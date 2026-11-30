"""O-0196 unit tests: plan_recovery, the note merge / bypass rule, validation, the core key, the hook file, the
startup order in relay.main.main() (e26), the notice, and a read-only contract with the real `hc` (e27)."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from relay import recovery as rv  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "hc"
SID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
CORE = {"pid": 7, "start_ms": 1_000_000}


def fixture(name: str) -> dict:
    return json.loads((FIX / f"{name}.json").read_text(encoding="utf-8"))


def kept_shell(cwd) -> dict:
    """[I] a --keep terminal after a core restart: the real live shell's shape (get_live_shell.json, a kept
    powershell with no agent) under our name. Not captured after a real restart (that needs the owner's core)."""
    t = fixture("get_live_shell")
    t.update(name=rv.AGENT_NAME, cwd=str(cwd), keep=True)
    return t


@pytest.fixture
def world(tmp_path):
    agent, projects = tmp_path / "agent", tmp_path / "projects"
    agent.mkdir()
    tr = projects / "C--agent" / f"{SID}.jsonl"
    tr.parent.mkdir(parents=True)
    tr.touch()
    rec = {"v": 1, "name": rv.AGENT_NAME, "address": "t5", "cwd": str(agent), "kind": "claude", "session": SID,
           "transcript": str(tr), "bypass": True, "root": SID, "labels": {"tab": "tb-x"}, "core": {"pid": 6, "start_ms": 5}}
    return agent, projects, rec


def plan(rec, agent, term, paused=False, core=CORE, projects=None):
    return rv.plan_recovery(rec, agent, core, term, paused, projects)


# ---------- plan_recovery ----------

def test_plan_rows(world):
    agent, projects, rec = world
    p = lambda term, **kw: plan(rec, agent, term, projects=projects, **kw)  # noqa: E731
    assert plan(None, agent, None) == ("none", "nothing recorded")
    assert p(None, core={"pid": 6, "start_ms": 30_000}) == ("none", "same core")  # within 60 s
    assert p(None, paused=True) == ("skip", "skipped_stop")
    assert p(None) == ("run", "claude")
    live = fixture("get_live_claude")
    assert p(live) == ("skip", "skipped_live")
    assert p(kept_shell(agent)) == ("send", f"claude --resume {SID} {rv.BYPASS}")
    assert p(dict(kept_shell(agent), cwd=str(agent.parent))) == ("fail", "its folder changed")
    busy = dict(kept_shell(agent), foreground={"name": "ping.EXE"})  # real get_program shape: no app, not a shell
    assert p(busy) == ("skip", "skipped_busy")
    assert p(dict(kept_shell(agent), state="finished")) == ("run", "claude")
    other = dict(rec, kind="other")
    assert plan(other, agent, None, projects=projects) == ("run_shell", "")
    assert plan(other, agent, kept_shell(agent), projects=projects) == ("skip", "opened")


def test_plan_without_bypass_never_adds_the_flag(world):
    agent, projects, rec = world
    assert plan(dict(rec, bypass=False), agent, kept_shell(agent), projects=projects) == ("send", f"claude --resume {SID}")


def test_plan_missing_transcript_or_folder(world, tmp_path):
    agent, projects, rec = world
    Path(rec["transcript"]).unlink()
    assert plan(rec, agent, None, projects=projects) == ("fail", "the old session is gone")
    gone = tmp_path / "gone"
    assert plan(dict(rec, cwd=str(gone)), gone, None, projects=projects) == ("fail", "its folder is gone")


@pytest.mark.parametrize("bad, why", [
    ({"name": "-x"}, "bad name"), ({"name": "a b"}, "bad name"), ({"name": 5}, "bad name"), ({"address": "t1;x"}, "bad address"),
    ({"kind": "calc"}, "bad kind"), ({"session": "x & calc"}, "bad session"), ({"session": SID.upper()}, "bad session"),
    ({"bypass": 1}, "bad bypass"), ({"labels": {"tab": "-x"}}, "bad labels"), ({"labels": {"evil": "x"}}, "bad labels"),
    ({"labels": "x"}, "bad labels")])
def test_valid_refuses_planted_values(world, bad, why):
    agent, projects, rec = world
    assert rv.valid(dict(rec, **bad), agent) == why
    assert plan(dict(rec, **bad), agent, kept_shell(agent), projects=projects)[0] == "fail"


def test_foreign_cwd_is_refused(world, tmp_path):
    agent, projects, rec = world
    other = tmp_path / "planted"
    other.mkdir()
    assert rv.valid(dict(rec, cwd=str(other)), agent) == "foreign folder"


def test_resume_tokens_are_literals_and_the_uuid():
    assert rv.resume_tokens({"session": SID, "bypass": True}) == ["--resume", SID, rv.BYPASS]
    assert rv.resume_tokens({"session": SID, "bypass": "true"}) == ["--resume", SID]


# ---------- the note ----------

def note(rec, session=SID, source="resume", terminal="t5", projects=None):
    tr = Path(rec["transcript"]).parent / f"{session}.jsonl"
    origin = rec.get("root") if source in ("clear", "compact") else session  # what make_note gives (F1)
    return {"terminal": terminal, "session": session, "origin": origin, "transcript": str(tr), "source": source,
            "ms": 9}


NEW = "11111111-2222-4333-8444-555555555555"


@pytest.mark.parametrize("source, keeps", [("clear", True), ("compact", True), ("startup", False), ("resume", False)])
def test_merge_note_bypass_rule(world, source, keeps):
    _, projects, rec = world
    out = rv.merge_note(rec, note(rec, NEW, source), projects)
    assert out["session"] == NEW and out["bypass"] is keeps


def test_merge_note_same_session_keeps_bypass(world):
    _, projects, rec = world
    assert rv.merge_note(rec, note(rec, SID, "startup"), projects)["bypass"] is True


@pytest.mark.parametrize("change", [{"terminal": "t9"}, {"session": "nope"}, {"source": "weird"},
                                    {"transcript": "C:/elsewhere/x.jsonl"}])
def test_merge_note_ignores_bad_or_foreign_notes(world, change):
    _, projects, rec = world
    assert rv.merge_note(rec, dict(note(rec, NEW, "clear"), **change), projects) == rec


def test_transcript_must_be_session_named_under_projects(tmp_path):
    p = tmp_path / "projects"
    assert rv.transcript_ok(str(p / "a" / f"{SID}.jsonl"), SID, p)
    assert not rv.transcript_ok(str(p / "a" / f"{NEW}.jsonl"), SID, p)
    assert not rv.transcript_ok(str(tmp_path / f"{SID}.jsonl"), SID, p)
    assert not rv.transcript_ok(str(p / ".." / f"{SID}.jsonl"), SID, p)


def test_make_note_needs_an_hc_terminal():
    hook = {"session_id": SID, "transcript_path": "x", "cwd": "c", "source": "startup"}
    assert rv.make_note(hook, None, 1) is None
    assert rv.make_note(hook, "t5", 1) == {"terminal": "t5", "session": SID, "origin": SID, "transcript": "x",
                                           "source": "startup", "cwd": "c", "ms": 1}


def test_note_cli_always_exits_0_and_writes_owner_only(tmp_path, monkeypatch):
    cmd = [sys.executable, str(ROOT / "bin" / "handby.py"), "recovery", "note"]
    env = {**__import__("os").environ, "BV_HOME": str(tmp_path), "HC_TERMINAL_ID": "t5"}
    for stdin in ("not json", "", json.dumps({"session_id": SID, "source": "startup"})):
        assert subprocess.run(cmd, input=stdin, text=True, env=env, capture_output=True).returncode == 0
    assert json.loads((tmp_path / rv.NOTE_FILE).read_text())["session"] == SID
    env.pop("HC_TERMINAL_ID")
    (tmp_path / rv.NOTE_FILE).unlink()
    assert subprocess.run(cmd, input="{}", text=True, env=env, capture_output=True).returncode == 0
    assert not (tmp_path / rv.NOTE_FILE).exists()  # not in an hc terminal: nothing


def test_record_file_is_owner_only(tmp_path):
    rv.write_json(tmp_path / rv.RECORD_FILE, {"v": 1})
    if sys.platform == "win32":
        acl = subprocess.run(["icacls", str(tmp_path / rv.RECORD_FILE)], capture_output=True, text=True).stdout
        assert "Everyone" not in acl and "Users" not in acl.replace(str(tmp_path), "")
    else:
        assert (tmp_path / rv.RECORD_FILE).stat().st_mode & 0o077 == 0


# ---------- core key, owned file ----------

def test_core_key_from_real_status():
    k = rv.core_key(fixture("server_status"), 10_000_000_000)
    assert k["pid"] == fixture("server_status")["pid"]
    assert rv.same_core(k, dict(k, start_ms=k["start_ms"] + 59_000))
    assert not rv.same_core(k, dict(k, start_ms=k["start_ms"] + 61_000))
    assert not rv.same_core(k, dict(k, pid=k["pid"] + 1))
    assert not rv.same_core(None, k) and rv.core_key(None, 1) is None and rv.core_key({"pid": "x"}, 1) is None


def test_owned_is_exactly_the_home_terminal_file(tmp_path):
    from relay.config import AgentConfig, Config
    c = lambda tf, adapter="herdr", on=True: Config(home=tmp_path, agent=AgentConfig(adapter=adapter, terminal_file=tf),  # noqa: E731
                                                    agent_recovery=on)
    assert rv.enabled(c(tmp_path / rv.TERMINAL_FILE))
    assert not rv.owned(c(tmp_path / "session.json")) and not rv.owned(c(None))
    assert not rv.owned(c(tmp_path / "sub" / rv.TERMINAL_FILE))
    assert not rv.enabled(c(tmp_path / rv.TERMINAL_FILE, on=False))
    assert not rv.enabled(c(tmp_path / rv.TERMINAL_FILE, adapter="headless"))


def test_config_flag_must_be_bool(tmp_path):
    from relay.config import load_config
    f = tmp_path / "config.json"
    f.write_text(json.dumps({"home": str(tmp_path), "agent_recovery": "yes"}))
    with pytest.raises(ValueError, match="agent_recovery"):
        load_config(f)


# ---------- the hook in <agent>/.claude/settings.json ----------

def test_hook_merges_is_idempotent_and_uninstall_keeps_the_rest(tmp_path):
    f = tmp_path / ".claude" / "settings.json"
    f.parent.mkdir()
    theirs = {"model": "x", "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "mine.sh"}]}],
                                      "Stop": [{"hooks": [{"type": "command", "command": "s"}]}]}}
    f.write_text(json.dumps(theirs))
    rv.install_hook(tmp_path, tmp_path / "home")
    rv.install_hook(tmp_path, tmp_path / "home")
    d = json.loads(f.read_text())
    assert d["model"] == "x" and len(d["hooks"]["SessionStart"]) == 2
    assert sum(rv._ours(h) for g in d["hooks"]["SessionStart"] for h in g["hooks"]) == 1
    assert rv.remove_hook(tmp_path) is True
    assert json.loads(f.read_text()) == theirs
    assert rv.remove_hook(tmp_path) is False


