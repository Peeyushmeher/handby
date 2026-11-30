"""Task 30: the macOS parts (launchd autostart, app-firewall note, caffeinate, doctor, install.sh).

Runs on Windows too: launchctl / socketfilterfw / caffeinate are never run for real here. Every call
goes through a module's `_run`/`_out`/Popen, which the tests replace. On a Mac, `plutil -lint` checks
the generated plist. The real launchd + install run is tests/e2e_install_macos.py (Codemagic).
"""
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from relay import autostart, firewall
from relay.config import Config, NetworkConfig
from relay.naming import APP_NAME, APP_SLUG

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bin"))
import handby as cli  # noqa: E402


def cfg(tmp_path, mode="lan") -> Config:
    return Config(home=tmp_path / "José home", network=NetworkConfig(mode, "192.168.1.5"),
                  livekit_port=17880, speak_port=18787, token_port=18788)


@pytest.fixture
def mac(monkeypatch, tmp_path):
    """Pretend to be a Mac: every launchctl/socketfilterfw call is logged, none is run."""
    log, out = [], {}

    def run(argv):
        log.append([str(a) for a in argv])
        return out.get("rc", 0)

    def text(argv):
        log.append([str(a) for a in argv])
        return next((v for k, v in out.items() if k != "rc" and k in argv), "")

    monkeypatch.setattr(autostart, "MAC", True)
    monkeypatch.setattr(autostart, "_run", run)
    monkeypatch.setattr(autostart, "_uid", lambda: 501)
    monkeypatch.setattr(autostart, "LAUNCH_AGENTS", tmp_path / "Library" / "LaunchAgents")
    monkeypatch.setattr(firewall, "MAC", True)
    monkeypatch.setattr(firewall, "_run", run)
    monkeypatch.setattr(firewall, "_out", text)
    return log, out


# ---------- launchd ----------

