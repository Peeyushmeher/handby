"""O-0192 part 2 (CONTRACT section 5): the switch suggestion in relay/handoff.py.

It only suggests; it never switches (edit 6). Unreadable idle = never suggest; home unknown = never suggest the PC.
"""
import ipaddress
import asyncio
import copy
import inspect
import json
import math
from pathlib import Path

import pytest

from relay import handoff
from relay.handoff import (ACTIVE_S, COOLDOWN_S, DISMISS_S, HEARD_S, IDLE_S, PC, PHONE, SHOW_S, Suggester,
                           at_home, dismissed, suggest)

FIX = Path(__file__).parent / "fixtures"
INF = math.inf


def st(live=PHONE, pc_ready=True, busy=False):
    return {"live": live, "pc_ready": pc_ready, "busy": busy}


def run(steps, last=None):
    """steps: (state, idle_s, home, heard_s, now) -> the list of suggestions and the final last."""
    last, out = last if last is not None else {}, []
    for s in steps:
        v, last = suggest(*s, last)
        out.append(v)
    return out, last


def back_at_pc(t=1000.0, live=PHONE, home=True, **kw):
    """PC idle one tick, active the next: the idle -> active change."""
    return [(st(live, **kw), IDLE_S, home, INF, t), (st(live, **kw), 2, home, INF, t + 15)]


def gone(t=1000.0, idle=IDLE_S, heard=HEARD_S, **kw):
    return (st(PC, **kw), idle, None, heard, t)


# ---- constants are the contract's ----

def test_constants():
    assert (IDLE_S, ACTIVE_S, HEARD_S, handoff.DESKTOP_S, SHOW_S, COOLDOWN_S, DISMISS_S, handoff.EVERY_S) == \
        (300, 60, 300, 30, 120, 1800, 7200, 15)


def test_phrase_untouched():
    assert handoff.phrase("[voice] I'm home, connect me on my computer.") == PC


# ---- to PC: an idle -> active change, phone live, at home ----

def test_to_pc_on_change():
    assert run(back_at_pc())[0] == [None, PC]


def test_to_pc_not_a_level():
    out, _ = run([(st(), 5, True, INF, 1000 + 15 * i) for i in range(20)])
    assert out == [None] * 20


def test_to_pc_first_reading_is_no_change():
    assert run([(st(), 2, True, INF, 1000)])[0] == [None]


def test_to_pc_edges():
    assert run([(st(), IDLE_S - 1, True, INF, 0), (st(), 2, True, INF, 15)])[0][1] is None
    assert run([(st(), IDLE_S, True, INF, 0), (st(), ACTIVE_S, True, INF, 15)])[0][1] is None
    assert run([(st(), IDLE_S, True, INF, 0), (st(), ACTIVE_S - 1, True, INF, 15)])[0][1] == PC


def test_to_pc_unreadable_idle_breaks_the_chain():
    out, _ = run([(st(), IDLE_S, True, INF, 0), (st(), None, True, INF, 15), (st(), 2, True, INF, 30)])
    assert out == [None, None, None]


@pytest.mark.parametrize("home", [None, False])
def test_to_pc_needs_home_true(home):
    assert run(back_at_pc(home=home))[0] == [None, None]


@pytest.mark.parametrize("kw", [dict(live=PC), dict(pc_ready=False), dict(busy=True)])
def test_to_pc_blocked(kw):
    assert PC not in run(back_at_pc(**kw))[0]


# ---- to phone: PC live, no input AND nothing heard (5b) ----

def test_to_phone():
    assert run([gone()])[0] == [PHONE]


@pytest.mark.parametrize("idle,heard", [(IDLE_S - 1, INF), (IDLE_S, HEARD_S - 1), (None, INF), (IDLE_S, None),
                                        (10 * IDLE_S, 20)])  # last: hands-free talk at the PC
def test_to_phone_not(idle, heard):
    assert run([gone(idle=idle, heard=heard)])[0] == [None]


def test_to_phone_never_heard_is_inf():
    assert run([gone(heard=INF)])[0] == [PHONE]


def test_to_phone_home_not_needed():
    """Contract: home None blocks only the PC side; the phone side reads idle + mic."""
    assert run([(st(PC), IDLE_S, None, INF, 0)])[0] == [PHONE]


@pytest.mark.parametrize("kw", [dict(pc_ready=False), dict(busy=True)])
def test_to_phone_blocked(kw):
    assert run([gone(**kw)])[0] == [None]


