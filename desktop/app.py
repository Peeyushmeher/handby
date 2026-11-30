"""O-0172 the desktop apps: build, install and remove them. See desktop/README.md for the stack choice.

Windows: desktop/windows/HandbyApp.cs, compiled here with the C# compiler that ships with Windows, into
<prefix>/desktop/<App>.exe, plus Start-menu, Startup (starts at logon) and Desktop shortcuts. All per user, no admin.
Mac: desktop/mac/build_app.sh builds and signs <App>.app on the release Mac; the .pkg puts it in /Applications and
the app adds its own login item. Here only the uninstall side (quit it, take it out of /Applications).

    python -m desktop.app install --home <home>     (Windows; the installer runs this)
    python -m desktop.app launch --home <home>      (Windows; waits for the relay, then opens the window)
    python -m desktop.app remove
    python -m desktop.app naming cs|swift|plist|name   (generated sources for the native builds)
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from relay.config import TOKEN_HEADER  # noqa: E402
from relay.naming import APP_NAME, APP_SLUG  # noqa: E402

HERE = Path(__file__).resolve().parent
ICON_PNG = HERE / "icon.png"  # a copy of the iPhone app's icon (ios/.../AppIcon.appiconset/icon-1024.png)
MAC_APP = Path("/Applications") / f"{APP_NAME}.app"
MAC_BUNDLE_ID = f"local.{APP_SLUG}.app"

# The status line both apps show. Each case: (status reply or None = not running, level, title).
# test_desktop_app runs these through the C# app (and the Swift one on a Mac) so the three never drift.
SUMMARY_CASES = [
    (None, "off", f"{APP_NAME} is not running"),
    ({"error": "x"}, "off", f"Can't open {APP_NAME}"),
    ({"stopped": True, "devices": [{"id": "a"}]}, "attn", "Agent stopped"),
    ({"devices": []}, "attn", "Pair your iPhone"),
    ({"devices": [{"id": "a"}], "network": [False, "Tailscale is stopped"]}, "attn", "Phone can't reach this computer"),
    ({"devices": [{"id": "a"}], "network": [True, "up"], "connected": True}, "ok", "Phone connected"),
    ({"devices": [{"id": "a"}], "network": [True, "up"], "connected": False, "last_heard": "09:12:00"}, "idle", "Ready"),
]


def naming_source(lang: str) -> str:
    """APP_NAME / APP_SLUG / the token header for the native code, which can't import relay/naming.py."""
    if lang == "cs":
        return (f'static class Naming {{ public const string App = "{APP_NAME}"; public const string Slug = "{APP_SLUG}";'
                f' public const string TokenHeader = "{TOKEN_HEADER}"; }}\n')
    if lang == "swift":
        return (f'enum Naming {{ static let app = "{APP_NAME}"; static let slug = "{APP_SLUG}";'
                f' static let tokenHeader = "{TOKEN_HEADER}"; static let bundleID = "{MAC_BUNDLE_ID}" }}\n')
    raise ValueError(lang)


def mac_info_plist(version: str = "1.0") -> bytes:
    import plistlib
    return plistlib.dumps({
        "CFBundleName": APP_NAME, "CFBundleDisplayName": APP_NAME, "CFBundleExecutable": APP_NAME,
        "CFBundleIdentifier": MAC_BUNDLE_ID, "CFBundlePackageType": "APPL", "CFBundleIconFile": "AppIcon",
        "CFBundleShortVersionString": version, "CFBundleVersion": version, "LSMinimumSystemVersion": "13.0",
        "LSUIElement": True,  # a menu-bar app: in the Dock only while its window is open
        "NSHighResolutionCapable": True,
        "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},  # the panel is http://127.0.0.1
        # O-0153 (pc_voice): talking in the window. UNTESTED ON MAC; also needs mac/entitlements.plist when signing
        "NSMicrophoneUsageDescription": f"{APP_NAME} listens while you talk to your agent in its window "
                                        "(only after you press the mic button).",
    })


