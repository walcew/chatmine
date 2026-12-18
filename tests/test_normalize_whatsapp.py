from pathlib import Path

from chatmine.providers.whatsapp._windows import (
    aggregate_reactions,
    epoch_to_iso,
    names_map,
)
from chatmine.providers.whatsapp._windows import normalize_conversation as win_conversation
from chatmine.providers.whatsapp._windows import normalize_message as win_message
from chatmine.providers.whatsapp.store import (
    SELF_ID,
    apple_to_iso,
    conversation_type,
    ms_to_apple,
    normalize_conversation,
    normalize_message,
)

GROUP = {"id": "123@g.us", "type": "group", "topic": "Família"}
DM = {"id": "5561999999999@s.whatsapp.net", "type": "oneOnOne", "topic": "Fulano"}
NAMES = {"111@lid": "Beltrano (agenda)"}
MEDIA = Path("/wa/Message")


def test_apple_epoch_roundtrip():
    assert apple_to_iso(0) == "2001-01-01T00:00:00.000Z"
    assert apple_to_iso(None) is None
    assert apple_to_iso(1e12) is None  # fora de 1..9999
    assert apple_to_iso(-1e12) is None
    assert ms_to_apple(978307200_000) == 0


def test_conversation_type():
    assert conversation_type("123@g.us") == "group"
    assert conversation_type("55@s.whatsapp.net") == "oneOnOne"
    assert conversation_type("99@lid") == "oneOnOne"
    assert conversation_type("x@newsletter") == "other"


def test_normalize_conversation():
    conv = normalize_conversation(
        {"ZCONTACTJID": "123@g.us", "ZPARTNERNAME": "Família", "ZLASTMESSAGEDATE": 0,
         "ZCREATIONDATE": None, "member_count": 7}
    )
    assert conv == {
        "id": "123@g.us", "type": "group", "topic": "Família", "memberCount": 7,
        "createdAt": None, "lastMessageTime": "2001-01-01T00:00:00.000Z",
    }


def test_group_sender_resolved_from_names():
    row = {"Z_PK": 1, "ZSTANZAID": "ABC", "ZMESSAGEDATE": 0, "ZISFROMME": 0,
           "ZMESSAGETYPE": 0, "ZTEXT": "oi", "ZMEMBERJID": "111@lid", "ZFIRSTNAME": "Bel"}
    out = normalize_message(row, GROUP, NAMES, MEDIA)
    assert out["id"] == "ABC"
    assert out["from"] == {"mri": "111@lid", "displayName": "Beltrano (agenda)"}
    assert out["conversationTopic"] == "Família"
    assert out["contentText"] == "oi"
    assert out["messagetype"] == "text"
    assert "raw" not in out


def test_dm_sender_falls_back_to_topic_and_self():
    incoming = {"Z_PK": 2, "ZISFROMME": 0, "ZFROMJID": DM["id"], "ZMESSAGETYPE": 0}
    assert normalize_message(incoming, DM, {}, MEDIA)["from"]["displayName"] == "Fulano"
    mine = {"Z_PK": 3, "ZISFROMME": 1, "ZMESSAGETYPE": 0}
    assert normalize_message(mine, DM, {}, MEDIA)["from"]["mri"] == SELF_ID


def test_media_attachment_and_raw(tmp_path):
    media = tmp_path / "Message"  # raiz absoluta por SO: /wa/Message não é absoluto no Windows
    row = {"Z_PK": 4, "ZISFROMME": 1, "ZMESSAGETYPE": 8, "ZTEXT": None,
           "media_title": "contrato.pdf", "media_path": "Media/x/contrato.pdf"}
    out = normalize_message(row, DM, {}, media, include_raw=True)
    assert out["id"] == "4"
    assert out["contentText"] == ""
    full = media / "Media/x/contrato.pdf"
    assert out["attachments"] == [
        {"name": "contrato.pdf", "contentType": "document",
         "contentUrl": full.as_uri(),
         "path": str(full), "url": None, "available": False}
    ]
    assert out["raw"] == row


def test_media_available_when_file_exists(tmp_path):
    (tmp_path / "Media").mkdir()
    (tmp_path / "Media" / "foto.jpg").write_bytes(b"x")
    row = {"Z_PK": 5, "ZISFROMME": 1, "ZMESSAGETYPE": 1, "media_path": "Media/foto.jpg"}
    att = normalize_message(row, DM, {}, tmp_path)["attachments"][0]
    assert att["path"] == str(tmp_path / "Media" / "foto.jpg")
    assert att["available"] is True


