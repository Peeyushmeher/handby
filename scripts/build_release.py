"""Build the release zip: the git-tracked tree + the two double-click installers at its top level.

    python scripts/build_release.py <src tree> <version> [<out dir>]

<src tree> is a git checkout (normally the folder scripts/export_public.py made). Writes
<out>/handby-v<version>.zip (one top folder, handby-v<version>/) and <out>/SHA256SUMS. Unsigned: macOS
Gatekeeper and Windows SmartScreen will warn until signing/notarization exists (needs the developer accounts).
The zip keeps Unix exec bits, so "Install Handby.command" and install.sh run after Archive Utility unzips it.
"""
import hashlib
import subprocess
import sys
import zipfile
from pathlib import Path

WRAPPERS = ("Install Handby.command", "Install Handby.cmd", "Uninstall Handby.command", "Uninstall Handby.cmd")  # in scripts/, placed at the zip's top level


def _exec(rel: str) -> bool:
    return rel.endswith((".sh", ".command")) or (rel.startswith("bin/") and "." not in rel.rsplit("/", 1)[-1])


PLACEHOLDER = "__HANDBY_RELEASE_REPO__"
FILLED = ("get.sh", "get.ps1", "README.md")  # where the one-liners and the clone link name the repo


def fill_repo(text: str, repo: str) -> str:
    """O-0138 A1: put the real GitHub owner/repo where the placeholder is."""
    import re
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}", repo):
        raise ValueError(f"--repo wants owner/name, got {repo!r}")
    return text.replace(PLACEHOLDER, repo)


def build(src: Path, version: str, out: Path, repo: str = "") -> Path:
    files = subprocess.run(["git", "-C", str(src), "ls-files", "-z"], capture_output=True,
                           check=True).stdout.decode("utf-8").split("\0")
    files = [f for f in files if f and (src / f).is_file()]
    top = f"handby-v{version}"
    out.mkdir(parents=True, exist_ok=True)
    z = out / f"{top}.zip"
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        entries = [(f, f) for f in files] + [(f"scripts/{w}", w) for w in WRAPPERS]
        for rel, name in entries:
            info = zipfile.ZipInfo(f"{top}/{name}", date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = (0o100755 if _exec(name) else 0o100644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            data = (src / rel).read_bytes()
            if _exec(name):  # a Windows checkout (autocrlf) gives CRLF; bash on the Mac can't run that
                data = data.replace(b"\r\n", b"\n")
            if repo and name in FILLED:
                data = fill_repo(data.decode("utf-8"), repo).encode("utf-8")
            zf.writestr(info, data)
    digest = hashlib.sha256(z.read_bytes()).hexdigest()
    sums = out / "SHA256SUMS"
    old = [l for l in (sums.read_text(encoding="utf-8").splitlines() if sums.exists() else [])
           if not l.endswith(f"  {z.name}")]
    sums.write_text("\n".join(old + [f"{digest}  {z.name}"]) + "\n", encoding="utf-8")
    return z


if __name__ == "__main__":
    args = sys.argv[1:]
    repo = ""
    if "--repo" in args:  # O-0138 A1: without it the one-liners stay a loud placeholder
        i = args.index("--repo")
        repo = args[i + 1]
        del args[i:i + 2]
    if len(args) not in (2, 3):
        sys.exit(__doc__)
    print(build(Path(args[0]), args[1], Path(args[2] if len(args) == 3 else "dist"), repo))
