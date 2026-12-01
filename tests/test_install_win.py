"""P6 relay/helper/install_win.py: no real sc/icacls/netsh/pip (a fake runner), dirs under tmp_path."""
import argparse
import io
import json
import re
import zipfile
from pathlib import Path

import pytest

from relay.helper import install_win as iw

ROOT = Path(__file__).resolve().parent.parent


class Run:
    def __init__(self, icacls_out=""):
        self.argv, self.icacls_out = [], icacls_out

    def run(self, argv, check=True):
        self.argv.append([str(a) for a in argv])
        if argv[0] == "sc.exe" and argv[1] == "query":
            return 1060, "does not exist"
        if argv[0] == "icacls" and len(argv) == 2:
            return 0, self.icacls_out
        return 0, ""

    def has(self, *words):
        return [a for a in self.argv if all(w in a for w in words)]


def _env(tmp_path, monkeypatch):
    from relay import helper_api  # review T3: the known folders, never the env vars
    monkeypatch.setattr(helper_api, "_win_folders", lambda: (str(tmp_path / "PF"), str(tmp_path / "PD")))


def _zip(path, name, data=b"x"):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(name, data)
    return path


def test_service_sid_matches_sc_showsid():
    # verified on this PC 2026-11-26: `sc showsid HandbyHelper` / `... HandbyHelperTest`
    assert iw.service_sid("HandbyHelper") == "S-1-5-80-3939045293-3561462296-1894497865-2228095622-3935898173"
    assert iw.service_sid("HandbyHelperTest") == "S-1-5-80-2667602245-2997648024-968968888-115537441-4252259660"


def test_test_layout_never_touches_the_real_names(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    real, test = iw.Layout.make(), iw.Layout.make(test=True)
    assert real.name == "HandbyHelper" and test.name == "HandbyHelperTest"
    assert {real.code, real.data, real.backup, real.addr}.isdisjoint({test.code, test.data, test.backup, test.addr})
    assert test.addr.endswith("-test") and str(test.code).startswith(str(tmp_path / "PF"))


def test_pins_match_install_ps1():
    ps = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert iw.LK_ZIP_SHA in ps and iw.PY_ZIP_SHA in ps and iw.PY_ZIP in ps


def test_install_code_checks_the_copy_and_writes_a_closed_pth(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    lay = iw.Layout.make(test=True)
    py = _zip(tmp_path / iw.PY_ZIP, "python.exe")
    lk = _zip(tmp_path / "lk.zip", "livekit-server.exe", b"LK")
    monkeypatch.setattr(iw, "PY_ZIP_SHA", iw.sha256(py))
    monkeypatch.setattr(iw, "LK_ZIP_SHA", iw.sha256(lk))
    r = Run()
    iw.install_code(lay, ROOT, py, lk, r)
    pth = (lay.code / "python" / iw.PTH).read_text(encoding="ascii").split()
    assert pth == ["python313.zip", ".", "..\\app", "..\\site"]  # no `import site`, nothing from the user
    assert (lay.code / "app" / "relay" / "helper_api.py").exists() and (lay.code / "app" / "relay" / "naming.py").exists()
    assert (lay.code / "app" / "relay" / "helper" / "install_win.py").exists()  # review S6: remove/rollback
    assert (lay.code / "app" / "relay" / "helper" / "migrate.py").exists()  # run this installed, admin-only copy
    assert lay.livekit.read_bytes() == b"LK" and not (lay.code / "dl").exists()
    pip = r.has("pip", "--require-hashes")[0]
    assert "--only-binary=:all:" in pip and pip[pip.index("--target") + 1] == str(lay.code / "site")
    assert pip[-1].endswith("helper_win_amd64.txt")
    reset = r.has("icacls", str(lay.code / "site"), "/reset", "/T")  # pip's moved files keep the admin TEMP ACL
    assert reset and r.argv.index(reset[0]) == r.argv.index(pip) + 1
    monkeypatch.setattr(iw, "PY_ZIP_SHA", "0" * 64)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        iw.install_code(lay, ROOT, py, lk, r)


def test_data_dir_locked_while_empty_and_squat_refused(tmp_path):
    d = tmp_path / "data"
    r = Run()
    grants = {iw.SYSTEM: iw.SYSTEM_NAME, "*S-1-5-80-1": r"NT SERVICE\HandbyHelper"}
    iw.lock_empty_dir(d, grants, r)
    lock = r.has("icacls", "/inheritance:r")[0]
    assert lock[1] == str(d) and "/T" not in lock and set(lock[4:]) == {f"{g}:(OI)(CI)F" for g in grants}
    assert not any(d.iterdir())
    good = f"{d} NT AUTHORITY\\SYSTEM:(OI)(CI)(F)\n    NT SERVICE\\HandbyHelper:(OI)(CI)(F)\n\nSuccessfully processed 1 files"
    iw.lock_empty_dir(d, grants, Run(good))  # a reinstall: our own ACL is fine

    class Locked(Run):  # what the elevated admin really sees once our own lock is on (owner SYSTEM, no Admins ACE):
        def run(self, argv, check=True):  # no READ_CONTROL until it owns d, and never WRITE_OWNER to give it back
            out = super().run(argv, check)
            if argv[0] == "icacls" and len(argv) == 2 and not self.has("takeown"):
                return 5, f"{d}: Access is denied.\nSuccessfully processed 0 files; Failed processing 1 files"
            if argv[0] == "icacls" and "/setowner" in argv:  # the real reinstall failure (error 5)
                if check:
                    raise RuntimeError("icacls /setowner failed (5): Access is denied.")
                return 5, "Access is denied."
            return out
    lr = Locked(good)
    iw.lock_empty_dir(d, grants, lr)  # a real reinstall failed here: /setowner SYSTEM, Access is denied
    assert [x[0] for x in lr.argv] == ["takeown", "icacls"]  # take the owner, read; no give-back
    assert lr.argv[0][1:] == ["/f", str(d), "/a"]  # Administrators, never the admin's own (agent's) account; not /r
    for bad in (good + "\n    DESKTOP\\sam:(OI)(CI)(F)", good.replace("(OI)(CI)(F)\n", "(I)(OI)(CI)(F)\n", 1),
                "nothing"):
        with pytest.raises(RuntimeError, match="other permissions"):
            iw.lock_empty_dir(d, grants, Run(bad))


def test_service_created_as_virtual_account(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    lay, r = iw.Layout.make(), Run()
    iw.create_service(lay, r)
    c = r.has("sc.exe", "create")[0]
    assert c[c.index("obj=") + 1] == "NT SERVICE\\HandbyHelper" and c[c.index("start=") + 1] == "auto"
    b = c[c.index("binPath=") + 1]
    assert b.startswith('"') and b.endswith(" -E -s -m relay.helper --service")  # quoted exe: no unquoted-path hijack
    test = iw.service_argv(iw.Layout.make(test=True))
    assert test[-2:] == ["--data", str(iw.Layout.make(test=True).data)]
    assert r.has("sc.exe", "sidtype", "unrestricted") and r.has("sc.exe", "failure")


def test_firewall_rules_name_the_helper_programs():
    from relay import firewall
    from relay.config import Config, NetworkConfig
    for mode, scope in (("lan", "remoteip=localsubnet"), ("tailscale", "remoteip=100.64.0.0/10")):
        cfg = Config(home=Path("."), network=NetworkConfig(mode=mode))
        rules = firewall.helper_rule_args(cfg, r"C:\PF\py.exe", r"C:\PF\lk.exe")
        assert len(rules) == 3 and all(scope in r for r in rules)
        assert "program=C:\\PF\\py.exe" in rules[0] and "localport=8788" in rules[0]
        assert all("program=C:\\PF\\lk.exe" in r for r in rules[1:])
        assert ("profile=private" in rules[0]) == (mode == "lan")


def test_install_test_mode_runs_in_order_and_does_not_migrate(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({"network": {"mode": "lan"}}), encoding="utf-8")
    a0 = argparse.Namespace(home=str(home), test=True, source=str(ROOT))
    with pytest.raises(RuntimeError, match="no network host"):  # host.json host "" -> cert/bind crash in the service
        iw.install(a0, Run(), None)
    (home / "config.json").write_text(json.dumps({"network": {"mode": "lan", "host": "192.0.2.5"}}), encoding="utf-8")
    (home / "devices.json").write_text("{}", encoding="utf-8")
    py = _zip(tmp_path / iw.PY_ZIP, "python.exe")
    lk = _zip(tmp_path / "lk.zip", "livekit-server.exe")
    monkeypatch.setattr(iw, "PY_ZIP_SHA", iw.sha256(py))
    monkeypatch.setattr(iw, "LK_ZIP_SHA", iw.sha256(lk))
    from relay import firewall
    fw = []
    monkeypatch.setattr(firewall, "_netsh", lambda *a: fw.append(a) or 0)

    class Client:
        calls = []

        def call(self, m, a=None):
            self.calls.append(m)
            return {"api": 1}
    a = argparse.Namespace(home=str(home), source=str(ROOT), python_zip=str(py), livekit_zip=str(lk), test=True,
                           owner_sid="S-1-5-21-1", offline_wheels=None)
    r = Run()
    out = iw.install(a, r, Client())
    order = [" ".join(x[:2]) for x in r.argv if x[0] == "sc.exe" and x[1] in ("create", "start")]
    assert order == ["sc.exe create", "sc.exe start"]
    i_create = r.argv.index(r.has("sc.exe", "create")[0])
    i_lock = r.argv.index(r.has("icacls", "/inheritance:r", str(tmp_path / "PD" / "Handby" / "helper-test"))[0])
    assert i_create < i_lock  # the service SID must exist before the ACL names it
    host = json.loads((iw.Layout.make(True).code / "host.json").read_text(encoding="utf-8"))
    assert host["token_port"] == 39787 and host["owner"] == "S-1-5-21-1" and host["addr"].endswith("-test")
    assert out["migrated"] is False and Client.calls == ["hello"] and (home / "devices.json").exists()
    assert any("Handby-Helper-TCP" in " ".join(x) for x in fw)


def test_installers_wire_the_helper_step():
    ps = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "relay\helper\install_win.py" in ps and "-Verb RunAs" in ps and "--owner-sid $sid" in ps
    assert "migrate-user" in ps and "safety helper not installed" in ps and "-not $helper" in ps
    post = (ROOT / "scripts" / "macpkg" / "postinstall").read_text(encoding="utf-8")
    assert '"$FPY" -I "$SRC/relay/helper/install_mac.py"' in post and "migrate-user" in post
    assert 'rm -rf "$SRC"' in post and 'rm -rf "/Library/Application Support/Handby"\n' not in post
    assert "opt/homebrew/bin /usr/local/bin; do" not in post  # Homebrew Python is never the helper's
    assert '-L "$UHOME/.handby"' in (ROOT / "scripts" / "macpkg" / "preinstall").read_text(encoding="utf-8")


def test_helper_locks_are_a_subset_of_the_main_locks():
    for t in ("win_amd64", "macos_arm64"):
        main = (ROOT / "requirements-lock" / f"{t}.txt").read_text(encoding="utf-8")
        helper = (ROOT / "requirements-lock" / f"helper_{t}.txt").read_text(encoding="utf-8")
        pins = re.findall(r"^([a-z0-9_.-]+==\S+) \\\s+--hash=sha256:([0-9a-f]{64})", helper, re.M)
        want = {"cffi==2.1.1", "cryptography==50.0.2", "pycparser==3.12", "qrcode==8.2"}
        if t == "win_amd64":
            want.add("colorama==0.4.6")  # qrcode's Windows-only dependency
        # every entry must match: a malformed line used to be skipped here silently
        assert {p for p, _ in pins} == want and helper.count("--hash=") == len(pins), t
        for p, h in pins:
            assert re.search(rf"^{re.escape(p)} \\\s+--hash=sha256:{h}", main, re.M), (t, p)


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="winsvc is Windows-only")
def test_service_entry_finds_host_json_in_the_installed_app_layout(tmp_path):
    """Installed layout is <code>/app/relay/..., host.json in <code>. The service entry once read <code>/app/host.json,
    crashed before StartServiceCtrlDispatcher, and the SCM timed out (7009). Run it outside the SCM: it must get as
    far as the dispatcher (error 1063 -> exit 1, logged), not die on a missing host.json."""
    import shutil
    import subprocess
    import sys
    code, data = tmp_path / "code", tmp_path / "data"
    shutil.copytree(Path(iw.__file__).resolve().parents[1], code / "app" / "relay",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (code / "host.json").write_text(json.dumps({"service_name": "HandbyHelperProbe"}), encoding="utf-8")
    data.mkdir()
    r = subprocess.run([sys.executable, "-E", "-s", "-m", "relay.helper", "--service", "--data", str(data)],
                       cwd=code / "app", capture_output=True, text=True, timeout=60)
    assert "host.json" not in r.stderr, r.stderr
    assert r.returncode == 1, r.stderr
    assert "not started by the service manager (error 1063)" in (data / "helper.log").read_text(encoding="utf-8")


@pytest.mark.parametrize("opt_in", [False, True])
def test_admin_install_service_is_opt_in_and_locked(tmp_path, monkeypatch, opt_in):
    """O-0170 option 2: LocalSystem install service only with --admin-install; fixed binPath args; SYSTEM+Admins dir."""
    _env(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({"network": {"mode": "lan", "host": "192.0.2.5"}}), encoding="utf-8")
    py = _zip(tmp_path / iw.PY_ZIP, "python.exe")
    lk = _zip(tmp_path / "lk.zip", "livekit-server.exe")
    monkeypatch.setattr(iw, "PY_ZIP_SHA", iw.sha256(py))
    monkeypatch.setattr(iw, "LK_ZIP_SHA", iw.sha256(lk))
    from relay import firewall
    monkeypatch.setattr(firewall, "_netsh", lambda *a: 0)

    devs = [{"device_id": "d1", "confirmed": True, "has_key": True, "key_migrated": False, "key_sha256": "ab" * 32},
            {"device_id": "d2", "confirmed": False, "has_key": True, "key_migrated": False, "key_sha256": "cd" * 32}]

    class Client:
        def call(self, m, a=None):
            return {"devices": devs} if m == "status" else {"api": 1}
    a = argparse.Namespace(home=str(home), source=str(ROOT), python_zip=str(py), livekit_zip=str(lk), test=True,
                           owner_sid="S-1-5-21-1", offline_wheels=None, admin_install=opt_in)
    r, out = Run(), []
    iw.install(a, r, Client())
    lay = iw.Layout.make(True)
    assert lay.inst_name == "HandbyInstallerTest" and lay.inst_data.name == "installer-test"
    host = json.loads((lay.code / "host.json").read_text(encoding="utf-8"))
    made = r.has("sc.exe", "create", "HandbyInstallerTest")
    if not opt_in:
        assert not made and "install_addr" not in host
        assert r.has("sc.exe", "delete", "HandbyInstallerTest")  # run again without it = admin installs off
        return
    argv = made[0]
    assert argv[argv.index("obj=") + 1] == "LocalSystem"
    bp = argv[argv.index("binPath=") + 1]
    for part in ("relay.helper.installsvc", "--service", str(lay.inst_data), str(lay.data / "state.json"),
                 iw.service_sid(lay.name), lay.inst_addr):
        assert part in bp
    lock = r.has("icacls", "/inheritance:r", str(lay.inst_data))[0]
    assert set(lock[4:]) == {f"{iw.SYSTEM}:(OI)(CI)F", f"{iw.ADMINS}:(OI)(CI)F"}  # never the user or the helper
    assert host["install_addr"] == lay.inst_addr and host["install_data"] == str(lay.inst_data)
    assert not (lay.inst_data / "phones.json").exists()  # D1: it pins no phone at all, even a confirmed one
    starts = [x[2] for x in r.argv if x[:2] == ["sc.exe", "start"]]
    assert starts == ["HandbyInstallerTest", lay.name]
    r2 = Run()
    iw.remove(argparse.Namespace(test=True, purge=False, home=None), r2)
    assert r2.has("sc.exe", "delete", "HandbyInstallerTest")


def test_d1_admin_install_never_pins_a_phone_and_says_to_pair(tmp_path, monkeypatch, capsys):
    """D1 (owner decision, 0.1.8): --admin-install pins NO phones (the helper's list is not trusted, and no listing to say yes
    to); only `handby admin pair` enrolls, one confirmed phone. The typed-yes listing path is gone."""
    from relay.helper import elevate
    assert not hasattr(iw, "confirm_pins") and not hasattr(elevate, "pin_phones")
    monkeypatch.setattr(iw, "install", lambda a: {"mode": {}, "migrated": False})
    assert iw.main(["--owner-sid", "S-1-5-21-1", "--home", str(tmp_path), "--source", "s", "--python-zip", "p",
                    "--livekit-zip", "l", "--admin-install"]) == 0
    assert "handby admin pair" in capsys.readouterr().out


def test_a2_install_service_dir_is_always_made_new(tmp_path):
    """O-0186 A2: a dir made first (a planted dl/X.msi) is moved aside and deleted, never reused; spent ids carry."""
    d = tmp_path / "installer"
    (d / "dl").mkdir(parents=True)
    (d / "dl" / "Demo.Tool.msi").write_bytes(b"planted")
    (d / "phones.json").write_text('{"agent-dev": "00"}')
    (d / "used.json").write_text('["a1", 5]')
    (d / "audit.jsonl").write_text('{"event": "installed"}\n')
    target = tmp_path / "outside"
    target.mkdir()
    (target / "keep.txt").write_text("x")
    import subprocess
    if subprocess.run(["cmd", "/c", "mklink", "/J", str(d / "j"), str(target)], capture_output=True).returncode:
        pytest.skip("no junctions")
    r = Run()
    grants = {iw.SYSTEM: iw.SYSTEM_NAME, iw.ADMINS: r"BUILTIN\Administrators"}
    iw.fresh_dir(d, grants, r)
    assert sorted(x.name for x in d.iterdir()) == ["audit.jsonl", "used.json"]
    assert json.loads((d / "used.json").read_text()) == ["a1"]
    lines = [json.loads(x) for x in (d / "audit.jsonl").read_text().splitlines()]
    assert lines[0] == {"event": "installed"} and lines[-1]["event"] == "reinstalled"  # hb-review-2 B2: it stays
    assert (target / "keep.txt").exists() and not list(tmp_path.glob("installer.old-*"))  # never through the junction
    assert r.argv[0][0] == "takeown" and r.has("icacls", "/inheritance:r", str(d))  # old taken; NEW dir locked


def test_admin_install_is_an_opt_in_installer_switch(monkeypatch):
    ps = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "[switch]$AdminInstall" in ps and "if ($AdminInstall) { $hArgs += ' --admin-install' }" in ps
    assert ps.count("--admin-install") == 1  # only behind the switch: off by default
    seen = {}
    monkeypatch.setattr(iw, "install", lambda a: seen.setdefault("a", a) and {"migrated": False})
    argv = ["--owner-sid", "S-1-5-21-1", "--home", "h", "--source", "s", "--python-zip", "p", "--livekit-zip", "l"]
    assert iw.main(argv + ["--admin-install"]) == 0 and seen.pop("a").admin_install is True
    assert iw.main(argv) == 0 and seen.pop("a").admin_install is False


def test_a_failed_reinstall_starts_the_old_services_again(monkeypatch):
    def boom(a, run, client=None):
        run.run(["sc.exe", "stop", "x"])  # it got as far as stopping them
        raise RuntimeError("icacls /setowner failed (5)")
    monkeypatch.setattr(iw, "_install", boom)
    r = Run()
    with pytest.raises(RuntimeError, match="setowner"):
        iw.install(argparse.Namespace(test=True), r)
    lay = iw.Layout.make(True)
    assert r.argv[1:] == [["sc.exe", "start", lay.inst_name], ["sc.exe", "start", lay.name]]
    ok = Run()
    monkeypatch.setattr(iw, "_install", lambda a, run, client=None: {"migrated": False})
    assert iw.install(argparse.Namespace(test=True), ok) == {"migrated": False} and ok.argv == []
