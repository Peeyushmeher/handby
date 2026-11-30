"""The helper's local channel (plan §1): one JSON line per request, the role from the OS peer, never from the caller.

Windows: named pipe, SDDL owner = the service SID, FIRST_PIPE_INSTANCE, REJECT_REMOTE_CLIENTS. The owner's user gets
read/write but NOT FILE_CREATE_PIPE_INSTANCE, so it can't add a rogue instance of our pipe. Role: impersonate the client
(identification level), token user == owner SID -> owner; Administrators enabled or SYSTEM -> admin; else closed.
macOS: Unix socket in a dir only _handby can write; getpeereid(): owner uid -> owner, 0 -> admin; else closed.
"""
from __future__ import annotations

import io
import logging
import os
import sys
import threading
from typing import Any, Callable, Iterator

from relay.helper_api import (ADMIN, API, MAX_LINE, OWNER, Dispatch, HelperError, decode, reply_err, reply_ok)

log = logging.getLogger("helper.server")
BIND_RETRY_S = 5  # the phone site's address (a tailnet IP) may appear after the helper starts
UNLOCKED = {"events"}  # long-polls up to 25 s: the core makes it thread-safe itself (it must not hold the lock)


class Locked:
    """ponytail: one global lock around the core (the call rate is tiny). Shared by server.py and web.py."""

    def __init__(self, core: Dispatch):
        self.core, self.lock = core, threading.Lock()

    def dispatch(self, method: str, args: dict, role: str) -> Any:
        if method in UNLOCKED:
            return self.core.dispatch(method, args, role)
        with self.lock:
            return self.core.dispatch(method, args, role)


def handle(rfile, wfile, role: str | None, core: Dispatch) -> None:
    """Serve one connection until EOF. role None (an unknown peer) -> closed with no answer."""
    if role not in (OWNER, ADMIN):
        return
    while True:
        line = rfile.readline(MAX_LINE + 1)
        if not line:
            return
        rid = None
        try:
            if len(line) > MAX_LINE:
                wfile.write(reply_err(None, "bad_request", "message too large"))
                return  # the rest of the line is unread: the stream can't be trusted any more
            req = decode(line)
            rid = req.get("id")
            if req.get("v") != API:
                raise HelperError("version", f"helper API {API}, client sent {req.get('v')}")
            m, a = req.get("m"), req.get("a", {})
            if not isinstance(m, str) or not isinstance(a, dict):
                raise HelperError("bad_request", "want m: str, a: object")
            out = reply_ok(rid, core.dispatch(m, a, role))  # raises bad_request if the reply is too large
        except HelperError as e:
            out = reply_err(rid, e.code, e.msg)
        except Exception as e:  # never leak a traceback to the peer; log it here
            log.exception("helper call failed")
            out = reply_err(rid, "internal", type(e).__name__)
        wfile.write(out)
        wfile.flush()


def serve(listener: Iterator[tuple[Any, Any, str | None, Callable[[], None]]], core: Dispatch) -> None:
    """listener yields (rfile, wfile, role, close) per client; one thread each."""
    for rf, wf, role, close in listener:
        if role is None:
            log.warning("refused a helper client: not the owner or an admin")

        def run(rf=rf, wf=wf, role=role, close=close):
            try:
                handle(rf, wf, role, core)
            except OSError:
                pass  # the client went away
            finally:
                close()
        threading.Thread(target=run, daemon=True, name="helper-conn").start()


# ---------- macOS / Unix ----------

def unix_role(uid: int, owner_uid: int) -> str | None:
    return OWNER if uid == owner_uid else ADMIN if uid == 0 else None


def getpeereid(fd: int) -> int:
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    uid, gid = ctypes.c_uint32(), ctypes.c_uint32()
    if libc.getpeereid(fd, ctypes.byref(uid), ctypes.byref(gid)) != 0:
        raise OSError(ctypes.get_errno(), "getpeereid")
    return uid.value


