"""livekit-server, owned by the helper (plan §0.2): keys and yaml live only in the helper's data dir, and the
process is the helper's child, so the owner's user (the agent) can't read LIVEKIT_KEYS from its env.
Ported from bin/handby.py (livekit_cmd, start_livekit, can_bind, the up_foreground loop)."""
from __future__ import annotations

import ipaddress
import logging
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("helper.lk")
WIN = sys.platform == "win32"
KEYS_FILE = "livekit.env"
EXE = "livekit-server.exe" if WIN else "livekit-server"


def _is_ip(s: str) -> bool:
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


def can_bind(host: str) -> bool:
    """True if this machine has the address now (a tailnet IP appears only while Tailscale is connected)."""
    try:
        with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as so:
            so.bind((host, 0))
        return True
    except OSError:
        return False


def listening(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def ensure_keys(data: Path) -> tuple[str, str]:
    """(api_key, api_secret) from <data>/livekit.env, made on first use (the migration makes new ones too)."""
    p = Path(data) / KEYS_FILE
    try:
        kv = dict(line.split("=", 1) for line in p.read_text(encoding="utf-8").splitlines() if "=" in line)
        if kv.get("LIVEKIT_API_KEY") and kv.get("LIVEKIT_API_SECRET"):
            return kv["LIVEKIT_API_KEY"], kv["LIVEKIT_API_SECRET"]
    except OSError:
        pass
    key, secret = "API" + secrets.token_hex(6), secrets.token_urlsafe(32)
    _write_private(p, f"LIVEKIT_API_KEY={key}\nLIVEKIT_API_SECRET={secret}\n")
    return key, secret


def _write_private(p: Path, text: str) -> None:
    """600 on Unix. On Windows the data dir's ACL (SYSTEM + the service SID only) is the boundary."""
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, p)


def livekit_cmd(exe: Path, yaml_path: Path, host: str, port: int) -> tuple[list[str], str]:
    """(argv, livekit.yaml text). Binds the configured host + loopback only, never 0.0.0.0."""
    # ponytail: UDP range shifts with the port so a second stack (tests) never shares 50000-50100
    lo = 50000 + (port - 7880) if 0 <= port - 7880 <= 15000 else 50000
    y = [f"port: {port}", "rtc:", "  tcp_port: 0", f"  port_range_start: {lo}",
         f"  port_range_end: {lo + 100}", "  use_external_ip: false",
         # livekit-server hands every client Google/Twilio STUN unless a list is set: keep it on the PC
         '  stun_servers: ["127.0.0.1:3478"]']
    loop = _is_ip(host) and ipaddress.ip_address(host).is_loopback  # same-PC tests only
    if loop:  # node-ip 127.0.0.1 would NAT-map every candidate to loopback; offer local ones as-is
        y += ["  enable_loopback_candidate: true"]
    else:  # filter by address: interface names differ per OS
        y += ["  ips:", f"    includes: [{host}/32]"]
    argv = [str(exe), "--config", str(yaml_path)] + ([] if loop else ["--node-ip", host])
    for b in dict.fromkeys([host, "127.0.0.1"]):
        argv += ["--bind", b]
    return argv, "\n".join(y) + "\n"


def _kill(p: subprocess.Popen | None) -> None:
    if p and p.poll() is None:
        if WIN:
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        else:
            p.kill()  # on SIGTERM livekit-server drains ~60 s holding the port; it keeps no state
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


PID_FILE = "livekit.pid"


def _image(pid: int) -> str | None:
    """The executable a pid runs, or None (gone / not ours to look at)."""
    if WIN:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            buf, n = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
            ok = k32.QueryFullProcessImageNameW(wintypes.HANDLE(h), 0, buf, ctypes.byref(n))
            return buf.value if ok else None
        finally:
            k32.CloseHandle(wintypes.HANDLE(h))
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        pass
    r = subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True, text=True)  # macOS: full path
    return r.stdout.strip() or None


def _same(a: str | Path, b: str | Path) -> bool:
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def kill_stale(exe: Path, data: Path) -> bool:
    """hb-win-test B1: a relay that exited (restart, crash) leaves its livekit child holding the port, and nobody can
    reach it. Kill it, but only when the pid we recorded still runs OUR livekit exe (never a foreign process)."""
    try:
        pid = int((Path(data) / PID_FILE).read_text().strip())
    except (OSError, ValueError):
        return False
    img = _image(pid)
    if not img or not _same(img, exe):
        return False
    log.warning("killing livekit-server %s left by an earlier relay", pid)
    if WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        import signal
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            return False
    (Path(data) / PID_FILE).unlink(missing_ok=True)
    return True


class LiveKit:
    """Keeps one livekit-server running: waits for the host address (O-0135), restarts it when it exits."""

    def __init__(self, exe: Path, data: Path, host: str, port: int, tick: float = 1.0, popen=subprocess.Popen):
        self.exe, self.data, self.host, self.port, self.tick = Path(exe), Path(data), host, port, tick
        self.key, self.secret = ensure_keys(self.data)
        self._popen = popen
        self.proc: subprocess.Popen | None = None
        self._halt = threading.Event()
        self.waiting = False

    def running(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def step(self) -> None:
        """One supervisor tick (the loop body; tests call it directly)."""
        if self.proc and self.proc.poll() is not None:
            log.warning("livekit-server exited (%s); starting it again", self.proc.returncode)
            self.proc = None
        if self.proc:
            return
        if listening(self.port):  # ours, left by an earlier relay: killed; anything else draining is waited out
            kill_stale(self.exe, self.data)
            return
        if not can_bind(self.host):
            if not self.waiting:
                log.warning("waiting for %s (is Tailscale connected?)", self.host)
            self.waiting = True
            return
        self.waiting = False
        yaml_path = self.data / "livekit.yaml"
        argv, text = livekit_cmd(self.exe, yaml_path, self.host, self.port)
        _write_private(yaml_path, text)
        # a fixed env: the keys go only to this child, nothing from the owner's environment
        env = {k: os.environ[k] for k in ("SystemRoot", "PATH", "TEMP", "TMP") if k in os.environ}
        env["LIVEKIT_KEYS"] = f"{self.key}: {self.secret}"
        with open(self.data / "livekit.log", "ab") as out:  # helper-only, like the rest of data
            self.proc = self._popen(argv, env=env, stdout=out, stderr=subprocess.STDOUT)
        _write_private(self.data / PID_FILE, str(self.proc.pid))

    def run(self) -> None:
        try:
            while not self._halt.is_set():
                try:
                    self.step()
                except OSError as e:  # e.g. the exe is missing: log, keep trying (the panel shows "not running")
                    log.error("livekit-server: %s", e)
                self._halt.wait(self.tick)
        finally:
            _kill(self.proc)

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.run, name="livekit", daemon=True)
        t.start()
        return t

    def stop(self) -> None:
        self._halt.set()
        _kill(self.proc)
