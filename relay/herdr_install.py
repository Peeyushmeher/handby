"""O-0168: install Herdr (the desktop app + herdr-core `hc`) on Windows from pinned, SHA-256-checked downloads.

Called by install.ps1 step 3c as `python relay/herdr_install.py --downloads DIR [--offline]`. It never pipes Herdr's
own installer into a shell (that one always fetches "latest"); it lays the files out exactly the way Herdr's
install.ps1 scripts do (read 2026-11-28), so the Herdr app finds its core and keeps both updated itself:
  %LOCALAPPDATA%\\Programs\\herdr-app\\herdr-app.exe, %LOCALAPPDATA%\\Programs\\herdr-core\\{herdr-core.exe, conpty\\},
  hc.exe = a hard link to herdr-core.exe (only if there is no `hc`). install.ps1 adds the Start menu entry + PATH.
Each part is installed only if missing. HANDBY_HERDR_ROOT (tests only) installs into that folder instead and never
looks at PATH, so the live Herdr is never seen or touched.

Prints human lines, then one JSON line {"installed": [...], "path": [...]}. Exit 1 = not installed (the reason and the
manual instructions were printed). Stdlib only.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

# Pinned on first sight: these hashes matched releases.herdr.dev/{core,app}/latest.json on 2026-11-28, and a download
# of each matched them. To re-pin: read those two manifests, copy the windows-x86_64 url + sha256, bump the version.
PINS = {
    "core": {"version": "0.1.22", "name": "herdr-core-windows-x86_64.zip",
             "url": "https://releases.herdr.dev/core/0.1.22/herdr-core-windows-x86_64.zip",
             "sha256": "37cae9d6c522e205efcdb55a42d354285f41b8cbb4c6e60fb505b73b151966c9"},
    "app": {"version": "0.1.18", "name": "herdr-app-windows-x86_64.tar.gz",
            "url": "https://releases.herdr.dev/app/0.1.18/herdr-app-windows-x86_64.tar.gz",
            "sha256": "e6e78e1bec1f47bd0d94dbc872a5670f4ac9c8f6740210b62365ab8b28f897c1"},
}
SIGNER = "O=herdr"  # verified 2026-11-28: both exes Authenticode-Valid, CN=herdr, O=herdr (Microsoft ID Verified CS)
MANUAL = ("To install it yourself: https://herdr.dev/download/  or in PowerShell: "
          'powershell -c "irm https://releases.herdr.dev/app/install.ps1 | iex"')


class Refused(Exception):
    pass


def say(m: str) -> None:
    print(f"==> {m}", flush=True)


def fetch(pin: dict, downloads: Path, offline: bool) -> bytes:
    """The file's bytes, read once: the same bytes are hashed and then unpacked."""
    f = downloads / pin["name"]
    fetched = False
    if not f.exists():
        if offline:
            raise Refused(f"offline, and {pin['name']} is not in {downloads}")
        say(f"downloading {pin['url']}")
        downloads.mkdir(parents=True, exist_ok=True)
        part = f.with_name(f.name + ".part")
        try:
            # releases.herdr.dev (Cloudflare) answers 403 to Python's default User-Agent (verified 2026-11-28)
            req = urllib.request.Request(pin["url"], headers={"User-Agent": "handby-installer"})
            with urllib.request.urlopen(req, timeout=300) as r:
                part.write_bytes(r.read())
        except OSError as e:
            part.unlink(missing_ok=True)
            raise Refused(f"download failed: {e}") from e
        part.replace(f)
        fetched = True
    data = f.read_bytes()
    got = hashlib.sha256(data).hexdigest()
    if got != pin["sha256"]:
        if fetched:
            f.unlink()
        raise Refused(f"SHA-256 mismatch for {pin['name']} (got {got}, pinned {pin['sha256']})")
    return data