def test_hook_refuses_a_broken_settings_file(tmp_path):
    f = tmp_path / ".claude" / "settings.json"
    f.parent.mkdir()
    f.write_text("{broken")
    with pytest.raises(ValueError):
        rv.install_hook(tmp_path, tmp_path)
    assert f.read_text() == "{broken"


def test_remove_hook_on_a_fresh_file_drops_hooks_key(tmp_path):
    rv.install_hook(tmp_path, tmp_path)
    assert rv.remove_hook(tmp_path)
    assert json.loads((tmp_path / ".claude" / "settings.json").read_text()) == {}


# ---------- notice ----------

def test_say_text():
    assert "Stop was on" in rv.say_text({"result": "skipped_stop"})
    assert "folder changed" in rv.say_text({"result": "failed", "reason": "its folder changed"})
    assert rv.say_text({"result": "skipped_live"}) is None and rv.say_text({"result": "none"}) is None


class FakeRelay:
    def __init__(self, connected):
        self.phone_connected, self.said = connected, []

    async def speak(self, text, reply):
        self.said.append(text)

    async def on_phone_joined(self):
        self.phone_connected = True


class FakeHelper:
    def __init__(self):
        self.calls = []

    def call(self, method, args=None):
        self.calls.append((method, args))
        return {}


