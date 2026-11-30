"""O-0192: relay/idle.py (CONTRACT section 4). Fakes only, plus live ioreg/tailscale reads on a Mac."""
import ctypes
import json
import subprocess
import sys
import types

import pytest

from relay import idle

IOREG = '''+-o IOHIDSystem  <class IOHIDSystem, id 0x100000656, registered, matched, active, busy 0, retain 14>
    {
      "IOClass" = "IOHIDSystem"
      "HIDScrollCountMaxTimeDeltaBetween" = 600
      "HIDIdleTime" = 680504888916
      "HIDPowerOnDelayNS" = 500000000
    }
'''


@pytest.fixture(autouse=True)
def _no_synthetic(monkeypatch):
    monkeypatch.setattr(idle, "_synthetic_at", None)


def fake_run(stdout="", code=0, exc=None):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if exc:
            raise exc
        return subprocess.CompletedProcess(cmd, code, stdout, "")
    run.calls = calls
    return run


def fake_ctypes(last=1000, tick=6000, ok=1, exc=None):
    def get_last(ref):
        if exc:
            raise exc
        ref._obj.dwTime = last
        return ok
    k32 = types.SimpleNamespace()
    k32.GetTickCount64 = type("F", (), {"restype": None, "__call__": lambda self: tick})()
    return types.SimpleNamespace(
        Structure=ctypes.Structure, c_uint=ctypes.c_uint, c_uint64=ctypes.c_uint64, sizeof=ctypes.sizeof,
        byref=ctypes.byref, windll=types.SimpleNamespace(user32=types.SimpleNamespace(GetLastInputInfo=get_last),
                                                         kernel32=k32))


# ---------- Mac ----------

def test_parse_ioreg():
    assert idle.parse_ioreg(IOREG) == pytest.approx(680.504888916)
    assert idle.parse_ioreg('"HIDIdleTime" = 0') == 0.0


@pytest.mark.parametrize("text", ["", None, "no such key", '"HIDIdleTime" = -5', '"HIDIdleTime" = "x"',
                                  '"HIDIdleTimeX" = 5'])
def test_parse_ioreg_unreadable(text):
    assert idle.parse_ioreg(text) is None


def test_mac_reads_ioreg():
    run = fake_run(IOREG)
    assert idle.idle_seconds("darwin", run=run) == pytest.approx(680.504888916)
    assert run.calls[0][:3] == ["ioreg", "-c", "IOHIDSystem"]


@pytest.mark.parametrize("run", [fake_run(IOREG, code=1), fake_run(""), fake_run(exc=FileNotFoundError()),
                                 fake_run(exc=subprocess.TimeoutExpired("ioreg", 5)),
                                 fake_run('"HIDIdleTime" = 99999999999999999999999999')])
def test_mac_errors_are_none(run):
    assert idle.idle_seconds("darwin", run=run) is None


# ---------- Windows ----------

def test_windows_ctypes():
    assert idle.idle_seconds("win32", ctypes_mod=fake_ctypes(last=1000, tick=6000)) == 5.0


def test_windows_uses_tick64():
    ct = fake_ctypes(last=1000, tick=6000)
    idle.idle_seconds("win32", ctypes_mod=ct)
    assert ct.windll.kernel32.GetTickCount64.restype is ctypes.c_uint64  # not truncated to 32 bits


def test_windows_past_49_days_uptime():
    # uptime > 2**32 ms: dwTime holds only the low 32 bits of the same clock
    tick = 3 * 2**32 + 5000
    assert idle.idle_seconds("win32", ctypes_mod=fake_ctypes(last=2000, tick=tick)) == 3.0
    assert idle.idle_seconds("win32", ctypes_mod=fake_ctypes(last=0xFFFFFC18, tick=2**33 + 1000)) == 2.0


@pytest.mark.parametrize("ct", [fake_ctypes(ok=0), fake_ctypes(exc=OSError("no user32")),
                                types.SimpleNamespace()])
