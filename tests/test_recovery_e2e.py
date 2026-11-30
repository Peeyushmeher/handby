"""O-0196 e2e without a reboot: `handby agent start` -> the relay learns the terminal -> a core restart (the fake
hc's `test-restart`: kept terminals become shells) -> Recovery.run() resumes the same session. The fake hc
(tests/fixtures/fake_hc.py) runs the REAL `handby recovery note` CLI the way Claude Code's SessionStart hook would."""
import argparse
import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "bin"))

import handby  # noqa: E402
from relay import recovery as rv  # noqa: E402
from relay.config import AgentConfig, Config, load_config, save_config  # noqa: E402

FAKE = ROOT / "tests" / "fixtures" / "fake_hc.py"


class Clock:
    """Real time, plus whatever the code under test sleeps (so a 60 s wait takes no time)."""
    def __init__(self):
        self.extra = 0.0

    def __call__(self):
        return time.time() + self.extra

    def sleep(self, s):
        self.extra += s


class Env:
    def __init__(self, tmp: Path, mp):
        self.tmp, self.home, self.agent, self.projects = tmp, tmp / "home", tmp / "agent", tmp / "projects"
        for d in (self.home, self.agent, self.projects, tmp / "bin"):
            d.mkdir(parents=True, exist_ok=True)
        self.state = tmp / "hc-state.json"
        self.state.write_text(json.dumps({"core_pid": 100, "core_started": int(time.time() * 1000), "terminals": [],
                                          "home": str(self.home), "projects": str(self.projects)}), encoding="utf-8")
        if os.name == "nt":
            shim = tmp / "bin" / "hc.cmd"
            shim.write_text(f'@"{sys.executable}" "{FAKE}" "{self.state}" %*\r\n', encoding="utf-8")
            (tmp / "bin" / "claude.cmd").write_text("@exit /b 0\r\n", encoding="utf-8")
        else:
            shim = tmp / "bin" / "hc"
            shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "{self.state}" "$@"\n', encoding="utf-8")
            (tmp / "bin" / "claude").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            for f in (shim, tmp / "bin" / "claude"):
                f.chmod(0o755)
        self.hc = [str(shim)]
        mp.setenv("PATH", str(tmp / "bin") + os.pathsep + os.environ.get("PATH", ""))
        mp.setenv("BV_HOME", str(self.home))
        mp.setenv("BV_CONFIG", str(self.home / "config.json"))
        save_config(Config(home=self.home, agent=AgentConfig(cwd=self.agent)), self.home / "config.json")
        self.clock = Clock()

    def st(self) -> dict:
        return json.loads(self.state.read_text(encoding="utf-8"))

    def edit(self, **kw) -> None:
        s = self.st()
        s.update(kw)
        self.state.write_text(json.dumps(s), encoding="utf-8")

    def fake(self, *args: str) -> None:
        import subprocess
        subprocess.run([sys.executable, str(FAKE), str(self.state), *args], check=True, capture_output=True)

    def rec(self) -> rv.Recovery:
        cfg = load_config(self.home / "config.json")
        return rv.Recovery(cfg, hc=[sys.executable, str(FAKE), str(self.state)], projects=self.projects,
                           clock=self.clock, sleep=self.clock.sleep)  # the shim is only for `agent start`

    def started(self) -> str:
        assert handby.cmd_agent(argparse.Namespace(what="start")) == 0
        assert handby.cmd_recovery(argparse.Namespace(what="on")) == 0  # Mac: agent start leaves it off (e31)
        r = self.rec()
        r.refresh(force=True)  # what the relay does after a delivered utterance
        return json.loads((self.home / rv.TERMINAL_FILE).read_text())["started"]["session"]

    def acted(self) -> list:
        return [x for x in self.st()["log"] if x[0] in ("send", "run")]


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def test_agent_start_writes_owned_terminal_file_and_hook(env):
    sid = env.started()
    cfg = load_config(env.home / "config.json")
    assert cfg.agent.adapter == "herdr" and rv.owned(cfg) and rv.enabled(cfg)
    hooks = json.loads((env.agent / ".claude" / "settings.json").read_text())["hooks"]["SessionStart"]
    assert rv._ours(hooks[0]["hooks"][0]) and hooks[0]["hooks"][0]["timeout"] == 10
    rec = json.loads((env.home / rv.RECORD_FILE).read_text())
    assert rec["session"] == sid and rec["bypass"] is True and rec["address"] == "t1" and rec["core"]["pid"] == 100
    assert env.st()["log"][0][-3:] == ["--session-id", sid, rv.BYPASS]


def test_kept_shell_after_restart_is_resumed_once(env):
    sid = env.started()
    assert env.rec().run(False)["result"] == "none"  # same core: the agent is live, nothing to do
    env.fake("test-restart")
    res = env.rec().run(False)
    assert res["result"] == "resumed", res
    assert env.acted()[-1] == ["send", rv.AGENT_NAME, f"claude --resume {sid} {rv.BYPASS}"]
    n = len(env.acted())
    assert env.rec().run(False)["result"] == "none"  # same core instance: never twice
    assert len(env.acted()) == n
    assert len([t for t in env.st()["terminals"] if t["state"] == "live" and t["name"] == rv.AGENT_NAME]) == 1


def test_absent_terminal_is_run_again_with_resume(env):
    sid = env.started()
    s = env.st()
    s["terminals"][0]["keep"] = False
    env.state.write_text(json.dumps(s))
    env.fake("test-restart")
    assert env.rec().run(False)["result"] == "resumed"
    run = env.acted()[-1]
    assert run[0] == "run" and run[run.index("--name") + 1] == rv.AGENT_NAME
    assert run[run.index("--cwd") + 1] == str(env.agent)
    assert run[-3:] == ["--resume", sid, rv.BYPASS] and "--keep" in run