@pytest.mark.parametrize("connected", [True, False])
def test_recover_audits_and_says_once(monkeypatch, connected):
    from relay import main
    w = main.Wiring.__new__(main.Wiring)
    w.relay, w.helper, w.paused = FakeRelay(connected), FakeHelper(), False

    class R:
        def run(self, paused):
            return {"result": "resumed", "reason": "", "kind": "claude", "terminal": rv.AGENT_NAME}
    w.recovery = R()
    w.shower = type("S", (), {"flush": lambda self: asyncio.sleep(0)})()
    w.approvals = None
    w._send_handoff = lambda: asyncio.sleep(0)

    async def go():
        await w._recover()
        assert w.relay.said == ([rv.SAY["resumed"]] if connected else [])
        await w._phone_joined()
        await w._phone_joined()
    asyncio.run(go())
    assert w.relay.said == [rv.SAY["resumed"]]
    assert [c[1]["event"] for c in w.helper.calls if c[0] == "audit_write"] == ["agent_recovery"]


def test_helper_unreachable_means_stopped_so_no_recovery():
    from relay import main
    from relay.helper_api import HelperError
    w = main.Wiring.__new__(main.Wiring)
    w.approvals = None

    class Down:
        def call(self, *a):
            raise HelperError("unreachable", "x")
    w.helper = Down()
    w.paused = False
    w.restore_stop()
    assert w.paused is True  # and run(paused=True) -> skipped_stop (tests/test_recovery_e2e.py)