def unix_listener(path: str, owner_uid: int, peer_uid=getpeereid):
    import socket
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    os.chmod(path, 0o666)  # anyone may connect; the peer check decides
    srv.listen(16)
    while True:
        conn, _ = srv.accept()
        try:
            role = unix_role(peer_uid(conn.fileno()), owner_uid)
        except OSError:
            role = None
        yield conn.makefile("rb"), conn.makefile("wb"), role, conn.close


# ---------- Windows ----------

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes as W

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    PIPE_ACCESS_DUPLEX, FILE_FLAG_FIRST_PIPE_INSTANCE = 0x3, 0x00080000
    PIPE_REJECT_REMOTE_CLIENTS, ERROR_PIPE_CONNECTED, INVALID = 0x8, 535, W.HANDLE(-1).value
    TOKEN_QUERY, TokenUser = 0x8, 1
    # read + write data, read attributes, READ_CONTROL (the client's owner check), SYNCHRONIZE.
    # NOT FILE_CREATE_PIPE_INSTANCE (0x4, part of GENERIC_WRITE): no rogue instance from the owner's user.
    CLIENT_RIGHTS = 0x120083

    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", W.DWORD), ("lpSecurityDescriptor", W.LPVOID), ("bInheritHandle", W.BOOL)]

    k32.CreateNamedPipeW.restype = W.HANDLE
    k32.CreateNamedPipeW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.DWORD, W.DWORD,
                                     ctypes.POINTER(SECURITY_ATTRIBUTES)]
    k32.ConnectNamedPipe.argtypes = [W.HANDLE, W.LPVOID]
    k32.DisconnectNamedPipe.argtypes = [W.HANDLE]
    k32.FlushFileBuffers.argtypes = [W.HANDLE]
    k32.CloseHandle.argtypes = [W.HANDLE]
    k32.GetCurrentThread.restype = W.HANDLE
    k32.LocalFree.argtypes = [W.HLOCAL]
    adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        W.LPCWSTR, W.DWORD, ctypes.POINTER(W.LPVOID), ctypes.POINTER(W.ULONG)]
    adv.ImpersonateNamedPipeClient.argtypes = [W.HANDLE]
    adv.OpenThreadToken.argtypes = [W.HANDLE, W.DWORD, W.BOOL, ctypes.POINTER(W.HANDLE)]
    adv.GetTokenInformation.argtypes = [W.HANDLE, ctypes.c_int, W.LPVOID, W.DWORD, ctypes.POINTER(W.DWORD)]
    adv.ConvertSidToStringSidW.argtypes = [W.LPVOID, ctypes.POINTER(W.LPWSTR)]
    adv.ConvertStringSidToSidW.argtypes = [W.LPCWSTR, ctypes.POINTER(W.LPVOID)]
    adv.CheckTokenMembership.argtypes = [W.HANDLE, W.LPVOID, ctypes.POINTER(W.BOOL)]

    def _err(what: str) -> OSError:
        return ctypes.WinError(ctypes.get_last_error(), what)

    def sid_str(psid) -> str:
        s = W.LPWSTR()
        if not adv.ConvertSidToStringSidW(psid, ctypes.byref(s)):
            raise _err("ConvertSidToStringSid")
        try:
            return s.value
        finally:
            k32.LocalFree(ctypes.cast(s, W.HLOCAL))

    def token_user_sid(tok) -> str:
        n = W.DWORD()
        adv.GetTokenInformation(tok, TokenUser, None, 0, ctypes.byref(n))
        buf = ctypes.create_string_buffer(n.value)
        if not adv.GetTokenInformation(tok, TokenUser, buf, n, ctypes.byref(n)):
            raise _err("GetTokenInformation")
        return sid_str(ctypes.cast(buf, ctypes.POINTER(W.LPVOID))[0])  # TOKEN_USER.User.Sid is first

    def token_in(tok, sid: str) -> bool:
        """CheckTokenMembership: the group is present AND enabled (a filtered, unelevated admin token says no)."""
        psid, yes = W.LPVOID(), W.BOOL()
        if not adv.ConvertStringSidToSidW(sid, ctypes.byref(psid)):
            raise _err("ConvertStringSidToSid")
        try:
            if not adv.CheckTokenMembership(tok, psid, ctypes.byref(yes)):
                raise _err("CheckTokenMembership")
            return bool(yes.value)
        finally:
            k32.LocalFree(ctypes.cast(psid, W.HLOCAL))

    def win_role(user_sid: str, elevated_admin: bool, owner_sid: str) -> str | None:
        if elevated_admin or user_sid == "S-1-5-18":
            return ADMIN
        return OWNER if user_sid == owner_sid else None

    def pipe_peer_role(h, owner_sid: str) -> str | None:
        """The client's identity from its own token (impersonation), not from a PID that can be reused."""
        if not adv.ImpersonateNamedPipeClient(h):
            return None  # e.g. the client allowed only anonymous impersonation
        tok = W.HANDLE()
        try:
            if not adv.OpenThreadToken(k32.GetCurrentThread(), TOKEN_QUERY, True, ctypes.byref(tok)):
                return None
        finally:
            adv.RevertToSelf()
        try:
            return win_role(token_user_sid(tok), token_in(tok, "S-1-5-32-544"), owner_sid)
        except OSError:
            return None
        finally:
            k32.CloseHandle(tok)

    def pipe_sddl(server_sid: str, owner_sid: str) -> str:
        r = f"0x{CLIENT_RIGHTS:x}"
        return (f"O:{server_sid}D:P(A;;GA;;;SY)(A;;GA;;;{server_sid})"
                f"(A;;{r};;;{owner_sid})(A;;{r};;;BA)")

    def pipe_listener(name: str, server_sid: str, owner_sid: str, role_of=pipe_peer_role):
        sd, n = W.LPVOID(), W.ULONG()
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                pipe_sddl(server_sid, owner_sid), 1, ctypes.byref(sd), ctypes.byref(n)):
            raise _err("ConvertStringSecurityDescriptorToSecurityDescriptor")
        sa = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), sd, False)
        first = FILE_FLAG_FIRST_PIPE_INSTANCE  # fails if anyone (a squatter) already made this pipe
        while True:
            h = k32.CreateNamedPipeW(name, PIPE_ACCESS_DUPLEX | first, PIPE_REJECT_REMOTE_CLIENTS, 255,
                                     65536, 65536, 0, ctypes.byref(sa))
            if h == INVALID or h is None:
                raise _err(f"CreateNamedPipe {name} (taken by another process?)")
            first = 0
            if not k32.ConnectNamedPipe(h, None) and ctypes.get_last_error() != ERROR_PIPE_CONNECTED:
                k32.CloseHandle(h)
                continue
            role = role_of(h, owner_sid)
            fd = msvcrt.open_osfhandle(h, 0)

            def close(h=h, fd=fd):
                k32.FlushFileBuffers(h)
                k32.DisconnectNamedPipe(h)
                os.close(fd)  # closes the handle
            yield io.open(fd, "rb", closefd=False), io.open(fd, "wb", buffering=0, closefd=False), role, close