def _safe_name(name: str) -> None:
    p = PurePosixPath(name.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or (p.parts and ":" in p.parts[0]):
        raise Refused(f"unsafe path in the download: {name!r}")


def unpack(name: str, data: bytes, dest: Path) -> None:
    """Plain files and folders only: absolute paths, '..', links (in or out) and devices are refused."""
    if name.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for i in z.infolist():
                _safe_name(i.filename)
                if (i.external_attr >> 16) & 0o170000 not in (0, 0o100000, 0o040000):
                    raise Refused(f"link or special file in the download: {i.filename!r}")
            z.extractall(dest)
    else:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
            for m in t.getmembers():
                _safe_name(m.name)
                if not (m.isfile() or m.isdir()):
                    raise Refused(f"link or special file in the download: {m.name!r}")
            t.extractall(dest, filter="data")


def authenticode(exe: Path) -> str:
    """'' if the exe has a Valid Authenticode signature from Herdr's identity, else why not."""
    ps = ("$s = Get-AuthenticodeSignature -LiteralPath $env:HB_SIG_FILE; "
          "'' + $s.Status + '|' + $s.SignerCertificate.Subject")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                           text=True, timeout=60, env={**os.environ, "HB_SIG_FILE": str(exe)})
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"could not check the signature of {exe.name}: {e}"
    status, _, subject = r.stdout.strip().partition("|")
    if status != "Valid":
        return f"{exe.name} signature is {status or 'unknown'}"
    if SIGNER not in [p.strip() for p in subject.split(",")]:
        return f"{exe.name} is signed by {subject!r}, not Herdr"
    return ""


def core_runs(exe: Path) -> bool:
    try:
        r = subprocess.run([str(exe), "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and r.stdout.startswith("hc ")


def run(root: Path, downloads: Path, offline: bool, test_mode: bool) -> dict:
    which = (lambda _: None) if test_mode else shutil.which
    app_dir, core_dir = root / "herdr-app", root / "herdr-core"
    core_exe = core_dir / "herdr-core.exe"
    need_app = not app_dir.exists()
    need_core = not core_exe.exists() and not which("herdr-core")
    installed: list[str] = []
    if not (need_app or need_core):
        say("Herdr is already installed")
    with tempfile.TemporaryDirectory(prefix="handby-herdr-") as tmp:
        stage = Path(tmp)
        # everything is fetched, checked and unpacked before anything is put in place
        if need_core:
            unpack(PINS["core"]["name"], fetch(PINS["core"], downloads, offline), stage / "core")
            new = stage / "core" / "herdr-core.exe"
            if not new.is_file() or not (stage / "core" / "conpty" / "conpty.dll").is_file():
                raise Refused("the download holds no complete herdr-core")
            if why := authenticode(new):
                raise Refused(why)
            if not core_runs(new):
                raise Refused("the downloaded herdr-core does not run on this computer")
        if need_app:
            unpack(PINS["app"]["name"], fetch(PINS["app"], downloads, offline), stage / "app")
            new_app = stage / "app" / "herdr-app" / "herdr-app.exe"
            if not new_app.is_file():
                raise Refused("the download holds no complete Herdr app")
            if why := authenticode(new_app):
                raise Refused(why)
        root.mkdir(parents=True, exist_ok=True)
        if need_core:
            core_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stage / "core" / "herdr-core.exe", core_exe)
            shutil.copytree(stage / "core" / "conpty", core_dir / "conpty", dirs_exist_ok=True)
            notices = stage / "core" / "THIRD-PARTY-NOTICES"
            if notices.is_dir():
                shutil.copytree(notices, core_dir / "THIRD-PARTY-NOTICES", dirs_exist_ok=True)
            installed.append("core")
            say(f"herdr-core {PINS['core']['version']} installed into {core_dir}")
        if core_exe.exists() and not which("hc") and not (core_dir / "hc.exe").exists():
            os.link(core_exe, core_dir / "hc.exe")  # Herdr's own installer hard-links it, never copies
        if need_app:
            shutil.move(str(stage / "app" / "herdr-app"), str(app_dir))
            installed.append("app")
            say(f"Herdr {PINS['app']['version']} installed into {app_dir}")
    path = [str(core_dir)] * ("core" in installed) + [str(app_dir)] * ("app" in installed)
    return {"installed": installed, "app_exe": str(app_dir / "herdr-app.exe"), "path": path}


def default_root() -> tuple[Path, bool]:
    test = os.environ.get("HANDBY_HERDR_ROOT")
    if test:
        return Path(test), True
    return Path(os.environ["LOCALAPPDATA"]) / "Programs", False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--downloads", type=Path, required=True)
    ap.add_argument("--offline", action="store_true")
    a = ap.parse_args(argv)
    try:
        if sys.platform != "win32":
            raise Refused("this step is for Windows; on a Mac use Herdr's one-line install")
        arch = os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE", "")
        if arch.upper() != "AMD64":
            raise Refused(f"Herdr has no build for {arch or 'this'} Windows yet (x64 only)")
        root, test_mode = default_root()
        res = run(root, a.downloads, a.offline, test_mode)
    except (Refused, OSError, zipfile.BadZipFile, tarfile.TarError) as e:
        say(f"Herdr didn't install ({e}). {MANUAL}")
        return 1
    print(json.dumps(res), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
