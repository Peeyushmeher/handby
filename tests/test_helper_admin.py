"""relay/helper/admin.py: the elevated admin tool (review R1), against the contract stub as role admin."""
from helper_stub import HelperStub

from relay.helper import admin


def run(h, *argv, answers=("yes",)):
    out, ans = [], list(answers)
    rc = admin.run(list(argv), h=h, ask=lambda q: ans.pop(0), out=out.append)
    return rc, "\n".join(out)


def test_caps_tiers_resume_revoke_as_admin():
    h = HelperStub(role="admin")
    h.stopped = True
    assert run(h, "resume") == (0, "resumed") and not h.stopped
    assert run(h, "caps", "--per-order", "50")[0] == 0 and h.caps["per_order"] == "50.00"
    assert run(h, "caps", "--per-order", "none")[0] == 0 and h.caps["per_order"] is None
    assert run(h, "tiers", "payment=3")[0] == 0 and h.policy["actions"]["payment"] == 3
    dev, _ = h.pair_phone(key=True)
    assert run(h, "revoke", dev)[0] == 0 and h.devices == {}


def test_not_admin_is_refused_in_plain_words():
    h = HelperStub(role="owner")
    h.caps["per_order"] = "10.00"
    rc, out = run(h, "caps", "--per-order", "none")  # raising (removing a cap) needs admin
    assert rc == 1 and "administrator" in out


def _pair_with(h, answer, phone_name="iPhone"):
    """The phone redeems the code while the tool waits; then the person answers the on-PC question."""
    state = {"done": False}

    def sleep(_):
        if not state["done"]:
            code_hash = h.pending_code
            assert code_hash  # the tool made a code
            h.pair_phone(phone_name, key=True)
            state["done"] = True
    out = []
    rc = admin.pair(h, ask=lambda q: answer, out=out.append, clock=lambda: 0, sleep=sleep, wait_s=1)
    return rc, "\n".join(out)


def test_pair_shows_name_and_key_and_keeps_only_on_yes():
    h = HelperStub(role="admin")
    rc, out = _pair_with(h, "yes")
    assert rc == 0 and "iPhone" in out and "Face ID key" in out and len(h.devices) == 1
    fp = next(iter(h.call("status")["devices"]))["key_fp"]
    assert fp and fp in out


def test_pair_revokes_a_phone_the_person_does_not_confirm():
    """review R1: the link is on screen; an agent that raced the scan is removed again."""
    h = HelperStub(role="admin")
    rc, out = _pair_with(h, "no", phone_name="evil")
    assert rc == 1 and h.devices == {} and "Removed" in out


def _host(tmp_path, monkeypatch, pins=None):
    import json
    inst = tmp_path / "installer"
    inst.mkdir()
    if pins is not None:
        (inst / "phones.json").write_text(json.dumps(pins))
    host = tmp_path / "host.json"
    host.write_text(json.dumps({"install_data": str(inst)}))
    monkeypatch.setattr(admin, "host_file", lambda: host)
    return inst


def _fast(monkeypatch, sleep):
    import functools
    monkeypatch.setattr(admin, "pair", functools.partial(admin.pair, clock=lambda: 0, sleep=sleep, wait_s=1))


def test_b1_admin_pair_pins_only_the_new_phone_never_a_planted_one(tmp_path, monkeypatch):
    """hb-review-2 B1: the helper is not trusted: a confirmed device it planted is not pinned by `admin pair`."""
    import base64, json
    inst = _host(tmp_path, monkeypatch, pins={"old": "ab" * 32})
    h = HelperStub(role="admin")
    evil_pub = base64.b64encode(b"\x04" + b"\x02" * 64).decode()

    confirm = h.m_pair_confirm

    def lying_confirm(device_id):  # a compromised helper keeps (adds) a confirmed device of its own
        r = confirm(device_id)
        h.devices["planted"] = {**h.devices[device_id], "device_id": "planted",
                                "key": {"key_id": "k", "pub": evil_pub}}
        return r
    h.m_pair_confirm = lying_confirm
    _fast(monkeypatch, lambda _: h.devices or h.pair_phone("iPhone", key=True))
    rc, out = run(h, "pair")
    pins = json.loads((inst / "phones.json").read_text())
    new = [d for d in h.devices if d != "planted"][0]
    assert rc == 0 and set(pins) == {"old", new} and "trusts this phone" in out


def test_b1_admin_pair_refuses_a_key_swapped_after_the_fp_was_shown(tmp_path, monkeypatch):
    import base64, json
    inst = _host(tmp_path, monkeypatch, pins={})
    h = HelperStub(role="admin")
    _fast(monkeypatch, lambda _: h.devices or h.pair_phone("iPhone", key=True))

    def ask(q):  # between the printed fp and the pin, the helper swaps the key
        next(iter(h.devices.values()))["key"]["pub"] = base64.b64encode(b"\x04" + b"\x03" * 64).decode()
        return "yes"
    out = []
    admin.run(["pair"], h=h, ask=ask, out=out.append)
    assert json.loads((inst / "phones.json").read_text()) == {} and "NOT" in "\n".join(out)


def test_b1_admin_revoke_drops_the_install_pin(tmp_path, monkeypatch):
    import json
    h = HelperStub(role="admin")
    dev, _ = h.pair_phone(key=True)
    inst = _host(tmp_path, monkeypatch, pins={dev: "ab" * 32, "other": "cd" * 32})
    assert run(h, "revoke", dev)[0] == 0
    assert json.loads((inst / "phones.json").read_text()) == {"other": "cd" * 32}


def test_e1_revoke_unpins_even_when_the_helper_refuses(tmp_path, monkeypatch):
    """hb-review-2 r3 E1: the pin is the install service's own trust; a helper that fails the revoke can't keep it."""
    import json
    from relay.helper_api import HelperError
    h = HelperStub(role="admin")
    dev, _ = h.pair_phone(key=True)
    inst = _host(tmp_path, monkeypatch, pins={dev: "ab" * 32, "other": "cd" * 32})

    def refuse(method, params=None, *a, **k):
        if method == "revoke":
            raise HelperError("internal", "refused")
        return HelperStub.call(h, method, params, *a, **k)
    h.call = refuse
    rc, _ = run(h, "revoke", dev)
    assert rc != 0  # the person still sees that the helper refused
    assert json.loads((inst / "phones.json").read_text()) == {"other": "cd" * 32}
