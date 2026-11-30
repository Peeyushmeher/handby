"""Task 7: relay/autostart.py + relay/firewall.py (Windows parts) and bin/hidden.vbs.

netsh / schtasks are never run for real: every call goes through the module's `_run`, which the
tests replace. Ports are never the live stack's (7880-7882, 8787/8788, 50000-50100).
"""
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from relay import autostart, firewall
from relay.config import Config, NetworkConfig, save_config
from relay.naming import APP_NAME, APP_SLUG

ROOT = Path(__file__).resolve().parent.parent
win = pytest.mark.skipif(os.name != "nt", reason="Windows part")


class Log(list):
    rc: dict


@pytest.fixture
def calls(monkeypatch):
    log = Log()
    rc = {"value": 0}

    def fake(argv):
        log.append([str(a) for a in argv])
        return rc["value"]

    monkeypatch.setattr(firewall, "_run", fake)
    monkeypatch.setattr(autostart, "_run", fake)
    log.rc = rc
    return log


def cfg(tmp_path, mode="lan") -> Config:
    return Config(home=tmp_path / "ho me", network=NetworkConfig(mode, "192.168.1.5"),
                  livekit_port=17880, speak_port=18787, token_port=18788)


# ---------- firewall ----------

@win
def test_add_rules_private_only_with_config_ports(calls, tmp_path):
    firewall.add_rules(cfg(tmp_path))
    adds = [c for c in calls if "add" in c]
    assert len(adds) == 2
    for c in adds:
        assert c[:4] == ["netsh", "advfirewall", "firewall", "add"]
        assert "profile=private" in c and "dir=in" in c and "action=allow" in c
        assert "remoteip=localsubnet" in c
        assert not any(a.startswith("profile=") and a != "profile=private" for a in c)
    tcp = next(c for c in adds if "protocol=TCP" in c)
    udp = next(c for c in adds if "protocol=UDP" in c)
    assert "localport=17880,18788" in tcp       # livekit signalling + token/pair
    assert "localport=60000-60100" in udp       # media range follows livekit_port (handby livekit_cmd)
    assert all(a != "localport=18787" for c in adds for a in c)  # speak API is loopback only


@win
def test_add_rules_replaces_old_rules_first(calls, tmp_path):
    firewall.add_rules(cfg(tmp_path))
    first_add = next(i for i, c in enumerate(calls) if "add" in c)
    deletes = [i for i, c in enumerate(calls) if "delete" in c]
    assert len(deletes) == 2 and max(deletes) < first_add


def test_default_ports_match_installer_contract(tmp_path):
    c = Config(home=tmp_path)  # pure: the defaults the real install uses, nothing bound
    assert firewall.tcp_ports(c) == [7880, 8788]
    assert firewall.udp_range(c) == (50000, 50100)


@win
def test_rules_present_needs_both(calls, tmp_path):
    assert firewall.rules_present(cfg(tmp_path)) is True
    assert [c[3] for c in calls] == ["show", "show"]
    calls.rc["value"] = 1
    assert firewall.rules_present(cfg(tmp_path)) is False


@win
def test_add_rules_raises_when_netsh_fails(calls, tmp_path):
    calls.rc["value"] = 1
    with pytest.raises(RuntimeError):
        firewall.add_rules(cfg(tmp_path))


@win
def test_remove_rules_deletes_both_names(calls):
    firewall.remove_rules()
    names = sorted(a for c in calls for a in c if a.startswith("name="))
    assert names == [f"name={APP_NAME}-TCP", f"name={APP_NAME}-UDP"]


@win
def test_main_add_loads_given_config(calls, tmp_path):
    c = cfg(tmp_path)
    c.home.mkdir(parents=True)
    save_config(c, c.home / "config.json")
    assert firewall.main(["add", str(c.home / "config.json")]) == 0
    assert any("localport=17880,18788" in x for x in calls)


# ---------- autostart ----------

@win
def test_install_registers_logon_task_for_this_user_hidden(calls, tmp_path, monkeypatch):
    seen = {}
    real = autostart._run

    def grab(argv):
        x = argv[argv.index("/XML") + 1]
        seen["xml"] = Path(x).read_text(encoding="utf-16")
        return real(argv)

    monkeypatch.setattr(autostart, "_run", grab)
    autostart.install(cfg(tmp_path))
    c = calls[-1]
    assert c[:2] == ["schtasks", "/Create"] and "/F" in c
    assert c[c.index("/TN") + 1] == APP_NAME
    xml = seen["xml"]
    assert "<LogonTrigger>" in xml and "<UserId>" in xml           # this user only: no admin needed
    assert "<RunLevel>LeastPrivilege</RunLevel>" in xml
    assert "<Command>wscript.exe</Command>" in xml
    vbs = ROOT / "bin" / "hidden.vbs"
    shim = tmp_path / "ho me" / "bin" / f"{APP_SLUG}.cmd"
    assert f"<Arguments>&quot;{vbs}&quot; &quot;{shim}&quot; up</Arguments>" in xml


@win
def test_install_raises_when_schtasks_fails(calls, tmp_path):
    calls.rc["value"] = 1
    with pytest.raises(RuntimeError):
        autostart.install(cfg(tmp_path))


@win
def test_status_and_remove(calls):
    assert autostart.status() is True
    calls.rc["value"] = 1
    assert autostart.status() is False
    autostart.remove()
    assert calls[0][:2] == ["schtasks", "/Query"] and calls[-1][:2] == ["schtasks", "/Delete"]
    assert all(c[c.index("/TN") + 1] == APP_NAME for c in calls)


# ---------- hidden.vbs (really run: a harmless .cmd in a temp dir with a space) ----------

@win
def test_hidden_vbs_quotes_args_and_returns_exit_code():
    d = Path(tempfile.mkdtemp(prefix="hb vbs "))
    out = d / "out.txt"
    (d / "w x.cmd").write_text(f'@echo %~1>"{out}"\r\n@exit /b 7\r\n', encoding="ascii")
    r = subprocess.run(["wscript.exe", str(ROOT / "bin" / "hidden.vbs"), str(d / "w x.cmd"), "two words"],
                       timeout=30)
    assert r.returncode == 7
    assert out.read_text().strip() == "two words"


def test_firewall_runs_as_a_file_from_any_cwd(tmp_path):
    """The installer's elevated step runs relay/firewall.py by path (fresh cwd, no PYTHONPATH)."""
    import sys
    r = subprocess.run([sys.executable, str(ROOT / "relay" / "firewall.py")], cwd=tmp_path,
                       capture_output=True, text=True, env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
    assert r.returncode == 1 and "usage" in r.stderr
