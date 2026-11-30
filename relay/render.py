"""Render templates/voice-rules.md into the agent's own rules file (CLAUDE.md, AGENTS.md, ...)."""
from __future__ import annotations

from pathlib import Path

from relay.config import Config
from relay.naming import APP_NAME, APP_SLUG

TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "voice-rules.md"
START, END = f"<!-- {APP_SLUG}:start -->", f"<!-- {APP_SLUG}:end -->"
# One reply path per agent, or the phone hears every reply twice.
SPEAK_RULES = """\
- A message starting `[voice]` is {{user_name}} speaking. Answer with
  `speak --reply "<at most 2 short, speakable sentences: no paths, code or lists>"`, then your normal text reply.
  If `speak` exits 2 (the voice relay is not running), reply in text only.
- On voice, {{user_name}} is NOT at the screen. Your text reply is only a log. Everything they must know goes in
  speech (several `speak --reply` calls if needed, each at most 2 sentences) or in a file shown on their phone.
  Never say "see the screen".
"""
CAPTURE_RULES = """\
- A message starting `[voice]` is {{user_name}} speaking. Do NOT run `speak`: your final text answer itself is
  read aloud to the phone. Answer in at most 2 short sentences first (speakable: no paths, code or lists),
  then any detail; the full answer is sent to the phone as a note.
- On voice, {{user_name}} is NOT at the screen. Never say "see the screen".
"""


def render_rules(cfg: Config, preset: dict) -> Path:
    capture = cfg.agent.capture_reply if cfg.agent.capture_reply is not None else preset.get("capture_reply", False)
    body = (TEMPLATE.read_text(encoding="utf-8")
            .replace("{{reply_rules}}\n", CAPTURE_RULES if capture else SPEAK_RULES)
            .replace("{{app_name}}", APP_NAME)
            .replace("{{app_slug}}", APP_SLUG)
            .replace("{{user_name}}", cfg.user_name))
    block = f"{START}\n{body.rstrip()}\n{END}\n"
    out = Path(cfg.agent.cwd or cfg.home / "agent") / preset["rules_file"]
    out.parent.mkdir(parents=True, exist_ok=True)
    old = out.read_text(encoding="utf-8") if out.exists() else ""
    i, j = old.find(START), old.find(END)
    if i != -1 and j > i:  # replace our block in place; the user's text around it stays
        new = old[:i] + block + old[j + len(END):].removeprefix("\n")
    elif old:
        new = old + ("" if old.endswith("\n") else "\n") + "\n" + block
    else:
        new = block
    out.write_text(new, encoding="utf-8")
    return out


def remove_rules(path: Path) -> bool:
    """Take our block out of the agent's rules file (uninstall); the user's own text stays. False = none there."""
    if not path.exists():
        return False
    old = path.read_text(encoding="utf-8")
    i, j = old.find(START), old.find(END)
    if i == -1 or j < i:
        return False
    new = (old[:i] + old[j + len(END):].removeprefix("\n")).strip("\n")
    if new:
        path.write_text(new + "\n", encoding="utf-8")
    else:
        path.unlink()  # we made the file
    return True
