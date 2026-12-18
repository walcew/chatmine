"""Ramo Windows do provider WhatsApp: lê o IndexedDB do wrapper WebView2.

No Windows o WhatsApp Desktop é um WebView2 e o histórico fica no IndexedDB/LevelDB
do Chromium (`web.whatsapp.com`). A metadata (quem, quando, tipo, reações, citações) é
plaintext; o texto mora cifrado em `msgRowOpaqueData` (AES-128-CBC) e é decifrado quando
dá para derivar a chave:

    chave = HKDF-SHA256(ikm=chave-mestra do `wawc_db_enc/keys`,
                        salt=`companion_enc_static`, info=`WebEncKeySalt`)

`companion_enc_static` é emitido pelo servidor no login e o app nunca o grava em disco —
só vive no heap do renderer enquanto o app roda. Sem ele (app fechado) a saída cai na
metadata com texto vazio, como antes.

As funções de normalização e de decifragem (`normalize_conversation`, `names_map`,
`normalize_message`, `aggregate_reactions`, `derive_opaque_key`, `decrypt_opaque`,
`opaque_text`) são puras — é o seam testado. A leitura real do LevelDB e a varredura de
memória ficam nas funções de I/O e são smoke manual.
"""

from __future__ import annotations

import atexit
import base64
import os
import pickle
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ...core.models import Account, Conversation, Message, Reaction, Session
from .store import APPLE_EPOCH, SELF_ID, apple_to_iso, conversation_type, resolve_sender

# Banco local não expira; o pipeline só exige uma data.
NEVER = datetime.max.replace(tzinfo=UTC)

MEDIA_TYPES = frozenset({"image", "video", "ptt", "audio", "document", "sticker", "ptv", "album"})

# shortcut: subconjunto conhecido dos tipos de sistema/notificação do WhatsApp Web (espelha
# o SYSTEM_TYPES do macOS); refinar com a sonda se algum tipo de sistema escapar. Na dúvida,
# o tipo é mantido (conteúdo real não entra aqui).
SYSTEM_TYPES = frozenset(
    {
        "gp2",
        "e2e_notification",
        "notification_template",
        "call_log",
        "message_history_notice",
        "protocol",
        "ciphertext",
    }
)

_LEVELDB = "https_web.whatsapp.com_0.indexeddb.leveldb"
_BLOB = "https_web.whatsapp.com_0.indexeddb.blob"


def _text(v: Any) -> str | None:
    """Campo textual do IndexedDB, ou None para ausente/sentinela `<Undefined>`."""
    return v if isinstance(v, str) and v else None


def epoch_to_iso(ts: Any) -> str | None:
    """Epoch em segundos (float) -> ISO em UTC (ms + Z), reusando o guard do macOS."""
    if not isinstance(ts, (int, float)):
        return None
    return apple_to_iso(ts - APPLE_EPOCH)


# --- normalizadores puros (seam testado) --------------------------------------


def names_map(contacts: Iterable[dict[str, Any]]) -> dict[str, str]:
    """Mapa JID -> nome a partir do store `contact`, chaveado por `id` (@lid) e por
    `phoneNumber` (@c.us), pois `from` de 1:1 é @c.us e `author` de grupo é @lid."""
    names: dict[str, str] = {}
    for c in contacts:
        display = (
            _text(c.get("name"))
            or _text(c.get("shortName"))
            or _text(c.get("verifiedName"))
            or _text(c.get("pushname"))
        )
        if not display:
            continue
        for key in (c.get("id"), c.get("phoneNumber")):
            if isinstance(key, str) and key:
                names[key] = display
    return names


def normalize_conversation(
    chat: dict[str, Any], group_meta: dict[str, Any] | None, names: dict[str, str]
) -> Conversation:
    """`chat` (+ `group-metadata` do mesmo JID) -> Conversation. 1:1 sem `name` cai no mapa."""
    jid = chat["id"]
    ctype = conversation_type(jid)
    subject = _text(group_meta.get("subject")) if group_meta else None
    return {
        "id": jid,
        "type": ctype,
        "topic": subject or _text(chat.get("name")) or names.get(jid) or "",
        "memberCount": (group_meta.get("size") if group_meta else None) if ctype == "group" else 2,
        "createdAt": epoch_to_iso(group_meta.get("creation")) if group_meta else None,
        "lastMessageTime": epoch_to_iso(chat.get("t")),
    }


