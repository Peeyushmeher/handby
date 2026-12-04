"""PLAN-pay2 P2: cards.json / profile.json are sealed (DPAPI on Windows, AES-GCM key file elsewhere)."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from relay.helper import store  # noqa: E402
from relay.helper.core import Core  # noqa: E402
from relay.helper_api import HelperError  # noqa: E402

SCHEMES = ["aes"] + (["dpapi"] if sys.platform == "win32" else [])
NUM = "4242424242424242"


@pytest.mark.parametrize("scheme", SCHEMES)
def test_round_trip_and_no_plaintext(tmp_path, scheme):
    p, key = tmp_path / "cards.json", tmp_path / "run" / "seal.key"
    store.write_sealed_json(p, {"4242": {"number": NUM, "exp": "12/30"}}, key, scheme)
    raw = p.read_bytes()
    assert NUM.encode() not in raw and b"12/30" not in raw and raw.startswith(store.MAGIC)
    assert store.read_sealed_json(p, {}, key, scheme)["4242"]["number"] == NUM
    assert store.read_sealed_json(tmp_path / "none.json", {"x": 1}, key) == {"x": 1}


def test_aes_key_file_made_once_and_32_bytes(tmp_path):
    key = tmp_path / "k"
    store.write_sealed_json(tmp_path / "a", {"a": 1}, key, "aes")
    first = key.read_bytes()
    store.write_sealed_json(tmp_path / "b", {"b": 1}, key, "aes")
    assert len(first) == 32 and key.read_bytes() == first


def test_plain_file_migrates_once(tmp_path):
    p, key = tmp_path / "cards.json", tmp_path / "k"
    p.write_text(json.dumps({"4242": {"number": NUM, "exp": "12/30"}}))
    assert store.read_sealed_json(p, {}, key, "aes")["4242"]["exp"] == "12/30"
    assert p.read_bytes().startswith(store.MAGIC) and NUM.encode() not in p.read_bytes()
    assert store.read_sealed_json(p, {}, key, "aes")["4242"]["number"] == NUM


def test_fail_closed(tmp_path):
    p, key = tmp_path / "c", tmp_path / "k"
    store.write_sealed_json(p, {"a": 1}, key, "aes")
    good = p.read_bytes()
    key.write_bytes(b"\x01" * 32)  # wrong key
    with pytest.raises(ValueError):
        store.read_sealed_json(p, {}, key)
    key.unlink()  # missing key: must NOT make a new one and read an empty store
    with pytest.raises(ValueError):
        store.read_sealed_json(p, {}, key)
    assert not key.exists()
    store.write_sealed_json(tmp_path / "d", {"a": 1}, key, "aes")
    p.write_bytes(good[:-3] + b"xyz")  # damaged
    with pytest.raises(ValueError):
        store.read_sealed_json(p, {}, key)
    p.write_bytes(b"\xff\xfenot json")
    with pytest.raises(ValueError):
        store.read_sealed_json(p, {}, key)
    p.write_bytes(b"{broken")
    with pytest.raises(ValueError):
        store.read_sealed_json(p, {}, key)


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI")
def test_dpapi_damaged_refused(tmp_path):
    p = tmp_path / "c"
    store.write_sealed_json(p, {"a": 1}, None, "dpapi")
    p.write_bytes(p.read_bytes()[:-4] + b"zzzz")
    with pytest.raises(ValueError):
        store.read_sealed_json(p, {})


def core(tmp_path):
    return Core(tmp_path / "data", {"pc_name": "pc", "mode": "daemon", "platform": "linux", "pair_mode": "lan",
                                    "cert_fp": "ab"})


def test_core_cards_sealed_and_broken_file_not_empty(tmp_path):
    c = core(tmp_path)
    c.dispatch("card_add", {"number": NUM, "exp": "12/30", "name": "A B"}, "admin")
    assert NUM.encode() not in c.cards_path.read_bytes()
    assert core(tmp_path)._cards()["4242"]["number"] == NUM
    c.cards_path.write_bytes(store.MAGIC + b"m" + b"\0" * 40)
    with pytest.raises(ValueError):
        c._cards()
    with pytest.raises(ValueError):  # an add must not overwrite the unreadable file with a fresh list
        c.dispatch("card_add", {"number": "5555555555554444", "exp": "11/29", "name": "C D"}, "admin")


def test_core_migrates_old_plain_cards_and_profile(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    (d / "cards.json").write_text(json.dumps({"4242": {"number": NUM, "exp": "12/30", "name": "A B"}}))
    (d / "profile.json").write_text(json.dumps({"email": "a@b.co"}))
    c = core(tmp_path)
    assert c._cards()["4242"]["name"] == "A B" and c._profile() == {"email": "a@b.co"}
    assert NUM.encode() not in (d / "cards.json").read_bytes()
    assert b"a@b.co" not in (d / "profile.json").read_bytes()


def test_profile_save_f2_address_replaces_keeps_email(tmp_path):
    c = core(tmp_path)
    c._profile_save({"email": "a@b.co"})
    c._profile_save({"line1": "1 Old St", "line2": "Apt 9", "city": "Old", "phone": "555"})
    c._profile_save({"line1": "2 New Rd", "city": "New"})
    assert c._profile() == {"email": "a@b.co", "line1": "2 New Rd", "city": "New"}
    c._profile_save({"email": "z@y.co"})  # an email changes email only
    assert c._profile() == {"email": "z@y.co", "line1": "2 New Rd", "city": "New"}


# ---- review fixes (hb-pay-rev2) ----
def test_m1_status_stays_up_when_cards_unreadable(tmp_path):
    c = core(tmp_path)
    c.dispatch("card_add", {"number": NUM, "exp": "12/30", "name": "A B"}, "admin")
    c.cards_path.write_bytes(store.MAGIC + b"m" + b"\0" * 40)
    st = c.dispatch("status", {}, "admin")
    assert st["cards"] == [] and st["cards_error"] == "unreadable"
    with pytest.raises(ValueError):  # add stays fail-closed
        c.dispatch("card_add", {"number": NUM, "exp": "12/30", "name": "A B"}, "admin")
    c.cards_path.unlink()
    assert "cards_error" not in c.dispatch("status", {}, "admin")


@pytest.mark.parametrize("mode", ["service", "daemon", "inprocess"])
def test_m2_plain_files_sealed_at_startup(tmp_path, mode):
    d = tmp_path / "data"
    d.mkdir()
    (d / "cards.json").write_text(json.dumps({"4242": {"exp": "12/30"}}))
    (d / "profile.json").write_text(json.dumps({"email": "a@b.co"}))
    Core(d, {"pc_name": "pc", "mode": mode, "vault": object()})
    assert (d / "cards.json").read_bytes().startswith(store.MAGIC)
    assert (d / "profile.json").read_bytes().startswith(store.MAGIC)


def test_m2_unreadable_file_does_not_stop_startup(tmp_path):
    d = tmp_path / "data"
    d.mkdir()
    (d / "cards.json").write_bytes(store.MAGIC + b"m" + b"\0" * 40)
    core(tmp_path)  # no raise


def test_l1_forget_reports_failure_on_unreadable(tmp_path):
    from relay.helper.core import forget_inprocess_cards
    (tmp_path / "cards.json").write_bytes(store.MAGIC + b"m" + b"\0" * 40)
    assert forget_inprocess_cards(tmp_path, keyring_store=object()) == (0, 1)
    (tmp_path / "cards.json").unlink()
    assert forget_inprocess_cards(tmp_path, keyring_store=object()) == (0, 0)


def test_l2_purge_survives_unreadable_cards(tmp_path):
    c = core(tmp_path)
    c.cards_path.write_bytes(store.MAGIC + b"m" + b"\0" * 40)
    c.dispatch("admin_wipe", {"purge": True}, "admin")
    assert not c.cards_path.exists()


def test_l3_key_written_whole_no_tmp_left_and_empty_never_seen(tmp_path):
    key = tmp_path / "k"
    store.write_sealed_json(tmp_path / "a", {"a": 1}, key, "aes")
    assert len(key.read_bytes()) == 32 and [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []
    # a loser of the create race keeps the winner's key
    first = key.read_bytes()
    assert store._aes_key(key, True) == first


def test_l4_ciphertext_bound_to_file_name(tmp_path):
    key = tmp_path / "k"
    store.write_sealed_json(tmp_path / "profile.json", {"a": 1}, key, "aes")
    (tmp_path / "cards.json").write_bytes((tmp_path / "profile.json").read_bytes())
    with pytest.raises(ValueError):
        store.read_sealed_json(tmp_path / "cards.json", {}, key)


def test_time_machine_exclusion_only_on_mac(tmp_path, monkeypatch):
    import subprocess
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: calls.append(a[0]))
    monkeypatch.setattr(store.sys, "platform", "linux")
    store._no_backup(tmp_path / "k")
    assert calls == []
    monkeypatch.setattr(store.sys, "platform", "darwin")
    store._no_backup(tmp_path / "k")
    assert calls == [["tmutil", "addexclusion", str(tmp_path / "k")]]