# ---------- e26: the startup path schedules recovery after restore_stop and the port bind ----------

def test_main_starts_recovery_after_stop_restore_and_bind(tmp_path, monkeypatch):
    from relay import main
    from relay.config import Config
    from relay.helper import client as helper_client
    order = []

    class W:
        def __init__(self, *a, **kw):
            order.append("Wiring(restore_stop)")
            self.relay = self.adapter = type("A", (), {"name": "herdr"})()

        def start_recovery(self):
            order.append("start_recovery")

        async def run_room(self):
            order.append("run_room")

        async def mic_ticker(self):
            pass

    async def site(*a, **kw):
        order.append("bind")

    monkeypatch.setattr(main, "CFG", Config(home=tmp_path))
    monkeypatch.setattr(main, "Wiring", W)
    monkeypatch.setattr(main, "start_site", site)
    monkeypatch.setattr(main, "speak_app", lambda *a, **kw: None)
    monkeypatch.setattr(main, "load_dotenv", lambda *a: None)
    monkeypatch.setattr(main.helper_api, "read_mode", lambda home: {"mode": "service"})
    monkeypatch.setattr(helper_client, "connect", lambda *a: object())
    monkeypatch.setenv("DEEPGRAM_API_KEY", "x")
    try:
        asyncio.run(main.main())
    finally:
        for h in list(main.log.handlers):
            if getattr(h, "baseFilename", "").startswith(str(tmp_path)):
                main.log.removeHandler(h)
                h.close()
    assert order == ["Wiring(restore_stop)", "bind", "start_recovery", "run_room"]


def test_start_recovery_only_when_enabled_and_once(tmp_path, monkeypatch):
    from relay import main
    from relay.config import AgentConfig, Config
    w = main.Wiring.__new__(main.Wiring)
    started = []
    monkeypatch.setattr(w, "_bg", lambda coro: (started.append(1), coro.close()))
    w.cfg = Config(home=tmp_path)  # headless: never
    w.start_recovery()
    assert w.recovery is None and started == []
    w.cfg = Config(home=tmp_path, agent=AgentConfig(adapter="herdr", terminal_file=tmp_path / rv.TERMINAL_FILE),
                   agent_recovery=True)
    w.start_recovery()
    w.start_recovery()
    assert started == [1]


# ---------- e27: the hc flags we use exist in the real hc (read-only; skipped without hc) ----------

USED = {"run": ["--bg", "--keep", "--no-parent", "--name", "--cwd", "--label"], "get": ["--json"],
        "send": [], "server": ["status"]}