# --- ramo Windows (IndexedDB): normalizadores puros ---------------------------

GROUP_W = {"id": "120363000000000001@g.us", "type": "group", "topic": "Equipe Exemplo"}
DM_W = {"id": "100000000000000001@lid", "type": "oneOnOne", "topic": "Contato Exemplo"}


def test_win_conversation_type_cus():
    assert conversation_type("5511900000001@c.us") == "oneOnOne"


def test_win_epoch_to_iso():
    assert epoch_to_iso(0) == "1970-01-01T00:00:00.000Z"
    assert epoch_to_iso(None) is None
    assert epoch_to_iso("<Undefined>") is None  # sentinela do IndexedDB vira "sem hora"
    assert epoch_to_iso(1712363595.0).endswith("Z")


def test_win_names_map_keys_and_priority():
    nm = names_map(
        [
            {"id": "100000000000000002@lid", "name": "Fulano de Tal", "shortName": "Fulano",
             "phoneNumber": "5511900000002@c.us"},
            {"id": "100000000000000003@lid", "pushname": "Ciclano",
             "phoneNumber": "5511900000003@c.us"},
            {"id": "x@lid"},  # sem nome: ignorado
        ]
    )
    assert nm["100000000000000002@lid"] == "Fulano de Tal"  # name > shortName
    assert nm["5511900000002@c.us"] == "Fulano de Tal"  # também chaveado por telefone
    assert nm["5511900000003@c.us"] == "Ciclano"  # cai no pushname
    assert "x@lid" not in nm


def test_win_conversation_group_and_dm():
    chat = {"id": "120363000000000001@g.us", "name": "Equipe Exemplo", "t": 1797593697.0}
    meta = {"id": "120363000000000001@g.us", "subject": "Equipe Exemplo", "creation": 1712363595.0,
            "size": 5}
    conv = win_conversation(chat, meta, {})
    assert conv == {
        "id": "120363000000000001@g.us", "type": "group", "topic": "Equipe Exemplo",
        "memberCount": 5, "createdAt": epoch_to_iso(1712363595.0),
        "lastMessageTime": epoch_to_iso(1797593697.0),
    }
    # 1:1 sem `name` no chat: topic resolvido pelo mapa de contatos
    dm = win_conversation(
        {"id": "100000000000000004@lid", "t": 1750701465.0},
        None,
        {"100000000000000004@lid": "Contato Exemplo"},
    )
    assert dm["type"] == "oneOnOne"
    assert dm["topic"] == "Contato Exemplo"
    assert dm["memberCount"] == 2
    assert dm["createdAt"] is None


def test_win_group_sender_from_author():
    rec = {"id": "false_120363000000000001@g.us_ABC_100000000000000005@lid", "type": "chat",
           "t": 1797593697.0, "from": "5511900000004@c.us",
           "author": {"server": "lid", "user": "100000000000000005",
                      "_serialized": "100000000000000005@lid"}}
    out = win_message(rec, GROUP_W, {"100000000000000005@lid": "Fulano Grupo"}, [])
    assert out["from"] == {"mri": "100000000000000005@lid", "displayName": "Fulano Grupo"}
    assert out["conversationId"] == "120363000000000001@g.us"
    assert out["contentText"] == ""  # sem content_text (chave do texto não derivada)
    assert out["contentHtml"] == ""
    assert out["isEdited"] is False
    assert "raw" not in out


def test_win_self_message_and_dm_fallback():
    mine = {"id": "true_100000000000000001@lid_3B32AB", "type": "chat", "t": 0.0, "from": "me@c.us"}
    out = win_message(mine, DM_W, {}, [])
    assert out["from"] == {"mri": SELF_ID, "displayName": "Eu"}
    # 1:1 recebida sem nome no mapa: cai no topic da conversa
    incoming = {"id": "false_100000000000000001@lid_3B32CD", "type": "chat", "t": 0.0,
                "from": "5511900000001@c.us"}
    assert win_message(incoming, DM_W, {}, [])["from"]["displayName"] == "Contato Exemplo"


def test_win_quoted_and_media_and_raw():
    rec = {"id": "false_100000000000000001@lid_3B324E", "type": "image", "t": 1776792107.0,
           "from": "5511900000001@c.us", "mimetype": "image/jpeg",
           "quotedStanzaID": "3B00000000000000000001"}
    out = win_message(rec, DM_W, {}, [], include_raw=True)
    assert out["parentMessageId"] == "3B00000000000000000001"
    assert out["messagetype"] == "image"
    assert out["attachments"] == [
        {"name": "image", "contentType": "image/jpeg", "contentUrl": None,
         "path": None, "url": None, "available": False}
    ]
    assert out["raw"] == rec


