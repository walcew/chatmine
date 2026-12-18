from __future__ import annotations

import base64
import ctypes
import json
import threading
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class BackendError(RuntimeError):
    pass


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _dpapi_unprotect(data: bytes) -> bytes:
    """Chama Win32 CryptUnprotectData num blob DPAPI de escopo de usuário."""
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL

    buf = (ctypes.c_byte * len(data)).from_buffer_copy(data)
    in_blob = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)
    )
    if not ok:
        err = ctypes.get_last_error()
        raise BackendError(
            f"CryptUnprotectData falhou (WinError {err}). "
            f"Rodando sob o mesmo usuário que logou no app?"
        )
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


@lru_cache(maxsize=4)
def get_master_key(local_state_path: Path) -> bytes:
    ls = Path(local_state_path)
    if not ls.exists():
        raise BackendError(f"Local State não encontrado: {ls}")
    data = json.loads(ls.read_text(encoding="utf-8"))
    os_crypt = data.get("os_crypt") or {}
    enc_key_b64 = os_crypt.get("encrypted_key")
    app_bound = os_crypt.get("app_bound_encrypted_key")
    if not enc_key_b64:
        if app_bound:
            raise BackendError(
                "Este perfil usa app-bound encryption (v20). Para decriptar "
                "a chave seria necessário executar como SYSTEM (ex.: "
                "`psexec -s -i`). Alternativa: rode logado no mesmo usuário "
                "do app e SEM app-bound, ou use SharpChromium/DonPAPI "
                "externamente para despejar a chave."
            )
        raise BackendError("Local State não contém os_crypt.encrypted_key — formato desconhecido.")
    raw = base64.b64decode(enc_key_b64)
    if raw[:5] != b"DPAPI":
        raise BackendError(f"Prefixo inesperado em encrypted_key: {raw[:5]!r}")
    key = _dpapi_unprotect(raw[5:])
    if len(key) != 32:
        raise BackendError(
            f"Master key com tamanho inesperado: {len(key)} bytes (esperado 32 p/ AES-256-GCM)"
        )
    return key


def decrypt_cookie(encrypted: bytes, key: bytes) -> bytes:
    if encrypted.startswith(b"v20"):
        raise BackendError(
            "Cookie v20 (app-bound) detectado. Ver orientação em get_master_key() — "
            "precisa rodar como SYSTEM."
        )
    if not encrypted.startswith(b"v10"):
        raise BackendError(f"prefixo não suportado no Windows: {encrypted[:4]!r}")
    # Layout v10 (Windows): [3 prefix][12 nonce][ciphertext][16 tag]
    nonce = encrypted[3:15]
    ct_and_tag = encrypted[15:]
    aesgcm = AESGCM(key)
    try:
        return aesgcm.decrypt(nonce, ct_and_tag, associated_data=None)
    except Exception as e:  # cryptography levanta InvalidTag
        raise BackendError(f"AES-GCM falhou: {e}") from e


# --- Leitura de arquivo travado (New Teams mantém o SQLite de cookies com trava
# exclusiva enquanto roda). Lê o conteúdo a partir do próprio processo dono, sem
# elevação: acha-o pelo RestartManager, duplica o handle do arquivo, mapeia e copia.

_PROCESS_DUP_HANDLE = 0x0040
_PROCESS_QUERY_INFORMATION = 0x0400
_DUPLICATE_SAME_ACCESS = 0x0002
_PROCESS_HANDLE_INFORMATION = 51
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
_FILE_TYPE_DISK = 1
_FILE_MAP_READ = 4
_PAGE_READONLY = 2

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")
_rm = ctypes.WinDLL("rstrtmgr", use_last_error=True)

_k32.OpenProcess.restype = wintypes.HANDLE
_k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_k32.GetCurrentProcess.restype = wintypes.HANDLE
_k32.DuplicateHandle.argtypes = [
    wintypes.HANDLE,
    wintypes.HANDLE,
    wintypes.HANDLE,
    ctypes.POINTER(wintypes.HANDLE),
    wintypes.DWORD,
    wintypes.BOOL,
    wintypes.DWORD,
]
_k32.GetFileType.argtypes = [wintypes.HANDLE]
_k32.GetFinalPathNameByHandleW.argtypes = [
    wintypes.HANDLE,
    wintypes.LPWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]
_k32.CreateFileMappingW.restype = wintypes.HANDLE
_k32.CreateFileMappingW.argtypes = [
    wintypes.HANDLE,
    ctypes.c_void_p,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPCWSTR,
]
_k32.MapViewOfFile.restype = ctypes.c_void_p
_k32.MapViewOfFile.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    ctypes.c_size_t,
]
_k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
_k32.GetFileSizeEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong)]
_ntdll.NtQueryInformationProcess.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    ctypes.c_void_p,
    wintypes.ULONG,
    ctypes.POINTER(wintypes.ULONG),
]
_ntdll.NtQueryInformationProcess.restype = ctypes.c_ulong


class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]


class _RM_UNIQUE_PROCESS(ctypes.Structure):
    _fields_ = [("dwProcessId", wintypes.DWORD), ("ProcessStartTime", _FILETIME)]


class _RM_PROCESS_INFO(ctypes.Structure):
    _fields_ = [
        ("Process", _RM_UNIQUE_PROCESS),
        ("strAppName", wintypes.WCHAR * 256),
        ("strServiceShortName", wintypes.WCHAR * 64),
        ("ApplicationType", ctypes.c_int),
        ("AppStatus", wintypes.ULONG),
        ("TSSessionId", wintypes.DWORD),
        ("bRestartable", wintypes.BOOL),
    ]


