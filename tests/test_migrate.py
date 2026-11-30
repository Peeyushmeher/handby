"""P6 migration (relay/helper/migrate.py): old ~/.handby -> helper bundle, with the stricter-of rules; rollback."""
import hashlib
import json

import pytest

from relay.helper import migrate as mg
from relay.helper_api import HelperError


class Store:  # the OS store (StateStore's get/set/delete/clear)
    def __init__(self, **kv):
        self.d = dict(kv)

    def get(self, k):
        return self.d.get(k)

    def set(self, k, v):
        self.d[k] = v

    def delete(self, k):
        self.d.pop(k, None)

    def clear(self):
        self.d.clear()


class Helper:
    def __init__(self, fail_import=False, slot=True):
        self.calls, self.fail_import, self.slot = [], fail_import, slot

    def call(self, m, a=None):
        self.calls.append((m, a))
        if m == "hello":
            return {"api": 1, "version": "x", "mode": "service", "owner": "o", "stopped": False}
        if m == "admin_import":
            if self.fail_import:
                raise HelperError("internal", "disk full")
            return {"devices": len(a["bundle"]["devices"])}
        if m == "import_keys":
            if not self.slot:
                raise HelperError("forbidden", "slot closed")
            return {"imported": len(a["keys"])}
        return {}

    def bundle(self):
        return next(a["bundle"] for m, a in self.calls if m == "admin_import")


class Keyring:
    def __init__(self, items):
        self.items = dict(items)

    def get_password(self, s, k):
        return self.items.get((s, k))

    def delete_password(self, s, k):
        from keyring.errors import PasswordDeleteError
        if (s, k) not in self.items:
            raise PasswordDeleteError(k)
        del self.items[(s, k)]


KEY = {"key_id": "k1", "pub": "BAAA", "added": 1}
MODE = {"mode": "service", "addr": r"\\.\pipe\handby-helper", "server_sid": "S-1-5-80-1"}