@pytest.mark.skipif(shutil.which("hc") is None, reason="no hc (herdr-core) on this machine")
@pytest.mark.parametrize("sub", sorted(USED))
def test_hc_contract(sub):
    out = subprocess.run(["hc", sub, "--help"], capture_output=True, text=True, errors="replace", timeout=15).stdout
    assert out, f"hc {sub} --help printed nothing"
    for flag in USED[sub]:
        assert flag in out, f"hc {sub} has no {flag}"


@pytest.mark.skipif(shutil.which("hc") is None, reason="no hc (herdr-core) on this machine")
def test_hc_server_status_shape():
    out = subprocess.run(["hc", "server", "status", "--json"], capture_output=True, text=True, timeout=15)
    if out.returncode != 0:
        pytest.skip("herdr-core not running")
    assert rv.core_key(json.loads(out.stdout), 10 ** 13) is not None


# ---------- security review (SEC-REVIEW.md) fixes: each test failed before its fix ----------

A, B, C, D = (f"{c * 8}-{c * 4}-4{c * 3}-8{c * 3}-{c * 12}" for c in "abcd")


def _chain(projects, *steps, terminal="t5"):
    """Notes as the hook CLI writes them, each seeing the previous note (one file, last writer wins)."""
    prev = None
    for session, source in steps:
        tr = projects / "C--agent" / f"{session}.jsonl"
        tr.parent.mkdir(parents=True, exist_ok=True)
        tr.touch()
        time.sleep(0.02)  # real clock order: transcript made, then the note (R1 compares the two)
        if source == "no-note":  # a session ran in this terminal but its hook never wrote a note (R1)
            continue
        prev = rv.make_note({"session_id": session, "transcript_path": str(tr), "source": source, "cwd": "c"},
                            terminal, int(time.time() * 1000), prev)
        time.sleep(0.02)
    return prev


def _rec(projects, agent, **kw):
    return dict({"v": 1, "name": rv.AGENT_NAME, "address": "t5", "cwd": str(agent), "kind": "claude", "session": A,
                 "root": A, "bypass": True, "transcript": str(projects / "C--agent" / f"{A}.jsonl")}, **kw)


def test_f1_note_origin_chain(tmp_path):
    assert _chain(tmp_path, (A, "startup"))["origin"] == A
    assert _chain(tmp_path, (A, "startup"), (C, "clear"))["origin"] == A
    assert _chain(tmp_path, (A, "startup"), (C, "clear"), (D, "compact"))["origin"] == A
    assert _chain(tmp_path, (A, "startup"), (B, "startup"), (C, "clear"))["origin"] == B
    assert _chain(tmp_path, (A, "startup"), (A, "resume"))["origin"] == A
    assert _chain(tmp_path, (C, "clear"))["origin"] is None  # no earlier note: unknown chain
    other = rv.make_note({"session_id": C, "source": "clear"}, "t9", 1, _chain(tmp_path, (A, "startup")))
    assert other["origin"] is None  # the earlier note came from another terminal


def test_f1_startup_then_clear_without_refresh_drops_bypass(tmp_path):
    agent = tmp_path / "agent"
    rec = _rec(tmp_path, agent)
    last = _chain(tmp_path, (A, "startup"), (B, "startup"), (C, "clear"))  # the relay only ever sees C
    out = rv.merge_note(rec, last, tmp_path)
    assert out["session"] == C and out["bypass"] is False
    assert rv.resume_tokens(out) == ["--resume", C]


def test_f1_clears_of_handbys_own_session_keep_bypass(tmp_path):
    agent = tmp_path / "agent"
    rec = _rec(tmp_path, agent)
    rec = rv.merge_note(rec, _chain(tmp_path, (A, "startup"), (C, "clear")), tmp_path)
    assert rec["session"] == C and rec["bypass"] is True
    rec = rv.merge_note(rec, _chain(tmp_path, (A, "startup"), (C, "clear"), (D, "compact")), tmp_path)
    assert rec["session"] == D and rec["bypass"] is True


