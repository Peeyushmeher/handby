"""Helper data files: atomic, owner-only (0600) writes. The data dir's ACL (set by the installer: SYSTEM + the
service SID only, or _handby 700) is the real boundary; files inherit it, so no per-file icacls here."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def write_bytes(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def write_json(path: Path, obj) -> None:
    write_bytes(path, (json.dumps(obj, indent=1, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))


def read_json(path: Path, default):
    """The file's JSON, or `default` if it is missing. A broken file raises ValueError (callers fail closed)."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


# ---- PLAN-pay2 P2: sealed files (cards.json, profile.json). Windows: DPAPI as the service account (ctypes, no new
# dependency). Mac / other: AES-GCM (`cryptography`, already pinned) with a 0600 key file made on first seal.
# Protects a copied or backed-up file, not root/admin or the helper's own account. Broken or wrong-key files raise
# ValueError (callers fail closed: never an empty store). ponytail: one key, no rotation.
MAGIC = b"HBSEAL1"
_DPAPI, _AES = b"w", b"m"


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    k32, c32 = ctypes.windll.kernel32, ctypes.windll.crypt32
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    src, out = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), Blob()
    fn = c32.CryptProtectData if protect else c32.CryptUnprotectData
    # 0x1 = CRYPTPROTECT_UI_FORBIDDEN
    if not fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out)):
        raise ValueError("DPAPI refused (wrong account or a damaged file)")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        k32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def _no_backup(path: Path) -> None:
    """Mac: keep the key out of Time Machine (sticky exclusion), so a backup of the data folder holds the sealed
    files without their key. No-op elsewhere; a failure is not fatal (the key is still 0600)."""
    if sys.platform != "darwin":
        return
    import subprocess
    try:
        subprocess.run(["tmutil", "addexclusion", str(path)], check=False, capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        pass


def _aes_key(key_path: Path, create: bool) -> bytes:
    key_path = Path(key_path)
    try:
        key = key_path.read_bytes()
    except FileNotFoundError:
        if not create:
            raise ValueError("seal key file missing") from None
        key_path.parent.mkdir(parents=True, exist_ok=True)
        # L3: write a whole tmp file, then link it into place only if absent: the key file is missing or complete
        tmp = key_path.with_name(f"{key_path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        try:
            os.write(fd, os.urandom(32))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp, key_path)
            _no_backup(key_path)
        except FileExistsError:  # a racing writer made it first
            pass
        finally:
            os.unlink(tmp)
        key = key_path.read_bytes()
    if len(key) != 32:
        raise ValueError("seal key file damaged")
    return key


def seal(data: bytes, key_path=None, scheme: str | None = None, name: str = "") -> bytes:
    scheme = scheme or ("dpapi" if sys.platform == "win32" else "aes")
    if scheme == "dpapi":
        return MAGIC + _DPAPI + _dpapi(data, True)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if key_path is None:
        raise ValueError("no seal key path")
    nonce = os.urandom(12)
    return MAGIC + _AES + nonce + AESGCM(_aes_key(key_path, True)).encrypt(nonce, data, MAGIC + name.encode())


def unseal(blob: bytes, key_path=None, name: str = "") -> bytes:
    if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 1:
        raise ValueError("not a sealed file")
    tag, body = blob[len(MAGIC):len(MAGIC) + 1], blob[len(MAGIC) + 1:]
    if tag == _DPAPI:
        if sys.platform != "win32":
            raise ValueError("file sealed with Windows DPAPI")
        return _dpapi(body, False)
    if tag != _AES or len(body) < 28 or key_path is None:
        raise ValueError("sealed file damaged")
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        return AESGCM(_aes_key(key_path, False)).decrypt(body[:12], body[12:], MAGIC + name.encode())
    except InvalidTag:
        raise ValueError("sealed file: wrong key or damaged") from None


def write_sealed_json(path: Path, obj, key_path=None, scheme: str | None = None) -> None:
    write_bytes(path, seal(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8"), key_path, scheme,
                           Path(path).name))


def read_sealed_json(path: Path, default, key_path=None, scheme: str | None = None):
    """Missing file -> default. A sealed file is opened; an old plain JSON file is read once and rewritten sealed.
    Anything else (broken, wrong key, wrong account) raises ValueError."""
    try:
        raw = Path(path).read_bytes()
    except FileNotFoundError:
        return default
    if raw.startswith(MAGIC):
        try:
            return json.loads(unseal(raw, key_path, Path(path).name).decode("utf-8"))
        except UnicodeDecodeError:
            raise ValueError("sealed file damaged") from None
    try:
        obj = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise ValueError("file is neither sealed nor JSON") from None
    write_sealed_json(path, obj, key_path, scheme)
    return obj
