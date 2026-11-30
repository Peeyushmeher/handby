"""relay/helper/{server,client,lk}.py: the wire loop, peer roles, squat check, client backoff, livekit supervisor.
No network, no phone. The real-pipe test runs on Windows only (a pipe is not a port)."""
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from relay.helper import client, lk, server
from relay.helper_api import ADMIN, API, OWNER, HelperError, request
from tests.helper_stub import HelperStub


def run(lines, role=OWNER, core=None):
    out = io.BytesIO()
    server.handle(io.BytesIO(b"".join(lines)), out, role, core or HelperStub())
    return [json.loads(x) for x in out.getvalue().splitlines()]


def test_handle_ok_and_errors():
    r = run([request(1, "hello", {"api": API}), b"{nope\n",
             json.dumps({"v": 99, "id": 3, "m": "status"}).encode() + b"\n",
             request(4, "no_such"), request(5, "phone_token", {"secret": "x"})])
    assert r[0]["ok"] and r[0]["id"] == 1
    assert r[1]["err"] == "bad_request"
    assert r[2]["id"] == 3 and r[2]["err"] == "version"
    assert r[3]["err"] == "unknown_method"
    assert r[4]["err"] == "forbidden"  # a socket peer never gets the web role


def test_unknown_peer_gets_nothing():
    assert run([request(1, "hello", {"api": API})], role=None) == []


def test_oversize_line_closes():
    r = run([b"x" * (300 * 1024) + b"\n", request(2, "hello", {"api": API})])
    assert len(r) == 1 and r[0]["err"] == "bad_request"


def test_crash_is_internal_without_detail():
    class Boom:
        def dispatch(self, m, a, role):
            raise KeyError("secret-path")
    r = run([request(1, "status")], core=Boom())
    assert r[0]["err"] == "internal" and "secret-path" not in r[0]["msg"]


def test_lock_skips_events():
    class Echo:
        def dispatch(self, m, a, role):
            return m
    locked = server.Locked(Echo())
    with locked.lock:  # another call holds the core
        assert locked.dispatch("events", {}, OWNER) == "events"
        t = threading.Thread(target=locked.dispatch, args=("status", {}, OWNER))
        t.start()
        t.join(0.2)
        assert t.is_alive()  # status waits for the lock
    t.join(2)


def test_roles():
    assert server.unix_role(501, 501) == OWNER and server.unix_role(0, 501) == ADMIN
    assert server.unix_role(502, 501) is None
    if sys.platform == "win32":
        assert server.win_role("S-1-5-21-1", False, "S-1-5-21-1") == OWNER
        assert server.win_role("S-1-5-21-2", False, "S-1-5-21-1") is None
        assert server.win_role("S-1-5-21-2", True, "S-1-5-21-1") == ADMIN
        assert server.win_role("S-1-5-18", False, "S-1-5-21-1") == ADMIN
        sddl = server.pipe_sddl("S-1-5-80-9", "S-1-5-21-1")
        assert sddl.startswith("O:S-1-5-80-9D:P") and "(A;;0x120083;;;S-1-5-21-1)" in sddl
        assert server.CLIENT_RIGHTS & 0x4 == 0  # no FILE_CREATE_PIPE_INSTANCE for the owner


def test_service_sid_matches_sc_showsid():
    # `sc showsid HandbyHelperSpikeTest` on this PC, 2026-11-26
    assert client.service_sid("HandbyHelperSpikeTest") == \
        "S-1-5-80-3420852068-2250187931-1520734838-3530279484-307802348"


def socket_opener(core, role=OWNER):
    def opener(addr, sid, timeout=30):
        a, b = socket.socketpair()
        threading.Thread(target=lambda: (server.handle(b.makefile("rb"), b.makefile("wb"), role, core), b.close()),
                         daemon=True).start()
        return a.makefile("rb"), a.makefile("wb"), a.close
    return opener


def test_client_round_trip_and_errors():
    s = HelperStub()
    c = client.HelperClient("x", opener=socket_opener(s))
    assert c.call("status")["stopped"] is False
    with pytest.raises(HelperError) as e:
        c.call("revoke", {"device_id": "nope"})
    assert e.value.code == "not_found"
    assert c.call("hello", {"api": API})["api"] == API


