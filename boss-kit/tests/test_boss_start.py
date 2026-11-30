"""The original boss tests for boss_start.py, pointed at a rendered kit (both flavours)."""
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

KIT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(KIT), str(KIT.parent)]
import render as rk  # noqa: E402

NEW = "11111111-1111-1111-1111-111111111111"
OLD = "22222222-2222-2222-2222-222222222222"


def load(tmp_path, flavour):
    rk.render_boss_kit(SimpleNamespace(user_name="Avery"), tmp_path / flavour, flavour)
    spec = importlib.util.spec_from_file_location(f"bs_{flavour}", tmp_path / flavour / "bin" / "boss_start.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture
def bs(tmp_path):
    return load(tmp_path, "claude")


def fresh(bs, prompt=None):
    return ["claude", "--dangerously-skip-permissions", "--disallowedTools", "AskUserQuestion", "--session-id", NEW,
            "--name", "boss", prompt or bs.STARTUP_PROMPT + " Your terminal id is t9."]


def yes(_):
    return True


def no(_):
    return False


def test_paths_point_at_kit(bs, tmp_path):
    assert bs.BOSS == tmp_path / "claude"
    assert bs.PROJECTS == rk.projects_dir(tmp_path / "claude")


def test_no_session_fresh(bs):
    assert bs.plan_start(None, yes, NEW, "t9") == [fresh(bs)]


def test_corrupt_session_fresh(bs, tmp_path):
    p = tmp_path / "session.json"
    p.write_text("{not json")
    assert bs.load_session(p) is None
    assert bs.plan_start(bs.load_session(p), yes, NEW, "t9") == [fresh(bs)]


def test_clean_exit_fresh(bs):
    assert bs.plan_start({"session_id": OLD, "clean_exit": True}, yes, NEW, "t9") == [fresh(bs)]


def test_crash_resumes_once_then_fresh(bs):
    seen = []
    plan = bs.plan_start({"session_id": OLD, "clean_exit": False}, lambda i: seen.append(i) or True, NEW, "t9")
    assert seen == [OLD]
    assert plan == [["claude", "-p", "--resume", OLD, "--dangerously-skip-permissions",
                     "--disallowedTools", "AskUserQuestion", bs.CRASH_PROMPT], fresh(bs)]


def test_crash_without_jsonl_fresh(bs):
    assert bs.plan_start({"session_id": OLD, "clean_exit": False}, no, NEW, "t9") == [fresh(bs)]


def test_legacy_session_without_id_fresh(bs):
    assert bs.plan_start({"terminal": "t1"}, yes, NEW, "t9") == [fresh(bs)]


def test_handoff_prompt(bs):
    (cmd,) = bs.plan_start(None, yes, NEW, "t9", handoff="t3")
    assert cmd[-1] == bs.STARTUP_PROMPT + " Your terminal id is t9. Previous boss terminal: t3; kill it after reading the files."


def test_codex_fresh_uses_wave0_flags(tmp_path):
    bs = load(tmp_path, "codex")
    # Codex picks its own session ids, so there is no crash-resume step.
    (cmd,) = bs.plan_start({"session_id": OLD, "clean_exit": False}, yes, NEW, "t9")
    assert cmd[:5] == ["codex", "-a", "never", "-s", "danger-full-access"]
    assert "AGENTS.md" in cmd[-1]


def test_main_writes_session_file(bs, monkeypatch):
    sess = bs.SESSION
    sess.write_text(json.dumps({"session_id": OLD, "terminal": "t1", "clean_exit": False,
                                "previous": ["x"], "other": 1}))
    ran = []
    monkeypatch.setattr(bs, "jsonl_exists", yes)
    monkeypatch.setattr(bs, "run", lambda argv: ran.append((argv, sess.read_text())) or 0)
    monkeypatch.setenv("HC_TERMINAL_ID", "t9")
    bs.main([])
    assert ran[0][0][1:4] == ["-p", "--resume", OLD]   # crash cleanup, before session.json rewrite
    assert json.loads(ran[0][1])["session_id"] == OLD
    assert ran[1][0][0] == "claude" and "--session-id" in ran[1][0]
    d = json.loads(sess.read_text())
    assert d["session_id"] == ran[1][0][ran[1][0].index("--session-id") + 1]
    assert d["terminal"] == "t9" and d["clean_exit"] is False
    assert d["previous"] == ["x", OLD] and d["other"] == 1
    assert "started" in d


def test_codex_main_trusts_folder_and_writes_session(tmp_path, monkeypatch):
    bs = load(tmp_path, "codex")
    toml = tmp_path / "codex-config.toml"
    monkeypatch.setattr(bs, "CODEX_CONFIG", toml)
    ran = []
    monkeypatch.setattr(bs, "run", lambda argv: ran.append(argv) or 0)
    monkeypatch.setenv("HC_TERMINAL_ID", "t9")
    bs.main([])
    assert len(ran) == 1 and ran[0][0] == "codex"
    assert str(bs.BOSS).lower() in toml.read_text(encoding="utf-8")
    bs.main([])
    assert toml.read_text(encoding="utf-8").count("trust_level") == 1  # added once
    d = json.loads(bs.SESSION.read_text())
    assert d["terminal"] == "t9" and d["clean_exit"] is False and d["session_id"] is None


def test_dry_run_prints_only(bs, capsys, monkeypatch):
    monkeypatch.setattr(bs, "run", lambda argv: (_ for _ in ()).throw(AssertionError("ran")))
    assert bs.main(["--dry-run"]) == 0
    assert "claude" in capsys.readouterr().out
    assert not bs.SESSION.exists()
