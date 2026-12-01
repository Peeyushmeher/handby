"""P6 relay/helper/install_mac.py, run on any OS: a tmp root and a fake runner (no dscl/launchctl/chown/pip)."""
import os
import argparse
import io
import json
import plistlib
import tarfile
from pathlib import Path

import pytest

from relay.helper import install_mac as im

ROOT = Path(__file__).resolve().parent.parent


class Run:
    def __init__(self, ids=""):
        self.argv, self.ids = [], ids

    def run(self, argv, check=True):
        argv = [str(a) for a in argv]
        self.argv.append(argv)
        if argv[:3] == ["dscl", ".", "-read"]:
            return 56, "no such user"
        if argv[:3] == ["dscl", ".", "-list"]:
            return 0, self.ids
        return 0, ""


def _bottle(path, data=b"LK"):
    with tarfile.open(path, "w:gz") as tf:
        info = tarfile.TarInfo(im.LK_IN_TAR)
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return path


def test_lk_pin_matches_install_sh():
    assert f"LK_SHA='{im.LK_SHA}'" in (ROOT / "install.sh").read_text(encoding="utf-8")


def test_hidden_user_gets_a_free_id_and_no_shell():
    r = Run(ids="root 0\n_www 70\nfoo 200\nbar 201\n")
    assert im.ensure_user(r) == 202
    flat = [" ".join(a) for a in r.argv]
    assert "dscl . -create /Users/_handby UserShell /usr/bin/false" in flat
    assert "dscl . -create /Users/_handby IsHidden 1" in flat and "dscl . -create /Groups/_handby PrimaryGroupID 202" in flat
    with pytest.raises(RuntimeError):
        im.free_id(set(im.ID_RANGE))


def test_plist_runs_framework_python_as_handby():
    d = im.plist_dict(im.Layout())
    assert d["UserName"] == d["GroupName"] == "_handby" and d["KeepAlive"] and d["RunAtLoad"]
    assert d["ProgramArguments"] == [str(im.FRAMEWORK_PY), "-E", "-s", "-m", "relay.helper"]
    assert d["WorkingDirectory"] == "/Library/Application Support/Handby/helper"
    assert "PYTHONPATH" not in d["EnvironmentVariables"] and "opt/homebrew" not in json.dumps(d)
    plistlib.dumps(d)


def test_install_lays_out_code_dirs_and_migrates(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text("{}", encoding="utf-8")
    tar = _bottle(tmp_path / "lk.tar.gz")
    monkeypatch.setattr(im, "LK_SHA", im.copy_verified.__globals__["sha256"](tar))
    monkeypatch.setattr(im, "stop_user_up", lambda *a: None)
    owned = []  # review R4: give_back works on the opened fd (fchown/fchmod), never on a path
    monkeypatch.setattr(im.os, "fchown", lambda fd, uid, gid: owned.append((os.fstat(fd).st_size, uid)), raising=False)
    monkeypatch.setattr(im.os, "fchmod", lambda fd, mode: owned.append(mode), raising=False)
    from relay import firewall
    allowed = []
    monkeypatch.setattr(firewall, "mac_add_apps", lambda apps: allowed.extend(apps))

    class Client:
        def call(self, m, a=None):
            return {"api": 1} if m == "hello" else {"devices": 0}
    r = Run()
    a = argparse.Namespace(owner="sam", home=str(home), source=str(ROOT), livekit_tar=str(tar))
    out = im.install(a, r, Client(), root=tmp_path / "root", owner_uid=501)
    lay = im.Layout(tmp_path / "root")
    assert (lay.code / "relay" / "helper_api.py").exists() and (lay.code / "relay" / "helper" / "migrate.py").exists()  # S6
    assert lay.livekit.read_bytes() == b"LK" and not (lay.code / "dl").exists()
    host = json.loads((lay.code / "host.json").read_text(encoding="utf-8"))
    assert host["owner_uid"] == 501 and host["server_sid"] is None and host["addr"].endswith("run/helper.sock")
    flat = [" ".join(x) for x in r.argv]
    assert f"chown _handby:_handby {lay.data}" in flat and f"chmod 700 {lay.data}" in flat
    assert f"chown root:wheel {lay.backup}" in flat and f"chown -R root:wheel {lay.code}" in flat
    assert any(x.startswith("launchctl bootstrap system") for x in flat)
    assert str(lay.livekit) in allowed
    assert out["mode"]["mode"] == "daemon" and json.loads((home / "helper.json").read_text())["mode"] == "daemon"
    assert not any(c.startswith("chown") and "helper.json" in c for c in flat)  # not by path any more
    assert 0o600 in owned and any(isinstance(x, tuple) and x[0] > 0 for x in owned)  # helper.json, via its fd


def test_symlinked_home_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("no symlink rights here")
    with pytest.raises(RuntimeError, match="symlink"):
        im.install(argparse.Namespace(owner="m", home=str(link), source=".", livekit_tar="x"), Run(), object(),
                   root=tmp_path / "root", owner_uid=1)


def test_a_failed_reinstall_loads_the_old_daemon_again(tmp_path, monkeypatch):
    ran = []

    class R:
        def run(self, argv, check=True):
            ran.append(list(argv))
            return 0, ""

    def boom(*a, **k):
        raise RuntimeError("copy failed")
    monkeypatch.setattr(im, "_install", boom)
    plist = tmp_path / "local.helper.plist"
    inst = tmp_path / "local.installer.plist"  # O-0224: the install service, loaded again too when it was on
    monkeypatch.setattr(im, "Layout", lambda root: argparse.Namespace(plist=plist, inst_plist=inst))
    with pytest.raises(RuntimeError):
        im.install(argparse.Namespace(), R(), root=tmp_path)
    assert ran == []  # no daemon there before: nothing to load
    plist.write_bytes(b"x")
    with pytest.raises(RuntimeError):
        im.install(argparse.Namespace(), R(), root=tmp_path)
    assert ran == [["launchctl", "bootstrap", "system", str(plist)]]
    inst.write_bytes(b"x")
    ran.clear()
    with pytest.raises(RuntimeError):
        im.install(argparse.Namespace(), R(), root=tmp_path)
    assert ran == [["launchctl", "bootstrap", "system", str(inst)], ["launchctl", "bootstrap", "system", str(plist)]]