# ---------- Windows ----------

def csc() -> Path:
    """.NET Framework 4.x's csc.exe: part of Windows 10/11 (C# 5)."""
    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    for fw in ("Framework64", "Framework"):
        f = windir / "Microsoft.NET" / fw / "v4.0.30319" / "csc.exe"
        if f.exists():
            return f
    raise RuntimeError("the C# compiler that comes with Windows (.NET Framework 4) is missing")


def csc_argv(out: Path, sources: list[Path]) -> list[str]:
    return [str(csc()), "/nologo", "/optimize+", "/target:winexe", f"/out:{out}",
            "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll", "/r:System.Web.Extensions.dll",
            *map(str, sources)]


def build_windows(out_dir: Path) -> Path:
    """Compile <out_dir>/<App>.exe and its icon. Returns the exe."""
    out_dir.mkdir(parents=True, exist_ok=True)
    exe = out_dir / f"{APP_NAME}.exe"
    stop_windows(exe)  # a running copy (an upgrade) holds the exe open
    with tempfile.TemporaryDirectory() as t:
        naming = Path(t) / "Naming.cs"
        naming.write_text(naming_source("cs"), encoding="utf-8")
        new = Path(t) / exe.name
        r = subprocess.run(csc_argv(new, [HERE / "windows" / "HandbyApp.cs", naming]), capture_output=True, text=True,
                           errors="replace")
        if r.returncode != 0:
            raise RuntimeError(f"building {exe.name} failed:\n{r.stdout}{r.stderr}")
        shutil.copyfile(new, exe)
    shutil.copyfile(ICON_PNG, out_dir / "icon.png")
    subprocess.run([str(exe), "--write-ico", str(out_dir / f"{APP_NAME}.ico")], check=True, timeout=30)
    return exe


def shortcut_paths() -> dict[str, Path]:
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    progs = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    return {"start_menu": progs / f"{APP_NAME}.lnk", "startup": progs / "Startup" / f"{APP_NAME}.lnk",
            "desktop": Path.home() / "Desktop" / f"{APP_NAME}.lnk"}


def _ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def shortcut_script(lnk: Path, exe: Path, args: str, icon: Path) -> str:
    """PowerShell that writes one .lnk (the shell's own COM object: no library writes .lnk files)."""
    return (f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut({_ps_quote(str(lnk))});"
            f"$s.TargetPath={_ps_quote(str(exe))};$s.Arguments={_ps_quote(args)};"
            f"$s.WorkingDirectory={_ps_quote(str(exe.parent))};$s.IconLocation={_ps_quote(str(icon) + ',0')};"
            f"$s.Description={_ps_quote(f'{APP_NAME}: talk to this computer from your iPhone')};$s.Save()")


def install_windows(home: Path, prefix: Path = ROOT) -> Path:
    exe = build_windows(app_dir(prefix))
    icon = exe.with_suffix(".ico")
    paths = shortcut_paths()
    script = ";".join(shortcut_script(paths[k], exe, f'--home "{home}"' + (" --background" if k == "startup" else ""),
                                      icon) for k in ("start_menu", "startup", "desktop"))
    for p in paths.values():
        p.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], check=True,
                   capture_output=True, timeout=60)
    old = Path.home() / "Desktop" / f"{APP_NAME}.url"  # the browser Desktop icon this app replaces
    old.unlink(missing_ok=True)
    return exe


def wait_relay(home: Path, seconds: float = 60) -> bool:
    """The window needs the panel: wait until the relay answers on its port (right after `up` it may still start)."""
    import json
    import socket
    import time
    try:
        port = int(json.loads((home / "config.json").read_text(encoding="utf-8"))["speak_port"])
    except (OSError, ValueError, KeyError):
        return False
    end = time.monotonic() + seconds
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
            return True
        except OSError:
            if time.monotonic() > end:
                return False
            time.sleep(0.5)


