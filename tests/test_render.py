from pathlib import Path

import pytest

from relay.config import AgentConfig, Config
from relay.naming import APP_SLUG
from relay.render import render_rules

START, END = f"<!-- {APP_SLUG}:start -->", f"<!-- {APP_SLUG}:end -->"


def cfg(tmp_path: Path, **agent) -> Config:
    return Config(home=tmp_path, user_name="Ana", agent=AgentConfig(cwd=tmp_path / "work", **agent))


@pytest.mark.parametrize("name", ["CLAUDE.md", "AGENTS.md", "GEMINI.md", "CONVENTIONS.md"])
def test_rules_file_name_per_preset(tmp_path, name):
    out = render_rules(cfg(tmp_path), {"rules_file": name})
    assert out == tmp_path / "work" / name
    text = out.read_text(encoding="utf-8")
    assert "speak --reply" in text and "show " in text and "Ana" in text
    assert "{{" not in text


def test_append_keeps_user_text(tmp_path):
    f = tmp_path / "work" / "AGENTS.md"
    f.parent.mkdir()
    f.write_text("# My project\nUse tabs.\n", encoding="utf-8")
    render_rules(cfg(tmp_path), {"rules_file": "AGENTS.md"})
    text = f.read_text(encoding="utf-8")
    assert text.startswith("# My project\nUse tabs.\n")
    assert text.count(START) == 1 and text.count(END) == 1


def test_rerun_replaces_block_once(tmp_path):
    f = tmp_path / "work" / "CLAUDE.md"
    f.parent.mkdir()
    f.write_text("before\n", encoding="utf-8")
    render_rules(cfg(tmp_path), {"rules_file": "CLAUDE.md"})
    with f.open("a", encoding="utf-8") as fh:
        fh.write("after\n")
    c2 = Config(home=tmp_path, user_name="Bo", agent=AgentConfig(cwd=tmp_path / "work"))
    render_rules(c2, {"rules_file": "CLAUDE.md"})
    text = f.read_text(encoding="utf-8")
    assert text.count(START) == 1 and text.count(END) == 1
    assert "Bo" in text and "Ana" not in text
    assert text.startswith("before\n") and text.endswith("after\n")


def test_capture_reply_adds_short_answer_rule(tmp_path):
    plain = render_rules(cfg(tmp_path), {"rules_file": "A.md"}).read_text(encoding="utf-8")
    cap = render_rules(cfg(tmp_path), {"rules_file": "B.md", "capture_reply": True}).read_text(encoding="utf-8")
    assert "2 short sentences first" in cap and "2 short sentences first" not in plain
    forced = render_rules(cfg(tmp_path, capture_reply=False), {"rules_file": "C.md", "capture_reply": True})
    assert "2 short sentences first" not in forced.read_text(encoding="utf-8")


def test_no_user_name_in_rendered(tmp_path):
    for preset in ({"rules_file": "X.md"}, {"rules_file": "Y.md", "capture_reply": True}):
        text = render_rules(cfg(tmp_path), preset).read_text(encoding="utf-8").lower()
        for bad in (Path.home().name.lower(), "c:\\users", "cmd //c", ".local\\bin", "boss", "vault", "hq"):
            assert bad not in text, bad


def test_one_reply_path_per_agent(tmp_path):
    """R1 (speak shim) and R2 (captured stdout) are exclusive, or the phone hears every reply twice."""
    r1 = render_rules(cfg(tmp_path), {"rules_file": "A.md"}).read_text(encoding="utf-8")
    assert "speak --reply" in r1 and "do not run `speak`" not in r1.lower()
    r2 = render_rules(cfg(tmp_path), {"rules_file": "B.md", "capture_reply": True}).read_text(encoding="utf-8")
    assert "speak --reply" not in r2 and "do not run `speak`" in r2.lower()
    assert "show " in r1 and "show " in r2  # showing files works in both modes
