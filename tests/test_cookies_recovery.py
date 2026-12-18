import os
import sqlite3
import sys
import types
from pathlib import Path

from chatmine.secrets import ChromiumVault, cookies
from chatmine.secrets.cookies import CookieRow, read_cookies

EXPECTED = CookieRow(
    host="teams.microsoft.com", name="authtoken", value="tok-123", path="/", last_access_utc=42
)


def _write_cookie_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE cookies "
        "(host_key TEXT, name TEXT, path TEXT, encrypted_value BLOB, last_access_utc INTEGER)"
    )
    conn.execute(
        "INSERT INTO cookies VALUES (?, ?, ?, ?, ?)",
        ("teams.microsoft.com", "authtoken", "/", b"tok-123", 42),
    )
    conn.commit()
    conn.close()


def _install_fake_backend(monkeypatch, read_locked_file):
    # O _backend real levanta RuntimeError no import fora de darwin/win32; um falso
    # mantém o teste determinístico e sem a leitura nativa (ctypes).
    fake = types.ModuleType("chatmine.secrets._backend")

    class BackendError(RuntimeError):
        pass

    fake.BackendError = BackendError
    fake.get_master_key = lambda vault: b"\x00" * 32
    fake.decrypt_cookie = lambda ev, key: bytes(ev)  # devolve o plaintext como está
    fake.read_locked_file = read_locked_file
    monkeypatch.setitem(sys.modules, "chatmine.secrets._backend", fake)


def _vault(cookie_db: Path) -> ChromiumVault:
    return ChromiumVault(
        keychain_service="Some Safe Storage",
        cookie_names=("authtoken", "skypetoken_asm"),
        host_filters=("%teams.microsoft.com%", "%asm.skype.com"),
        cookie_dbs=lambda profile: [cookie_db],
        local_state=lambda: Path("/nonexistent"),
    )


def test_recovers_locked_db_on_windows(tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite"  # a "cópia legível" que o hook devolve
    _write_cookie_db(source)

    recovered = []

    def read_locked_file(path):
        recovered.append(Path(path))
        return source.read_bytes()

    _install_fake_backend(monkeypatch, read_locked_file)

    temps = []
    real_mkstemp = cookies.tempfile.mkstemp

    def spy_mkstemp(*a, **k):
        fd, p = real_mkstemp(*a, **k)
        temps.append(p)
        return fd, p

    monkeypatch.setattr(cookies.tempfile, "mkstemp", spy_mkstemp)
    monkeypatch.setattr(cookies.sys, "platform", "win32")

    missing = tmp_path / "locked" / "Cookies"  # não existe: o connect direto falha
    rows = read_cookies(_vault(missing))

    assert rows == [EXPECTED]
    assert recovered == [missing]
    assert temps and not os.path.exists(temps[0])  # temp apagado ao fim


def test_happy_path_opens_directly(tmp_path, monkeypatch):
    db = tmp_path / "Cookies"
    _write_cookie_db(db)

    recovered = []
    _install_fake_backend(monkeypatch, lambda path: recovered.append(path) or b"")

    rows = read_cookies(_vault(db))

    assert rows == [EXPECTED]
    assert recovered == []  # arquivo abre direto: recuperação não é usada
