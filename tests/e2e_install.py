"""Installer acceptance test (plan-generic Task 7). Windows only. Prints INSTALL E2E OK.

1. Offline install of this checkout into a temp prefix and home whose paths hold spaces, from a
   download cache (the real pinned livekit zip + Kokoro files, and wheels for requirements.txt;
   fetched once into %TEMP%\\<slug>-e2e-cache, the installer itself never goes online here).
   Asserts the layout and the doctor lines. -NoFirewall/-NoAutostart/-NoPath: asserts no firewall
   rule, no logon task and no PATH change happened (all read-only checks).
2. Same, with a cache whose voices file has the wrong SHA-256: the installer aborts and leaves no
   livekit-server.exe and no model file behind.
Never touches %LOCALAPPDATA%\\<name>, the live relay or its ports.
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import winreg
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from relay.naming import APP_NAME, APP_SLUG  # noqa: E402

PS1 = ROOT / "install.ps1"
CACHE = Path(tempfile.gettempdir()) / f"{APP_SLUG}-e2e-cache"
PORTS = "17880,18787,18788"  # never the live stack's 7880/8787/8788


def fail(msg: str) -> None:
    print("FAIL:", msg)
    sys.exit(1)


def user_path() -> str:
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        try:
            return winreg.QueryValueEx(k, "Path")[0]
        except FileNotFoundError:
            return ""


def prime_cache() -> None:
    """The installer's own pinned URLs, fetched once. Hashes are checked by the installer, not here."""
    CACHE.mkdir(exist_ok=True)
    for url in re.findall(r"Url\s*=\s*'(https://[^']+)'", PS1.read_text(encoding="utf-8")):
        dest = CACHE / url.rsplit("/", 1)[1]
        if not dest.exists():
            print("fetching", url)
            urllib.request.urlretrieve(url, dest.with_suffix(".part"))
            dest.with_suffix(".part").rename(dest)
    # hb-win-test T1: the installer installs from the hash lock (Python 3.13), so fetch exactly that, and again
    # whenever the lock changes (a stale cache gave "anyio==4.16.0 not found")
    lock = ROOT / "requirements-lock" / "win_amd64.txt"
    req = lock if sys.version_info[:2] == (3, 13) and lock.is_file() else ROOT / "requirements.txt"
    stamp = hashlib.sha256(req.read_bytes()).hexdigest()
    wheels = CACHE / "wheels"
    if not (wheels / ".lock-sha256").is_file() or (wheels / ".lock-sha256").read_text().strip() != stamp:
        print("fetching wheels from", req.name)
        part = wheels.with_suffix(".part")
        shutil.rmtree(part, ignore_errors=True)
        extra = ["--require-hashes", "--only-binary=:all:"] if req == lock else []
        subprocess.run([sys.executable, "-m", "pip", "download", "-q", *extra, "-r", str(req), "-d", str(part)],
                       check=True)
        (part / ".lock-sha256").write_text(stamp)
        shutil.rmtree(wheels, ignore_errors=True)
        part.rename(wheels)


def install(prefix: Path, home: Path, downloads: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()
           if k not in ("BV_CONFIG", "BV_HOME", "BV_MODELS", "BV_LIVEKIT_SERVER", "DEEPGRAM_API_KEY")}
    argv = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(PS1),
            "-Prefix", str(prefix), "-HomeDir", str(home), "-Source", str(ROOT), "-Offline",
            "-Downloads", str(downloads), "-NoFirewall", "-NoAutostart", "-NoPath",
            "-Yes", "-NoHelper", "-NoOpen", "-NoHerdr",  # T1: no Read-Host (stdin closed), no UAC, no relay left, no real Herdr
            "--non-interactive", "--agent", "claude", "--network", "lan", "--host", "127.0.0.1",
            "--ports", PORTS]
    r = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=1200)
    print(r.stdout[-3000:], r.stderr[-2000:], sep="\n")
    return r


def main() -> None:
    if os.name != "nt":
        fail("Windows only")
    text = PS1.read_text(encoding="utf-8")
    if f"$AppName = '{APP_NAME}'; $AppSlug = '{APP_SLUG}'" not in text:
        fail("install.ps1 name constants differ from relay/naming.py")
    prime_cache()
    tmp = Path(tempfile.mkdtemp(prefix=f"{APP_SLUG} e2e "))
    path_before = user_path()
    task_before = subprocess.run(["schtasks", "/Query", "/TN", APP_NAME], capture_output=True).returncode

    # 1. good install
    prefix, home = tmp / "Pro gram", tmp / "José home"
    r = install(prefix, home, CACHE)
    if r.returncode != 0:
        fail(f"installer exit {r.returncode}")
    for p in (prefix / "relay" / "main.py", prefix / "bin" / f"{APP_SLUG}.py", prefix / "bin" / "hidden.vbs",
              prefix / "bin" / "livekit-server.exe", prefix / ".venv" / "Scripts" / "python.exe",
              home / "config.json", home / "bin" / f"{APP_SLUG}.cmd",
              home / "models" / "kokoro-v1.0.onnx", home / "models" / "voices-v1.0.bin"):
        if not p.is_file():
            fail(f"missing {p}")
    if (prefix / "tests").exists() or (prefix / ".git").exists():
        fail("installed dev-only files")
    out = r.stdout
    for line in (f"OK   config {home / 'config.json'}", f"OK   livekit-server {prefix / 'bin' / 'livekit-server.exe'}",
                 f"OK   Kokoro models in {home / 'models'}", "FIX: firewall rules missing",
                 "OK   no Deepgram key"):
        if line not in out:
            fail(f"doctor line not found: {line!r}")
    if user_path() != path_before:
        fail("-NoPath changed the user PATH")
    if subprocess.run(["schtasks", "/Query", "/TN", APP_NAME], capture_output=True).returncode != task_before:
        fail("-NoAutostart changed the logon task")
    print("good install OK")

    # 2. wrong SHA-256 aborts and leaves no binary
    bad = tmp / "bad cache"
    bad.mkdir()
    for f in CACHE.iterdir():
        if f.is_file() and f.name != "voices-v1.0.bin":
            os.link(f, bad / f.name)  # hard links: no 300 MB copy
    shutil.copytree(CACHE / "wheels", bad / "wheels")
    (bad / "voices-v1.0.bin").write_bytes(b"not the real voices file")
    prefix2, home2 = tmp / "Pro gram 2", tmp / "home 2"
    r = install(prefix2, home2, bad)
    if r.returncode == 0:
        fail("wrong SHA-256 did not abort")
    if "SHA-256" not in r.stdout + r.stderr:
        fail("abort message does not name the SHA-256 mismatch")
    left = [p for p in (prefix2 / "bin" / "livekit-server.exe", home2 / "models" / "kokoro-v1.0.onnx",
                        home2 / "models" / "voices-v1.0.bin") if p.exists()]
    if left:
        fail(f"left behind after abort: {left}")
    print("bad SHA abort OK")

    shutil.rmtree(tmp, ignore_errors=True)
    print("INSTALL E2E OK")


if __name__ == "__main__":
    main()