def test_win_reactions_aggregated():
    recs = [
        {"parentMsgKey": "false_g_AB_168@lid", "reactionText": "A", "senderUserJid": "a@c.us"},
        {"parentMsgKey": "false_g_AB_168@lid", "reactionText": "A", "senderUserJid": "a@c.us"},
        {"parentMsgKey": "false_g_AB_168@lid", "reactionText": "A", "senderUserJid": "b@c.us"},
        {"parentMsgKey": "false_g_AB_168@lid", "reactionText": "B", "senderUserJid": "c@c.us"},
        {"parentMsgKey": "other", "reactionText": "", "senderUserJid": "x@c.us"},  # vazio: ignora
    ]
    agg = aggregate_reactions(recs)
    assert "other" not in agg  # reação retirada (texto vazio) não entra
    msg = {"id": "false_g_AB_168@lid", "type": "chat", "t": 0.0, "from": "z@c.us"}
    out = win_message(msg, GROUP_W, {}, agg.get("false_g_AB_168@lid", []))
    assert {r["key"]: r["count"] for r in out["reactions"]} == {"A": 2, "B": 1}


def test_win_iter_messages_filters_system_types():
    # O ramo Windows espelha o macOS: sem include_system, tipos de sistema/notificação saem.
    from datetime import UTC, datetime

    from chatmine.core.models import Account, Session
    from chatmine.providers.whatsapp._windows import WindowsStore, iter_messages

    conv = {"id": "x@c.us", "type": "oneOnOne", "topic": "X"}
    recs = [
        {"id": "false_x@c.us_A", "t": 100.0, "type": "chat"},
        {"id": "false_x@c.us_B", "t": 99.0, "type": "e2e_notification"},
        {"id": "false_x@c.us_C", "t": 98.0, "type": "gp2"},
    ]
    never = datetime.max.replace(tzinfo=UTC)
    account = Account(id="personal", label="WhatsApp (local)", expires_at=never)
    store = WindowsStore(db=None, names={}, index={"x@c.us": recs}, reactions={})
    session = Session(account=account, expires_at=never, self_id="self", label="", raw=store)

    assert [m["id"] for m in iter_messages(session, conv, 0)] == ["false_x@c.us_A"]
    assert len(list(iter_messages(session, conv, 0, include_system=True))) == 3


def test_win_opaque_text_decrypts_and_parses():
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    from chatmine.providers.whatsapp._windows import (
        decrypt_opaque,
        derive_opaque_key,
        opaque_text,
    )

    def field(tag, *parts):  # tag de 1 byte; length de 1 byte basta para os vetores do teste
        body = b"".join(parts)
        return bytes([tag, len(body)]) + body

    key = derive_opaque_key(b"m" * 128, b"i" * 128, b"s" * 32)
    assert len(key) == 16

    plain = field(0x0A, field(0x0A, b"oi"))  # currentMsg.body
    assert opaque_text(plain) == "oi"
    assert opaque_text(field(0x0A, field(0x1A, b"legenda"))) == "legenda"  # caption
    # mídia: o `body` é a miniatura em base64 — só a legenda vale
    thumb = field(0x0A, field(0x0A, b"/9j/4AAQSkZJRg"), field(0x1A, b"foto"))
    assert opaque_text(thumb) == "foto"
    assert opaque_text(field(0x0A, field(0x0A, b"/9j/4AAQSkZJRg"))) == ""
    assert opaque_text(b"\xff\xff\xff") == ""  # lixo: não explode

    iv = bytes(range(16))
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    envelope = {
        "_scheme": 1,
        "_keyId": 1,
        "iv": tuple(iv),
        "_data": encryptor.update(padded) + encryptor.finalize(),
    }
    assert opaque_text(decrypt_opaque(envelope, key)) == "oi"
    assert decrypt_opaque(envelope, b"k" * 16) is None  # chave errada: padding inválido
    assert decrypt_opaque({**envelope, "_scheme": 2}, key) is None
    assert decrypt_opaque(None, key) is None
    assert win_message({"id": "x", "type": "chat"}, DM_W, {}, [], content_text="oi")[
        "contentText"
    ] == "oi"
