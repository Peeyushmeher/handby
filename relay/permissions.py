"""O-0220: the OS permissions full computer control needs, checked live, asked for on a click at the computer.

The Setup screen shows one row per permission. On a clean install the person allows them all in the first sitting,
so no OS prompt pops up later in the middle of a task. Allowing them does NOT turn computer control on: that stays
the panel's Face ID switch (desktop_control_on). Said plainly on the page: the OS grants are live from the moment
they are given, and the agent (a child of the relay) inherits them; Face ID is a rule the relay obeys, not an OS lock.

Mac: the checks run in relay/macprobe.py, a child process with a timeout (security review fix 1: a native crash
can't take the relay down; any failure reads "unknown"), cached 5 s. A child is charged to the same responsible app
as the relay, so they answer for the process that acts. ctypes only, no new dependency. UNTESTED ON MAC: see
.boss/o0220/BUILD.md.
- Accessibility: AXIsProcessTrusted; Ask = AXIsProcessTrustedWithOptions(prompt) (lists the app in the pane).
- Screen Recording: CGPreflightScreenCaptureAccess (stale until the relay restarts); Ask = CGRequestScreenCaptureAccess
  once. Never in a loop: it prompts. Screenshot test = one `screencapture`, which raises Sequoia's
  "bypass the private window picker" Allow while the person is there (no API can check that one).
- Automation: AEDeterminePermissionToAutomateTarget(ask=False) per target, which is System Events plus the browsers
  card.py scripts that are installed (no Finder: nothing scripts it). Ask = one harmless Apple Event (`get name`)
  through osascript, like desktop.py's own calls. It launches the target, so a browser opens once.
- Files: Desktop, Documents, Downloads, listed once on Ask (each raises its own Allow). No check without prompting,
  so the row shows the last Ask in this run.
- App Management: no request API and no check: the row opens the pane and says "add it with +".
- Full Disk Access: not asked (nothing needs it; the agent would inherit it).
Windows: the safety helper service and the admin-install service (installer -AdminInstall), then `handby admin pair`.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from relay.naming import APP_SLUG

PANE_URL = "x-apple.systempreferences:com.apple.preference.security?"
PANES = {"accessibility": "Privacy_Accessibility", "screen": "Privacy_ScreenCapture",
         "automation": "Privacy_Automation", "app_mgmt": "Privacy_AppBundles", "files": "Privacy_FilesAndFolders"}
SYSTEM_EVENTS = ("System Events", "com.apple.systemevents")
# The browsers card.py reads the address of (its AppleScript lists them by these names; a test checks they match)
BROWSERS = (("Safari", "com.apple.Safari"), ("Safari Technology Preview", "com.apple.SafariTechnologyPreview"),
            ("Google Chrome", "com.google.Chrome"), ("Arc", "company.thebrowser.Browser"),
            ("Microsoft Edge", "com.microsoft.edgemac"), ("Brave Browser", "com.brave.Browser"),
            ("Chromium", "org.chromium.Chromium"))
FOLDERS = ("Desktop", "Documents", "Downloads")
ASKS = ("accessibility", "screen", "screenshot", "files", "automation")
PROBE = Path(__file__).resolve().parent / "macprobe.py"
MAC_CACHE_S, WIN_CACHE_S, ASK_EVERY_S = 5.0, 30.0, 10.0
# AEDeterminePermissionToAutomateTarget: 0 allowed, -1743 denied, -1744 would ask, -600 target not running
AE_STATE = {0: "ok", -1743: "denied", -1744: "ask", -600: "not_running"}

def on_mac() -> bool:
    return sys.platform == "darwin"


_last: dict = {}  # what the last Ask found, this run only: {"files": bool, "screenshot": bool, "ae:<bundle>": state}
_busy: set = set()  # Asks still waiting on a person (a prompt blocks its thread); one at a time per kind
_asked_at: dict = {}  # kind -> monotonic time of its last Ask (fix 3: at most one per ASK_EVERY_S)
_cache: dict = {}  # "mac" / "win:<mode>" -> (monotonic time, status)


def probe(argv: list[str], timeout: float = 10, run=subprocess.run) -> dict | None:
    """relay/macprobe.py in its own process. None on ANY failure (crash, timeout, bad output): never raises."""
    try:
        r = run([sys.executable, "-I", str(PROBE), *argv], capture_output=True, text=True, timeout=timeout)
        out = json.loads((r.stdout or "").strip().splitlines()[-1]) if r.returncode == 0 else None
        return out if isinstance(out, dict) else None
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None


def _cached(key: str, ttl: float, fn):
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    v = fn()
    _cache[key] = (time.monotonic(), v)
    return v


def installed_browsers(dirs=None) -> list[tuple[str, str]]:
    """Safari always; the others only when their .app is in /Applications or ~/Applications."""
    dirs = dirs or (Path("/Applications"), Path.home() / "Applications")
    return [b for b in BROWSERS if b[0] == "Safari" or any((d / f"{b[0]}.app").is_dir() for d in dirs)]


def targets(dirs=None) -> list[tuple[str, str]]:
    return [SYSTEM_EVENTS, *installed_browsers(dirs)]


def mac_status(dirs=None, probe=probe) -> dict:
    """Any probe failure = "unknown" (None / "unknown"), never ready, never a crash."""
    tg = targets(dirs)
    got = _cached("mac", MAC_CACHE_S, lambda: probe(["check", *[b for _, b in tg]])) or {}
    ae = got.get("ae") if isinstance(got.get("ae"), dict) else {}
    auto = []
    for name, bundle in tg:
        st = AE_STATE.get(ae.get(bundle), "unknown") if bundle in ae else "unknown"
        if st in ("not_running", "unknown"):  # can't tell until it runs: keep what the last Ask found
            st = _last.get("ae:" + bundle, st)
        auto.append({"name": name, "bundle": bundle, "state": st})
    tri = lambda v: v if isinstance(v, bool) else None  # noqa: E731
    out = {"platform": "darwin", "accessibility": tri(got.get("ax")), "screen": tri(got.get("screen")), "automation": auto,
           "files": _last.get("files"), "screenshot": _last.get("screenshot"), "asked_screen": "screen" in _last,
           "busy": sorted(_busy), **({} if got else {"unknown": True})}
    out["ready"] = out["accessibility"] is True and out["screen"] is True and all(a["state"] == "ok" for a in auto)
    return out


def win_installer_service() -> str:
    """The install service's name (install_win.Layout.inst_name, without importing the installer)."""
    from relay.helper_api import SERVICE_NAME
    return SERVICE_NAME.replace("Helper", "") + "Installer"


