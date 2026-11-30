"""Start the product at logon, this user only, no admin, no window.

Windows: one Task Scheduler task running `wscript.exe bin\\hidden.vbs <home>\\bin\\<slug>.cmd up`.
macOS: one launchd LaunchAgent (~/Library/LaunchAgents/<label>.plist) running
`<home>/bin/<slug> up --foreground`, so launchd owns the process. Both shims set BV_HOME themselves.
"""
from __future__ import annotations

import getpass
import os
import plistlib
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.sax.saxutils import escape

from relay.config import Config
from relay.naming import APP_NAME, APP_SLUG

ROOT = Path(__file__).resolve().parent.parent
MAC = sys.platform == "darwin"
LABEL = f"local.{APP_SLUG}"
LAUNCH_AGENTS = Path.home() / "Library" / "LaunchAgents"


def _run(argv: list[str]) -> int:
    return subprocess.run(argv, capture_output=True).returncode


def _user() -> str:
    dom = os.environ.get("USERDOMAIN")
    return f"{dom}\\{getpass.getuser()}" if dom else getpass.getuser()


def _uid() -> int:
    return os.getuid()


def plist_path() -> Path:
    return LAUNCH_AGENTS / f"{LABEL}.plist"


def plist_bytes(cfg: Config) -> bytes:
    # launchd's own PATH is /usr/bin:/bin:/usr/sbin:/sbin; keep the installer's PATH so the agent CLI
    # (npm / Homebrew) is found, plus both Homebrew prefixes
    path = [str(cfg.home / "bin"), *os.environ.get("PATH", "").split(os.pathsep),
            "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    log = str(cfg.home / "up.log")
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [str(cfg.home / "bin" / APP_SLUG), "up", "--foreground"],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},  # restart on a crash; `up` exits 0 if already up
        "ThrottleInterval": 10,
        "EnvironmentVariables": {"PATH": ":".join(dict.fromkeys(p for p in path if p))},
        "StandardOutPath": log,
        "StandardErrorPath": log,
    })


def _mac_install(cfg: Config) -> None:
    f = plist_path()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(plist_bytes(cfg))
    _run(["launchctl", "bootout", f"gui/{_uid()}/{LABEL}"])  # rc != 0 when not loaded: fine
    # bootout returns before the old job has exited; bootstrap meanwhile fails with rc 5 (seen on a real
    # Mac upgrade, O-0076). ponytail: retry 10 s; a still-draining livekit is handled by `up` itself.
    for _ in range(20):
        if _run(["launchctl", "bootstrap", f"gui/{_uid()}", str(f)]) == 0:
            return
        time.sleep(0.5)
    raise RuntimeError(f"launchctl could not load the {APP_NAME} login item ({f})")


def task_xml(cfg: Config) -> str:
    args = f'"{ROOT / "bin" / "hidden.vbs"}" "{cfg.home / "bin" / f"{APP_SLUG}.cmd"}" up'
    user = escape(_user())
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Start {escape(APP_NAME)} at logon</Description></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{user}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>{user}</UserId><LogonType>InteractiveToken</LogonType>
    <RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author"><Exec><Command>wscript.exe</Command><Arguments>{escape(args, {'"': "&quot;"})}</Arguments></Exec></Actions>
</Task>
"""


def install(cfg: Config) -> None:
    if MAC:
        return _mac_install(cfg)
    fd, tmp = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    try:
        Path(tmp).write_text(task_xml(cfg), encoding="utf-16")
        if _run(["schtasks", "/Create", "/TN", APP_NAME, "/XML", tmp, "/F"]) != 0:
            raise RuntimeError(f"schtasks could not create the {APP_NAME} logon task")
    finally:
        os.unlink(tmp)


def installed_text() -> str:
    """The login item as installed now ('' when there is none)."""
    if MAC:
        f = plist_path()
        return f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""
    r = subprocess.run(["schtasks", "/Query", "/XML", "/TN", APP_NAME], capture_output=True, text=True,
                       errors="replace")
    return r.stdout if r.returncode == 0 else ""


def remove(cfg: Config | None = None) -> bool:
    """With cfg (uninstall): only when the login item starts THIS install (its home); True = removed.
    t7y: a second install's uninstall must not take away the logon task of the one in use."""
    if cfg is not None:
        text = installed_text()
        mine = (escape(str(cfg.home / "bin" / f"{APP_SLUG}.cmd")),  # Windows task: the .cmd it runs
                escape(str(cfg.home / "bin" / APP_SLUG)) + "<")  # Mac plist: <string>.../bin/handby</string>
        if text and not any(m in text for m in mine):  # exact launcher path: ~/.handby2 is not ~/.handby
            return False
    if MAC:
        _run(["launchctl", "bootout", f"gui/{_uid()}/{LABEL}"])
        plist_path().unlink(missing_ok=True)
        return True
    _run(["schtasks", "/Delete", "/TN", APP_NAME, "/F"])  # rc 1 when absent: fine
    return True


def status() -> bool:
    if MAC:
        return _run(["launchctl", "print", f"gui/{_uid()}/{LABEL}"]) == 0
    return _run(["schtasks", "/Query", "/TN", APP_NAME]) == 0