def test_client_closed_by_helper():
    c = client.HelperClient("x", opener=socket_opener(HelperStub(), role=None))
    with pytest.raises(HelperError, match="closed the connection"):
        c.call("status")


def test_client_backoff_then_gives_up():
    tries = []

    def opener(addr, sid, timeout=30):
        tries.append(time.monotonic())
        raise ConnectionError("no pipe")
    with pytest.raises(HelperError, match="not running"):
        client.HelperClient("x", connect_wait=0.8, opener=opener).call("status")
    assert len(tries) >= 2


def test_inprocess_json_copies():
    h = client.InProcess(HelperStub())
    st = h.call("status")
    st["stopped"] = "mutated"
    assert h.call("status")["stopped"] is False


def test_connect_reads_helper_json(tmp_path):
    (tmp_path / "helper.json").write_text(json.dumps({"mode": "service", "addr": "a", "server_sid": "S"}))
    c = client.connect(tmp_path)
    assert isinstance(c, client.HelperClient) and (c.addr, c.server_sid) == ("a", "S")


# ---------- real named pipe (Windows) ----------

def my_sid():
    out = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, text=True).stdout
    return out.strip().split(",")[-1].strip('"')


@pytest.mark.skipif(sys.platform != "win32", reason="named pipes")
def test_real_pipe_owner_and_squat_check():
    sid = my_sid()
    name = rf"\\.\pipe\helper-test-{os.getpid()}"
    s = HelperStub()
    listen = server.pipe_listener(name, sid, sid)  # as if the helper ran as this user
    threading.Thread(target=server.serve, args=(listen, s), daemon=True).start()
    c = client.HelperClient(name, sid, connect_wait=5)
    assert c.call("status")["stopped"] is False
    assert s.caller in (OWNER, ADMIN)  # admin when the test runs elevated
    # the pipe belongs to someone other than the expected helper SID: refused before anything is sent
    with pytest.raises(HelperError, match="SQUAT"):
        client.HelperClient(name, "S-1-5-80-1-2-3-4-5", connect_wait=1).call("status")
    # a second server on the same name (a squatter racing the helper) can't create it
    with pytest.raises(OSError):
        next(server.pipe_listener(name, sid, sid))


# ---------- livekit supervisor ----------

def test_livekit_cmd():
    argv, y = lk.livekit_cmd(Path("lk"), Path("d/livekit.yaml"), "192.0.2.3", 7881)
    assert argv == ["lk", "--config", str(Path("d/livekit.yaml")), "--node-ip", "192.0.2.3",
                    "--bind", "192.0.2.3", "--bind", "127.0.0.1"]
    assert "port: 7881" in y and "port_range_start: 50001" in y and "includes: [192.0.2.3/32]" in y
    argv, y = lk.livekit_cmd(Path("lk"), Path("y"), "127.0.0.1", 7880)
    assert "--node-ip" not in argv and "enable_loopback_candidate: true" in y


def test_keys_made_once(tmp_path):
    k = lk.ensure_keys(tmp_path)
    assert lk.ensure_keys(tmp_path) == k and k[0].startswith("API") and len(k[1]) > 30


def test_supervisor(tmp_path, monkeypatch):
    started = []

    class P:
        def __init__(self, argv, env, **kw):
            self.argv, self.env, self.rc, self.pid = argv, env, None, 1
            started.append(self)

        def poll(self):
            self.returncode = self.rc
            return self.rc
    monkeypatch.setattr(lk, "listening", lambda port, host="127.0.0.1": False)
    monkeypatch.setattr(lk, "can_bind", lambda h: False)
    monkeypatch.setenv("BV_HOME", "user-stuff")
    sup = lk.LiveKit(tmp_path / "lk", tmp_path, "192.0.2.3", 7880, popen=P)
    sup.step()
    assert not started and sup.waiting  # the tailnet IP isn't up yet
    monkeypatch.setattr(lk, "can_bind", lambda h: True)
    sup.step()
    sup.step()
    assert len(started) == 1 and sup.running()
    assert started[0].env["LIVEKIT_KEYS"] == f"{sup.key}: {sup.secret}" and "BV_HOME" not in started[0].env
    started[0].rc = 1  # it crashed
    sup.step()
    assert len(started) == 2


