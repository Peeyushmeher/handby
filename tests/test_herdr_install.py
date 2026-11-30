"""O-0168: relay/herdr_install.py and the Herdr steps in install.ps1 (3c) / install.sh (4c). No network, no real Herdr:
fixture archives served from file:// URLs, the signature and --version checks faked, a temp install root."""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

from relay import herdr_install as hi
from test_autostart_macos import BASH  # Git Bash, never WSL's (it hangs)

ROOT = Path(__file__).resolve().parents[1]


def _zip(entries: dict[str, bytes], links: tuple[str, ...] = ()) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, d in entries.items():
            z.writestr(n, d)
        for n in links:
            i = zipfile.ZipInfo(n)
            i.external_attr = (0o120777 << 16)
            z.writestr(i, "../../evil")
    return buf.getvalue()


def _tgz(entries: dict[str, bytes], link: tuple[str, str] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for n, d in entries.items():
            i = tarfile.TarInfo(n)
            i.size = len(d)
            t.addfile(i, io.BytesIO(d))
        if link:
            i = tarfile.TarInfo(link[0])
            i.type, i.linkname = tarfile.SYMTYPE, link[1]
            t.addfile(i)
    return buf.getvalue()


CORE = {"herdr-core.exe": b"core-exe", "conpty/conpty.dll": b"dll", "conpty/x64/OpenConsole.exe": b"oc",
        "LICENSE": b"l", "THIRD-PARTY-NOTICES/herdr-core.txt": b"n"}
APP = {"herdr-app/herdr-app.exe": b"app-exe", "herdr-app/LICENSE": b"l"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Pins pointing at local fixture files; signature + --version faked OK. Returns a helper to (re)serve archives."""
    srv, dl, root = tmp_path / "srv", tmp_path / "dl", tmp_path / "root"
    srv.mkdir()
    pins = {}

    def serve(core: bytes = _zip(CORE), app: bytes = _tgz(APP), sha: dict | None = None):
        for part, data, name in (("core", core, "c.zip"), ("app", app, "a.tar.gz")):
            (srv / name).write_bytes(data)
            pins[part] = {"version": "9.9", "name": name, "url": (srv / name).as_uri(),
                          "sha256": (sha or {}).get(part, hashlib.sha256(data).hexdigest())}
        monkeypatch.setattr(hi, "PINS", pins)

    serve()
    monkeypatch.setattr(hi, "authenticode", lambda exe: "")
    monkeypatch.setattr(hi, "core_runs", lambda exe: True)
    return serve, dl, root


def test_installs_both_parts_like_herdr(env):
    _, dl, root = env
    res = hi.run(root, dl, offline=False, test_mode=True)
    assert res["installed"] == ["core", "app"]
    core = root / "herdr-core"
    assert (core / "herdr-core.exe").read_bytes() == b"core-exe"
    assert (core / "conpty" / "conpty.dll").exists() and (core / "conpty" / "x64" / "OpenConsole.exe").exists()
    assert (core / "THIRD-PARTY-NOTICES" / "herdr-core.txt").exists()
    hc = core / "hc.exe"
    assert hc.read_bytes() == b"core-exe" and hc.stat().st_nlink == 2  # a hard link, not a copy
    assert (root / "herdr-app" / "herdr-app.exe").read_bytes() == b"app-exe"
    assert res["path"] == [str(core), str(root / "herdr-app")]
    assert res["app_exe"] == str(root / "herdr-app" / "herdr-app.exe")
    # downloads are kept (like the other pins) so a re-run or -Offline reuses them
    assert sorted(p.name for p in dl.iterdir()) == ["a.tar.gz", "c.zip"]


def test_second_run_skips_everything(env, capsys):
    _, dl, root = env
    hi.run(root, dl, False, True)
    res = hi.run(root, dl, False, True)
    assert res["installed"] == [] and res["path"] == []
    assert "already installed" in capsys.readouterr().out


def test_each_part_is_checked_on_its_own(env):
    _, dl, root = env
    (root / "herdr-app").mkdir(parents=True)  # app there, core not
    assert hi.run(root, dl, False, True)["installed"] == ["core"]
    shutil.rmtree(root)
    (root / "herdr-core").mkdir(parents=True)
    (root / "herdr-core" / "herdr-core.exe").write_bytes(b"mine")  # core there, app not
    assert hi.run(root, dl, False, True)["installed"] == ["app"]
    assert (root / "herdr-core" / "herdr-core.exe").read_bytes() == b"mine"  # never replaced


def test_existing_hc_command_means_no_link(env, monkeypatch):
    _, dl, root = env
    monkeypatch.setattr(hi.shutil, "which", lambda n: "C:/elsewhere/hc.exe" if n == "hc" else None)
    hi.run(root, dl, False, test_mode=False)
    assert not (root / "herdr-core" / "hc.exe").exists()


def test_core_on_path_is_left_alone_outside_test_mode(env, monkeypatch):
    _, dl, root = env
    monkeypatch.setattr(hi.shutil, "which", lambda n: "C:/x/" + n)
    assert hi.run(root, dl, False, test_mode=False)["installed"] == ["app"]
    # test mode never looks at PATH (so the live Herdr on this PC can't change what a test does)
    shutil.rmtree(root)
    assert hi.run(root, dl, False, test_mode=True)["installed"] == ["core", "app"]


def test_sha_mismatch_deletes_the_download_and_installs_nothing(env):
    serve, dl, root = env
    serve(sha={"app": "0" * 64})
    with pytest.raises(hi.Refused, match="SHA-256 mismatch"):
        hi.run(root, dl, False, True)
    assert not (dl / "a.tar.gz").exists()
    assert not root.exists()  # core passed its checks, but nothing is placed until everything has


def test_a_kept_bad_download_is_not_deleted_if_we_did_not_fetch_it(env):
    serve, dl, root = env
    dl.mkdir()
    (dl / "c.zip").write_bytes(b"someone else's file")
    with pytest.raises(hi.Refused, match="SHA-256 mismatch"):
        hi.run(root, dl, False, True)
    assert (dl / "c.zip").exists()


def test_offline_without_the_file(env):
    _, dl, root = env
    with pytest.raises(hi.Refused, match="offline"):
        hi.run(root, dl, offline=True, test_mode=True)


def test_offline_with_the_files(env):
    _, dl, root = env
    hi.run(root / "first", dl, False, True)  # fills dl
    assert hi.run(root, dl, offline=True, test_mode=True)["installed"] == ["core", "app"]


@pytest.mark.parametrize("bad", ["../evil.txt", "/abs.txt", "C:/win.txt", "a/../../evil.txt", "..\\evil.txt"])
def test_traversal_and_absolute_entries_refused(env, bad):
    serve, dl, root = env
    serve(core=_zip({**CORE, bad: b"x"}))
    with pytest.raises(hi.Refused, match="unsafe path"):
        hi.run(root, dl, False, True)
    assert not root.exists()


def test_links_refused_in_zip_and_tar(env, tmp_path):
    serve, dl, root = env
    serve(core=_zip(CORE, links=("conpty/link.dll",)))
    with pytest.raises(hi.Refused, match="link"):
        hi.run(root, dl, False, True)
    serve(app=_tgz(APP, link=("herdr-app/out", "../../../../outside")))  # a link pointing out of the folder
    (root / "herdr-core").mkdir(parents=True)
    (root / "herdr-core" / "herdr-core.exe").write_bytes(b"x")
    with pytest.raises(hi.Refused, match="link"):
        hi.run(root, dl, False, True)
    assert not (root / "herdr-app").exists()


def test_incomplete_downloads_refused(env):
    serve, dl, root = env
    serve(core=_zip({"herdr-core.exe": b"x"}))  # no conpty.dll
    with pytest.raises(hi.Refused, match="no complete herdr-core"):
        hi.run(root, dl, False, True)
    serve(app=_tgz({"herdr-app/LICENSE": b"l"}))
    (root / "herdr-core").mkdir(parents=True)
    (root / "herdr-core" / "herdr-core.exe").write_bytes(b"x")
    with pytest.raises(hi.Refused, match="no complete Herdr app"):
        hi.run(root, dl, False, True)


def test_bad_signature_or_broken_core_refused(env, monkeypatch):
    _, dl, root = env
    monkeypatch.setattr(hi, "authenticode", lambda exe: f"{exe.name} signature is NotSigned")
    with pytest.raises(hi.Refused, match="NotSigned"):
        hi.run(root, dl, False, True)
    monkeypatch.setattr(hi, "authenticode", lambda exe: "")
    monkeypatch.setattr(hi, "core_runs", lambda exe: False)
    with pytest.raises(hi.Refused, match="does not run"):
        hi.run(root, dl, False, True)
    assert not root.exists()


def test_the_hashed_bytes_are_the_unpacked_bytes(env, monkeypatch):
    """fetch reads the file once; unpack gets those bytes, never a second read of the file."""
    _, dl, root = env
    seen = []
    real = hi.unpack
    monkeypatch.setattr(hi, "unpack", lambda name, data, dest: (seen.append(hashlib.sha256(data).hexdigest()),
                                                                real(name, data, dest))[1])
    hi.run(root, dl, False, True)
    assert seen == [hi.PINS["core"]["sha256"], hi.PINS["app"]["sha256"]]


def test_main_prints_json_or_the_manual_line(env, monkeypatch, capsys):
    _, dl, root = env
    monkeypatch.setattr(hi.sys, "platform", "win32")
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "AMD64")
    monkeypatch.delenv("PROCESSOR_ARCHITEW6432", raising=False)
    monkeypatch.setenv("HANDBY_HERDR_ROOT", str(root))
    assert hi.main(["--downloads", str(dl)]) == 0
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(last)["installed"] == ["core", "app"]
    monkeypatch.setenv("PROCESSOR_ARCHITECTURE", "ARM64")
    assert hi.main(["--downloads", str(dl)]) == 1
    out = capsys.readouterr().out
    assert "Herdr didn't install" in out and "herdr.dev/download" in out and "x64 only" in out


def test_pins_shape():
    assert set(hi.PINS) == {"core", "app"}
    for part, p in hi.PINS.items():
        assert re.fullmatch(r"[0-9a-f]{64}", p["sha256"])
        assert p["url"] == f"https://releases.herdr.dev/{part}/{p['version']}/{p['name']}"
        assert "windows-x86_64" in p["name"]


@pytest.mark.skipif(sys.platform != "win32", reason="Authenticode is Windows-only")
def test_real_authenticode_check_refuses_an_unsigned_exe(tmp_path):
    f = tmp_path / "herdr-core.exe"
    f.write_bytes(b"MZ not really an exe")
    assert hi.authenticode(f) != ""


# ---------- the installer steps: a failing Herdr step never stops the install ----------

def _block(path: Path) -> str:
    t = path.read_text(encoding="utf-8")
    m = re.search(r"# >>> herdr\n(.*?)# <<< herdr", t, re.S)
    assert m, f"no herdr block in {path.name}"
    return m.group(1)


def _run_ps1_block(tmp_path, module_src: str) -> subprocess.CompletedProcess:
    prefix = tmp_path / "prefix"
    (prefix / "relay").mkdir(parents=True)
    (prefix / "relay" / "herdr_install.py").write_text(module_src, encoding="utf-8")
    script = tmp_path / "t.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "function Say($m) { Write-Host \"==> $m\" }\n"
        "function Confirm-Step($q) { Write-Host \"ASK $q\"; return $true }\n"
        f"$NoHerdr = $false; $Offline = $false; $Prefix = '{prefix}'; $Downloads = '{tmp_path}'; $vpy = '{sys.executable}'\n"
        f"$env:HANDBY_HERDR_ROOT = '{tmp_path / 'root'}'\n"
        + _block(ROOT / "install.ps1") + "\nWrite-Host 'AFTER-HERDR'\nexit 0\n", encoding="utf-8")
    return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                          capture_output=True, text=True, timeout=120)


@pytest.mark.skipif(not shutil.which("powershell"), reason="needs Windows PowerShell")
@pytest.mark.parametrize("src", ["import sys; print('==> boom'); sys.exit(1)",
                                 "raise SystemExit('crashed')",
                                 "print('not json')"])
def test_ps1_step_failure_keeps_the_installer_going(tmp_path, src):
    r = _run_ps1_block(tmp_path, src)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "AFTER-HERDR" in r.stdout
    assert "Herdr didn't install" in r.stdout and "herdr.dev/download" in r.stdout
    assert "ASK Install Herdr (recommended)?" in r.stdout and "updates itself" in r.stdout


@pytest.mark.skipif(not shutil.which("powershell"), reason="needs Windows PowerShell")
def test_ps1_step_success_in_test_mode_touches_no_start_menu_or_path(tmp_path):
    res = {"installed": ["app"], "app_exe": "X:/nope/herdr-app.exe", "path": ["X:/nope"]}
    r = _run_ps1_block(tmp_path, f"print('==> fine'); print({json.dumps(json.dumps(res))})")
    assert r.returncode == 0 and "AFTER-HERDR" in r.stdout, r.stdout + r.stderr
    assert "Herdr is installed" in r.stdout and "didn't install" not in r.stdout


def test_ps1_has_the_switch_and_skips_when_asked():
    t = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "[switch]$NoHerdr" in t and "if (-not $NoHerdr)" in _block(ROOT / "install.ps1")
    assert t.index("# >>> herdr") < t.index("# 4. init")
    assert "HANDBY_HERDR_ROOT" in _block(ROOT / "install.ps1")  # test mode skips Start menu + PATH
    assert _block(ROOT / "install.ps1").isascii()  # Windows PowerShell 5.1 reads a BOM-less script as ANSI


@pytest.mark.skipif(not BASH, reason="needs bash")
def test_sh_step_shows_the_one_line_install_and_never_fails(tmp_path):
    script = ("set -euo pipefail\nsay() { printf '==> %s\\n' \"$*\"; }\n" + _block(ROOT / "install.sh")
              + "echo AFTER-HERDR\n")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    r = subprocess.run([BASH, "-c", script], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0 and "AFTER-HERDR" in r.stdout, r.stdout + r.stderr
    assert "curl -fsSL https://releases.herdr.dev/app/install.sh | sh" in r.stdout
    (tmp_path / "Applications" / "Herdr.app").mkdir(parents=True)  # already there: says nothing
    r = subprocess.run([BASH, "-c", script], capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0 and "releases.herdr.dev" not in r.stdout


def test_downloads_send_a_user_agent(env, monkeypatch):
    """releases.herdr.dev answers 403 to Python's default User-Agent (found on the real run, 2026-11-28)."""
    _, dl, root = env
    seen = []
    real = hi.urllib.request.urlopen
    monkeypatch.setattr(hi.urllib.request, "urlopen", lambda req, timeout: (seen.append(req), real(req, timeout=timeout))[1])
    hi.run(root, dl, False, True)
    assert seen and all(r.get_header("User-agent") == "handby-installer" for r in seen)


def _run_real_block(tmp_path, res: dict, nopath: bool, env_lines: str = "") -> str:
    """The real herdr block in REAL mode (no HANDBY_HERDR_ROOT). The raw user PATH is snapshotted and put back
    if anything changed (prints PATH-CHANGED), so nothing is left behind even when a test fails."""
    prefix = tmp_path / "prefix"
    (prefix / "relay").mkdir(parents=True)
    (prefix / "relay" / "herdr_install.py").write_text(f"print({json.dumps(json.dumps(res))})", encoding="utf-8")
    script = tmp_path / "t.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "function Say($m) { Write-Host \"==> $m\" }\n"
        "function Confirm-Step($q) { return $true }\n"
        f"$NoHerdr = $false; $NoPath = ${str(nopath).lower()}; $Offline = $false; $Prefix = '{prefix}'; "
        f"$Downloads = '{tmp_path}'; $vpy = '{sys.executable}'\n"
        "Remove-Item Env:HANDBY_HERDR_ROOT -ErrorAction SilentlyContinue\n" + env_lines +
        "$k = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment', $true)\n"
        "$had = $k.GetValueNames() -contains 'Path'\n"
        "$raw = [string]$k.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)\n"
        "$kind = if ($had) { $k.GetValueKind('Path') } else { $null }\n"
        "try {\n" + _block(ROOT / "install.ps1") + "\n} finally {\n"
        "  $now = [string]$k.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)\n"
        "  if ($now -ne $raw) { Write-Host 'PATH-CHANGED'; if ($had) { $k.SetValue('Path', $raw, $kind) } else { $k.DeleteValue('Path') } }\n"
        "  $k.Close()\n}\n"
        f"if (($env:Path -split ';') -contains '{res['path'][0]}') {{ Write-Host 'PROC-PATH-CHANGED' }}\n"
        "Write-Host 'AFTER-HERDR'\nexit 0\n", encoding="utf-8")
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                       capture_output=True, text=True, timeout=120)
    assert "AFTER-HERDR" in r.stdout, r.stdout + r.stderr
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
        try:
            assert res["path"][0] not in winreg.QueryValueEx(k, "Path")[0]  # put back
        except FileNotFoundError:
            pass
    return r.stdout


@pytest.mark.skipif(not shutil.which("powershell"), reason="needs Windows PowerShell")
def test_ps1_step_respects_nopath(tmp_path):
    """hb-merge finding: with -NoPath the Herdr step must not touch the user PATH (real mode, not test mode)."""
    out = _run_real_block(tmp_path, {"installed": [], "path": ["X:\handby-nopath-test"]}, nopath=True)
    assert "PATH-CHANGED" not in out and "PROC-PATH-CHANGED" not in out, out


@pytest.mark.skipif(not shutil.which("powershell"), reason="needs Windows PowerShell")
def test_ps1_start_menu_failure_still_adds_path_and_says_installed(tmp_path):
    """hb-win-test: a failing Start menu line (no Programs folder when USERPROFILE is elsewhere) skipped the PATH
    step and said "Herdr didn't install" although it was. The shortcut has its own try now."""
    res = {"installed": ["app", "core"], "app_exe": "X:/nope/herdr-app.exe", "path": ["X:\handby-lnk-test"]}
    out = _run_real_block(tmp_path, res, nopath=False, env_lines=f"$env:USERPROFILE = '{tmp_path / 'nobody'}'\n")
    assert "didn't install" not in out, out
    assert "PATH-CHANGED" in out and "Herdr is installed" in out and "Start menu" in out, out