def aggregate_reactions(records: Iterable[dict[str, Any]]) -> dict[str, list[Reaction]]:
    """Store `reactions` -> {chave-da-mensagem: [{key, count}]}, 1 reação por emoji
    por remetente (dedupe por `senderUserJid`; `parentMsgKey` casa com `message.id`)."""
    senders: dict[str, dict[str, set[Any]]] = {}
    for r in records:
        key = r.get("parentMsgKey")
        text = _text(r.get("reactionText"))
        if not isinstance(key, str) or not text:
            continue
        senders.setdefault(key, {}).setdefault(text, set()).add(r.get("senderUserJid"))
    return {
        key: [{"key": text, "count": len(s)} for text, s in by_text.items()]
        for key, by_text in senders.items()
    }


# --- texto da mensagem: derivação da chave e decifragem -----------------------


def derive_opaque_key(master: bytes, info: bytes, salt: bytes) -> bytes:
    """AES-128 do `msgRowOpaqueData`: HKDF-SHA256(chave-mestra, salt, info) -> 16 bytes."""
    return HKDF(algorithm=hashes.SHA256(), length=16, salt=salt, info=info).derive(master)


def decrypt_opaque(opaque: Any, key: bytes) -> bytes | None:
    """`msgRowOpaqueData` -> protobuf em claro; None se a chave não confere ou o envelope
    não é o esquema 1 (AES-CBC)."""
    if not isinstance(opaque, dict) or opaque.get("_scheme") != 1:
        return None
    data, iv = opaque.get("_data"), opaque.get("iv")
    if not isinstance(data, bytes) or not data or len(data) % 16 or iv is None:
        return None
    try:
        decryptor = Cipher(algorithms.AES(key), modes.CBC(bytes(iv))).decryptor()
        unpadder = padding.PKCS7(128).unpadder()
        return unpadder.update(decryptor.update(data) + decryptor.finalize()) + unpadder.finalize()
    except ValueError:  # padding inválido = chave errada
        return None


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if i >= len(buf):
            raise ValueError("varint truncado")
        byte = buf[i]
        i += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, i
        shift += 7
        if shift > 63:
            raise ValueError("varint longo demais")


def _proto_fields(buf: bytes) -> Iterator[tuple[int, int, Any]]:
    i = 0
    while i < len(buf):
        tag, i = _varint(buf, i)
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 2:
            length, i = _varint(buf, i)
            if i + length > len(buf):
                raise ValueError("campo truncado")
            value, i = buf[i : i + length], i + length
        elif wire == 1:
            value, i = buf[i : i + 8], i + 8
        elif wire == 5:
            value, i = buf[i : i + 4], i + 4
        else:
            raise ValueError(f"wire type {wire}")
        yield field, wire, value


def opaque_text(plain: bytes) -> str:
    """`MsgRowOpaqueData` -> texto. Campo 1 = `currentMsg`; dentro dele 1 = `body`,
    3 = `caption` (legenda de mídia). Em mídia sem legenda o `body` é a miniatura em
    base64 (JPEG/PNG) — não é texto e não sai."""
    try:
        for field, wire, value in _proto_fields(plain):
            if field != 1 or wire != 2:
                continue
            body = caption = ""
            for inner, inner_wire, inner_value in _proto_fields(value):
                if inner_wire != 2:
                    continue
                if inner == 1:
                    body = inner_value.decode("utf-8", "replace")
                elif inner == 3:
                    caption = inner_value.decode("utf-8", "replace")
            return caption or ("" if body.startswith(_THUMBNAIL) else body)
    except ValueError:
        return ""
    return ""


# prefixo base64 de imagem: campo `body` de mensagem de mídia carrega a miniatura.
_THUMBNAIL = ("/9j/", "iVBORw0KGgo")


