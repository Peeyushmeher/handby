"""Render the optional boss kit (an orchestrator on herdr-core) into a folder.

    render_boss_kit(cfg, dest, "claude" | "codex") -> list[Path]   # the files it wrote

The files next to this module are templates with {{placeholders}}. Kit files are rewritten on
every render; state files (roster.json, orders.md, log.md, session.json) are created once and
never overwritten. After rendering, the CLI should point the voice agent at the boss with
boss_agent() and render the voice rules (relay/render.py) into the same folder.
"""
import dataclasses
import json
import re
import shutil
import sys
from datetime import date
from pathlib import Path
from typing import Literal

KIT = Path(__file__).resolve().parent
RULES = {"claude": "CLAUDE.md", "codex": "AGENTS.md"}
# Claude workers report with hc send; sandboxed Codex workers cannot reach hc, so they report by exiting.
REPORT = {"claude": ", then run: hc send <boss>",
          "codex": " and end with this line as your final answer:"}


def app_slug() -> str:
    sys.path.insert(0, str(KIT.parent))
    from relay.naming import APP_SLUG
    return APP_SLUG


def projects_dir(cwd: Path) -> Path:
    """Claude Code's transcript folder for sessions started in cwd: every non-[A-Za-z0-9] char -> '-'."""
    return Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def boss_agent(agent, dest: Path):
    """The relay's agent config for a boss kit: hc send into the terminal named in session.json."""
    return dataclasses.replace(agent, adapter="herdr", terminal_file=Path(dest) / "session.json")


def _fill(text: str, values: dict[str, str], json_escape: bool) -> str:
    for k, v in values.items():
        text = text.replace("{{" + k + "}}", json.dumps(v)[1:-1] if json_escape else v)
    if "{{" in text:
        raise ValueError(f"unfilled placeholder: {re.search(r'{{[^}]*}}', text).group()}")
    return text


def _keep_marked_block(old: Path, new_text: str) -> str:
    """Carry the voice-rules block (relay/render.py markers) over a re-render."""
    slug = re.escape(app_slug())
    try:
        m = re.search(rf"<!-- {slug}:start -->.*?<!-- {slug}:end -->\n?", old.read_text(encoding="utf-8"), re.S)
    except FileNotFoundError:
        return new_text
    return new_text if not m else new_text.rstrip("\n") + "\n\n" + m.group()


def render_boss_kit(cfg, dest: Path, flavour: Literal["claude", "codex"],
                    herdr_app: bool | None = None) -> list[Path]:
    if flavour not in RULES:
        raise ValueError(f"unknown boss kit flavour: {flavour!r} (claude or codex)")
    dest = Path(dest).resolve()
    if herdr_app is None:  # ponytail: installed, not running; pass herdr_app explicitly to override
        herdr_app = shutil.which("herdr-app") is not None
    values = {
        "user_name": cfg.user_name,
        "boss_dir": str(dest),
        "app_slug": app_slug(),
        "flavour": flavour,
        "python": sys.executable,
        "projects_dir": str(projects_dir(dest)),
        "home_glob": str(Path.home() / "**"),
        "roster": str(dest / "roster.json"),
        "hook": str(dest / "hooks" / "shift_check.py"),
        "report": REPORT[flavour],
        "space_line": ("\n- Your Herdr space: `hc get <your terminal id> --json` → `labels[\"herdr.space\"]`."
                       if herdr_app else ""),
        "labels": " --label herdr.space=<your space id> --label herdr.tab=tb-<name>" if herdr_app else "",
        "boss_labels": " --label herdr.space=<space> --label herdr.tab=tb-boss-<n>" if herdr_app else "",
    }
    files = {RULES[flavour]: RULES[flavour], "bin/boss_start.py": "bin/boss_start.py"}
    files |= {f"roles/{p.name}": f"roles/{p.name}" for p in sorted((KIT / "roles").glob("*.md"))}
    if flavour == "claude":
        files |= {".claude/settings.json": ".claude/settings.json.tmpl", "hooks/shift_check.py": "hooks/shift_check.py"}

    written = []
    for out, src in files.items():
        text = _fill((KIT / src).read_text(encoding="utf-8"), values, json_escape=not src.endswith(".md"))
        path = dest / out
        if out == RULES[flavour]:
            text = _keep_marked_block(path, text)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(path)

    state = {
        "roster.json": json.dumps({"boss": "", "workers": {}, "groups": {}}, indent=2) + "\n",
        "orders.md": "# Orders (open)\nNext id: O-0001\n",
        "log.md": f"# {date.today().isoformat()}\n\n## Waiting for {cfg.user_name}\n",
    }
    for name, text in state.items():
        path = dest / name
        if not path.exists():
            path.write_text(text, encoding="utf-8")
            written.append(path)
    return written