def test_f1_note_without_origin_or_record_without_root_never_keeps_bypass(tmp_path):
    agent = tmp_path / "agent"
    note = _chain(tmp_path, (A, "startup"), (C, "clear"))
    assert rv.merge_note(_rec(tmp_path, agent, root=None), note, tmp_path)["bypass"] is False
    assert rv.merge_note(_rec(tmp_path, agent), dict(note, origin=None), tmp_path)["bypass"] is False


class _StopRec(rv.Recovery):
    def __init__(self, cfg, stop_after, **kw):
        self.t = 1e9  # a fake clock: sleeps move it, so a 60 s confirm window takes no real time
        kw["clock"], kw["sleep"] = (lambda: self.t), (lambda s: setattr(self, "t", self.t + s))
        super().__init__(cfg, **kw)
        self.calls, self.n, self.stop_after, self.stopped = [], 0, stop_after, False

    def core(self):
        self.n += 1
        if self.n == self.stop_after:
            self.stopped = True  # Stop pressed on the phone while Herdr is still starting
        return CORE if self.n >= 3 else None

    def term(self, name):
        return None

    def _hc(self, *args):
        self.calls.append(args)
        return 0, '{"address": "t6"}', ""


def _cfg(tmp_path, agent):
    from relay.config import AgentConfig, Config
    return Config(home=tmp_path, agent=AgentConfig(adapter="herdr", cwd=agent, terminal_file=tmp_path / rv.TERMINAL_FILE),
                  agent_recovery=True)


def _planted(tmp_path):
    agent, projects = tmp_path / "agent", tmp_path / "projects"
    agent.mkdir(exist_ok=True)
    tr = projects / "C--agent" / f"{A}.jsonl"
    tr.parent.mkdir(parents=True, exist_ok=True)
    tr.touch()
    rv.write_json(tmp_path / rv.RECORD_FILE, _rec(projects, agent, core={"pid": 1, "start_ms": 0}))
    return agent, projects


def test_f2_stop_pressed_during_core_wait_is_honoured(tmp_path):
    agent, projects = _planted(tmp_path)
    r = _StopRec(_cfg(tmp_path, agent), 2, projects=projects, sleep=lambda s: None, which=lambda n: "claude")
    res = r.run(lambda: r.stopped)
    assert res["result"] == "skipped_stop"
    assert not [c for c in r.calls if c[0] in ("run", "send")]
    assert rv.read_json(tmp_path / rv.RECORD_FILE)["core"] == CORE  # saved: a later resume doesn't recover
    _planted(tmp_path)  # and Stop is read live, not once: never pressed -> it does recover
    r = _StopRec(_cfg(tmp_path, agent), 0, projects=projects, sleep=lambda s: None, which=lambda n: "claude")
    r.confirm = lambda rec, since, expect=None: True
    assert r.run(lambda: False)["result"] == "resumed"


def test_f3_regexes_refuse_a_trailing_newline():
    assert not rv.UUID_RE.match(A + "\n") and not rv.NAME_RE.match("handby-agent\n")


