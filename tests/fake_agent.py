"""Fake headless agent for tests/e2e_fresh_install.py. Reads the utterance on stdin.

R1 (default): answers with `speak --reply "Agent heard: <first 5 words>"`, prints nothing.
R2 (--stdout-only): prints the answer; the relay's capture_reply path must speak it.
If FAKE_AGENT_LOG is set, the raw stdin is appended there so the test can prove delivery.
"""
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path


def main() -> int:
    text = sys.stdin.buffer.read().decode("utf-8", errors="replace")
    if log := os.environ.get("FAKE_AGENT_LOG"):
        with open(log, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    words = re.sub(r"\[[^\]]*\]", " ", text)  # drop the [voice] / [image: ...] tags
    words = re.findall(r"[A-Za-z0-9']+", words)[:5]  # ponytail: ASCII-only answer, safe as a .cmd arg
    answer = "Agent heard: " + (" ".join(words) or "nothing")
    if "--stdout-only" in sys.argv[1:]:
        print(answer)
        return 0
    home = Path(os.environ["BV_HOME"])  # no BV_HOME = not under `<cli> up`; never guess a port
    shim = home / "bin" / ("speak.cmd" if os.name == "nt" else "speak")
    if shim.exists():  # the real shim `<cli> init` writes (config-aware)
        argv = ["cmd", "/c", str(shim)] if os.name == "nt" else [str(shim)]
        return subprocess.run([*argv, "--reply", answer]).returncode
    port = json.loads((home / "config.json").read_text(encoding="utf-8")).get("speak_port", 8787)
    if port == 8787:
        sys.exit("fake_agent: refusing port 8787 (that is a live relay)")
    req = urllib.request.Request(f"http://127.0.0.1:{port}/speak",
                                 data=json.dumps({"text": answer, "reply": True}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10):
        return 0


if __name__ == "__main__":
    sys.exit(main())
