"""O-0172 the desktop apps (desktop/): naming, status rules in the real binaries, install / remove, installer hooks."""
import json
import os
import plistlib
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from desktop import app
from relay import setup
from relay.config import TOKEN_HEADER
from relay.naming import APP_NAME, APP_SLUG

ROOT = Path(__file__).resolve().parent.parent


def test_generated_naming_comes_from_relay_naming():
    for lang in ("cs", "swift"):
        src = app.naming_source(lang)
        assert f'"{APP_NAME}"' in src and f'"{APP_SLUG}"' in src and f'"{TOKEN_HEADER}"' in src
    # the native sources never spell the name themselves
    for f in ("windows/HandbyApp.cs", "mac/main.swift"):
        text = (ROOT / "desktop" / f).read_text(encoding="utf-8")
        assert f'"{APP_NAME}' not in text and TOKEN_HEADER not in text


def test_mac_info_plist_is_a_menu_bar_app_that_may_load_the_local_panel():
    d = plistlib.loads(app.mac_info_plist("2.1"))
    assert d["CFBundleExecutable"] == APP_NAME and d["CFBundleIdentifier"] == app.MAC_BUNDLE_ID
    assert d["LSUIElement"] is True and d["NSAppTransportSecurity"] == {"NSAllowsLocalNetworking": True}
    assert d["CFBundleShortVersionString"] == "2.1"


def run_summaries(exe: list[str], tmp_path: Path) -> list[list[str]]:
    out = []
    for i, (status, _, _) in enumerate(app.SUMMARY_CASES):
        f = tmp_path / f"s{i}.json"
        f.write_text(json.dumps(status), encoding="utf-8")
        r = subprocess.run([*exe, "--summary", str(f)], capture_output=True, timeout=60)
        assert r.returncode == 0, r.stderr
        out.append(r.stdout.decode("utf-8").split("|"))
    return out


def check_cases(got):
    for (status, level, title), g in zip(app.SUMMARY_CASES, got):
        assert g[:2] == [level, title], (status, g)
        assert g[2]  # a plain-language next step / detail, never empty


@pytest.mark.skipif(os.name != "nt", reason="the Windows app builds with Windows' own C# compiler")
def test_windows_app_builds_and_its_status_rules_match(tmp_path):
    exe = app.build_windows(tmp_path / "out")  # stops only a copy running from this new path
    assert exe.name == f"{APP_NAME}.exe"
    ico = (tmp_path / "out" / f"{APP_NAME}.ico").read_bytes()
    assert ico[:6] == b"\0\0\1\0\1\0" and ico[22:30] == b"\x89PNG\r\n\x1a\n"  # one 256 px PNG image
    check_cases(run_summaries([str(exe)], tmp_path))


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("swiftc"), reason="needs a Mac with swiftc")
def test_mac_app_compiles_and_its_status_rules_match(tmp_path):
    naming = tmp_path / "Naming.swift"
    naming.write_text(app.naming_source("swift"), encoding="utf-8")
    exe = tmp_path / APP_NAME
    subprocess.run(["swiftc", "-o", str(exe), str(ROOT / "desktop" / "mac" / "main.swift"), str(naming)], check=True,
                   timeout=600)
    check_cases(run_summaries([str(exe)], tmp_path))


def test_panel_shows_the_same_status_at_a_glance():
    page = setup.page()
    for _, _, title in app.SUMMARY_CASES[1:]:
        assert title.replace(APP_NAME, "{{app}}") in setup.PAGE, title
    assert "{{" not in page
    assert '@font-face{font-family:"Fraunces"' in page and '"DM Sans"' in page  # the iPhone app's type
    assert "--acc:#fb724b" in page and "--onacc:#090808" in page  # O-0207 brand coral, dark text on it
    assert "background:var(--orb-gradient)" in page  # the talk orb is the logo's gradient


