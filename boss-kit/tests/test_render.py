import dataclasses
import json
import sys
from pathlib import Path
from types import SimpleNamespace

KIT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(KIT), str(KIT.parent)]
import render as rk  # noqa: E402

CFG = SimpleNamespace(user_name="Avery")


def scrub(text: str, *paths) -> str:
    """Drop machine paths (the temp dir and home contain the PC user's name) before scanning."""
    for p in paths:
        for form in (str(p), json.dumps(str(p))[1:-1]):
            text = text.replace(form, "<path>")
    return text


def test_render_no_placeholders_no_user_name(tmp_path):
    for flavour in ("claude", "codex"):
        dest = tmp_path / flavour
        written = rk.render_boss_kit(CFG, dest, flavour, herdr_app=True)
        assert written
        for p in written:
            text = scrub(p.read_text(encoding="utf-8"), dest, rk.projects_dir(dest), Path.home(), sys.executable)
            assert "{{" not in text and "}}" not in text, p
            assert Path.home().name.lower() not in text.lower(), p  # no PC user name left
            assert "C:\\Users" not in text, p
        assert "Avery" in (dest / rk.RULES[flavour]).read_text(encoding="utf-8")
    s = json.loads((tmp_path / "claude" / ".claude" / "settings.json").read_text(encoding="utf-8"))
    hook = s["hooks"]["PostToolUse"][0]["hooks"][0]
    assert Path(hook["args"][0]) == tmp_path / "claude" / "hooks" / "shift_check.py"


def test_render_keeps_state(tmp_path):
    rk.render_boss_kit(CFG, tmp_path, "claude")
    roster = json.loads((tmp_path / "roster.json").read_text(encoding="utf-8"))
    assert set(roster) == {"boss", "workers", "groups"}
    (tmp_path / "roster.json").write_text('{"boss": "t1", "workers": {"w": {}}, "groups": {}}', encoding="utf-8")
    (tmp_path / "orders.md").write_text("mine", encoding="utf-8")
    (tmp_path / "log.md").write_text("my log", encoding="utf-8")
    (tmp_path / "session.json").write_text('{"terminal": "t1"}', encoding="utf-8")
    written = rk.render_boss_kit(CFG, tmp_path, "claude")
    assert json.loads((tmp_path / "roster.json").read_text(encoding="utf-8"))["boss"] == "t1"
    assert (tmp_path / "orders.md").read_text(encoding="utf-8") == "mine"
    assert (tmp_path / "log.md").read_text(encoding="utf-8") == "my log"
    assert (tmp_path / "session.json").read_text(encoding="utf-8") == '{"terminal": "t1"}'
    assert not {tmp_path / n for n in ("roster.json", "orders.md", "log.md", "session.json")} & set(written)


def test_rerender_keeps_voice_rules_block(tmp_path):
    rk.render_boss_kit(CFG, tmp_path, "claude")
    md = tmp_path / "CLAUDE.md"
    block = f"<!-- {rk.app_slug()}:start -->\nvoice rules\n<!-- {rk.app_slug()}:end -->\n"
    md.write_text(md.read_text(encoding="utf-8") + "\n" + block, encoding="utf-8")
    rk.render_boss_kit(CFG, tmp_path, "claude")
    rk.render_boss_kit(CFG, tmp_path, "claude")
    assert md.read_text(encoding="utf-8").count("voice rules") == 1


def test_codex_flavour_writes_agents_md_not_claude_md(tmp_path):
    written = rk.render_boss_kit(CFG, tmp_path, "codex")
    assert (tmp_path / "AGENTS.md").exists()
    assert not (tmp_path / "CLAUDE.md").exists()
    assert not (tmp_path / ".claude").exists()
    assert not (tmp_path / "hooks").exists()
    assert tmp_path / "bin" / "boss_start.py" in written


def test_codex_spawn_line_uses_codex_exec(tmp_path):
    rk.render_boss_kit(CFG, tmp_path, "codex", herdr_app=False)
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "-- codex exec --skip-git-repo-check -s workspace-write" in text
    assert "claude" not in text.lower()
    assert "--label herdr" not in text
    role = (tmp_path / "roles" / "implementer.md").read_text(encoding="utf-8")
    assert "hc send" not in role  # sandboxed codex workers cannot reach the hc pipe (Wave 0 step 9)


def test_claude_spawn_line_labels_only_with_herdr_app(tmp_path):
    rk.render_boss_kit(CFG, tmp_path / "a", "claude", herdr_app=True)
    rk.render_boss_kit(CFG, tmp_path / "b", "claude", herdr_app=False)
    assert "--label herdr.space=" in (tmp_path / "a" / "CLAUDE.md").read_text(encoding="utf-8")
    b = (tmp_path / "b" / "CLAUDE.md").read_text(encoding="utf-8")
    assert "--label herdr" not in b and "-- claude " in b
    assert "hc send" in (tmp_path / "b" / "roles" / "implementer.md").read_text(encoding="utf-8")


def test_bad_flavour_rejected(tmp_path):
    try:
        rk.render_boss_kit(CFG, tmp_path, "gemini")
    except ValueError as e:
        assert "gemini" in str(e)
    else:
        raise AssertionError("no error")


def test_projects_dir_name():
    # verified against existing ~/.claude/projects names (e.g. "<user>\.local\bin" -> "<user>--local-bin")
    assert rk.projects_dir(Path(r"C:\Users\sam\boss")).name == "C--Users-sam-boss"
    assert rk.projects_dir(Path(r"C:\Users\sam\.local\bin")).name == "C--Users-sam--local-bin"
    assert rk.projects_dir(Path("x")).parent == Path.home() / ".claude" / "projects"


def test_projects_dir_name_unicode():
    # inferred: Claude Code maps every non-[A-Za-z0-9] char (spaces, accents) to "-"
    assert rk.projects_dir(Path(r"C:\Users\José Pérez\boss")).name == "C--Users-Jos--P-rez-boss"


def test_boss_agent_sets_herdr(tmp_path):
    @dataclasses.dataclass(frozen=True)
    class Agent:
        adapter: str = "headless"
        terminal_file: Path | None = None
        preset: str = "claude"

    a = rk.boss_agent(Agent(), tmp_path)
    assert (a.adapter, a.terminal_file, a.preset) == ("herdr", tmp_path / "session.json", "claude")