# ---------- the host: core + phone web site + livekit, the same in service and in-process mode ----------

class Host:
    """conf keys (service: <data>/host.json written by the installer; in-process: from the relay's Config):
    the host.json keys (helper_api: owner, network{mode,host}, token_port, livekit_port, public_livekit_url,
    livekit_exe, pc_name, addr, server_sid, owner_sid, owner_uid) + data, mode, tls_dir.
    Service only: addr, server_sid, owner_sid (Windows), owner_uid (macOS)."""

    def __init__(self, conf: dict, make_core=None):
        self.conf, self.make_core = conf, make_core
        self.lk = self.web = None
        self._halt = threading.Event()

    @classmethod
    def from_host_json(cls, code, data, mode: str):
        """Service / daemon: <code>/host.json (admin-only write), data in the helper-only dir."""
        import json
        from pathlib import Path
        from relay.helper_api import HOST_FILE
        conf = json.loads((Path(code) / HOST_FILE).read_text(encoding="utf-8"))
        conf.update(data=str(data), mode=mode, tls_dir=str(Path(data) / "tls"))
        return cls(conf)

    @classmethod
    def from_relay_config(cls, cfg):
        import platform
        import shutil
        from pathlib import Path
        from relay.helper_api import inprocess_data
        exe = "livekit-server.exe" if sys.platform == "win32" else "livekit-server"
        root = Path(__file__).resolve().parents[2]
        found = next((str(p) for p in (os.environ.get("BV_LIVEKIT_SERVER"), cfg.home / "bin" / exe, root / "bin" / exe)
                      if p and Path(p).is_file()), None) or shutil.which("livekit-server")
        return cls({"data": str(inprocess_data(cfg.home)), "owner": os.environ.get("USERNAME") or os.environ.get("USER", ""),
                    "mode": "inprocess", "pc_name": platform.node(),
                    "network": {"mode": cfg.network.mode, "host": cfg.network.host}, "token_port": cfg.token_port, "livekit_port": cfg.livekit_port,
                    "public_livekit_url": cfg.network.public_livekit_url, "livekit_exe": found,
                    "tls_dir": str(cfg.home / "tls")})

    def core_conf(self, fp: str, key: str, secret: str) -> dict:
        c, host = self.conf, self.conf["network"]["host"]
        return {"owner": c.get("owner", ""), "mode": c["mode"], "pc_name": c.get("pc_name", ""),
                "pair_url": f"https://{host}:{c['token_port']}", "pair_mode": c["network"].get("mode", "tailscale"),
                "cert_fp": fp, "lk_api_key": key, "lk_api_secret": secret,
                "lk_relay_url": f"ws://127.0.0.1:{c['livekit_port']}",
                "lk_phone_url": c.get("public_livekit_url") or f"ws://{host}:{c['livekit_port']}",
                "livekit_running": lambda: bool(self.lk and self.lk.running())}

    def start(self) -> Locked:
        """Core + web + livekit threads; returns the locked core (what server.serve and InProcess call)."""
        from pathlib import Path
        from relay import tls
        from relay.helper import lk, web
        c, host = self.conf, self.conf["network"]["host"]
        data = Path(c["data"])
        data.mkdir(parents=True, exist_ok=True)
        key, secret = lk.ensure_keys(data)
        if c.get("livekit_exe"):
            self.lk = lk.LiveKit(Path(c["livekit_exe"]), data, host, int(c["livekit_port"]))
            self.lk.start()
        else:
            log.error("livekit-server not found: re-run the installer")
        tls_dir = Path(c["tls_dir"])
        _, _, fp = tls.ensure_cert(tls_dir, host)
        make = self.make_core
        if make is None:
            from relay.helper.core import Core
            make = Core
        inner = make(data, self.core_conf(fp, key, secret))
        if c.get("install_addr"):  # O-0170 option 2: the LocalSystem install service (opt-in at install)
            from relay.helper import installsvc
            inner.installer = installsvc.client(c["install_addr"])
        core = Locked(inner)
        addr, ctx = (host, int(c["token_port"])), web.CertContext(tls_dir)

        def bind() -> bool:
            try:
                self.web = web.PhoneSite(addr, core, ctx)
            except OSError as e:
                if not self._halt.is_set() and not getattr(self, "_bind_warned", False):
                    log.warning("phone site can't bind %s:%s yet (%s); retrying every %s s", *addr, e, BIND_RETRY_S)
                    self._bind_warned = True
                return False
            self.web.start()
            return True
        if not bind():  # al-fable-2 #3: boot before Tailscale must not take Stop and approvals down with it
            def retry():
                while not self._halt.wait(BIND_RETRY_S) and not bind():
                    pass
            threading.Thread(target=retry, name="phone-web-bind", daemon=True).start()
        return core

    def stop(self) -> None:
        self._halt.set()
        for x in (self.web, self.lk):
            if x:
                x.stop()

    def listener(self):
        c = self.conf
        if sys.platform == "win32":
            return pipe_listener(c["addr"], c["server_sid"], c["owner_sid"])
        return unix_listener(c["addr"], int(c["owner_uid"]))
