"""The relay's side of the helper (plan §1). `connect(home, cfg)` is the one factory (t7y decision):
- service / daemon mode (helper.json present): HelperClient over the pipe / socket;
- in-process mode (no helper.json): InProcess, the same Core in this process plus the phone web site and livekit
  threads. Not isolated (Linux, tests, dev homes)."""
from __future__ import annotations

import itertools
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

from relay.helper_api import API, MAX_LINE, OWNER, HelperError, decode, read_mode, request, result_of

BACKOFF = (0.5, 1, 2, 4, 8)


def service_sid(name: str) -> str:
    """S-1-5-80-<SHA1(UTF-16LE(UPPER(name)))> as 5 little-endian uint32: equals `sc showsid` (checked on Windows)."""
    import hashlib
    import struct
    d = hashlib.sha1(name.upper().encode("utf-16-le")).digest()
    return "S-1-5-80-" + "-".join(str(x) for x in struct.unpack("<5I", d))


# ---------- transports ----------

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes as W

    from relay.helper.server import CLIENT_RIGHTS, adv, k32, sid_str
    OPEN_EXISTING, SECURITY_SQOS_PRESENT, SECURITY_IDENTIFICATION = 3, 0x00100000, 0x00010000
    ERROR_FILE_NOT_FOUND, ERROR_PIPE_BUSY = 2, 231
    SE_KERNEL_OBJECT, OWNER_SECURITY_INFORMATION = 6, 1
    k32.CreateFileW.restype = W.HANDLE
    k32.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, W.LPVOID, W.DWORD, W.DWORD, W.HANDLE]
    k32.WaitNamedPipeW.argtypes = [W.LPCWSTR, W.DWORD]
    adv.GetSecurityInfo.argtypes = [W.HANDLE, ctypes.c_int, W.DWORD, ctypes.POINTER(W.LPVOID),
                                    ctypes.POINTER(W.LPVOID), ctypes.POINTER(W.LPVOID), ctypes.POINTER(W.LPVOID),
                                    ctypes.POINTER(W.LPVOID)]

    def pipe_owner(h) -> str:
        owner, sd = W.LPVOID(), W.LPVOID()
        rc = adv.GetSecurityInfo(h, SE_KERNEL_OBJECT, OWNER_SECURITY_INFORMATION, ctypes.byref(owner), None,
                                 None, None, ctypes.byref(sd))
        if rc:
            raise ctypes.WinError(rc, "GetSecurityInfo")
        try:
            return sid_str(owner)
        finally:
            k32.LocalFree(ctypes.cast(sd, W.HLOCAL))

    def open_pipe(addr: str, server_sid: str | None, timeout: float = 30):  # ponytail: no read timeout on the pipe
        """(rfile, wfile, close). Identification-level only: the helper can see who we are, not act as us.
        Squat check: the pipe object's owner must be the helper's SID. Nobody else can set that owner, and the
        helper's pipe DACL gives no one else FILE_CREATE_PIPE_INSTANCE."""
        h = k32.CreateFileW(addr, CLIENT_RIGHTS, 0, None, OPEN_EXISTING,
                            SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, None)
        if h in (None, W.HANDLE(-1).value):
            e = ctypes.get_last_error()
            if e == ERROR_PIPE_BUSY:
                k32.WaitNamedPipeW(addr, 2000)
            raise ConnectionError(f"helper pipe: error {e}")
        try:
            if server_sid and (got := pipe_owner(h)) != server_sid:
                raise HelperError("forbidden", f"SQUAT: {addr} is owned by {got}, not the safety helper "
                                               f"({server_sid}). Refusing to talk to it.")
        except BaseException:
            k32.CloseHandle(h)
            raise
        fd = msvcrt.open_osfhandle(h, 0)
        rf = open(fd, "rb", closefd=False)
        return rf, open(fd, "wb", buffering=0, closefd=False), lambda: os.close(fd)


def open_unix(addr: str, server_sid: str | None, timeout: float = 30):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(max(timeout, 30))  # longer than an events long-poll (EVENTS_MAX_WAIT_S)
    try:
        s.connect(addr)
    except OSError as e:
        s.close()
        raise ConnectionError(f"helper socket: {e}") from None
    return s.makefile("rb"), s.makefile("wb"), s.close


class HelperClient:
    """call() opens one short connection per call: thread-safe with no shared stream. Retries the connect with
    backoff (0.5 -> 8 s) for up to connect_wait s (60 at start: the service may still be starting)."""

    def __init__(self, addr: str, server_sid: str | None = None, timeout: float = 30, connect_wait: float = 60,
                 opener=None):
        self.addr, self.server_sid, self.timeout, self.connect_wait = addr, server_sid, timeout, connect_wait
        self._open = opener or (open_pipe if sys.platform == "win32" else open_unix)
        self._id = 0
        self._lock = threading.Lock()
        self._hello: dict | None = None

    def _connect(self):
        deadline = time.monotonic() + self.connect_wait
        for i in itertools.count():
            try:
                return self._open(self.addr, self.server_sid, self.timeout)
            except ConnectionError as e:
                if time.monotonic() >= deadline:
                    raise HelperError("internal", f"safety helper not running ({e})") from None
                time.sleep(min(BACKOFF[min(i, len(BACKOFF) - 1)], max(0.0, deadline - time.monotonic())))

    def _raw(self, method: str, args: dict | None) -> Any:
        with self._lock:
            self._id += 1
            rid = self._id
        rf, wf, close = self._connect()
        try:
            wf.write(request(rid, method, args))
            wf.flush()
            line = rf.readline(MAX_LINE + 1)
        except OSError:  # reset / broken pipe: the helper dropped us
            line = b""
        finally:
            close()
        if not line:
            raise HelperError("internal", "the safety helper closed the connection (not the owner or an admin?)")
        rep = decode(line)
        if rep.get("id") not in (rid, None):
            raise HelperError("internal", "reply for another request")
        return result_of(rep)

    def hello(self) -> dict:
        if self._hello is None:
            self._hello = self._raw("hello", {"api": API})  # raises HelperError("version") on a mismatch
        return self._hello

    def call(self, method: str, args: dict | None = None) -> Any:
        if method != "hello":
            self.hello()
        return self._raw(method, args or {})


class InProcess:
    """The Helper protocol with the core in this process. Args and results go through JSON, as on the wire, so
    nothing shares mutable state with the core. stop() ends the web site and livekit threads."""

    def __init__(self, core, host=None):
        self.core, self.host = core, host

    def call(self, method: str, args: dict | None = None) -> Any:
        a = json.loads(json.dumps(args or {}))
        return json.loads(json.dumps(self.core.dispatch(method, a, OWNER)))

    def stop(self) -> None:
        if self.host:
            self.host.stop()


def connect(home: Path, cfg=None):
    """helper.json present -> HelperClient; absent -> InProcess (starts the phone web site and livekit)."""
    mode = read_mode(home)
    if mode["mode"] in ("service", "daemon"):
        return HelperClient(mode["addr"], mode.get("server_sid"))
    from relay.helper.server import Host
    host = Host.from_relay_config(cfg)
    return InProcess(host.start(), host)
