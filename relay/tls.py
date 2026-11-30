"""LAN self-signed TLS cert for the pair/token HTTPS server. The phone pins its SHA-256 (from the QR)."""
import datetime
import getpass
import hashlib
import ipaddress
import os
import ssl
import subprocess
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

# Apple rejects a non-system-trusted leaf valid > 825 days (HT 103769; iOS 26 errSecCertificateValidityPeriodTooLong).
# 397 = under the 398-day public limit too. The relay reissues it near expiry; the phone then has to pair again.
VALID_DAYS = 397
RENEW_DAYS = 30
MAX_DAYS = 825


# O-0138 M2: the relay's own writes (resolved path -> SHA-256), so a change made by anything else is noticed.
OWN_WRITES: dict[str, str] = {}
ON_WRITE: list = []  # callbacks(path): the approvals watcher keeps its saved baseline current (re-test F2/F3)


def write_private(path: Path, data: bytes) -> None:
    """Atomic write of an owner-only file: temp file locked down first, then filled, then os.replace."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        if os.name == "nt":
            user = f"{os.environ.get('USERDOMAIN', '')}\\{getpass.getuser()}".lstrip("\\")
            subprocess.run(["icacls", str(tmp), "/inheritance:r", "/grant:r", f"{user}:F"],
                           check=True, capture_output=True)
        os.write(fd, data)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    import hashlib
    OWN_WRITES[str(path.resolve())] = hashlib.sha256(data).hexdigest()
    for cb in list(ON_WRITE):
        cb(path)


def _san_for(host: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        return x509.DNSName(host)


def _fingerprint(cert: x509.Certificate) -> str:
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def _usable(c: x509.Certificate, now: datetime.datetime) -> bool:
    """Apple-acceptable lifetime and more than RENEW_DAYS left (a v0.1.x 10-year cert is not)."""
    return ((c.not_valid_after_utc - c.not_valid_before_utc).days <= MAX_DAYS
            and (c.not_valid_after_utc - now).days > RENEW_DAYS)


def cert_issue(dir: Path, now: datetime.datetime | None = None) -> str | None:
    """For doctor: None if the pairing cert is fine or not made yet, else what to do."""
    p = Path(dir) / "cert.pem"
    if not p.exists():
        return None
    try:
        c = x509.load_pem_x509_certificate(p.read_bytes())
    except ValueError:
        return "pairing certificate unreadable: restart the relay to replace it, then pair the phone again"
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if (c.not_valid_after_utc - c.not_valid_before_utc).days > MAX_DAYS:
        return ("pairing certificate is valid > 825 days, which iPhones reject: restart the relay to replace it, "
                "then pair the phone again")
    left = (c.not_valid_after_utc - now).days
    if left <= RENEW_DAYS:
        return (f"pairing certificate expires in {max(left, 0)} days: restart the relay to renew it, "
                "then pair the phone again")
    return None


def ensure_cert(dir: Path, host: str) -> tuple[Path, Path, str]:
    """(cert.pem, key.pem, sha256 hex of the cert DER). Reuses the existing cert if its SAN is `host` and it is
    _usable; otherwise makes a new one (new fingerprint: the phone pairs again)."""
    dir = Path(dir)
    cert_p, key_p = dir / "cert.pem", dir / "key.pem"
    want = _san_for(host)
    if cert_p.exists() and key_p.exists():
        try:
            c = x509.load_pem_x509_certificate(cert_p.read_bytes())
            if (list(c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value) == [want]
                    and _usable(c, datetime.datetime.now(datetime.timezone.utc))):
                return cert_p, key_p, _fingerprint(c)
        except (ValueError, x509.ExtensionNotFound):
            pass  # unreadable or foreign cert: replace it
    dir.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.datetime.now(datetime.timezone.utc)
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=VALID_DAYS))
        .add_extension(x509.SubjectAlternativeName([want]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(True, False, False, False, False, False, False, False, False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(ski, critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), critical=False)
        .sign(key, hashes.SHA256())
    )
    write_private(key_p, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    cert_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_p, key_p, _fingerprint(cert)


def ssl_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx
