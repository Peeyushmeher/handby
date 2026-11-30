"""relay/helper/web.py: the phone-facing routes (plan §2b) against the contract stub. No phone, no network."""
import json
import ssl
import urllib.error
import urllib.request

import pytest

from relay.helper import web
from relay.helper_api import OWNER
from tests.helper_stub import HelperStub


def go(stub, verb, path, auth="", body=None, fails=None, ip="1.2.3.4"):
    raw = json.dumps(body).encode() if body is not None else b""
    return web.respond(stub, fails or web.Fails(), ip, verb, path, auth, raw)


def paired(stub, **extra):
    code = stub.dispatch("pair_code", {}, OWNER)["code"]
    st, out = go(stub, "POST", "/pair", body={"code": code, "device_name": "x" * 100, **extra})
    assert st == 200, out
    return out


def test_pair_token_key_stop_resume():
    s = HelperStub()
    p = paired(s)
    assert s.devices[p["device_id"]]["name"] == "x" * 64  # trimmed, as main.py did
    bearer = "Bearer " + p["secret"]
    for verb in ("GET", "POST"):  # the shipped app GETs /token
        st, out = go(s, verb, "/token", bearer)
        assert st == 200 and out["participantToken"].endswith(p["identity"])
    assert go(s, "POST", "/key", bearer, {"key_id": "k", "pub": "P1"}) == (200, {"ok": True})
    assert go(s, "POST", "/key", bearer, {"key_id": "k", "pub": "P2"})[0] == 409  # TOFU: a new key = pair again
    assert go(s, "POST", "/stop", bearer)[1]["stopped"] is True and s.stopped
    assert go(s, "POST", "/resume", bearer) == (200, {"stopped": False}) and not s.stopped


def test_pair_with_key_stores_it():
    s = HelperStub()
    p = paired(s, key_id="k1", pub="PUB")
    assert s.devices[p["device_id"]]["key"] == {"key_id": "k1", "pub": "PUB"}


def test_bad_secret_and_rate_limit():
    s, f = HelperStub(), web.Fails()
    paired(s)
    for _ in range(web.FAILS_PER_MIN):
        assert go(s, "GET", "/token", "Bearer nope", fails=f) == (401, {"error": "Scan again"})
    assert go(s, "GET", "/token", "Bearer nope", fails=f)[0] == 429
    assert go(s, "GET", "/token", "Bearer nope", fails=f, ip="5.6.7.8")[0] == 401  # per IP
    assert go(s, "POST", "/stop", "")[0] == 401  # no bearer
    assert go(s, "POST", "/pair", body={"code": "wrong"})[0] == 401


def test_bad_requests():
    s = HelperStub()
    assert go(s, "GET", "/pair")[0] == 404  # only /token takes GET
    assert go(s, "POST", "/nope")[0] == 404
    assert web.respond(s, web.Fails(), "ip", "POST", "/pair", "", b"[1]")[0] == 400
    assert web.respond(s, web.Fails(), "ip", "POST", "/pair", "", b"{nope")[0] == 400
    assert go(s, "POST", "/pair", body={"device_name": "p"})[0] == 400  # no code
    # the body can't supply the secret: only the Authorization header does
    p = paired(s)
    assert go(s, "POST", "/stop", "Bearer bad", {"secret": p["secret"]})[0] == 401


def test_tls_round_trip(tmp_path):
    """A real HTTPS request on 127.0.0.1 (ephemeral port)."""
    from relay import tls
    tls.ensure_cert(tmp_path, "127.0.0.1")
    site = web.PhoneSite(("127.0.0.1", 0), HelperStub(), web.CertContext(tmp_path))
    site.start()
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        url = f"https://127.0.0.1:{site.server_address[1]}/token"
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": "Bearer x"}),
                                   context=ctx, timeout=5)
        assert e.value.code == 401 and json.loads(e.value.read()) == {"error": "Scan again"}
    finally:
        site.stop()