def _sha(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def old_home(tmp_path, keys_file=True):
    h = tmp_path / "home"
    (h / "tls").mkdir(parents=True)
    (h / "devices.json").write_text(json.dumps({"pending": None, "devices": [
        {"device_id": "d1", "device_name": "iPhone", "paired_at": 1.0, "secret_hash": "ab"}]}), encoding="utf-8")
    if keys_file:
        (h / "approval_keys.json").write_text(json.dumps({"d1": KEY}), encoding="utf-8")
    (h / "approvals.json").write_text(json.dumps({"v": 1, "unknown_tier": 2, "actions": {"send_email": 0}}),
                                      encoding="utf-8")
    (h / "buy.json").write_text(json.dumps({"per_order": "50", "per_day": None}), encoding="utf-8")
    (h / "buys.json").write_text(json.dumps([{"id": "p1", "total": "9.99"}]), encoding="utf-8")
    (h / "audit.log").write_text('{"event":"a"}\n{"event":"b"}\n', encoding="utf-8")
    (h / "tls" / "key.pem").write_text("KEY", encoding="ascii")
    (h / "tls" / "cert.pem").write_text("CERT", encoding="ascii")
    (h / ".env.livekit").write_text("LIVEKIT_API_KEY=HBx\nLIVEKIT_API_SECRET=s3cret\nLIVEKIT_URL=ws://127.0.0.1:7880\n",
                                    encoding="utf-8")
    (h / "config.json").write_text("{}", encoding="utf-8")
    return h


def intact_store(h):
    from relay.approvals import WATCHED
    return Store(keys=json.dumps({"d1": KEY}), baseline=json.dumps({n: (_sha(h / n) if (h / n).exists() else "")
                                                                     for n in WATCHED}),
                 policy=json.dumps({"unknown_tier": 2, "actions": {"send_email": 1}}), desktop_enabled="1")


def test_intact_install_moves_everything(tmp_path):
    h = old_home(tmp_path)
    hp, store = Helper(), intact_store(h)
    out = mg.migrate(h, hp, tmp_path / "bk", MODE, store=store, now=1000)
    b = hp.bundle()
    assert [d["device_id"] for d in b["devices"]] == ["d1"] and b["keys"] == {"d1": KEY}
    assert b["open_key_slot"] is False and b["stopped"] is False and b["desktop_enabled"] is True
    assert b["policy"]["actions"]["send_email"] == 1  # stricter of the OS store (1) and the file (0)
    assert b["caps"] == {"per_order": "50", "per_day": None} and b["ledger"][0]["id"] == "p1"
    assert b["audit_lines"] == ['{"event":"a"}', '{"event":"b"}'] and b["tls"] == {"key_pem": "KEY", "cert_pem": "CERT"}
    for rel in mg.MOVED + ("tls/key.pem", "tls/cert.pem"):
        assert not (h / rel).exists(), rel
    env = (h / ".env.livekit").read_text(encoding="utf-8")
    assert "s3cret" not in env and "LIVEKIT_API_KEY" not in env and "LIVEKIT_URL=ws://127.0.0.1:7880" in env
    assert json.loads((h / "helper.json").read_text(encoding="utf-8")) == MODE
    bk = tmp_path / "bk" / out["backup"].split("\\")[-1].split("/")[-1]
    assert (bk / "devices.json").exists() and "s3cret" in (bk / ".env.livekit").read_text(encoding="utf-8")
    assert (h / "config.json").exists()  # untouched


def test_untrusted_keys_file_is_not_imported(tmp_path):
    h = old_home(tmp_path)
    store = intact_store(h)
    del store.d["keys"]  # only the file holds keys, and it was changed after the baseline
    (h / "approval_keys.json").write_text(json.dumps({"d1": {"key_id": "evil", "pub": "BEVIL"}}), encoding="utf-8")
    hp = Helper()
    out = mg.migrate(h, hp, tmp_path / "bk", MODE, store=store)
    assert hp.bundle()["keys"] == {} and hp.bundle()["open_key_slot"] is False and "admin pair" in str(out["notes"])


def test_keys_file_trusted_when_it_matches_the_baseline(tmp_path):
    h = old_home(tmp_path)
    store = intact_store(h)
    del store.d["keys"]
    b, _ = mg.build_bundle(h, store)
    assert b["keys"] == {"d1": KEY}


def test_stopped_file_or_store_or_missing_state(tmp_path):
    h = old_home(tmp_path)
    store = intact_store(h)
    assert mg.build_bundle(h, store)[0]["stopped"] is False
    store.d["stopped"] = "1"
    assert mg.build_bundle(h, store)[0]["stopped"] is True
    del store.d["stopped"]
    (h / "stopped").write_text("stopped\n", encoding="utf-8")
    assert mg.build_bundle(h, store)[0]["stopped"] is True
    (h / "stopped").unlink()
    b, notes = mg.build_bundle(h, Store())  # paired, but no saved state at all (or root can't read the keychain)
    assert b["stopped"] is True and b["keys"] == {} and b["desktop_enabled"] is False and notes


def test_file_cannot_lower_a_tier_or_turn_desktop_on(tmp_path):
    h = old_home(tmp_path)
    store = intact_store(h)
    del store.d["desktop_enabled"]
    (h / "desktop.json").write_text('{"enabled": true}', encoding="utf-8")
    (h / "approvals.json").write_text(json.dumps({"unknown_tier": 0, "actions": {"payment": 0, "send_email": 0}}),
                                      encoding="utf-8")
    b, _ = mg.build_bundle(h, store)
    assert b["desktop_enabled"] is False and b["policy"]["unknown_tier"] == 2
    assert b["policy"]["actions"]["payment"] == 2 and b["policy"]["actions"]["send_email"] == 1


def test_failed_import_leaves_the_home_untouched(tmp_path):
    h = old_home(tmp_path)
    before = {p.relative_to(h): p.read_bytes() for p in h.rglob("*") if p.is_file()}
    with pytest.raises(HelperError):
        mg.migrate(h, Helper(fail_import=True), tmp_path / "bk", MODE, store=intact_store(h))
    assert {p.relative_to(h): p.read_bytes() for p in h.rglob("*") if p.is_file()} == before


def test_idempotent_second_run_skips(tmp_path):
    h = old_home(tmp_path)
    mg.migrate(h, Helper(), tmp_path / "bk", MODE, store=intact_store(h))
    hp = Helper()
    assert mg.migrate(h, hp, tmp_path / "bk", MODE, store=Store())["skipped"]
    assert [m for m, _ in hp.calls] == ["hello"]


def test_keeps_last_three_backups(tmp_path):
    h = old_home(tmp_path)
    for i in range(5):
        mg.backup(h, tmp_path / "bk", now=1000 + i)
    assert len(list((tmp_path / "bk").glob("backup-*"))) == 3


def test_user_step_cards_keys_then_clears(tmp_path):
    from relay.card import SERVICE
    h = old_home(tmp_path)
    (h / "cards.json").write_text(json.dumps([{"last4": "4242", "exp": "12/30"}, {"last4": "1111", "exp": "1/1"}]),
                                  encoding="utf-8")
    kr = Keyring({(SERVICE, "card-4242"): json.dumps({"number": "4242424242424242", "exp": "12/30", "name": "M"})})
    store, hp = intact_store(h), Helper()
    out = mg.migrate_user(h, hp, store=store, keyring_backend=kr)
    assert ("card_add", {"number": "4242424242424242", "exp": "12/30", "name": "M"}) in hp.calls
    assert out["cards"] == 1 and out["keys"] == 0 and any("1111" in n for n in out["notes"])
    assert store.d == {} and kr.items == {}
    assert not any(m == "import_keys" for m, _ in hp.calls)  # review M4: the user step never sends keys


def test_rollback_round_trip_restores_the_old_layout(tmp_path):
    from relay.approvals import Approvals
    h = old_home(tmp_path)
    before = {p.relative_to(h): p.read_bytes() for p in h.rglob("*") if p.is_file()}
    mg.migrate(h, Helper(), tmp_path / "bk", MODE, store=intact_store(h))
    mg.rollback(h, tmp_path / "bk")
    after = {p.relative_to(h): p.read_bytes() for p in h.rglob("*") if p.is_file()}
    assert after == before
    store = Store()
    mg.rollback_user(h, store)
    # the previous release trusts the restored files: keys kept, not stopped, not "state missing"
    from relay.approvals import StateStore
    old, StateStore.backend = StateStore.backend, None
    try:
        a = Approvals.__new__(Approvals)
        a.home, a.keys_path, a._trusted = h, h / "approval_keys.json", None
        a.state_store, a.audit = store, type("A", (), {"write": lambda *x, **k: None})()
        a._devices_at_start, a.state_missing, a.keys_untrusted = {"d1"}, False, False
        assert a.trusted_keys() == {"d1": KEY} and not a.state_missing and not a.keys_untrusted
    finally:
        StateStore.backend = old
    with pytest.raises(FileNotFoundError):
        mg.rollback(h, tmp_path / "nothing")


def test_against_the_contract_stub_admin_then_user(tmp_path):
    """The bundle passes the frozen contract's arg checks, and the key slot works: admin step finds no key (root
    can't read the keychain), the user step brings it."""
    from relay import helper_api as api
    from tests.helper_stub import HelperStub
    h = old_home(tmp_path, keys_file=False)
    stub = HelperStub(role=api.ADMIN)
    out = mg.migrate(h, stub, tmp_path / "bk", MODE, store=Store())  # admin: no OS store readable
    assert out["report"]["key_slot_open"] is False and out["report"]["tls"] is True and stub.stopped
    stub.role = api.OWNER
    with pytest.raises(HelperError) as e:
        stub.call("admin_import", {"bundle": {}})  # the owner (= the agent) can't import
    assert e.value.code == "forbidden"
    store = intact_store(h)
    res = mg.migrate_user(h, stub, store=store, keyring_backend=Keyring({}))
    assert res["keys"] == 0 and stub.devices["d1"]["key"] is None and store.d == {}  # review M4: pair again


def test_inprocess_first_start_imports_without_re_pairing(tmp_path):
    """i4: no helper service (Linux, install.sh alone, declined UAC): the in-process Core gets the old state."""
    from relay import helper_api as api
    from tests.helper_stub import HelperStub
    h = old_home(tmp_path)
    store = intact_store(h)
    core = HelperStub(role=api.ADMIN)

    class As:
        def __init__(self, role):
            self.role = role

        def call(self, m, a=None):
            return core.dispatch(m, a or {}, self.role)
    out = mg.migrate_inprocess(h, As(api.ADMIN), As(api.OWNER), store=store, keyring_backend=Keyring({}))
    assert core.devices["d1"]["key"]["pub"] == KEY["pub"] and out["report"]["devices"] == 1
    assert not (h / "devices.json").exists() and (h / "pre-p6").is_dir() and not (h / "helper.json").exists()
    assert "s3cret" in (h / ".env.livekit").read_text(encoding="utf-8")  # in-process: left alone
    assert mg.migrate_inprocess(h, As(api.ADMIN), As(api.OWNER), store=Store()) is None  # second start: nothing
    assert mg.migrate_inprocess(tmp_path / "fresh", As(api.ADMIN), As(api.OWNER), store=Store()) is None