@pytest.mark.parametrize("bad", [{}, {"live": "x", "pc_ready": True, "busy": False},
                                 {"live": PC, "pc_ready": True}, {"live": PC, "pc_ready": "yes", "busy": False},
                                 {"live": PC, "pc_ready": True, "busy": 0}, None])
def test_garbled_state_never_suggests(bad):
    assert suggest(bad, IDLE_S, True, INF, 0, {})[0] is None


@pytest.mark.parametrize("idle", [True, "400", math.nan])
def test_garbled_idle_never_suggests(idle):
    assert suggest(st(PC), idle, True, INF, 0, {})[0] is None


# ---- how long a suggestion shows ----

def test_shown_stays_for_show_s_then_clears():
    out, _ = run([gone(0), gone(15, idle=1, heard=1), gone(SHOW_S - 1, idle=1, heard=1), gone(SHOW_S)])
    assert out == [PHONE, PHONE, PHONE, None]


def test_shown_clears_when_sides_change():
    out, _ = run([gone(0), (st(PHONE), 1, None, 0, 15)])  # accepted: phone live now
    assert out == [PHONE, None]


def test_shown_clears_when_busy():
    out, _ = run([gone(0), gone(15, busy=True), gone(30)])
    assert out == [PHONE, None, None]  # and the cooldown holds it off afterwards


# ---- cooldown and dismiss ----

def test_cooldown_per_side():
    out, last = run([gone(0), gone(SHOW_S), gone(COOLDOWN_S - 1)])
    assert out == [PHONE, None, None]
    assert run([gone(COOLDOWN_S)], last)[0] == [PHONE]


def test_cooldown_is_per_side():
    out, _ = run([gone(0)] + back_at_pc(t=15))
    assert out == [PHONE, None, PC]


def test_to_pc_cooldown():
    out, last = run(back_at_pc(0) + back_at_pc(600))
    assert out == [None, PC, None, None]
    assert run(back_at_pc(COOLDOWN_S + 15), last)[0] == [None, PC]


def test_dismiss_quiet_two_hours():
    v, last = suggest(*gone(0), {})
    last = dismissed(last, 10)
    assert last["current"] is None and last["dismissed"] == {PHONE: 10}
    out, last2 = run([gone(15), gone(COOLDOWN_S + 15), gone(10 + DISMISS_S - 1)], last)
    assert out == [None, None, None]
    assert run([gone(10 + DISMISS_S)], last2)[0] == [PHONE]


def test_dismiss_only_that_side():
    _, last = suggest(*gone(0), {})
    last = dismissed(last, 10)
    assert run(back_at_pc(20), last)[0] == [None, PC]


def test_dismiss_with_nothing_shown():
    assert dismissed({}, 5)["dismissed"] == {}


def test_clock_backwards_stays_quiet():
    _, last = suggest(*gone(10_000), {})
    assert run([gone(5_000)], dismissed(last, 10_000))[0] == [None]


def test_pure_no_mutation():
    _, last = run([gone(0)])
    state, frozen = st(PC), copy.deepcopy(last)
    suggest(state, IDLE_S, True, INF, COOLDOWN_S + 1, last)
    dismissed(last, 5)
    assert last == frozen and state == st(PC)


# ---- at_home ----

def ts(*peers, state="Running"):
    return {"BackendState": state, "Peer": {f"nodekey:{i}": p for i, p in enumerate(peers)}}


def ios(cur="192.168.2.40:41641", online=True, os="iOS"):
    return {"OS": os, "Online": online, "CurAddr": cur, "TailscaleIPs": ["fd7a:115c:a1e0::9"]}


def test_lan_mode_always_home():
    assert at_home("lan", None) is True


# a tailnet (CGNAT) address is not your LAN; built, not written: export_public refuses 100.x literals
CGNAT = str(ipaddress.ip_network("100.64.0.0/10")[6 * 65536 + 257])


@pytest.mark.parametrize("cur", ["192.168.2.40:41641", "10.1.2.3:1", "172.31.0.1:1", "169.254.1.1:1",
                                 "[fd12::1]:41641", "[fe80::1%en0]:41641"])
def test_home(cur):
    assert at_home("tailscale", ts(ios(cur))) is True


