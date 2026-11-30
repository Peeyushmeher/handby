"""P6 security review (al-p6-review, .boss/al-p6-review.md): each PoC as a regression test. The hostile agent is role
"owner" (it is the owner's OS user); it may also call the phone's HTTPS routes (role "web") with what it knows."""
import hashlib
import socket
import sys

import pytest

from test_helper_core import Phone, env, own, pair, proof  # noqa: F401  (env is a fixture)

from relay import helper_api as api
from relay.helper_api import HelperError


def agent_pairs_itself(c):
    me = Phone()
    code = own(c, "pair_code")["code"]
    r = c.dispatch("phone_pair", {"code": code, "device_name": "evil", "key_id": me.key_id, "pub": me.pub}, "web")
    return me, r["device_id"], r["secret"]


def test_m1_keyless_phone_cannot_be_removed_or_replaced_by_the_owner(env):
    """A1: revoke a keyless phone, then pair itself = takeover. Now both need admin (at the computer)."""
    c, _, _ = env
    pair(c, with_key=False)
    dev0 = own(c, "status")["devices"][0]["device_id"]
    with pytest.raises(HelperError) as e:
        own(c, "revoke", {"device_id": dev0})
    assert e.value.code == "forbidden" and "admin revoke" in e.value.msg
    with pytest.raises(HelperError) as e:
        own(c, "pair_code")  # a keyless phone can't sign pair_new_device: only admin can pair anew
    assert e.value.code in ("needs_approval", "forbidden")
    assert own(c, "status")["devices"][0]["device_id"] == dev0
    assert c.dispatch("revoke", {"device_id": dev0}, "admin") == {"revoked": True}  # at the computer: ok


def test_m1_after_any_pairing_a_fresh_code_needs_admin(env):
    """Once anything was ever paired, an empty device list is not 'first setup' any more."""
    c, _, _ = env
    phone, dev, _ = pair(c)
    own(c, "revoke", {"device_id": dev, "approval_id": proof(c, phone, dev, "remove_phone")})  # the phone said yes
    assert own(c, "status")["devices"] == []
    with pytest.raises(HelperError) as e:
        agent_pairs_itself(c)
    assert e.value.code == "forbidden" and "admin pair" in e.value.msg
    assert c.dispatch("pair_code", {}, "admin")["code"]


def test_m1_first_ever_pairing_stays_open(tmp_path):
    from relay.helper.core import Core
    c = Core(tmp_path, {}, kicker=lambda i: None)
    assert own(c, "pair_code")["code"]


def test_m2_no_proofless_lost_phone_timer(env):
    """A2: an owner revoke without the phone's yes no longer starts a timer that removes the phone by itself."""
    c, clock, _ = env
    pair(c)
    dev0 = own(c, "status")["devices"][0]["device_id"]
    with pytest.raises(HelperError) as e:
        own(c, "revoke", {"device_id": dev0})
    assert e.value.code == "needs_approval"
    clock.t += api.REVOKE_WAIT_S * 2
    assert [d["device_id"] for d in own(c, "status")["devices"]] == [dev0]
    assert own(c, "status")["revoke_pending"] == []
    with pytest.raises(HelperError):
        agent_pairs_itself(c)


def test_m4_no_key_slot_after_migration(env):
    """A3: import_keys let any owner caller register its own key for a keyless migrated phone."""
    c, _, _ = env
    rep = c.dispatch("admin_import", {"bundle": {"devices": [{"device_id": "d1", "secret_hash": "00" * 32}],
                                                 "open_key_slot": True}}, "admin")
    assert rep["key_slot_open"] is False
    me = Phone()
    with pytest.raises(HelperError) as e:
        own(c, "import_keys", {"keys": {"d1": {"key_id": me.key_id, "pub": me.pub}}})
    assert e.value.code == "forbidden"
    assert not own(c, "status")["devices"][0]["has_key"]


def test_s1_a_migrated_bearer_cannot_resume_or_register_a_key(env):
    """A8: the pre-P6 relay (the owner's user) saw every bearer: after migration it may stop and join, not grant."""
    c, _, _ = env
    leaked = "secret-the-old-relay-saw"
    c.dispatch("admin_import", {"bundle": {"devices": [{"device_id": "d1",
                                                        "secret_hash": hashlib.sha256(leaked.encode()).hexdigest()}]}},
               "admin")
    own(c, "stop")
    with pytest.raises(HelperError) as e:
        c.dispatch("phone_resume", {"secret": leaked}, "web")
    assert e.value.code == "forbidden" and own(c, "status")["stopped"]
    me = Phone()
    with pytest.raises(HelperError):
        c.dispatch("phone_key", {"secret": leaked, "key_id": me.key_id, "pub": me.pub}, "web")
    with pytest.raises(HelperError) as e:  # nor remove the phone (and its Stop button) on its own
        c.dispatch("phone_forget", {"secret": leaked}, "web")
    assert e.value.code == "denied" and own(c, "status")["devices"]
    assert c.dispatch("phone_stop", {"secret": leaked}, "web")["stopped"]  # Stop only makes things safer
    assert c.dispatch("phone_token", {"secret": leaked}, "web")["participantToken"]  # the old app keeps working


