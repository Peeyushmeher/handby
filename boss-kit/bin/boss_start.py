"""Start a fresh boss chat; first let a crashed previous boss save its state (Claude or Codex flavour).

Rendered by boss-kit/render.py. Usage: boss_start.py [--handoff <old terminal>] [--dry-run]
"""
import json
import os
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

FLAVOUR = "{{flavour}}"  # "claude" | "codex"
BOSS = Path(__file__).resolve().parent.parent
SESSION = BOSS / "session.json"
PROJECTS = Path("{{projects_dir}}")  # Claude Code transcripts of this folder
CODEX_CONFIG = Path.home() / ".codex" / "config.toml"
RULES = "AGENTS.md" if FLAVOUR == "codex" else "CLAUDE.md"

CRASH_PROMPT = ("You crashed. Update orders.md, roster.json and log.md with everything in progress, "
                "set clean_exit to true in session.json, then stop.")
STARTUP_PROMPT = f"Startup: follow the Startup section in {RULES}."


def jsonl_exists(session_id: str) -> bool:
    return (PROJECTS / f"{session_id}.jsonl").exists()


def load_session(path: Path = SESSION) -> dict | None:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


# O-0170: a menu (AskUserQuestion) blocks the voice line; the boss asks in plain text instead.
NO_MENUS = ["--disallowedTools", "AskUserQuestion"]


def plan_start(session: dict | None, jsonl_exists: Callable[[str], bool], new_id: str,
               terminal: str, handoff: str | None = None) -> list[list[str]]:
    prompt = STARTUP_PROMPT
    if terminal:
        prompt += f" Your terminal id is {terminal}."
    if handoff:
        prompt += f" Previous boss terminal: {handoff}; kill it after reading the files."
    if FLAVOUR == "codex":
        # Wave 0 step 9 (verified): a sandboxed boss cannot reach the hc pipe. Codex picks its own
        # session ids, so there is no crash-resume step; the next boss reads the files instead.
        return [["codex", "-a", "never", "-s", "danger-full-access", prompt]]
    fresh = ["claude", "--dangerously-skip-permissions", *NO_MENUS, "--session-id", new_id, "--name", "boss", prompt]
    old = (session or {}).get("session_id")
    if old and session.get("clean_exit") is False and jsonl_exists(old):
        return [["claude", "-p", "--resume", old, "--dangerously-skip-permissions", *NO_MENUS, CRASH_PROMPT], fresh]
    return [fresh]


def ensure_codex_trust(config: Path, folder: Path) -> bool:
    """Pre-trust the boss folder so Codex skips its folder-trust screen. True if it added the entry."""
    header = "[projects.'" + str(folder).lower() + "']"  # Codex writes lower-cased Windows paths
    try:
        text = config.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    if header in text:
        return False
    config.parent.mkdir(parents=True, exist_ok=True)
    sep = "" if not text or text.endswith("\n") else "\n"
    config.write_text(f'{text}{sep}{header}\ntrust_level = "trusted"\n', encoding="utf-8")
    return True


def run(argv: list[str]) -> int:
    # shutil.which finds npm .cmd shims (codex.cmd) that CreateProcess would not. The prompts are
    # fixed text, never user input, so passing them through a .cmd is safe.
    return subprocess.run([shutil.which(argv[0]) or argv[0], *argv[1:]]).returncode


def main(args: list[str]) -> int:
    handoff = args[args.index("--handoff") + 1] if "--handoff" in args else None
    new_id = str(uuid.uuid4())
    terminal = os.environ.get("HC_TERMINAL_ID", "")
    session = load_session(SESSION)
    steps = plan_start(session, jsonl_exists, new_id, terminal, handoff)
    if "--dry-run" in args:
        for s in steps:
            print(s)
        return 0

    for step in steps[:-1]:          # crash cleanup; the crashed chat exits by itself (-p)
        run(step)
    if FLAVOUR == "codex":
        ensure_codex_trust(CODEX_CONFIG, BOSS)

    d = load_session(SESSION) or {}  # re-read: the crash step may have edited it; keep unknown keys
    previous = list(d.get("previous") or [])
    if (session or {}).get("session_id"):
        previous.append(session["session_id"])
    d.update(session_id=new_id if FLAVOUR == "claude" else None, terminal=terminal, clean_exit=False,
             previous=previous, started=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    SESSION.write_text(json.dumps(d, indent=2), encoding="utf-8")

    return run(steps[-1])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
