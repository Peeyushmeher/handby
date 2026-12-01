"""A UAC prompt while the agent works is told on the phone once per prompt, never clicked. Detection is faked."""
import asyncio
import math
import subprocess
import time
from types import SimpleNamespace

import pytest

from relay import uac


class _Done(BaseException):  # stops the loop: the watcher's guard only catches Exception
    pass


def _run(states, pending=lambda: True):
    seen, told = list(states), []

    def prompt_up():
        if not seen:
            raise _Done
        return seen.pop(0)

    async def tell():
        told.append(1)

    with pytest.raises(_Done):
        asyncio.run(uac.watch(pending, tell, prompt_up, every=0))
    return len(told), seen


def test_tells_once_per_prompt_while_pending():
    assert _run([False, True, True, True, False, True])[0] == 2  # two prompts, two notices, no repeats


def test_a_failing_pass_is_logged_and_the_watcher_goes_on(caplog):
    seen, told = [RuntimeError("tasklist broke"), True], []

    def prompt_up():
        if not seen:
            raise _Done
        x = seen.pop(0)
        if isinstance(x, Exception):
            raise x
        return x

    async def tell():
        told.append(1)

    with pytest.raises(_Done):
        asyncio.run(uac.watch(lambda: True, tell, prompt_up, every=0))
    assert told == [1] and "tasklist broke" in caplog.text


def test_silent_when_nothing_is_pending():
    calls = []

    async def go():
        async def tell():
            raise AssertionError("told with nothing pending")
        t = asyncio.create_task(uac.watch(lambda: False, tell, lambda: calls.append(1) or True, every=0))
        await asyncio.sleep(0.05)
        t.cancel()
    asyncio.run(go())
    assert calls == []  # not even checked


def test_consent_running_reads_tasklist(monkeypatch):
    monkeypatch.setattr(uac.sys, "platform", "win32")
    out = {"s": '"consent.exe","1234","Console","1","9,000 K"\n'}
    monkeypatch.setattr(uac.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=out["s"]))
    assert uac.consent_running()
    out["s"] = "INFO: No tasks are running which match the specified criteria.\n"
    assert not uac.consent_running()

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("tasklist", 10)
    monkeypatch.setattr(uac.subprocess, "run", boom)
    assert not uac.consent_running()


def test_relay_pending_and_the_phone_message():
    from relay.main import Wiring
    w = SimpleNamespace(approvals=SimpleNamespace(pending={}), _active_at=-math.inf)
    assert not Wiring._agent_pending(w)
    w.approvals.pending = {"a1": object()}  # a Face ID card waiting
    assert Wiring._agent_pending(w)
    w.approvals.pending, w._active_at = {}, time.monotonic()  # the agent is working
    assert Wiring._agent_pending(w)
    sent = []

    async def status(state, label=""):
        sent.append(("status", state, label))

    async def speak(text, reply):
        sent.append(("speak", text))
    w.send_status, w.relay = status, SimpleNamespace(speak=speak)
    asyncio.run(Wiring._tell_uac(w))
    w2 = SimpleNamespace(_active_at=-math.inf, room=None, phone_identity=None)

    async def pc_json(_):
        pass
    w2._pc_json = pc_json
    asyncio.run(Wiring.send_status(w2, "working", uac.LABEL))
    assert w2._active_at == -math.inf  # our own notice doesn't count as the agent being busy
    asyncio.run(Wiring.send_status(w2, "working", "Searching"))
    assert w2._active_at > -math.inf
    assert ("speak", "Your computer is showing an admin prompt that needs someone at the PC; I can't click it.") \
        in sent and sent[0][:2] == ("status", "working")


def test_secure_prompt_up_sees_uac_and_credential_boxes_and_fails_closed(monkeypatch):
    out = {"s": '"explorer.exe","1","Console","1","9 K"\n'}
    monkeypatch.setattr(uac.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=out["s"]))
    assert not uac.secure_prompt_up()
    for name in ("consent.exe", "CredentialUIBroker.exe"):
        out["s"] = f'"explorer.exe","1","Console","1","9 K"\n"{name}","2","Console","1","9 K"\n'
        assert uac.secure_prompt_up(), name
    out["s"] = ""
    assert uac.secure_prompt_up()  # no answer: can't tell, so yes

    def boom(*a, **k):
        raise OSError("no tasklist")
    monkeypatch.setattr(uac.subprocess, "run", boom)
    assert uac.secure_prompt_up()
