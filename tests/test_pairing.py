import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from relay.pairing import PAIR_TTL_S, DeviceStore

T0 = 1_000_000.0


def store(tmp_path):
    return DeviceStore(tmp_path / "devices.json")


def test_redeem_ok_then_authenticate(tmp_path):
    s = store(tmp_path)
    code = s.new_pair_code(T0)
    device_id, secret = s.redeem(code, "iPhone", T0 + 1)
    assert s.authenticate(secret) == device_id
    assert len(secret) >= 43  # 32 bytes urlsafe
    assert s.authenticate("nope") is None
    assert s.authenticate("") is None


def test_redeem_single_use(tmp_path):
    s = store(tmp_path)
    code = s.new_pair_code(T0)
    assert s.redeem(code, "a", T0) is not None
    assert s.redeem(code, "b", T0) is None


def test_redeem_expired(tmp_path):
    s = store(tmp_path)
    code = s.new_pair_code(T0)
    assert s.redeem(code, "a", T0 + PAIR_TTL_S + 1) is None
    assert s.redeem(code, "a", T0) is None  # an expired code is cleared, not revived


def test_wrong_code_none(tmp_path):
    s = store(tmp_path)
    code = s.new_pair_code(T0)
    assert s.redeem("x" + code, "a", T0) is None
    assert s.redeem("", "a", T0) is None
    assert s.redeem(code, "a", T0) is not None  # wrong guesses don't burn the real code


def test_new_code_replaces_old(tmp_path):
    s = store(tmp_path)
    old = s.new_pair_code(T0)
    new = s.new_pair_code(T0)
    assert old != new
    assert s.redeem(old, "a", T0) is None
    assert s.redeem(new, "a", T0) is not None


def test_redeem_revokes_previous_device(tmp_path):
    s = store(tmp_path)
    d1, s1 = s.redeem(s.new_pair_code(T0), "old", T0)
    d2, s2 = s.redeem(s.new_pair_code(T0), "new", T0)
    assert d1 != d2
    assert s.authenticate(s1) is None
    assert s.authenticate(s2) == d2
    assert [d["device_id"] for d in s.devices()] == [d2]


def test_revoke(tmp_path):
    s = store(tmp_path)
    d, secret = s.redeem(s.new_pair_code(T0), "a", T0)
    assert s.revoke(d) is True
    assert s.authenticate(secret) is None
    assert s.revoke(d) is False
    assert s.devices() == []


def test_secret_not_stored_plain(tmp_path):
    s = store(tmp_path)
    code = s.new_pair_code(T0)
    raw = (tmp_path / "devices.json").read_text()
    assert code not in raw
    d, secret = s.redeem(code, "a", T0)
    raw = (tmp_path / "devices.json").read_text()
    assert secret not in raw
    for dev in s.devices():
        assert not any("hash" in k for k in dev)
        assert secret not in json.dumps(dev)


def test_survives_reload(tmp_path):
    s = store(tmp_path)
    code = s.new_pair_code(T0)
    s2 = store(tmp_path)  # pending code survives too
    d, secret = s2.redeem(code, "phone", T0)
    s3 = store(tmp_path)
    assert s3.authenticate(secret) == d
    assert s3.devices()[0]["device_name"] == "phone"
    assert s3.is_phone(f"phone-{d}")


def test_is_phone(tmp_path):
    s = store(tmp_path)
    assert not s.is_phone("phone-")
    d, _ = s.redeem(s.new_pair_code(T0), "a", T0)
    assert s.is_phone(f"phone-{d}")
    assert not s.is_phone(d)
    assert not s.is_phone("relay")
    assert not s.is_phone("phone-other")
    s.revoke(d)
    assert not s.is_phone(f"phone-{d}")
