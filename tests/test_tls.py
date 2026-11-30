import getpass
import hashlib
import ipaddress
import os
import ssl
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography import x509

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from relay.tls import ensure_cert, ssl_context


def _san(cert_path):
    c = x509.load_pem_x509_certificate(cert_path.read_bytes())
    return c, c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value


def test_cert_has_san_ip(tmp_path):
    cert, key, _ = ensure_cert(tmp_path, "192.168.1.20")
    c, san = _san(cert)
    assert san.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("192.168.1.20")]
    assert 390 <= (c.not_valid_after_utc - c.not_valid_before_utc).days <= 397  # Apple: <= 825 (O-0051)
    ctx = ssl_context(cert, key)
    assert isinstance(ctx, ssl.SSLContext)


def test_cert_has_san_dns(tmp_path):
    cert, _, _ = ensure_cert(tmp_path, "my-pc.local")
    _, san = _san(cert)
    assert san.get_values_for_type(x509.DNSName) == ["my-pc.local"]


def test_reuse_same_host(tmp_path):
    a = ensure_cert(tmp_path, "10.0.0.5")
    b = ensure_cert(tmp_path, "10.0.0.5")
    assert a == b


def test_new_cert_when_host_changes(tmp_path):
    _, _, fp1 = ensure_cert(tmp_path, "10.0.0.5")
    cert, _, fp2 = ensure_cert(tmp_path, "10.0.0.6")
    assert fp1 != fp2
    _, san = _san(cert)
    assert san.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("10.0.0.6")]


def test_fingerprint_matches_der(tmp_path):
    cert, _, fp = ensure_cert(tmp_path, "127.0.0.1")
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    assert fp == hashlib.sha256(der).hexdigest()


def test_handshake_with_pinned_cert(tmp_path):
    # the same pinning the phone / e2e test does: cadata=pem + hostname check against the SAN
    import socket
    import threading

    cert, key, _ = ensure_cert(tmp_path, "127.0.0.1")
    srv_ctx = ssl_context(cert, key)
    ls = socket.create_server(("127.0.0.1", 0))
    port = ls.getsockname()[1]

    def serve():
        conn, _ = ls.accept()
        with srv_ctx.wrap_socket(conn, server_side=True) as s:
            s.sendall(b"ok")

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    cli = ssl.create_default_context(cadata=cert.read_text())
    with socket.create_connection(("127.0.0.1", port)) as raw:
        with cli.wrap_socket(raw, server_hostname="127.0.0.1") as s:
            assert s.recv(2) == b"ok"
    t.join(5)
    ls.close()


@pytest.mark.skipif(os.name != "nt", reason="icacls is Windows-only")
def test_key_file_owner_only(tmp_path):
    _, key, _ = ensure_cert(tmp_path, "127.0.0.1")
    out = subprocess.run(["icacls", str(key)], capture_output=True, text=True, check=True).stdout
    lines = [l.strip() for l in out.splitlines()[:-1] if l.strip()]  # last line is the summary
    lines[0] = lines[0][len(str(key)):].strip()
    assert len(lines) == 1, out
    assert lines[0].lower().startswith(f"{os.environ['USERDOMAIN']}\\{getpass.getuser()}:".lower()), out


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_key_file_owner_only_posix(tmp_path):
    _, key, _ = ensure_cert(tmp_path, "127.0.0.1")
    assert key.stat().st_mode & 0o077 == 0


def test_long_or_expiring_cert_is_replaced_and_flagged(tmp_path, monkeypatch):
    """O-0051: v0.1.x made 10-year certs, which iPhones reject (> 825 days). Reuse only a short, fresh one."""
    import datetime
    from relay import tls
    monkeypatch.setattr(tls, "VALID_DAYS", 3650)
    _, _, old = ensure_cert(tmp_path, "192.0.2.7")
    assert "825" in tls.cert_issue(tmp_path)
    monkeypatch.setattr(tls, "VALID_DAYS", 20)
    _, _, short = ensure_cert(tmp_path, "192.0.2.7")
    assert short != old and "expires in" in tls.cert_issue(tmp_path)
    monkeypatch.setattr(tls, "VALID_DAYS", 397)
    _, _, fresh = ensure_cert(tmp_path, "192.0.2.7")
    assert fresh != short and tls.cert_issue(tmp_path) is None
    assert ensure_cert(tmp_path, "192.0.2.7")[2] == fresh  # still reused while fresh
    later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=380)
    assert "expires in" in tls.cert_issue(tmp_path, now=later)
    assert tls.cert_issue(tmp_path / "none") is None


def test_ios_ats_allows_pinned_self_signed_to_raw_ips():
    """O-0051: a real iPhone refused pinned https to a 100.x IP with only NSAllowsLocalNetworking (-1200).
    NSAllowsArbitraryLoads is ignored whenever a fine-grained ATS key is present, so none may come back."""
    import plistlib
    ats = plistlib.loads((Path(__file__).resolve().parent.parent / "ios/BossVoice/Info.plist").read_bytes())[
        "NSAppTransportSecurity"]
    assert ats == {"NSAllowsArbitraryLoads": True}