def test_f4_relative_cwd_is_refused_and_hc_gets_the_config_folder(tmp_path, monkeypatch):
    agent, projects = _planted(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert rv.valid(_rec(projects, agent, cwd="agent"), agent) == "foreign folder"
    other_spelling = str(agent).upper() if os.name == "nt" else str(agent) + "/."
    rv.write_json(tmp_path / rv.RECORD_FILE, _rec(projects, agent, cwd=other_spelling, core={"pid": 1, "start_ms": 0}))
    r = _StopRec(_cfg(tmp_path, agent), 0, projects=projects, sleep=lambda s: None, which=lambda n: "claude")
    r.confirm = lambda rec, since, expect=None: True
    assert r.run(lambda: False)["result"] == "resumed"
    run = [c for c in r.calls if c[0] == "run"][0]
    assert run[run.index("--cwd") + 1] == str(agent)


def test_f5_refresh_with_a_bad_name_never_calls_hc(tmp_path):
    agent, projects = _planted(tmp_path)
    rv.write_json(tmp_path / rv.RECORD_FILE, _rec(projects, agent, name="--x"))
    r = _StopRec(_cfg(tmp_path, agent), 0, projects=projects)
    r.term = lambda name: rv.Recovery.term(r, name)  # the real one, through _hc
    r.refresh(force=True)
    rv.write_json(tmp_path / rv.RECORD_FILE, _rec(projects, agent, name=5))
    r.refresh(force=True)
    assert r.calls == []


def test_f6_bad_note_or_internal_error_ends_failed_and_saved(tmp_path, monkeypatch):
    agent, projects = _planted(tmp_path)
    rv.write_json(tmp_path / rv.NOTE_FILE, {"terminal": "t6", "session": A, "source": "resume", "ms": "soon"})
    r = _StopRec(_cfg(tmp_path, agent), 0, projects=projects, sleep=lambda s: None, which=lambda n: "claude")
    assert r.run(lambda: False)["result"] == "failed"  # no exception; status.app fallback says no
    assert rv.read_json(tmp_path / rv.RECORD_FILE)["core"] == CORE
    rv.write_json(tmp_path / rv.RECORD_FILE, _rec(projects, agent, core={"pid": 1, "start_ms": 0}))
    monkeypatch.setattr(rv, "plan_recovery", lambda *a, **k: 1 / 0)
    res = _StopRec(_cfg(tmp_path, agent), 0, projects=projects, sleep=lambda s: None).run(lambda: False)
    assert res["result"] == "failed" and res["reason"] == "internal error"
    assert rv.read_json(tmp_path / rv.RECORD_FILE)["core"] == CORE


def test_f6_confirm_needs_the_note_from_the_new_terminal(tmp_path):
    agent, projects = _planted(tmp_path)
    r = _StopRec(_cfg(tmp_path, agent), 0, projects=projects, sleep=lambda s: None)
    rv.write_json(tmp_path / rv.NOTE_FILE, {"terminal": "t99", "session": A, "source": "resume", "ms": 10 ** 15})
    assert r.confirm({"name": rv.AGENT_NAME, "session": A}, 0, "t6") is False
    rv.write_json(tmp_path / rv.NOTE_FILE, {"terminal": "t6", "session": A, "source": "resume", "ms": 10 ** 15})
    assert r.confirm({"name": rv.AGENT_NAME, "session": A}, 0, "t6") is True


@pytest.mark.parametrize("body", [{"hooks": []}, {"hooks": {"SessionStart": {}}}, {"hooks": {"SessionStart": [5]}},
                                  [1, 2]])
def test_f7_odd_settings_shapes_refuse_cleanly(tmp_path, body):
    f = tmp_path / ".claude" / "settings.json"
    f.parent.mkdir()
    f.write_text(json.dumps(body))
    with pytest.raises(ValueError):
        rv.install_hook(tmp_path, tmp_path)
    assert json.loads(f.read_text()) == body
    assert rv.remove_hook(tmp_path) is False


def test_f7_bom_settings_file_is_read(tmp_path):
    f = tmp_path / ".claude" / "settings.json"
    f.parent.mkdir()
    f.write_bytes(b"\xef\xbb\xbf" + json.dumps({"model": "x"}).encode())
    rv.install_hook(tmp_path, tmp_path)
    assert json.loads(f.read_text(encoding="utf-8-sig"))["model"] == "x"
    assert rv.remove_hook(tmp_path) is True


def test_r1_missing_note_in_the_chain_fails_closed(tmp_path):
    """SEC-REVIEW r2 R1: own `claude` B in t5 whose SessionStart note was never written, then /clear C: the chain has a
    gap, so C's origin is unknown and Handby's flag is not carried (was: C inherited A's origin and kept the bypass)."""
    agent = tmp_path / "agent"
    last = _chain(tmp_path, (A, "startup"), (B, "no-note"), (C, "clear"))
    assert last["origin"] is None
    out = rv.merge_note(_rec(tmp_path, agent), last, tmp_path)
    assert out["session"] == C and out["bypass"] is False
    assert rv.resume_tokens(out) == ["--resume", C]  # no --dangerously-skip-permissions
    # Handby's own chain with no gap still keeps the flag
    assert rv.merge_note(_rec(tmp_path / "ok", agent), _chain(tmp_path / "ok", (A, "startup"), (C, "clear"),
                                                                (D, "compact")), tmp_path / "ok")["bypass"] is True