def normalize_message(
    rec: dict[str, Any],
    conv: Conversation,
    names: dict[str, str],
    reactions: list[Reaction],
    *,
    include_raw: bool = False,
    content_text: str = "",
) -> Message:
    """Registro do store `message` -> Message. `content_text` vem de `decrypt_opaque` +
    `opaque_text`; vazio quando a chave do texto não pôde ser derivada."""
    raw_id = rec.get("id")
    from_me = isinstance(raw_id, str) and raw_id.split("_", 1)[0] == "true"
    # Em grupo o remetente é `author`; em 1:1 é `from`.
    author = rec.get("author")
    mri_candidate = author.get("_serialized") if isinstance(author, dict) else rec.get("from")
    mri, display = resolve_sender(
        from_me=from_me,
        mri=mri_candidate if isinstance(mri_candidate, str) else None,
        fallback="",
        names=names,
        conversation=conv,
    )
    mtype = _text(rec.get("type"))
    mimetype = _text(rec.get("mimetype"))
    attachments = []
    if mimetype or mtype in MEDIA_TYPES:
        # shortcut: sem mapa confiável mensagem->arquivo local no Windows, path/url/available
        # ficam nulos/false; cruzar com o mediaDownloads.db da sessão quando precisarem. Sem
        # campo de nome de arquivo no store, `name` é o rótulo do tipo da mídia.
        attachments.append(
            {
                "name": mtype,
                "contentType": mimetype or mtype,
                "contentUrl": None,
                "path": None,
                "url": None,
                "available": False,
            }
        )
    out: Message = {
        "id": raw_id if isinstance(raw_id, str) else _text(rec.get("internalId")),
        "conversationId": conv["id"],
        "conversationTopic": conv["topic"],
        "composetime": epoch_to_iso(rec.get("t")),
        "from": {"mri": mri, "displayName": display},
        "messagetype": mtype,
        "contentHtml": "",
        "contentText": content_text,
        # shortcut: isEdited fica falso; o estado de edição vem cifrado em
        # `message_edit_encrypted`, que não é decifrado.
        "isEdited": False,
        "parentMessageId": _text(rec.get("quotedStanzaID")),
        "reactions": reactions,
        "attachments": attachments,
    }
    if include_raw:
        out["raw"] = rec
    return out


# --- leitura do IndexedDB (smoke manual; fora do CI) ---------------------------


@dataclass
class WindowsStore:
    db: Any  # WrappedDatabase de "model-storage"
    names: dict[str, str]
    index: dict[str, list[dict[str, Any]]] | None = None  # conv_id -> registros de message
    reactions: dict[str, list[Reaction]] | None = None
    opaque_key: bytes | None = None  # None = sem chave: texto vazio
    raw_by_conv: dict[str, list[Any]] | None = None  # conv_id -> registros crus do LevelDB
    cache: dict[str, Any] | None = None  # mensagens já desserializadas de execuções anteriores


def _indexeddb_dirs() -> tuple[Path, Path]:
    local = os.environ.get("LOCALAPPDATA")
    if not local:
        raise RuntimeError("%LOCALAPPDATA% não definido no ambiente")
    pattern = "Packages/5319275A.WhatsAppDesktop_*/LocalCache/EBWebView/Default/IndexedDB"
    for idb_dir in sorted(Path(local).glob(pattern)):
        ldb = idb_dir / _LEVELDB
        if ldb.exists():
            return ldb, idb_dir / _BLOB
    raise FileNotFoundError(
        "IndexedDB do WhatsApp Desktop não encontrado em "
        f"{Path(local) / 'Packages/5319275A.WhatsAppDesktop_*'}"
    )


def _iter_store(db: Any, name: str) -> Iterator[dict[str, Any]]:
    # O handler é obrigatório: alguns registros não desserializam e sem ele a iteração
    # levanta IndexError; aqui são apenas pulados.
    store = db.get_object_store_by_name(name)
    for rec in store.iterate_records(
        live_only=True, bad_deserializer_data_handler=lambda k, v: None
    ):
        if isinstance(rec.value, dict):
            yield rec.value


def discover_accounts(profile: str | None) -> list[Account]:
    try:
        ldb, _ = _indexeddb_dirs()
    except (FileNotFoundError, RuntimeError):
        return []
    return [
        Account(id=profile or "personal", label="WhatsApp (local)", expires_at=NEVER, hint=str(ldb))
    ]