def _admin_service(run) -> bool:
    try:
        r = run(["sc.exe", "query", win_installer_service()], capture_output=True, text=True, timeout=10)
        return r.returncode == 0 and "RUNNING" in (r.stdout or "")
    except (OSError, subprocess.TimeoutExpired):
        return False


def win_status(helper_mode: str, run=subprocess.run) -> dict:
    admin = _cached("win", WIN_CACHE_S, lambda: _admin_service(run))  # fix 5: sc.exe at most every 30 s
    helper = helper_mode in ("service", "daemon")
    return {"platform": "win32", "helper": helper, "admin_service": admin, "ready": helper and admin,
            "pair_cmd": f"{APP_SLUG} admin pair",
            "install_cmd": "powershell -ExecutionPolicy Bypass -File .\\install.ps1 -AdminInstall"}


def status(helper_mode: str = "inprocess") -> dict:
    """The Setup screen's rows. Blocking: call it in a thread. {} on Linux (nothing to set up)."""
    if on_mac():
        return mac_status()
    if sys.platform == "win32":
        return win_status(helper_mode)
    return {}


# ---------- the Asks (a person's click on the Setup screen; never the poll) ----------

def pane_url(pane: str) -> str:
    if pane not in PANES:
        raise ValueError(f"unknown pane {pane!r}")
    return PANE_URL + PANES[pane]


def open_pane(pane: str, run=subprocess.run) -> None:
    run(["open", pane_url(pane)], check=False, timeout=15)


def _osascript(script: str, timeout: float) -> tuple[int, str]:
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stderr or ""


def ask_automation(bundle: str, run=_osascript) -> str:
    """One harmless Apple Event to the target. Its consent box blocks osascript until answered (2 min cap)."""
    if bundle not in {b for _, b in (SYSTEM_EVENTS, *BROWSERS)}:
        raise ValueError(f"unknown target {bundle!r}")
    try:
        rc, err = run(f'tell application id "{bundle}" to get name', 120)
    except (OSError, subprocess.TimeoutExpired):
        return "ask"
    st = "ok" if rc == 0 else "denied" if "-1743" in err else "ask"
    _last["ae:" + bundle] = st
    return st


def ask_files(home: Path | None = None) -> bool:
    """List each folder once: macOS shows its Allow box for each one not yet decided (and blocks until answered)."""
    ok = True
    for f in FOLDERS:
        try:
            os.listdir((home or Path.home()) / f)
        except FileNotFoundError:
            continue
        except OSError:
            ok = False
    _last["files"] = ok
    return ok


def screenshot_test(run=subprocess.run) -> bool:
    """One capture to a temp file, deleted at once. Green = it worked (the picker Allow, if shown, was answered)."""
    fd, p = tempfile.mkstemp(suffix=".png", prefix=f"{APP_SLUG}-perm-")
    os.close(fd)
    try:
        r = run(["screencapture", "-x", p], capture_output=True, timeout=60)
        ok = r.returncode == 0 and os.path.getsize(p) > 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    finally:
        try:
            os.unlink(p)
        except OSError:
            pass
    _last["screenshot"] = ok
    return ok


def _ask_os(what: str, probe=probe) -> None:
    """Accessibility / Screen Recording prompts, through the probe process (fix 1). Screen: the row then offers
    Restart (the grant applies after one)."""
    if what == "screen":
        _last["screen"] = True
    probe(["ask", what], timeout=60)
    _cache.pop("mac", None)  # the next poll checks again


def ask(what: str, bundle: str = "", probe=probe) -> dict:
    """Start one Ask, in a thread (a prompt can block until answered); the poll shows the result. One at a time per
    kind, and at most one per kind every ASK_EVERY_S (fix 3). ValueError for anything not on the fixed lists."""
    if what not in ASKS:
        raise ValueError(f"unknown permission {what!r}")
    if not on_mac():
        raise ValueError("these permissions are Mac only")
    if what in ("accessibility", "screen"):
        fn, key = (lambda: _ask_os(what, probe)), what
    elif what == "automation":
        if bundle not in {b for _, b in targets()}:
            raise ValueError(f"unknown target {bundle!r}")
        fn, key = (lambda: ask_automation(bundle)), "ae:" + bundle
    else:
        fn, key = {"files": ask_files, "screenshot": screenshot_test}[what], what
    now = time.monotonic()
    if key in _busy or now - _asked_at.get(key, -1e9) < ASK_EVERY_S:
        return {"started": key, "skipped": True}
    _busy.add(key)
    _asked_at[key] = now

    def go():
        try:
            fn()
        finally:
            _busy.discard(key)
    threading.Thread(target=go, name=f"perm-{what}", daemon=True).start()
    return {"started": key}