class _HANDLE_ENTRY(ctypes.Structure):
    _fields_ = [
        ("HandleValue", wintypes.HANDLE),
        ("HandleCount", ctypes.c_size_t),
        ("PointerCount", ctypes.c_size_t),
        ("GrantedAccess", wintypes.ULONG),
        ("ObjectTypeIndex", wintypes.ULONG),
        ("HandleAttributes", wintypes.ULONG),
        ("Reserved", wintypes.ULONG),
    ]


def _lockers(path: Path) -> list[int]:
    """PIDs dos processos que mantêm `path` aberto, via RestartManager."""
    sess = wintypes.DWORD()
    key = ctypes.create_unicode_buffer(33)
    if _rm.RmStartSession(ctypes.byref(sess), 0, key) != 0:
        raise BackendError("RmStartSession falhou")
    try:
        arr = (wintypes.LPCWSTR * 1)(str(path))
        if _rm.RmRegisterResources(sess, 1, arr, 0, None, 0, None) != 0:
            raise BackendError("RmRegisterResources falhou")
        needed = wintypes.UINT()
        n = wintypes.UINT(0)
        reason = wintypes.DWORD()
        _rm.RmGetList(sess, ctypes.byref(needed), ctypes.byref(n), None, ctypes.byref(reason))
        infos = (_RM_PROCESS_INFO * max(needed.value, 1))()
        n = wintypes.UINT(needed.value)
        r = _rm.RmGetList(sess, ctypes.byref(needed), ctypes.byref(n), infos, ctypes.byref(reason))
        if r != 0:
            raise BackendError("RmGetList falhou")
        return [infos[i].Process.dwProcessId for i in range(n.value)]
    finally:
        _rm.RmEndSession(sess)


def _handles(hproc: wintypes.HANDLE) -> list[_HANDLE_ENTRY]:
    """Handles abertos pelo processo (ProcessHandleInformation)."""
    size = 1 << 16
    while True:
        buf = ctypes.create_string_buffer(size)
        ret = wintypes.ULONG()
        st = _ntdll.NtQueryInformationProcess(
            hproc, _PROCESS_HANDLE_INFORMATION, buf, size, ctypes.byref(ret)
        )
        if st == _STATUS_INFO_LENGTH_MISMATCH:
            size = max(size * 2, ret.value + 4096)
            continue
        if st != 0:
            raise BackendError(f"NtQueryInformationProcess falhou: {st:#x}")
        n = ctypes.c_size_t.from_buffer(buf).value
        base = ctypes.sizeof(ctypes.c_size_t) * 2
        return list((_HANDLE_ENTRY * n).from_buffer_copy(buf, base))


def _final_path(handle: wintypes.HANDLE, timeout: float = 1.0) -> str | None:
    """Caminho final do arquivo de `handle`, ou None.

    Roda numa thread com timeout porque GetFinalPathNameByHandleW pode travar em
    handles que não são de disco (pipes, sockets).
    """
    out: dict[str, str] = {}

    def run() -> None:
        if _k32.GetFileType(handle) != _FILE_TYPE_DISK:
            return
        b = ctypes.create_unicode_buffer(1024)
        if _k32.GetFinalPathNameByHandleW(handle, b, 1024, 0):
            out["p"] = b.value

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    return out.get("p")


def _read_mapping(handle: wintypes.HANDLE) -> bytes | None:
    """Mapeia e copia o conteúdo de `handle`; None se o handle não permite o mapeamento."""
    size = ctypes.c_longlong()
    _k32.GetFileSizeEx(handle, ctypes.byref(size))
    mapping = _k32.CreateFileMappingW(handle, None, _PAGE_READONLY, 0, 0, None)
    if not mapping:
        return None
    view = _k32.MapViewOfFile(mapping, _FILE_MAP_READ, 0, 0, 0)
    if not view:
        _k32.CloseHandle(mapping)
        return None
    try:
        return ctypes.string_at(view, size.value)
    finally:
        _k32.UnmapViewOfFile(view)
        _k32.CloseHandle(mapping)


def read_locked_file(path: Path) -> bytes:
    """Conteúdo de um arquivo travado por outro processo do mesmo usuário, sem elevação.

    Para cada processo que mantém `path` aberto, duplica seus handles e, no que
    aponta para `path`, mapeia o conteúdo. O mesmo arquivo pode ter vários handles
    com acessos diferentes, então segue tentando até um permitir o mapeamento.
    """
    target = ("\\\\?\\" + str(path.resolve())).lower()
    me = _k32.GetCurrentProcess()
    for pid in _lockers(path):
        hproc = _k32.OpenProcess(_PROCESS_DUP_HANDLE | _PROCESS_QUERY_INFORMATION, False, pid)
        if not hproc:
            continue
        try:
            for entry in _handles(hproc):
                dup = wintypes.HANDLE()
                ok = _k32.DuplicateHandle(
                    hproc,
                    entry.HandleValue,
                    me,
                    ctypes.byref(dup),
                    0,
                    False,
                    _DUPLICATE_SAME_ACCESS,
                )
                if not ok:
                    continue
                try:
                    fp = _final_path(dup)
                    if fp and fp.lower() == target:
                        data = _read_mapping(dup)
                        if data is not None:
                            return data
                finally:
                    _k32.CloseHandle(dup)
        finally:
            _k32.CloseHandle(hproc)
    raise BackendError(f"Não foi possível ler o arquivo travado a partir do processo dono: {path}")
