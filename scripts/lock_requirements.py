"""O-0138 S12: write requirements-lock/<platform>.txt: every package the installer will pip install (including
indirect ones), pinned to one version with the SHA-256 of the exact wheel for that platform. The installers then
run `pip install --require-hashes` with the lock for their platform, so a changed or swapped file on PyPI (or on the
way) is refused.

Run after changing requirements.txt:   python scripts/lock_requirements.py
It uses pip's own resolver (`pip install --dry-run --report`), nothing extra to install. Python 3.13 wheels: the
installers use the lock only when their Python is 3.13 (what they install when Python is missing), else they say
so and fall back to requirements.txt (versions pinned, no hashes).
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = "3.13"
# No Intel Mac lock: Handby supports Apple silicon only (install.sh refuses Intel); onnxruntime 1.32.0,
# cryptography and livekit-server have no Intel macOS build anyway.
TARGETS = {  # lock name -> pip --platform tags
    "win_amd64": ["win_amd64"],
    "macos_arm64": [f"macosx_{v}_0_arm64" for v in range(11, 16)] + [f"macosx_{v}_0_universal2" for v in range(11, 16)],
}


# P6: the safety helper's own (smaller) set; written here too so nobody hand-edits a lock again (a hand edit
# once left a literal "\n" where the line continuation belongs, and pip refused the file).
HELPER_REQS = ("cryptography", "qrcode")


def helper_reqs() -> list[str]:
    """The helper's pins, taken from requirements.txt so the two can't drift."""
    pins = {ln.split("==")[0].strip().lower(): ln.strip() for ln in
            (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines() if "==" in ln and not ln.startswith("#")}
    return [pins[n] for n in HELPER_REQS]


def resolve(platforms: list[str], reqs: list[str] | None = None) -> dict:
    with tempfile.TemporaryDirectory() as d:
        report = Path(d) / "report.json"
        cmd = [sys.executable, "-m", "pip", "install", "--dry-run", "--ignore-installed", "--quiet",
               "--disable-pip-version-check", "--report", str(report), "--only-binary=:all:",
               "--python-version", PY, "--implementation", "cp", "--target", str(Path(d) / "t"),
               *(reqs or ["-r", str(ROOT / "requirements.txt")])]
        for p in platforms:
            cmd += ["--platform", p]
        subprocess.run(cmd, check=True)
        return json.loads(report.read_text(encoding="utf-8"))


def lock_text(report: dict, target: str, head: str | None = None) -> str:
    lines = []
    for item in report["install"]:
        name, version = item["metadata"]["name"].lower(), item["metadata"]["version"]
        sha = item["download_info"].get("archive_info", {}).get("hashes", {}).get("sha256")
        if not sha:
            raise ValueError(f"{name}=={version}: pip reported no SHA-256, refusing to lock it")
        lines.append(f"{name}=={version} \\\n    --hash=sha256:{sha}")
    head = head or (f"# {target}, Python {PY}: written by scripts/lock_requirements.py from requirements.txt. Every package\n"
            f"# with the hash of its exact wheel; the installers use it with --require-hashes (O-0138 S12).\n")
    return head + "\n".join(sorted(lines)) + "\n"


def main() -> int:
    out = ROOT / "requirements-lock"
    out.mkdir(exist_ok=True)
    for target, platforms in TARGETS.items():
        text = lock_text(resolve(platforms), target)
        (out / f"{target}.txt").write_text(text, encoding="utf-8")
        print(f"{target}: {text.count('--hash=')} packages")
        reqs = helper_reqs()
        head = (f"# helper_{target}, Python {PY}: the safety helper's packages only (P6), written by\n"
                f"# scripts/lock_requirements.py from `{' '.join(reqs)}`. Used with --require-hashes.\n")
        text = lock_text(resolve(platforms, reqs), f"helper_{target}", head)
        (out / f"helper_{target}.txt").write_text(text, encoding="utf-8")
        print(f"helper_{target}: {text.count('--hash=')} packages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