@pytest.mark.parametrize("cur", ["198.51.100.20:43385", CGNAT + ":41641", "172.32.0.1:1", "[2001:db8::1]:1",
                                 "", "garbage", None, 7])
def test_away(cur):
    assert at_home("tailscale", ts(ios(cur))) is False


def test_any_ios_peer_at_lan_wins():
    assert at_home("tailscale", ts(ios(""), ios("192.168.1.5:1"))) is True


@pytest.mark.parametrize("bad", [None, {}, [], "x", ts(ios(), state="Stopped"), {"BackendState": "Running"},
                                 {"BackendState": "Running", "Peer": None}, {"BackendState": "Running", "Peer": []},
                                 ts("x"), ts(ios(online=False)), ts(ios(os="macOS")), ts()])
def test_unknown(bad):
    assert at_home("tailscale", bad) is None


def test_unknown_mode():
    assert at_home("bluetooth", ts(ios())) is None


def test_spike_fixture():
    """Shape of `tailscale status --json` 1.102.2 on the Mac (IPs and names replaced): the online iPhone has no
    session, so CurAddr is '' -> not home; the offline one is ignored."""
    data = json.loads((FIX / "tailscale_status_mac.json").read_text())
    assert at_home("tailscale", data) is False
    data["Peer"]["nodekey:b"]["CurAddr"] = "192.168.2.40:41641"
    assert at_home("tailscale", data) is True


# ---- Suggester (edit 6: only callables, no switch()) ----

class Box:
    def __init__(self, **kw):
        self.state, self.idle, self.home, self.heard, self.t = st(PC), IDLE_S, True, INF, 1000.0
        self.__dict__.update(kw)
        self.sent = []

    def make(self):
        async def publish(v):
            self.sent.append(v)
        return Suggester(lambda: self.state, lambda: self.idle, lambda: self.home, lambda: self.heard,
                         publish, clock=lambda: self.t)


def test_constructs_with_only_callables_and_holds_no_switch():
    params = list(inspect.signature(Suggester).parameters)
    assert params == ["read_state", "idle", "home", "heard", "publish", "clock"]
    s = Box().make()
    assert s.current is None
    src = inspect.getsource(handoff)
    assert "switch(" not in src.split("class Suggester", 1)[1]
    assert "relay.main" not in src and "import main" not in src


def test_publishes_only_on_change():
    b = Box()
    s = b.make()

    async def go():
        assert await s.tick() == PHONE
        b.t += 15
        assert await s.tick() == PHONE
        b.t += SHOW_S
        assert await s.tick() is None
        b.t += 15
        await s.tick()
    asyncio.run(go())
    assert b.sent == [PHONE, None]


def test_dismiss_publishes_clear():
    b = Box()
    s = b.make()

    async def go():
        await s.tick()
        s.dismiss()
        assert s.current is None
        await asyncio.sleep(0)
        b.t += COOLDOWN_S + 1
        assert await s.tick() is None  # dismissed: quiet 2 h
    asyncio.run(go())
    assert b.sent == [PHONE, None]


def test_dismiss_without_loop():
    b = Box()
    s = b.make()
    asyncio.run(s.tick())
    s.dismiss()  # no running loop: no error; the next tick sends the clear
    asyncio.run(s.tick())
    assert b.sent == [PHONE, None]


def test_signal_that_raises_is_unknown():
    def boom():
        raise OSError("ioreg failed")
    b = Box()
    s = b.make()
    s._idle = boom
    assert asyncio.run(s.tick()) is None and b.sent == []


def test_run_survives_a_failing_publish(monkeypatch):
    calls = []

    async def publish(v):
        calls.append(v)
        raise RuntimeError("phone gone")

    async def fast_sleep(_):
        if len(calls) >= 1:
            raise asyncio.CancelledError
    s = Suggester(lambda: st(PC), lambda: IDLE_S, lambda: True, lambda: INF, publish, clock=lambda: 0.0)
    monkeypatch.setattr(handoff.asyncio, "sleep", fast_sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(s.run())
    assert calls == [PHONE]


def test_idle_and_home_reads_run_off_the_loop(monkeypatch):
    seen = []
    real = asyncio.to_thread

    async def spy(f, *a):
        seen.append(a[0] if a else f)
        return await real(f, *a)
    monkeypatch.setattr(handoff.asyncio, "to_thread", spy)
    b = Box()
    s = b.make()
    asyncio.run(s.tick())
    assert s._idle in seen and s._home in seen
