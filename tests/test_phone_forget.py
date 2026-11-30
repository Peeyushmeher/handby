"""POST /forget, the phone removes itself. Real Core behind web.respond; no network."""
import hashlib
import json

import pytest

from test_helper_core import Phone, env, own, pair  # noqa: F401  (env is a fixture)

from relay.helper import web
from relay.helper_api import HelperError


def forget(c, secret, body=None):
    raw = json.dumps(body).encode() if body is not None else b""
    return web.respond(c, web.Fails(), "1.2.3.4", "POST", "/forget", f"Bearer {secret}" if secret else "", raw)


def ids(c):
    return [d["device_id"] for d in own(c, "status")["devices"]]


def candidate(c):
    """A second, not yet confirmed device (one phone per PC, so this is the only way to have two)."""
    code = c.dispatch("pair_code", {}, "admin")["code"]
    r = c.dispatch("phone_pair", {"code": code, "device_name": "other"}, "web")
    return r["device_id"], r["secret"]


def test_forget_removes_only_the_caller_and_ignores_a_device_id(env):
    c, _, kicked = env
    _, dev, secret = pair(c)
    other, other_secret = candidate(c)
    c.once_cards["4242"] = {"until": 1e18}
    st, out = forget(c, secret, {"device_id": other})  # a device_id in the body is ignored, not a 400
    assert (st, out) == (200, {"removed": True})
    assert ids(c) == [other] and f"phone-{dev}" in kicked and not c.once_cards
    assert c.st["ever_paired"]
    assert forget(c, other_secret)[0] == 409  # unconfirmed: nothing until confirmed
    assert ids(c) == [other]


def test_forget_unknown_or_missing_secret_removes_nothing(env):
    c, _, _ = env
    _, dev, secret = pair(c)
    assert forget(c, "nope")[0] == 401
    assert forget(c, "")[0] == 401
    assert ids(c) == [dev]
    assert forget(c, secret)[0] == 200
    assert forget(c, secret)[0] == 401  # already gone: the app treats that as told


def test_forget_works_while_stopped_and_a_new_phone_still_needs_admin(env):
    c, _, _ = env
    _, _, secret = pair(c)
    own(c, "stop")
    assert forget(c, secret)[0] == 200 and ids(c) == []
    assert c.st["ever_paired"]
    me = Phone()
    with pytest.raises(HelperError) as e:  # no takeover: the agent can't pair itself into the empty slot
        code = own(c, "pair_code")["code"]
        c.dispatch("phone_pair", {"code": code, "device_name": "evil", "key_id": me.key_id, "pub": me.pub}, "web")
    assert e.value.code in ("forbidden", "needs_approval")


def test_migrated_phone_gets_403_so_the_app_says_it_is_still_listed(env):
    c, _, _ = env
    leaked = "secret-the-old-relay-saw"
    c.dispatch("admin_import", {"bundle": {"devices": [{"device_id": "d1",
                                                        "secret_hash": hashlib.sha256(leaked.encode()).hexdigest()}]}},
               "admin")
    assert forget(c, leaked)[0] == 403
    assert ids(c) == ["d1"]


def test_a_removed_phones_unused_yes_is_void(env):
    from test_helper_core import proof
    c, _, _ = env
    phone, dev, secret = pair(c)
    pid = proof(c, phone, dev, "desktop_control_on")
    assert forget(c, secret)[0] == 200
    with pytest.raises(HelperError) as e:
        own(c, "desktop_set", {"enabled": True, "approval_id": pid})
    assert e.value.code == "needs_approval"


def test_forget_is_never_a_socket_method(env):
    c, _, _ = env
    _, _, secret = pair(c)
    for role in ("owner", "admin"):
        with pytest.raises(HelperError) as e:
            c.dispatch("phone_forget", {"secret": secret}, role)
        assert e.value.code == "forbidden"