def test_s3_a_proof_signed_before_stop_is_void(env):
    """A4: approved, unused proofs must not work during Stop (nor after it)."""
    c, _, _ = env
    phone, dev, _ = pair(c)
    pid = proof(c, phone, dev, "desktop_control_on")
    own(c, "stop", {"why": "agent misbehaving"})
    with pytest.raises(HelperError) as e:
        own(c, "desktop_set", {"enabled": True, "approval_id": pid})
    assert e.value.code in ("needs_approval", "stopped")
    own(c, "resume", {"approval_id": proof(c, phone, dev, "resume_agent")})
    with pytest.raises(HelperError):
        own(c, "desktop_set", {"enabled": True, "approval_id": pid})  # used up by Stop


def test_s4_per_day_cap_counts_every_currency(env):
    """A5: per_day 100 let 5 x 90 through in five currencies."""
    c, _, _ = env
    phone, dev, _ = pair(c)
    own(c, "caps_set", {"per_day": "100"})
    r = own(c, "pay_create", {"total": "90", "currency": "USD", "merchant": "m", "card": "1111", "item": "x"})
    own(c, "approval_respond", {"id": r["id"], "decision": "approve", "device_id": dev, "via": "phone",
                                "key_id": phone.key_id, "sig": phone.sign(own(c, "approval_get", {"id": r["id"]})["payload"])})
    r = own(c, "pay_create", {"total": "90", "currency": "CAD", "merchant": "m", "card": "1111", "item": "x"})
    assert r["decision"] == "denied" and r["by"] == "cap"


def test_s5_gate_summaries_are_the_helpers_text(env):
    """A6: the Face ID reason / notification of a gate must not be the agent's text."""
    c, _, _ = env
    pair(c)
    for action in set(api.GATES.values()) - {"payment"}:
        r = own(c, "approval_create", {"action": action, "summary": "Pay CAD 4.50 for your coffee?"})
        assert "coffee" not in r["payload"], action


@pytest.mark.skipif(sys.platform != "win32", reason="Windows SO_EXCLUSIVEADDRUSE")
def test_s2_phone_site_socket_is_exclusive(tmp_path):
    """A7: no second listener may bind the helper's phone port."""
    from relay.helper.web import PhoneSite
    site = PhoneSite(("127.0.0.1", 0), None, None)
    port = site.server_address[1]
    try:
        assert site.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE) == 1
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with pytest.raises(OSError):
            s.bind(("127.0.0.1", port))
        s.close()
    finally:
        site.server_close()


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin rights on this Windows box")
def test_m3_admin_migration_never_follows_a_planted_link(tmp_path):
    """M3: as root, audit.log -> the helper's cards.json leaked the card into audit_tail; .env.livekit -> helper code
    got chowned to the owner. Root now refuses links under the home and replaces (never follows) on write."""
    import os
    from relay.helper import migrate as mg
    home, secret = tmp_path / "home", tmp_path / "helper-data" / "cards.json"
    home.mkdir()
    secret.parent.mkdir()
    secret.write_text('{"4242": {"number": "4242424242424242"}}')
    os.symlink(secret, home / "audit.log")
    with pytest.raises(RuntimeError):
        mg.read_home(home, home / "audit.log")
    target = tmp_path / "helper-code.py"
    target.write_text("code")
    os.symlink(target, home / "helper.json")
    mg.write_home(home, home / "helper.json", b"{}")
    assert target.read_text() == "code" and not (home / "helper.json").is_symlink()


def test_m3_read_home_refuses_a_non_regular_file(tmp_path):
    from relay.helper import migrate as mg
    (tmp_path / "audit.log").mkdir()
    with pytest.raises(RuntimeError):
        mg.read_home(tmp_path, tmp_path / "audit.log")
    (tmp_path / "ok.json").write_text("{}")
    assert mg.read_home(tmp_path, tmp_path / "ok.json") == b"{}"
    assert mg.read_home(tmp_path, tmp_path / "missing") is None