def launch_windows(exe: Path, home: Path) -> None:
    """Start the tray app and open its window (first run: the pairing code)."""
    subprocess.Popen([str(exe), "--home", str(home)], close_fds=True,
                     creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))


def app_dir(prefix: Path = ROOT) -> Path:
    """Where the built app lives: only build output, so removing it never touches the sources next to it."""
    return prefix / "desktop" / "bin"


def stop_windows(exe: Path) -> None:
    """Stop the tray app started from `exe` (not another install's)."""
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                    f"Get-Process -Name {_ps_quote(exe.stem)} -ErrorAction SilentlyContinue | "
                    f"Where-Object {{ $_.Path -eq {_ps_quote(str(exe))} }} | Stop-Process -Force"],
                   capture_output=True, timeout=60)


def _points_at(lnk: Path, exe: Path) -> bool:
    """A .lnk stores its target path (ANSI and/or UTF-16): is it this install's exe?"""
    try:
        data = lnk.read_bytes().lower()
    except OSError:
        return False
    t = str(exe).lower()
    return t.encode("utf-16-le") in data or t.encode("mbcs" if os.name == "nt" else "utf-8", "replace") in data


def remove_windows(prefix: Path = ROOT) -> list[Path]:
    """Only this install's app (t7y: a second install's uninstall must not take away the one in use)."""
    d = app_dir(prefix)
    exe = d / f"{APP_NAME}.exe"
    if not exe.exists():
        return []
    stop_windows(exe)
    gone = [p for p in shortcut_paths().values() if _points_at(p, exe)]
    for p in gone:
        p.unlink()
    shutil.rmtree(d)
    return gone + [d]


# ---------- Mac ----------

def remove_mac(app: Path = MAC_APP) -> list[Path]:
    """Quit the menu-bar app and take it out of /Applications. The .pkg put it there as root, so this can fail
    without admin: then the caller says to drag it to the Bin."""
    subprocess.run(["osascript", "-e", f'tell application id "{MAC_BUNDLE_ID}" to quit'], capture_output=True,
                   timeout=15)
    if not app.exists():
        return []
    shutil.rmtree(app)  # PermissionError when root owns it and we're not admin
    return [app]


def remove(prefix: Path = ROOT, home: Path | None = None) -> list[Path]:
    """The Mac app always opens ~/.<slug> (it has no --home): remove it only with the install that uses that home."""
    if sys.platform == "darwin":
        return remove_mac() if home is None or Path(home) == Path.home() / f".{APP_SLUG}" else []
    return remove_windows(prefix) if os.name == "nt" else []


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="desktop.app")
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("install")
    i.add_argument("--home", type=Path, required=True)
    i.add_argument("--no-launch", action="store_true")
    la = sub.add_parser("launch")
    la.add_argument("--home", type=Path, required=True)
    sub.add_parser("remove")
    n = sub.add_parser("naming")
    n.add_argument("lang", choices=("cs", "swift", "plist", "name"))
    n.add_argument("--version", default="1.0")
    a = p.parse_args(argv)
    if a.cmd == "naming":
        if a.lang == "plist":
            sys.stdout.buffer.write(mac_info_plist(a.version))
        else:
            sys.stdout.write(APP_NAME if a.lang == "name" else naming_source(a.lang))
    elif a.cmd == "install":
        if os.name != "nt":
            print("the Mac app comes in the .pkg (desktop/mac/build_app.sh)", file=sys.stderr)
            return 2
        exe = install_windows(a.home)
        print(f"{APP_NAME} app: Start menu, Desktop, and starts at logon ({exe})")
        if not a.no_launch:
            launch_windows(exe, a.home)
    elif a.cmd == "launch":
        exe = app_dir() / f"{APP_NAME}.exe"
        if not exe.exists() or not wait_relay(a.home):
            return 1
        launch_windows(exe, a.home)
    else:
        for f in remove():
            print(f"  removed {f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