@contextmanager
def _leveldb_snapshot(leveldb_dir: Path) -> Iterator[Path]:
    """Cópia do LevelDB num temporário, para ler um diretório que o app está mexendo.

    Com o WhatsApp rodando, a compactação apaga `.ldb` já listados (e abre `.log` em escrita):
    o leitor levanta FileNotFoundError no meio da leitura. A cópia congela o estado; arquivos
    travados (LOCK) ou que somem durante a cópia são simplesmente pulados."""
    with tempfile.TemporaryDirectory(prefix="chatmine-leveldb-") as tmp:
        copy = Path(tmp) / leveldb_dir.name
        copy.mkdir()
        try:
            entries = list(leveldb_dir.iterdir())
        except OSError:
            entries = []
        for path in entries:
            try:
                if path.is_file():
                    shutil.copyfile(path, copy / path.name)
            except OSError:
                continue
        yield copy


def _local_storage(eb_dir: Path) -> dict[str, str]:
    """Valores do localStorage do app que interessam: `WebEncKeySalt` e o wid da conta."""
    from ccl_chromium_reader import ccl_chromium_localstorage as chromeless

    wanted = {"WebEncKeySalt", "last-wid-md"}
    out: dict[str, str] = {}
    with _leveldb_snapshot(eb_dir / "Local Storage" / "leveldb") as snapshot:
        try:
            db = chromeless.LocalStoreDb(snapshot)
        except Exception:
            return out
        for rec in db.iter_all_records():
            if rec.storage_key != "https://web.whatsapp.com":
                continue
            if (k := str(rec.script_key)) in wanted:
                out[k] = str(rec.value)
    return out


def _account_wid(eb_dir: Path) -> str:
    """`last-wid-md` do localStorage: identifica a conta logada no app."""
    return _local_storage(eb_dir).get("last-wid-md", "")


def _manifest_name(ldb: Path) -> str:
    """MANIFEST mais alto do LevelDB; muda se o IndexedDB for recriado."""
    try:
        names = sorted(p.name for p in ldb.iterdir() if p.name.startswith("MANIFEST-"))
    except OSError:
        return ""
    return names[-1] if names else ""


def _web_enc_salt(eb_dir: Path) -> bytes | None:
    """`WebEncKeySalt` do localStorage do app (o `info` do HKDF)."""
    value = _local_storage(eb_dir).get("WebEncKeySalt")
    if not value:
        return None
    try:
        return base64.b64decode(value.strip('"'))
    except Exception:
        return None


def _master_key(wrapped: Any) -> bytes | None:
    """IKM do HKDF: o `CryptoKey` do store `keys` em `wawc_db_enc`."""
    try:
        store = wrapped["wawc_db_enc"].get_object_store_by_name("keys")
    except KeyError:
        return None
    records = store.iterate_records(
        live_only=True, bad_deserializer_data_handler=lambda k, v: None
    )
    for rec in records:
        key = rec.value.get("key") if isinstance(rec.value, dict) else None
        key_data = getattr(key, "key_data", None)
        if key_data:
            return bytes(key_data)
    return None


def _reference_opaque(db: Any) -> list[tuple[bytes, bytes]]:
    """Alguns `msgRowOpaqueData` do esquema 1 para validar uma chave candidata."""
    refs: list[tuple[bytes, bytes]] = []
    for rec in _iter_store(db, "message"):
        opaque = rec.get("msgRowOpaqueData")
        if not isinstance(opaque, dict) or opaque.get("_scheme") != 1:
            continue
        data, iv = opaque.get("_data"), opaque.get("iv")
        if isinstance(data, bytes) and data and not len(data) % 16 and iv is not None:
            refs.append((bytes(iv), data))
            if len(refs) == 3:
                break
    return refs


_B64 = re.compile(rb"[A-Za-z0-9+/]{16,96}={0,2}")


def _renderer_pids() -> list[int]:
    """PIDs dos renderers WebView2 do WhatsApp Desktop (o heap JS é onde o segredo vive)."""
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='msedgewebview2.exe'\" | "
        "ForEach-Object { '{0}|{1}' -f $_.ProcessId, $_.CommandLine }"
    )
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for line in out.splitlines():
        pid, _, cmd = line.partition("|")
        if "WhatsAppDesktop" in cmd and "--type=renderer" in cmd and pid.isdigit():
            pids.append(int(pid))
    return pids