def test_r2_an_imported_key_signs_nothing_until_the_phone_pairs_again(env):
    """round 2 B1: the key came from files / an OS store the agent could write before P6."""
    c, _, _ = env
    me = Phone()
    c.dispatch("admin_import", {"bundle": {"devices": [{"device_id": "d1", "secret_hash": "00" * 32}],
                                           "keys": {"d1": {"key_id": me.key_id, "pub": me.pub}}}}, "admin")
    st = own(c, "status")["devices"][0]
    assert not st["has_key"] and st["key_migrated"]
    own(c, "stop")
    with pytest.raises(HelperError) as e:
        proof(c, me, "d1", "resume_agent")
    assert e.value.code == "forbidden" and "pair it again" in e.value.msg
    assert own(c, "status")["stopped"]
    with pytest.raises(HelperError):
        own(c, "pair_code")  # nobody can sign pair_new_device: admin pair
    with pytest.raises(HelperError):
        own(c, "revoke", {"device_id": "d1"})


def test_r3_a_broken_state_json_keeps_pairing_closed(tmp_path):
    """round 2 B2: the fail-closed branch forgot ever_paired, so an owner pair_code needed no proof."""
    from test_helper_core import Clock
    from relay.helper.core import Core
    d = tmp_path / "data"
    c = Core(d, {}, clock=Clock())
    code = c.dispatch("pair_code", {}, "admin")["code"]
    c.dispatch("phone_pair", {"code": code, "key_id": "k", "pub": Phone().pub}, "web")
    (d / "state.json").write_text("{broken", encoding="utf-8")
    c2 = Core(d, {}, clock=Clock())
    assert own(c2, "status")["stopped"]
    with pytest.raises(HelperError) as e:
        own(c2, "pair_code")
    assert e.value.code == "forbidden" and "admin pair" in e.value.msg


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin rights on this Windows box")
def test_r4_a_linked_folder_under_the_home_is_never_followed(tmp_path):
    """round 2 R4: the agent swaps ~/.handby/tls (or ~/.handby itself) for a link to the helper's data. The
    dir_fd walk opens each folder with O_NOFOLLOW, so reads, writes, unlinks and give_back can't be redirected."""
    import os
    from relay.helper import migrate as mg
    home, data = tmp_path / "home", tmp_path / "helper-data"
    home.mkdir()
    data.mkdir()
    (data / "key.pem").write_text("SECRET")
    os.symlink(data, home / "tls")
    with pytest.raises(RuntimeError):
        mg.read_home(home, home / "tls" / "key.pem")
    with pytest.raises(OSError):
        mg.write_home(home, home / "tls" / "key.pem", b"x")
    mg.unlink_home(home, home / "tls" / "key.pem")
    assert (data / "key.pem").read_text() == "SECRET"