def test_windows_errors_are_none(ct):
    assert idle.idle_seconds("win32", ctypes_mod=ct) is None


def test_windows_without_windll_is_none():
    # the real ctypes on a Mac/Linux has no windll: still None, never raises
    if sys.platform != "win32":
        assert idle.idle_seconds("win32") is None


@pytest.mark.parametrize("plat", ["linux", "freebsd", "", "cygwin"])
def test_other_platforms_none(plat):
    assert idle.idle_seconds(plat, run=fake_run(IOREG)) is None


# ---------- the agent's own synthetic input (edit 5d) ----------

def test_synthetic_post_masks_reading():
    idle.note_synthetic(now=100.0)
    # ioreg says 1 s idle at t=101: the last input was the agent's post -> unknown
    assert idle.idle_seconds("darwin", now=101.0, run=fake_run('"HIDIdleTime" = 1000000000')) is None
    # long after, still no real input since the post: still unknown (true idle can't be known)
    assert idle.idle_seconds("darwin", now=900.0, run=fake_run('"HIDIdleTime" = 800000000000')) is None


def test_real_input_after_synthetic_reads():
    idle.note_synthetic(now=100.0)
    # user touched the mouse at t=150 (idle 50 s at t=200): a real reading
    assert idle.idle_seconds("darwin", now=200.0, run=fake_run('"HIDIdleTime" = 50000000000')) == 50.0


def test_input_before_synthetic_masked():
    idle.note_synthetic(now=100.0)
    assert idle.idle_seconds("win32", now=200.0, ctypes_mod=fake_ctypes(last=0, tick=200_000)) is None


def test_never_raises_on_bad_probe():
    assert idle.idle_seconds("darwin", run=lambda *a, **k: 1 / 0) is None
    assert idle.idle_seconds("darwin", bogus_kw=1) is None


# ---------- tailscale_status ----------

def test_tailscale_parses():
    run = fake_run(json.dumps({"Peer": {"k": {"OS": "iOS"}}}))
    assert idle.tailscale_status(run=run, which=lambda n: "/x/tailscale") == {"Peer": {"k": {"OS": "iOS"}}}
    assert run.calls[0] == ["/x/tailscale", "status", "--json"]


def test_tailscale_mac_app_fallback():
    run = fake_run("{}")
    assert idle.tailscale_status(run=run, which=lambda n: None, exists=lambda p: True) == {}
    assert run.calls[0][0] == idle.TAILSCALE_MAC


def test_tailscale_timeout_is_3s():
    seen = {}

    def run(cmd, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 0, "{}", "")
    idle.tailscale_status(run=run, which=lambda n: "t")
    assert seen["timeout"] == 3


@pytest.mark.parametrize("run", [fake_run("{}", code=1), fake_run("not json"), fake_run("[1, 2]"), fake_run(""),
                                 fake_run(exc=subprocess.TimeoutExpired("t", 3)), fake_run(exc=OSError())])
def test_tailscale_errors_are_none(run):
    assert idle.tailscale_status(run=run, which=lambda n: "t") is None


def test_tailscale_missing_is_none():
    run = fake_run("{}")
    assert idle.tailscale_status(run=run, which=lambda n: None, exists=lambda p: False) is None
    assert run.calls == []


def test_stdlib_only():
    import ast
    tree = ast.parse(open(idle.__file__).read())
    mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert mods <= set(sys.stdlib_module_names) | {"__future__"}


# ---------- live ----------

@pytest.mark.skipif(sys.platform != "darwin", reason="Mac only")
def test_live_mac_reads():
    s = idle.idle_seconds()
    assert s is not None and 0 <= s < 365 * 86400


@pytest.mark.skipif(sys.platform != "darwin", reason="Mac only")
def test_live_tailscale_never_raises():
    d = idle.tailscale_status()
    assert d is None or isinstance(d, dict)
