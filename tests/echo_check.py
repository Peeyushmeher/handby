"""Echo check: does the boss's own TTS come back as a [voice] utterance? Reads relay.log.

An utterance within 30 s after a `speak:` line that repeats any run of 5 consecutive words from
it counts as echo (a loudspeaker echo is verbatim; the user answering reuses only short phrases). Run: .venv\\Scripts\\python tests\\echo_check.py [since HH:MM]
"""
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

LOG = Path(__file__).resolve().parent.parent / "relay.log"
LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ INFO (speak: (?P<s>.*)|utterance sent=\w+: (?P<u>.*))$")


def words(t: str) -> set[tuple[str, ...]]:
    w = re.findall(r"[a-z']+", t.lower())
    return {tuple(w[i:i + 5]) for i in range(len(w) - 4)}


def echoes(lines, since: str = "") -> tuple[int, int, list[str]]:
    spoken, n_speak, n_utt, hits = [], 0, 0, []
    for line in lines:
        m = LINE.match(line)
        if not m or m.group(1)[11:16] < since:
            continue
        t = datetime.fromisoformat(m.group(1))
        if m.group("s") is not None:
            spoken.append((t, words(m.group("s"))))
            n_speak += 1
            continue
        n_utt += 1
        u = words(re.sub(r"\[[^\]]*\]", "", m.group("u")))
        for st, sw in spoken:
            if t - timedelta(seconds=30) <= st <= t and u & sw:
                hits.append(line.strip())
                break
    return n_speak, n_utt, hits


if __name__ == "__main__":
    since = sys.argv[1] if len(sys.argv) > 1 else ""
    s, u, hits = echoes(LOG.read_text(encoding="utf-8", errors="replace").splitlines(), since)
    print(f"speak lines {s}, utterances {u}, echo hits {len(hits)}")
    for h in hits:
        print("  ECHO:", h)