@pytest.mark.skipif(not shutil.which("node"), reason="needs node to parse the page script")
def test_panel_script_parses(tmp_path):
    blocks = [b.split("</script>")[0] for b in setup.page().split("<script>")[1:]]  # O-0208 edit 7: every block
    assert blocks
    for i, js in enumerate(blocks):
        (tmp_path / f"p{i}.js").write_text(js, encoding="utf-8")
        r = subprocess.run(["node", "--check", str(tmp_path / f"p{i}.js")], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_shortcut_script_quotes_for_powershell():
    s = app.shortcut_script(Path("C:/it's/H.lnk"), Path("C:/p/H.exe"), '--home "C:/x"', Path("C:/p/H.ico"))
    assert "'C:\\it''s\\H.lnk'" in s or "'C:/it''s/H.lnk'" in s
    assert "$s.Arguments='--home \"C:/x\"'" in s and s.endswith("$s.Save()")


def test_install_windows_makes_three_shortcuts_only_startup_in_background(tmp_path, monkeypatch):
    lnks = {k: tmp_path / k / f"{APP_NAME}.lnk" for k in ("start_menu", "startup", "desktop")}
    monkeypatch.setattr(app, "shortcut_paths", lambda: lnks)
    monkeypatch.setattr(app, "build_windows", lambda d: d / f"{APP_NAME}.exe")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (tmp_path / "Desktop").mkdir()
    (tmp_path / "Desktop" / f"{APP_NAME}.url").write_text("old browser icon")
    ran = []
    monkeypatch.setattr(app.subprocess, "run", lambda argv, **k: ran.append(argv))
    app.install_windows(tmp_path / "home", tmp_path / "prefix")
    script = ran[0][-1]
    assert script.count("CreateShortcut(") == 3
    parts = script.split("CreateShortcut(")[1:]
    by = {k: next(p for p in parts if str(lnks[k]) in p) for k in lnks}
    assert "--background" in by["startup"] and "--background" not in by["start_menu"] + by["desktop"]
    assert all(f'--home "{tmp_path / "home"}"' in p for p in parts)
    assert not (tmp_path / "Desktop" / f"{APP_NAME}.url").exists()  # replaced by the app's shortcut


def test_remove_windows_takes_away_only_this_installs_app(tmp_path, monkeypatch):
    d = app.app_dir(tmp_path)
    d.mkdir(parents=True)
    exe = d / f"{APP_NAME}.exe"
    for f in (exe.name, f"{APP_NAME}.ico", "icon.png"):
        (d / f).write_text("x")
    (tmp_path / "desktop" / "app.py").write_text("source")
    lnks = {k: tmp_path / f"{k}.lnk" for k in ("start_menu", "startup", "desktop")}
    lnks["start_menu"].write_bytes(b"\x00" + str(exe).encode("utf-16-le") + b"\x00")
    lnks["startup"].write_bytes(str(exe).upper().encode("ascii"))
    lnks["desktop"].write_bytes(r"C:\other\Handby.exe".encode("utf-16-le"))  # another install's shortcut
    monkeypatch.setattr(app, "shortcut_paths", lambda: lnks)
    stopped = []
    monkeypatch.setattr(app, "stop_windows", stopped.append)
    gone = app.remove_windows(tmp_path)
    assert stopped == [exe] and set(gone) == {lnks["start_menu"], lnks["startup"], d}
    assert lnks["desktop"].exists() and not d.exists()
    assert (tmp_path / "desktop" / "app.py").exists()  # sources stay
    assert app.remove_windows(tmp_path) == []  # nothing built here: nothing touched


def test_mac_app_is_removed_only_with_the_home_it_opens(tmp_path, monkeypatch):
    monkeypatch.setattr(app.sys, "platform", "darwin")
    monkeypatch.setattr(app, "remove_mac", lambda: ["app"])
    assert app.remove(tmp_path, tmp_path / "home") == []
    assert app.remove(tmp_path, Path.home() / f".{APP_SLUG}") == ["app"]


def test_remove_mac_quits_then_deletes_and_reports_a_root_owned_copy(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(app.subprocess, "run", lambda argv, **k: ran.append(argv))
    assert app.remove_mac(tmp_path / "none.app") == []
    assert ran[0][0] == "osascript" and app.MAC_BUNDLE_ID in ran[0][-1]
    a = tmp_path / f"{APP_NAME}.app"
    (a / "Contents").mkdir(parents=True)
    assert app.remove_mac(a) == [a] and not a.exists()

    def denied(p):
        raise PermissionError(p)
    monkeypatch.setattr(app.shutil, "rmtree", denied)
    a.mkdir()
    with pytest.raises(PermissionError):  # handby uninstall then says: drag it to the Bin
        app.remove_mac(a)


def test_wait_relay_sees_the_port(tmp_path):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    (tmp_path / "config.json").write_text(json.dumps({"speak_port": srv.getsockname()[1]}))
    try:
        assert app.wait_relay(tmp_path, 5)
    finally:
        srv.close()
    assert not app.wait_relay(tmp_path, 0)
    assert not app.wait_relay(tmp_path / "missing", 0)


def test_installers_ship_and_start_the_app():
    ps = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "'requirements-lock', 'desktop')" in ps
    assert "'desktop\\app.py') install --home $HomeDir --no-launch" in ps and "'desktop\\app.py') launch" in ps
    pkg = (ROOT / "scripts" / "build_pkg.sh").read_text(encoding="utf-8")
    assert 'desktop/mac/build_app.sh" "$W/root/Applications"' in pkg and "BundleIsRelocatable" in pkg
    post = (ROOT / "scripts" / "macpkg" / "postinstall").read_text(encoding="utf-8")
    assert f'APP="/Applications/{APP_NAME}.app"' in post and 'open -a "$APP" --args --show' in post
    build = (ROOT / "desktop" / "mac" / "build_app.sh").read_text(encoding="utf-8")
    assert '--options runtime' in build and '"Developer ID Application"' in build
    cli = (ROOT / "bin" / f"{APP_SLUG}.py").read_text(encoding="utf-8")
    assert "desktop_app.remove(ROOT, cfg.home)" in cli


def test_cli_naming_prints_the_sources():
    r = subprocess.run([sys.executable, str(ROOT / "desktop" / "app.py"), "naming", "name"], capture_output=True,
                       text=True, check=True)
    assert r.stdout == APP_NAME