def test_name_taken_race_is_skipped_live(env):
    env.started()
    s = env.st()
    s["terminals"][0]["keep"] = False
    env.state.write_text(json.dumps(s))
    env.fake("test-restart")
    env.edit(race=True)
    assert env.rec().run(False)["result"] == "skipped_live"


def test_stop_on_skips_and_a_later_resume_does_not_recover(env):
    env.started()
    env.fake("test-restart")
    n = len(env.acted())
    assert env.rec().run(True)["result"] == "skipped_stop"  # Stop on (or the helper down: restore_stop)
    assert env.rec().run(False)["result"] == "none"  # e13: the phone's resume later never triggers it
    assert len(env.acted()) == n


def test_note_from_another_terminal_is_ignored(env):
    sid = env.started()
    other = "0" * 8 + "-0000-4000-8000-" + "0" * 12
    tr = env.projects / "x" / f"{other}.jsonl"
    tr.parent.mkdir()
    tr.touch()
    (env.home / rv.NOTE_FILE).write_text(json.dumps({"terminal": "t99", "session": other, "transcript": str(tr),
                                                     "source": "startup", "ms": 1}))
    env.fake("test-restart")
    assert env.rec().run(False)["result"] == "resumed"
    assert env.acted()[-1][2] == f"claude --resume {sid} {rv.BYPASS}"


def hook(env, session: str, source: str, terminal: str = "t1") -> None:
    """Claude Code's SessionStart hook in terminal `terminal`, through the REAL `handby recovery note` CLI."""
    import subprocess
    tr = env.projects / "C--agent" / f"{session}.jsonl"
    tr.touch()
    subprocess.run([sys.executable, str(ROOT / "bin" / "handby.py"), "recovery", "note"], check=True, text=True,
                   input=json.dumps({"session_id": session, "transcript_path": str(tr), "source": source}),
                   env={**os.environ, "HC_TERMINAL_ID": terminal})


NEW = "1" * 8 + "-1111-4111-8111-" + "1" * 12
OWN = "2" * 8 + "-2222-4222-8222-" + "2" * 12


@pytest.mark.parametrize("steps, flag", [
    ([(NEW, "clear")], True),                      # /clear of the session Handby started: same process, same flags
    ([(NEW, "clear"), (OWN, "compact")], True),    # ... and a compaction after that
    ([(NEW, "startup")], False),                   # the user restarted claude by hand
    ([(NEW, "resume")], False),                    # the user resumed another session by hand
    ([(OWN, "startup"), (NEW, "clear")], False),   # F1: their own claude, then /clear, no refresh between
])
def test_bypass_kept_only_for_the_chain_handby_started(env, steps, flag):
    env.started()
    for session, source in steps:
        hook(env, session, source)
    last = steps[-1][0]
    env.fake("test-restart")
    assert env.rec().run(False)["result"] == "resumed"
    assert env.acted()[-1][2] == f"claude --resume {last}" + (f" {rv.BYPASS}" if flag else "")


@pytest.mark.parametrize("bad", [{"kind": "calc"}, {"session": "x; calc"}, {"name": "-x"}, {"cwd": "FOREIGN"},
                                 {"labels": {"tab": "a b"}}, {"address": "t1 & calc"}, {"bypass": "yes"}])
def test_planted_record_fails_and_starts_nothing(env, bad):
    env.started()
    f = env.home / rv.RECORD_FILE
    rec = json.loads(f.read_text())
    if bad.get("cwd") == "FOREIGN":
        (env.tmp / "planted").mkdir()
        bad = {"cwd": str(env.tmp / "planted")}
    rec.update(bad)
    f.write_text(json.dumps(rec))
    (env.home / rv.NOTE_FILE).unlink()  # the note must not repair it
    env.fake("test-restart")
    n = len(env.acted())
    res = env.rec().run(False)
    assert res["result"] == "failed" and "not valid" in res["reason"], res
    assert len(env.acted()) == n


def test_core_late_then_up(env):
    env.started()
    env.fake("test-restart")
    env.edit(core_down=4)
    assert env.rec().run(False)["result"] == "resumed"


def test_core_never_up_fails_and_starts_herdr_once(env, monkeypatch):
    env.started()
    env.fake("test-restart")
    r = env.rec()
    monkeypatch.setattr(r, "core", lambda: None)  # the core never answers (fake hc's core_down: test_core_late)
    calls = []
    monkeypatch.setattr(r, "start_core", lambda: calls.append(1))
    res = r.run(False)
    assert res == {"result": "failed", "reason": "Herdr didn't start", "kind": "claude", "terminal": rv.AGENT_NAME}
    assert calls == [1]


def test_claude_that_never_starts_fails(env):
    env.started()
    env.fake("test-restart")
    env.edit(claude_fails=True)
    res = env.rec().run(False)
    assert res["result"] == "failed" and "Claude didn't start" in res["reason"]


def test_transcript_gone_reports_and_starts_nothing(env):
    env.started()
    rec = json.loads((env.home / rv.RECORD_FILE).read_text())
    Path(rec["transcript"]).unlink()
    env.fake("test-restart")
    n = len(env.acted())
    assert env.rec().run(False) == {"result": "failed", "reason": "the old session is gone", "kind": "claude",
                                    "terminal": rv.AGENT_NAME}
    assert len(env.acted()) == n


def test_hand_pointed_terminal_file_is_never_enabled(env):
    env.started()
    cfg = load_config(env.home / "config.json")
    import dataclasses
    other = dataclasses.replace(cfg, agent=dataclasses.replace(cfg.agent, terminal_file=env.tmp / "session.json"))
    assert not rv.owned(other) and not rv.enabled(other)  # e2: a boss kit's session.json never recovers