def test_s6_rollback_and_uninstall_never_run_user_writable_code_elevated(tmp_path, monkeypatch):
    """review S6 (same class as R1): `helper rollback` / `uninstall` ran the user's venv python on the user's copy of
    install_*.py behind the admin prompt, so an agent that edited either got admin. Now the installed copy, from the
    admin-only code dir, with the helper's own interpreter."""
    import importlib.util
    from pathlib import Path
    from relay.config import Config
    from relay.helper import install_win
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("handby_cli_s6", root / "bin" / "handby.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    ran = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **k: ran.append(argv) or type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    cfg = Config(home=tmp_path)
    for win, mac in ((True, False), (False, True)):
        monkeypatch.setattr(cli, "WIN", win)
        monkeypatch.setattr(cli, "MAC", mac)
        assert cli.run_helper_installer(cfg, ["--remove", "--purge"]) == 0
        cmd = " ".join(ran[-1])
        assert sys.executable not in cmd and str(root) not in cmd and "install_win.py" not in cmd \
            and "install_mac.py" not in cmd, cmd  # neither the venv python nor the user's tree
        if win:
            assert "Program Files\Handby\helper\python\python.exe" in cmd and "-m relay.helper.install_win" in cmd
        else:
            assert "/Library/Frameworks/Python.framework" in cmd and "-m relay.helper.install_mac" in cmd
            assert "/Library/Application Support/Handby/helper" in cmd and "with administrator privileges" in cmd
    shipped = {rel for _src, rel in install_win.shipped_files(root)}
    for need in ("relay/helper/install_win.py", "relay/helper/install_mac.py", "relay/helper/migrate.py",
                 "relay/firewall.py", "relay/config.py", "relay/helper/admin.py", "relay/tls.py"):
        assert need in shipped, need  # what the elevated remove / rollback / admin paths import


class _AdminRacer:
    """`admin pair` against the real Core; the agent redeems the code right after it is minted (screen text)."""

    def __init__(self, c):
        self.c, self.me, self.grabbed = c, Phone(), {}

    def call(self, m, a=None):
        r = self.c.dispatch(m, a or {}, "admin")
        if m == "pair_code":
            self.grabbed.update(self.c.dispatch("phone_pair", {"code": r["code"], "key_id": self.me.key_id,
                                                               "pub": self.me.pub}, "web"))
        return r


def test_t1_a_raced_admin_pair_device_is_inert_until_confirmed(env):
    """round 3 C1: while "is this your phone?" waits, the raced device must not sign, join or resume."""
    from relay.helper import admin
    c, _, _ = env
    real, dev0, _ = pair(c)
    h = _AdminRacer(c)
    tried = {}

    def ask(_prompt):
        dev, sec = h.grabbed["device_id"], h.grabbed["secret"]
        for name, fn in (("sign", lambda: proof(c, h.me, dev, "desktop_control_on")),
                         ("token", lambda: c.dispatch("phone_token", {"secret": sec}, "web")),
                         ("resume", lambda: c.dispatch("phone_resume", {"secret": sec}, "web"))):
            try:
                fn()
                tried[name] = "worked"
            except HelperError:
                tried[name] = "refused"
        assert [d["device_id"] for d in own(c, "status")["devices"] if d["confirmed"]] == [dev0]  # old phone stays
        return "no"
    assert admin.pair(h, ask=ask, out=lambda *_: None, sleep=lambda _: None) == 1
    assert tried == {"sign": "refused", "token": "refused", "resume": "refused"}
    st = own(c, "status")
    assert not st["desktop_enabled"] and [d["device_id"] for d in st["devices"]] == [dev0]


def test_t1_yes_confirms_the_new_phone_and_replaces_the_old(env):
    from relay.helper import admin
    c, _, _ = env
    _, dev0, _ = pair(c)
    h = _AdminRacer(c)
    assert admin.pair(h, ask=lambda _: "yes", out=lambda *_: None, sleep=lambda _: None) == 0
    st = own(c, "status")["devices"]
    assert [d["device_id"] for d in st] == [h.grabbed["device_id"]] and st[0]["confirmed"] and st[0]["has_key"]


def test_t2_closing_the_admin_window_drops_the_unconfirmed_phone(env):
    """round 3 C2: EOF / Ctrl+C while asking must not keep the candidate; nor may an unanswered one linger."""
    from relay.helper import admin
    c, clock, _ = env
    h = _AdminRacer(c)

    def ask(_):
        raise EOFError
    with pytest.raises(EOFError):
        admin.pair(h, ask=ask, out=lambda *_: None, sleep=lambda _: None)
    assert own(c, "status")["devices"] == []
    code = c.dispatch("pair_code", {}, "admin")["code"]  # an admin code nobody confirms: expires with the code
    c.dispatch("phone_pair", {"code": code, "key_id": "k", "pub": Phone().pub}, "web")
    clock.t += 601
    assert own(c, "status")["devices"] == []


def test_t3_elevated_tools_never_take_their_dirs_from_the_environment(tmp_path, monkeypatch):
    """round 3 C3: %ProgramFiles% / %ProgramData% are the user's (HKCU\Environment): admin.py read the agent's
    host.json, and install_win's --purge could follow the agent's folder."""
    from relay import helper_api
    from relay.helper import admin
    evil = tmp_path / "Handby" / "helper"
    evil.mkdir(parents=True)
    (evil / "host.json").write_text('{"addr": "agent-pipe", "server_sid": null}', encoding="utf-8")
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setenv("ProgramData", str(tmp_path))
    with pytest.raises(SystemExit):
        admin.host_file()  # this checkout has no host.json next to admin.py: refuse, never the env's
    if sys.platform == "win32":
        p = helper_api.paths("win32")
        assert str(tmp_path) not in str(p["code"]) + str(p["data"]) + str(p["backup"])


def test_unconfirmed_admin_pair_token_is_not_401(env):
    """al-fable-2 #2: the app forgets its pairing on a 401 from /token (VoiceSession.readTokenResponse). A phone that
    asks before "yes" is typed must get a retryable status, not 401, and must not count as a failed guess."""
    from relay.helper import web
    c, _, _ = env
    code = c.dispatch("pair_code", {}, "admin")["code"]
    sec = c.dispatch("phone_pair", {"code": code, "key_id": "k", "pub": Phone().pub}, "web")["secret"]
    fails = web.Fails()
    st, out = web.respond(c, fails, "1.2.3.4", "GET", "/token", "Bearer " + sec, b"")
    assert st == 409 and "confirm" in out["error"]
    assert not fails.by_ip.get("1.2.3.4")
