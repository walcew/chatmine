"""Ramo Windows do provider WhatsApp: lê a metadata do IndexedDB do wrapper WebView2.

No Windows o WhatsApp Desktop é um WebView2 e o histórico fica no IndexedDB/LevelDB
do Chromium (`web.whatsapp.com`). O corpo das mensagens é um blob cifrado
(`msgRowOpaqueData`), que NÃO é lido: a saída traz só metadata (quem, quando, tipo,
reações, citações), no mesmo schema canônico do macOS, com texto vazio.

As funções de normalização (`normalize_conversation`, `names_map`, `normalize_message`,
`aggregate_reactions`) são puras sobre dicts de registro — é o seam testado. A leitura
real do LevelDB (lenta, exige dado vivo) fica nas funções de I/O e é smoke manual.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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


def normalize_message(
    rec: dict[str, Any],
    conv: Conversation,
    names: dict[str, str],
    reactions: list[Reaction],
    *,
    include_raw: bool = False,
) -> Message:
    """Registro do store `message` -> Message. Texto vazio (corpo cifrado)."""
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
        # shortcut: corpo cifrado em msgRowOpaqueData; contentText vazio no Windows até
        # decodificar o blob. Mesmo motivo para isEdited: estado de edição vem cifrado.
        "contentText": "",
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


def authenticate(profile: str | None) -> Session:
    ldb, blob = _indexeddb_dirs()
    from ccl_chromium_reader import ccl_chromium_indexeddb as idb

    db = idb.WrappedIndexDB(ldb, blob)["model-storage"]
    account = Account(
        id=profile or "personal", label="WhatsApp (local)", expires_at=NEVER, hint=str(ldb)
    )
    return Session(
        account=account,
        expires_at=NEVER,
        self_id=SELF_ID,
        label=account.label,
        raw=WindowsStore(db=db, names=names_map(_iter_store(db, "contact"))),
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


def _build_index(
    db: Any, start_s: float
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[Reaction]]]:
    # shortcut: varre o store `message` inteiro (sem índice por chat/tempo exposto pela lib);
    # quando o volume incomodar, buscar um seek por prefixo de chave.
    buckets: dict[str, list[dict[str, Any]]] = {}
    for v in _iter_store(db, "message"):
        t = v.get("t")
        mid = v.get("id")
        if not isinstance(t, (int, float)) or t < start_s or not isinstance(mid, str):
            continue
        parts = mid.split("_")
        if len(parts) >= 3:
            buckets.setdefault(parts[1], []).append(v)  # id = fromMe_remoteJid_stanza[_participant]
    return buckets, aggregate_reactions(_iter_store(db, "reactions"))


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
        store.index, store.reactions = _build_index(store.db, start_time_ms / 1000)
    reactions = store.reactions or {}
    bucket = sorted(store.index.get(conv["id"], []), key=lambda r: r.get("t") or 0, reverse=True)
    for rec in bucket:
        if not include_system and _text(rec.get("type")) in SYSTEM_TYPES:
            continue
        yield normalize_message(
            rec, conv, store.names, reactions.get(rec.get("id") or "", []), include_raw=include_raw
        )