def _memory_chunks(pid: int) -> Iterator[bytes]:
    """Blocos legíveis da memória do processo, com sobreposição para não cortar token."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.ReadProcessMemory.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]

    class MBI(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_void_p),
            ("AllocationBase", ctypes.c_void_p),
            ("AllocationProtect", wintypes.DWORD),
            ("PartitionId", wintypes.WORD),
            ("RegionSize", ctypes.c_size_t),
            ("State", wintypes.DWORD),
            ("Protect", wintypes.DWORD),
            ("Type", wintypes.DWORD),
        ]

    k32.VirtualQueryEx.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.POINTER(MBI),
        ctypes.c_size_t,
    ]
    k32.VirtualQueryEx.restype = ctypes.c_size_t

    handle = k32.OpenProcess(0x0010 | 0x0400, False, pid)  # VM_READ | QUERY_INFORMATION
    if not handle:
        return
    chunk_size = 8 << 20
    buf = ctypes.create_string_buffer(chunk_size)
    read = ctypes.c_size_t(0)
    try:
        addr = 0
        mbi = MBI()
        while k32.VirtualQueryEx(
            handle, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)
        ):
            start, size = mbi.BaseAddress or 0, mbi.RegionSize
            if (
                mbi.State == 0x1000  # MEM_COMMIT
                and mbi.Protect in (0x02, 0x04, 0x08, 0x20, 0x40, 0x80)  # páginas legíveis
                and size < (512 << 20)
            ):
                tail = b""
                off, left = start, size
                while left > 0:
                    want = min(chunk_size, left)
                    if not (
                        k32.ReadProcessMemory(
                            handle, ctypes.c_void_p(off), buf, want, ctypes.byref(read)
                        )
                        and read.value
                    ):
                        break
                    data = buf.raw[: read.value]
                    yield tail + data
                    tail = data[-128:]
                    off += read.value
                    left -= read.value
            addr = start + size
            if addr > 0x7FFFFFFFFFFF:
                break
    finally:
        k32.CloseHandle(handle)


def scan_enc_static(valid: Callable[[bytes], bool]) -> bytes | None:
    """`companion_enc_static` (o `salt` do HKDF): o servidor manda no login e o app nunca
    grava em disco, então só existe no heap do renderer. Varre a memória do app atrás de
    tokens base64 e devolve o primeiro que `valid` aceitar."""
    seen: set[bytes] = set()
    for pid in _renderer_pids():
        for chunk in _memory_chunks(pid):
            for match in _B64.finditer(chunk):
                token = match.group(0)
                if token in seen:
                    continue
                seen.add(token)
                try:
                    raw = base64.b64decode(token + b"=" * (-len(token) % 4))
                except Exception:
                    continue
                if 8 <= len(raw) <= 64 and valid(raw):
                    return raw
    return None


def _opaque_key(wrapped: Any, eb_dir: Path) -> bytes | None:
    """Chave AES-128 do texto, ou None quando não dá para derivar (app fechado, perfil sem
    os segredos, etc.) — nesse caso a saída fica só com a metadata."""
    info = _web_enc_salt(eb_dir)
    master = _master_key(wrapped)
    refs = _reference_opaque(wrapped["model-storage"])
    if not info or not master or not refs:
        return None

    def valid(salt: bytes) -> bool:
        key = derive_opaque_key(master, info, salt)
        return all(
            decrypt_opaque({"_scheme": 1, "_data": data, "iv": iv}, key) is not None
            for iv, data in refs
        )

    salt = scan_enc_static(valid)
    return derive_opaque_key(master, info, salt) if salt else None


def authenticate(profile: str | None) -> Session:
    ldb, blob = _indexeddb_dirs()
    _patch_snappy()
    from ccl_chromium_reader import ccl_chromium_indexeddb as idb

    with _leveldb_snapshot(ldb) as snapshot:
        wrapped = idb.WrappedIndexDB(snapshot, blob)
    db = wrapped["model-storage"]
    account = Account(
        id=profile or "personal", label="WhatsApp (local)", expires_at=NEVER, hint=str(ldb)
    )
    eb_dir = ldb.parents[1]
    # conta + banco atual (MANIFEST novo = IndexedDB recreado) presos ao cache
    store_key = f"{_account_wid(eb_dir)}|{_manifest_name(ldb)}"
    cache = _load_cache(store_key)
    atexit.register(_save_cache, cache)
    return Session(
        account=account,
        expires_at=NEVER,
        self_id=SELF_ID,
        label=account.label,
        raw=WindowsStore(
            db=db,
            names=names_map(_iter_store(db, "contact")),
            opaque_key=_opaque_key(wrapped, eb_dir),
            cache=cache,
        ),
    )


def list_conversations(session: Session, start_time_ms: int) -> list[Conversation]:
    store: WindowsStore = session.raw
    start_s = start_time_ms / 1000
    groups = {
        g["id"]: g
        for g in _iter_store(store.db, "group-metadata")
        if isinstance(g.get("id"), str)
    }
    chats: dict[str, dict[str, Any]] = {}
    for c in _iter_store(store.db, "chat"):
        cid = c.get("id")
        if not isinstance(cid, str) or cid.endswith(("@status", "@broadcast")):
            continue
        prev = chats.get(cid)
        if prev is None or (c.get("t") or 0) >= (prev.get("t") or 0):
            chats[cid] = c  # store guarda versões; fica a de maior `t`
    convs = [
        normalize_conversation(c, groups.get(cid), store.names)
        for cid, c in chats.items()
        if not (isinstance(c.get("t"), (int, float)) and c["t"] < start_s)
    ]
    convs.sort(key=lambda x: x["lastMessageTime"] or "", reverse=True)
    return convs


def _patch_snappy() -> None:
    """Troca o snappy em Python puro do ccl_chromium_reader por um em C (cramjam), quando
    disponível: o parse do LevelDB cai de ~35 s para ~8 s."""
    try:
        import cramjam
    except ImportError:
        return
    from ccl_chromium_reader.storage_formats import ccl_leveldb

    class _FastSnappy:
        @staticmethod
        def decompress(buff: Any) -> bytes:
            return bytes(cramjam.snappy.decompress_raw(buff.read()))

    ccl_leveldb.ccl_simplesnappy = _FastSnappy


_DESERIALIZE_LOCK = threading.Lock()


def _index_raw_messages(db: Any) -> dict[str, list[Any]]:
    """Índice cru (sem desserializar valor) das mensagens vivas, por conversa.

    O store `message` tem dezenas de milhares de registros e desserializar cada um custa
    ~0,8 ms: agrupar pela chave (que já traz o id da conversa) deixa a desserialização
    para as conversas pedidas. De cada chave fica a versão de maior `seq` — o app regrava
    a linha quando o `ack` muda, e sem dedupe a mensagem saía repetida."""
    from ccl_chromium_reader import ccl_chromium_indexeddb as idb
    from ccl_chromium_reader.storage_formats import ccl_leveldb

    raw = db._raw_db
    store = db.get_object_store_by_name("message")
    prefix = idb.IndexedDb.make_prefix(db.db_number, store.object_store_id, 1)
    blob_prefix = idb.IndexedDb.make_prefix(db.db_number, store.object_store_id, 3)
    newest: dict[bytes, Any] = {}
    blobs: list[Any] = []
    for rec in raw._fetched_records:
        if rec.key.startswith(prefix):
            if rec.state != ccl_leveldb.KeyState.Live:
                continue
            prev = newest.get(rec.user_key)
            if prev is None or rec.seq > prev.seq:
                newest[rec.user_key] = rec
        elif rec.key.startswith(blob_prefix):
            blobs.append(rec)
    out: dict[str, list[Any]] = {}
    for user_key, rec in newest.items():
        try:
            mid = idb.IdbKey(user_key[len(prefix) :]).value
        except Exception:
            continue
        if not isinstance(mid, str):
            continue
        parts = mid.split("_")  # fromMe_remoteJid_stanza[_participant]
        if len(parts) >= 3:
            out.setdefault(parts[1], []).append(rec)
    for recs in out.values():
        recs.extend(blobs)  # valores grandes (wrapping 0x11) precisam dos blobs do store
    return out


def _conv_records(store: WindowsStore, conv_id: str) -> list[dict[str, Any]]:
    """Mensagens desserializadas de uma conversa, a partir do índice cru."""
    if store.raw_by_conv is None:
        with _DESERIALIZE_LOCK:
            if store.raw_by_conv is None:
                store.raw_by_conv = _index_raw_messages(store.db)
    records = store.raw_by_conv.get(conv_id) or []
    if not records:
        return []
    by_conv = store.cache.setdefault("by_conv", {}) if store.cache is not None else {}
    cached: dict[bytes, tuple[int, dict[str, Any]]] = by_conv.get(conv_id, {})
    pending = [
        r for r in records if (hit := cached.get(r.user_key)) is None or hit[0] != r.seq
    ]
    fresh = _deserialize_records(store, pending) if pending else {}
    merged: dict[bytes, tuple[int, dict[str, Any]]] = {}
    for r in records:
        hit = cached.get(r.user_key)
        if hit is not None and hit[0] == r.seq:
            merged[r.user_key] = hit
        elif (value := fresh.get(r.seq)) is not None:
            merged[r.user_key] = (r.seq, value)
    if store.cache is not None and (pending or len(merged) != len(cached)):
        by_conv[conv_id] = merged
        store.cache["dirty"] = True
    return [value for _, value in merged.values()]


def _deserialize_records(store: WindowsStore, records: list[Any]) -> dict[int, dict[str, Any]]:
    """Desserializa os valores V8 desses registros; devolve {seq: valor}."""
    raw_db = store.db._raw_db
    obj_store = store.db.get_object_store_by_name("message")
    # a lib itera `_fetched_records`: troca-se pela lista pedida só durante a leitura
    with _DESERIALIZE_LOCK:
        saved = raw_db._fetched_records
        raw_db._fetched_records = records
        try:
            out: dict[int, dict[str, Any]] = {}
            for rec in obj_store.iterate_records(
                live_only=True, bad_deserializer_data_handler=lambda k, v: None
            ):
                if isinstance(rec.value, dict):
                    out[rec.ldb_seq_no] = rec.value
            return out
        finally:
            raw_db._fetched_records = saved


def _cache_root() -> Path:
    if sys.platform == "win32" and (local := os.environ.get("LOCALAPPDATA")):
        return Path(local) / "chatmine" / "whatsapp"
    return Path.home() / "Library" / "Caches" / "chatmine" / "whatsapp"


def _load_cache(key: str) -> dict[str, Any]:
    """Cache das mensagens já desserializadas, preso à conta e ao arquivo do banco.

    Guarda o dict cru do registro (com o blob cifrado), não o texto. A chave é o
    `user_key` mais o `seq`: se o app regrava a linha (um `ack` novo, por exemplo) o
    `seq` sobe e só ela é desserializada de novo."""
    path = _cache_root() / "messages.pickle"
    try:
        with path.open("rb") as f:
            cache = pickle.load(f)
    except Exception:
        return {"key": key, "by_conv": {}}
    if not isinstance(cache, dict) or cache.get("key") != key:
        return {"key": key, "by_conv": {}}
    return cache


def _save_cache(cache: dict[str, Any]) -> None:
    if not cache.get("dirty"):
        return
    cache.pop("dirty", None)
    try:
        root = _cache_root()
        root.mkdir(parents=True, exist_ok=True)
        tmp = root / ".messages.pickle.part"
        with tmp.open("wb") as f:
            pickle.dump(cache, f, protocol=pickle.HIGHEST_PROTOCOL)
        tmp.replace(root / "messages.pickle")
    except Exception:
        cache["dirty"] = True


def iter_messages(
    session: Session,
    conv: Conversation,
    start_time_ms: int,
    *,
    include_system: bool = False,
    include_raw: bool = False,
) -> Iterator[Message]:
    store: WindowsStore = session.raw
    if store.index is None:
        store.index = {}
    if store.reactions is None:
        store.reactions = aggregate_reactions(_iter_store(store.db, "reactions"))
    reactions = store.reactions
    if conv["id"] not in store.index:
        store.index[conv["id"]] = _conv_records(store, conv["id"])
    start_s = start_time_ms / 1000
    bucket = [
        r
        for r in store.index[conv["id"]]
        if isinstance(r.get("t"), (int, float)) and r["t"] >= start_s
    ]
    bucket.sort(key=lambda r: r.get("t") or 0, reverse=True)
    for rec in bucket:
        if not include_system and _text(rec.get("type")) in SYSTEM_TYPES:
            continue
        text = ""
        if store.opaque_key is not None:
            plain = decrypt_opaque(rec.get("msgRowOpaqueData"), store.opaque_key)
            if plain is not None:
                text = opaque_text(plain)
        yield normalize_message(
            rec,
            conv,
            store.names,
            reactions.get(rec.get("id") or "", []),
            include_raw=include_raw,
            content_text=text,
        )
