"""The original boss tests for shift_check.py, pointed at the kit's hook (copied as is)."""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "hooks"))
import shift_check as sc  # noqa: E402

HOOK = os.path.join(os.path.dirname(__file__), "..", "hooks", "shift_check.py")
LIMIT = 1000


def asst(tokens, sidechain=False):
    return {"type": "assistant", "isSidechain": sidechain, "message": {"usage": {
        "input_tokens": tokens[0], "cache_read_input_tokens": tokens[1], "cache_creation_input_tokens": tokens[2],
        "output_tokens": 999}}}


def transcript(tmp_path, entries, name="t.jsonl"):
    p = tmp_path / name
    p.write_text("\n".join(e if isinstance(e, str) else json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return str(p)


def hook_input(path, session="s1", event="PostToolUse"):
    return json.dumps({"session_id": session, "transcript_path": path, "hook_event_name": event})


def test_fraction_uses_last_assistant_usage(tmp_path):
    p = transcript(tmp_path, [
        asst((1, 100, 9)),
        {"type": "user", "message": {"content": "hi"}},
        asst((2, 300, 98)),                 # last main-thread assistant: 400
        asst((0, 900, 0), sidechain=True),  # subagent entry, ignored
        "not json",
        {"type": "user", "message": {"content": "later"}},
    ])
    assert sc.context_fraction(p, LIMIT) == 0.4


def test_below_threshold_silent(tmp_path):
    p = transcript(tmp_path, [asst((0, 399, 0))])
    assert sc.run(hook_input(p), str(tmp_path / "st"), LIMIT) == ""
    assert not (tmp_path / "st").exists()


def test_at_threshold_emits_once_then_every_5pct(tmp_path):
    st = str(tmp_path / "st")

    def at(n, session="s1"):
        return sc.run(hook_input(transcript(tmp_path, [asst((0, n, 0))]), session, "UserPromptSubmit"), st, LIMIT)

    out = json.loads(at(400))
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert out["hookSpecificOutput"]["additionalContext"] == (
        "SHIFT CHANGE: context is 40%. Follow the Shift change section in CLAUDE.md now.")
    assert at(400) == "" and at(449) == ""
    assert "47%" not in at(449)
    assert "45%" in json.loads(at(452))["hookSpecificOutput"]["additionalContext"]
    assert at(460) == ""
    assert "50%" in at(500)
    assert "41%" in at(410, session="s2")  # new boss session starts fresh


def test_bad_transcript_exits_zero_silently(tmp_path):
    cases = [
        hook_input(str(tmp_path / "missing.jsonl")),
        "not json at all",
        json.dumps({"session_id": "x"}),
        "",
    ]
    for stdin in cases:
        r = subprocess.run([sys.executable, HOOK], input=stdin, capture_output=True, text=True, timeout=30)
        assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), stdin


def test_cli_emits_valid_json_at_threshold(tmp_path, monkeypatch):
    # Real process, real limit: 500k of 1M tokens -> 50%. State goes to a temp copy of the hook's dir.
    p = transcript(tmp_path, [asst((0, 500_000, 0))])
    hooks = tmp_path / "boss" / "hooks"
    hooks.mkdir(parents=True)
    (hooks / "shift_check.py").write_text(open(HOOK, encoding="utf-8").read(), encoding="utf-8")
    r = subprocess.run([sys.executable, str(hooks / "shift_check.py")], input=hook_input(p),
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0
    assert "50%" in json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
    assert (tmp_path / "boss" / ".shift_state").exists()