def test_host_wires_core_and_web(tmp_path):
    seen = {}

    def make(data, conf):
        seen.update(conf, data=data)
        return HelperStub()
    h = server.Host({"data": str(tmp_path / "d"), "mode": "inprocess", "network": {"mode": "lan", "host": "127.0.0.1"},
                     "token_port": 0, "livekit_port": 7899, "livekit_exe": None, "tls_dir": str(tmp_path / "tls")},
                    make_core=make)
    core = h.start()
    try:
        assert core.dispatch("status", {}, OWNER)["stopped"] is False
        assert seen["lk_relay_url"] == "ws://127.0.0.1:7899" and len(seen["cert_fp"]) == 64
        assert seen["lk_api_secret"] and seen["livekit_running"]() is False
        assert h.web.server_address[1] > 0
    finally:
        h.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows service host")
def test_winsvc_outside_scm_returns_1():
    from relay.helper import winsvc
    assert winsvc.run("NotAService", lambda stop: None) == 1


def test_host_starts_when_its_phone_address_is_not_up_yet(tmp_path, monkeypatch):
    """al-fable-2 #3: at boot before Tailscale, binding the tailnet address raised and the whole helper body died
    (Stop, approvals, the relay's pipe: all down). The core must come up and the phone site follow the address."""
    import socket
    from relay.helper import lk
    up = {"v": False}
    monkeypatch.setattr(lk, "can_bind", lambda host: up["v"])
    monkeypatch.setattr(server, "BIND_RETRY_S", 0.05, raising=False)
    h = server.Host({"data": str(tmp_path / "d"), "mode": "inprocess", "network": {"mode": "tailscale", "host": "127.0.0.1"},
                     "token_port": 0, "livekit_port": 7899, "livekit_exe": None, "tls_dir": str(tmp_path / "tls")},
                    make_core=lambda data, conf: HelperStub())
    from relay.helper import web as web_mod
    orig = web_mod.PhoneSite.__init__

    def fussy(self, addr, *a, **k):
        if not up["v"]:
            raise OSError(10049, "address not available")
        orig(self, addr, *a, **k)
    monkeypatch.setattr(web_mod.PhoneSite, "__init__", fussy)
    core = h.start()
    try:
        assert core.dispatch("status", {}, OWNER)["stopped"] is False and h.web is None
        up["v"] = True
        for _ in range(100):
            if h.web is not None:
                break
            time.sleep(0.02)
        assert h.web is not None and h.web.server_address[1] > 0
    finally:
        h.stop()


LISTEN = "import socket,sys,time; s=socket.socket(); s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(); time.sleep(120)"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait(cond, t=15):
    end = time.time() + t
    while time.time() < end and not cond():
        time.sleep(0.1)
    return cond()


def test_stale_livekit_from_a_dead_relay_is_killed_only_if_ours(tmp_path):
    """hb-win-test B1: a relay restart left its livekit-server running on the port; the next relay neither
    started nor adopted it. Now the new one kills it when the recorded pid runs OUR exe, never a foreign one."""
    port = _free_port()
    exe = Path(sys.executable)  # stands in for <prefix>/bin/livekit-server(.exe)
    spawn = lambda argv, **kw: subprocess.Popen([sys.executable, "-c", LISTEN, str(port)], **kw)
    old = lk.LiveKit(exe, tmp_path, "127.0.0.1", port, popen=spawn)
    old.step()
    stale = old.proc
    assert _wait(lambda: lk.listening(port))
    try:
        # foreign: same pid file, but this relay's livekit is another exe -> left alone
        other = lk.LiveKit(tmp_path / "bin" / "livekit-server.exe", tmp_path, "127.0.0.1", port, popen=spawn)
        other.step()
        time.sleep(0.5)
        assert stale.poll() is None and other.proc is None
        new = lk.LiveKit(exe, tmp_path, "127.0.0.1", port, popen=spawn)  # "after a relay restart"
        new.step()
        assert _wait(lambda: stale.poll() is not None), "the stale livekit was not killed"
        assert _wait(lambda: not lk.listening(port))
        new.step()
        assert new.running()
        new.stop()
    finally:
        lk._kill(stale)
