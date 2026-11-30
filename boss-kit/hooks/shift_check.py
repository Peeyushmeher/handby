"""Shift-change hook: nudge the boss to hand off at ~40% context.

Runs on UserPromptSubmit and PostToolUse. Silent below SHIFT_AT; at/above it
prints hookSpecificOutput.additionalContext once per 5 percentage points.
Never crashes, never blocks: any error -> exit 0 with no output.
"""
import json
import os
import sys

# Calibration knob: the boss model's context window. Opus 4.7+ runs with a native 1M window in Claude Code
# (code.claude.com/docs/en/model-config, "Extended context"). Set to 200_000 if
# CLAUDE_CODE_DISABLE_1M_CONTEXT is ever turned on.
CONTEXT_LIMIT = 1_000_000
SHIFT_AT = 0.40
STEP = 5  # percentage points between repeat notices
STATE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".shift_state")
TAIL_BYTES = 4 << 20  # ponytail: only scan the last 4 MB; a single entry bigger than that reads as 0%


def context_fraction(transcript_path: str, limit: int) -> float:
    with open(transcript_path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - TAIL_BYTES))
        lines = f.read().splitlines()
    for raw in reversed(lines):
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict) or d.get("type") != "assistant" or d.get("isSidechain"):
            continue
        u = (d.get("message") or {}).get("usage")
        if not u:
            continue
        used = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        return used / limit
    return 0.0


def run(stdin_text: str, state_path: str = STATE_PATH, limit: int = CONTEXT_LIMIT) -> str:
    """Return what the hook should print ('' = nothing)."""
    data = json.loads(stdin_text)
    frac = context_fraction(data["transcript_path"], limit)
    if frac < SHIFT_AT:
        return ""
    pct = int(frac * 100)
    bucket = pct - pct % STEP
    session = data.get("session_id", "")
    try:
        with open(state_path, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    if st.get("session") == session and st.get("bucket", -1) >= bucket:
        return ""
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump({"session": session, "bucket": bucket}, f)
    return json.dumps({
        "hookSpecificOutput": {
            "hookEventName": data.get("hook_event_name", "PostToolUse"),
            "additionalContext": f"SHIFT CHANGE: context is {pct}%. Follow the Shift change section in CLAUDE.md now.",
        }
    })


def main() -> None:
    try:
        out = run(sys.stdin.read())
        if out:
            sys.stdout.write(out)
    except BaseException:  # a hook must never break the boss
        pass
    sys.exit(0)


if __name__ == "__main__":
    main()