def test_plist_runs_the_shim_in_foreground_at_login(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", os.pathsep.join(["/opt/homebrew/bin", "/usr/bin"]))
    c = cfg(tmp_path)
    p = plistlib.loads(autostart.plist_bytes(c))
    assert p["Label"] == autostart.LABEL and APP_SLUG in p["Label"]
    # launchd owns the process: `up --foreground`, never the detaching `up`
    assert p["ProgramArguments"] == [str(c.home / "bin" / APP_SLUG), "up", "--foreground"]
    assert p["RunAtLoad"] is True
    assert p["KeepAlive"] == {"SuccessfulExit": False}  # `up` exits 0 when already up: no restart loop
    assert p["StandardOutPath"] == p["StandardErrorPath"] == str(c.home / "up.log")
    # launchd's PATH is /usr/bin:/bin:...; the agent CLI (npm, Homebrew) must still be found
    first = str(c.home / "bin") + ":"  # (a Windows test path holds "C:", so no plain split)
    assert p["EnvironmentVariables"]["PATH"].startswith(first)
    path = p["EnvironmentVariables"]["PATH"][len(first):].split(":")
    assert "/opt/homebrew/bin" in path and "/usr/local/bin" in path and "/usr/bin" in path
    assert len(path) == len(set(path))


@pytest.mark.skipif(not shutil.which("plutil"), reason="plutil is macOS-only")
def test_plist_lints(tmp_path):
    f = tmp_path / "a.plist"
    f.write_bytes(autostart.plist_bytes(cfg(tmp_path)))
    assert subprocess.run(["plutil", "-lint", str(f)]).returncode == 0


def test_mac_install_writes_plist_and_bootstraps(mac, tmp_path):
    log, _ = mac
    c = cfg(tmp_path)
    autostart.install(c)
    f = autostart.LAUNCH_AGENTS / f"{autostart.LABEL}.plist"
    assert plistlib.loads(f.read_bytes())["Label"] == autostart.LABEL
    assert log[0] == ["launchctl", "bootout", f"gui/501/{autostart.LABEL}"]  # old copy first
    assert log[1] == ["launchctl", "bootstrap", "gui/501", str(f)]
    assert not any("schtasks" in a for c_ in log for a in c_)


def test_mac_install_retries_bootstrap_while_the_old_job_exits(mac, tmp_path, monkeypatch):
    """O-0076: on a real upgrade, bootstrap right after bootout returned 5 until the old job was gone."""
    log, _ = mac
    rcs = iter([1, 5, 5, 0])  # bootout, then two failed bootstraps, then success
    monkeypatch.setattr(autostart, "_run", lambda argv: log.append([str(a) for a in argv]) or next(rcs))
    monkeypatch.setattr(autostart.time, "sleep", lambda s: None)
    autostart.install(cfg(tmp_path))
    assert [c[1] for c in log] == ["bootout", "bootstrap", "bootstrap", "bootstrap"]


def test_mac_install_raises_when_bootstrap_fails(mac, tmp_path, monkeypatch):
    log, out = mac
    out["rc"] = 5
    monkeypatch.setattr(autostart.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="launchctl"):
        autostart.install(cfg(tmp_path))


def test_mac_remove_and_status(mac, tmp_path):
    log, out = mac
    autostart.install(cfg(tmp_path))
    f = autostart.LAUNCH_AGENTS / f"{autostart.LABEL}.plist"
    assert autostart.status() is True
    assert log[-1] == ["launchctl", "print", f"gui/501/{autostart.LABEL}"]
    autostart.remove()
    assert not f.exists()
    assert ["launchctl", "bootout", f"gui/501/{autostart.LABEL}"] in log
    out["rc"] = 113  # launchctl print: no such service
    assert autostart.status() is False


# ---------- app firewall (pf is never touched) ----------

FW = "/usr/libexec/ApplicationFirewall/socketfilterfw"


def test_mac_firewall_off_is_ok(mac, tmp_path):
    _, out = mac
    out["--getglobalstate"] = "Firewall is disabled. (State = 0)"
    good, msg = firewall.mac_status(cfg(tmp_path))
    assert good and "off" in msg


def test_mac_firewall_block_all_is_flagged(mac, tmp_path):
    _, out = mac
    out["--getglobalstate"] = "Firewall is enabled. (State = 1)"
    out["--getblockall"] = "Firewall has block all state set to enabled."
    good, msg = firewall.mac_status(cfg(tmp_path))
    assert not good and "Block all incoming" in msg


def test_mac_firewall_on_needs_both_apps_permitted(mac, tmp_path):
    _, out = mac
    out["--getglobalstate"] = "Firewall is enabled. (State = 1)"
    out["--getblockall"] = "Firewall has block all state set to disabled."
    out["--getappblocked"] = "The application is blocked"
    good, msg = firewall.mac_status(cfg(tmp_path))
    assert not good and "installer" in msg
    out["--getappblocked"] = "Incoming connection to the application is permitted"
    assert firewall.mac_status(cfg(tmp_path))[0]


def test_mac_add_rules_unblocks_livekit_and_python_only(mac, tmp_path):
    log, out = mac
    out["--getglobalstate"] = "Firewall is enabled. (State = 1)"
    firewall.add_rules(cfg(tmp_path))
    adds = [c for c in log if "--add" in c or "--unblockapp" in c]
    apps = {c[-1] for c in adds}
    assert str(firewall.ROOT / "bin" / "livekit-server") in apps
    assert os.path.realpath(sys.executable) in apps
    assert all(c[0] == FW for c in adds)
    assert not any("netsh" in a or "pfctl" in a for c in log for a in c)


def test_mac_add_rules_nothing_when_firewall_off(mac, tmp_path):
    log, out = mac
    out["--getglobalstate"] = "Firewall is disabled. (State = 0)"
    firewall.add_rules(cfg(tmp_path))
    assert not [c for c in log if "--add" in c]


# ---------- caffeinate while a phone is connected ----------

class FakeProc:
    def __init__(self, argv):
        self.argv, self.done = argv, False

    def poll(self):
        return 0 if self.done else None

    def terminate(self):
        self.done = True


def test_keep_awake_only_while_phone_connected(monkeypatch):
    import relay.main as m
    spawned = []
    monkeypatch.setattr(m.subprocess, "Popen", lambda argv, **kw: spawned.append(FakeProc(argv)) or spawned[-1])
    k = m.KeepAwake(on=True)
    k.set(True)
    k.set(True)  # a reconnect re-announces the phone: still one caffeinate
    assert len(spawned) == 1
    assert spawned[0].argv == ["caffeinate", "-i", "-w", str(os.getpid())]  # dies with the relay
    k.set(False)
    assert spawned[0].done
    k.set(False)
    k.set(True)
    assert len(spawned) == 2


def test_keep_awake_off_elsewhere(monkeypatch):
    import relay.main as m
    monkeypatch.setattr(m.subprocess, "Popen", lambda *a, **k: pytest.fail("ran caffeinate"))
    m.KeepAwake(on=False).set(True)
    assert m.KeepAwake().on is (sys.platform == "darwin")


# ---------- doctor on a Mac ----------

@pytest.mark.parametrize("machine,ver,bad", [
    ("arm64", "15.1", None), ("arm64", "26.0", None),
    ("x86_64", "15.1", "Apple Silicon"), ("arm64", "14.6", "macOS 15"), ("arm64", "", "macOS 15")])
def test_mac_platform_issue(machine, ver, bad):
    got = cli.mac_platform_issue(machine, ver)
    assert (got is None) if bad is None else (bad in got)


def test_certs_issue(tmp_path):
    pem = tmp_path / "cert.pem"
    pem.write_text("x")
    assert cli.certs_issue(str(pem), None, {}) is None
    msg = cli.certs_issue(str(tmp_path / "none.pem"), None, {})
    assert "Install Certificates" in msg
    assert cli.certs_issue(str(tmp_path / "none.pem"), None, {"SSL_CERT_FILE": str(pem)}) is None


def test_tailscale_exe_finds_the_mac_app(monkeypatch, tmp_path):
    app = tmp_path / "Tailscale"
    app.write_text("")
    monkeypatch.setattr(cli.shutil, "which", lambda n: None)
    monkeypatch.setattr(cli, "TAILSCALE_APP", app)
    assert cli.tailscale_exe() == str(app)
    monkeypatch.setattr(cli.shutil, "which", lambda n: "/usr/local/bin/tailscale")
    assert cli.tailscale_exe() == "/usr/local/bin/tailscale"


def test_add_to_path_writes_zprofile_once(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "WIN", False)
    monkeypatch.setattr(cli.Path, "home", lambda: tmp_path)
    d = tmp_path / "José home" / "bin"
    cli.add_to_user_path(d)
    cli.add_to_user_path(d)
    text = (tmp_path / ".zprofile").read_text(encoding="utf-8")
    assert text.count(str(d)) == 1 and f'export PATH="{d}:$PATH"' in text


def test_doctor_on_mac_reports_platform_certs_firewall(tmp_path, monkeypatch, capsys):
    home = tmp_path / "h"
    monkeypatch.setenv("BV_HOME", str(home))
    monkeypatch.delenv("BV_CONFIG", raising=False)
    assert cli.main(["init", "--non-interactive", "--home", str(home), "--agent", "custom",
                     "--agent-cmd", '["python","a.py"]', "--network", "lan", "--host", "127.0.0.1",
                     "--ports", "17880,17881,17882"]) == 0
    monkeypatch.setattr(cli, "MAC", True)
    monkeypatch.setattr(cli, "mac_platform_issue", lambda m, v: "needs Apple Silicon")
    monkeypatch.setattr(cli, "certs_issue", lambda *a: "run Install Certificates.command")
    monkeypatch.setattr(firewall, "mac_status", lambda c: (False, "macOS Firewall blocks it"))
    monkeypatch.setattr(firewall, "rules_present", lambda c: pytest.fail("Windows check on a Mac"))
    capsys.readouterr()
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert "FIX: needs Apple Silicon" in out
    assert "FIX: run Install Certificates.command" in out
    assert "FIX: macOS Firewall blocks it" in out


# ---------- install.sh (static: there is no Mac here; Codemagic runs it) ----------

SH = ROOT / "install.sh"


def _bash():  # Git Bash on Windows; never WSL's system32 bash (it may hang or have no distro)
    for p in (shutil.which("bash"), r"C:\Program Files\Git\bin\bash.exe"):
        if p and Path(p).exists() and not re.search(r"system32|windowsapps", p, re.I):
            return p
    return None


BASH = _bash()
PS1 = ROOT / "install.ps1"


def _sha(text: str, name: str) -> str:
    m = re.search(re.escape(name) + r"(?:[^\n]*?\n){0,2}?[^\n]*?([0-9a-f]{64})", text)
    assert m, f"no pin for {name}"
    return m.group(1)


def test_install_sh_pins_match_install_ps1():
    sh, ps1 = SH.read_text(encoding="utf-8"), PS1.read_text(encoding="utf-8")
    for f in ("kokoro-v1.0.onnx", "voices-v1.0.bin"):
        assert _sha(sh, f) == _sha(ps1, f)
    lk_ver = re.search(r"livekit_(\d+\.\d+\.\d+)_windows", ps1).group(1)
    assert f"livekit-{lk_ver}.arm64_sequoia.bottle.tar.gz" in sh  # the SAME livekit-server version
    # sourced: formulae.brew.sh livekit 1.13.11 bottle digest; verified against a download 2026-11-20
    assert "1268330c7264fcc1626f673f5abb8cb1a1691344ac171f1941014c45fe4da214" in sh
    # sourced: python.org API sha256_sum; verified against a download 2026-11-20
    assert "3053592af66128269efab37fe7851a4894920b27c442aeec99ce4d34d17c07e3" in sh


def test_install_sh_names_match_naming():
    sh = SH.read_text(encoding="utf-8")
    assert f"APP_NAME='{APP_NAME}'" in sh and f"APP_SLUG='{APP_SLUG}'" in sh


def test_install_sh_asks_before_installing_and_never_uses_pf():
    sh = SH.read_text(encoding="utf-8")
    # every system change (brew/python.org Python, sudo firewall) sits behind confirm
    lines = sh.splitlines()
    for i, line in enumerate(lines):
        if not line.strip().startswith("#") and re.search(r"\bbrew install\b|\binstaller -pkg\b|\bsudo\b", line):
            assert any("confirm " in x for x in lines[max(0, i - 4):i + 1]), line
    assert "pfctl" not in sh
    assert "0.0.0.0" not in sh
    assert "bash 3.2" in sh  # macOS /bin/bash; no bash-4 features


def test_install_sh_has_unix_line_endings():
    assert b"\r\n" not in SH.read_bytes()


@pytest.mark.skipif(not BASH, reason="no bash")
def test_install_sh_parses():
    r = subprocess.run([BASH, "-n", str(SH)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(not shutil.which("shellcheck"), reason="shellcheck not installed")
def test_install_sh_shellcheck():
    r = subprocess.run(["shellcheck", "-s", "bash", str(SH)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


@pytest.mark.skipif(not BASH, reason="no bash")
def test_install_sh_refuses_off_mac():
    r = subprocess.run([BASH, str(SH), "--yes"], capture_output=True, text=True,
                       env={**os.environ, "HANDBY_UNAME": "Linux"})
    assert r.returncode != 0 and "macOS" in (r.stdout + r.stderr)
