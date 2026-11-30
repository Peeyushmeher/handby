"""O-0138 S12: hash-locked dependencies per platform (every package, including indirect ones, with its wheel hash);
the installers use them with --require-hashes."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("lockreq", ROOT / "scripts" / "lock_requirements.py")
lock = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lock)

REPORT = {"install": [
    {"metadata": {"name": "Zeta-Pkg", "version": "1.0"},
     "download_info": {"url": "https://files.example/zeta.whl", "archive_info": {"hashes": {"sha256": "a" * 64}}}},
    {"metadata": {"name": "alpha", "version": "2.5"},
     "download_info": {"url": "https://files.example/alpha.whl", "archive_info": {"hashes": {"sha256": "b" * 64}}}},
]}


def test_lock_text_pins_every_package_with_its_hash():
    text = lock.lock_text(REPORT, "win_amd64")
    assert "alpha==2.5 \\\n    --hash=sha256:" + "b" * 64 in text
    assert "zeta-pkg==1.0 \\\n    --hash=sha256:" + "a" * 64 in text
    assert text.index("alpha==") < text.index("zeta-pkg==")  # sorted
    assert text.startswith("# ") and "win_amd64" in text


def test_a_package_without_a_hash_refuses_to_lock():
    import pytest
    bad = {"install": [{"metadata": {"name": "x", "version": "1"}, "download_info": {"url": "u"}}]}
    with pytest.raises(ValueError):
        lock.lock_text(bad, "win_amd64")


def test_the_committed_locks_cover_each_platform_and_installers_require_hashes():
    for target in lock.TARGETS:
        f = ROOT / "requirements-lock" / f"{target}.txt"
        assert f.exists(), target
        body = f.read_text(encoding="utf-8")
        assert "--hash=sha256:" in body and "faster-whisper==1.2.1" in body and "keyring==25.7.0" in body
    ps1, sh = (ROOT / "install.ps1").read_text(encoding="utf-8"), (ROOT / "install.sh").read_text(encoding="utf-8")
    assert "--require-hashes" in ps1 and "requirements-lock" in ps1
    assert "--require-hashes" in sh and "requirements-lock" in sh


def _entries(path):
    """Strict parse of a lock as pip reads it: comments, then `name==ver` + line continuation, `    --hash=sha256:<64 hex>` pairs."""
    import re
    lines = path.read_text(encoding="utf-8").splitlines()
    body = [ln for ln in lines if not ln.startswith("#")]
    assert body and len(body) % 2 == 0, path.name
    out = []
    for req, h in zip(body[::2], body[1::2]):
        assert re.fullmatch(r"[A-Za-z0-9._-]+==[A-Za-z0-9.]+ \\", req), f"{path.name}: {req!r}"
        assert re.fullmatch(r"    --hash=sha256:[0-9a-f]{64}", h), f"{path.name}: {h!r}"
        out.append((req, h))
    return out


def test_every_committed_lock_is_pip_parseable():
    # a hand edit once wrote a literal backslash-n instead of the line continuation; pip refused the file
    files = sorted((ROOT / "requirements-lock").glob("*.txt"))
    assert len(files) >= 4
    for f in files:
        assert "\\n" not in f.read_text(encoding="utf-8"), f.name
        _entries(f)


def test_helper_reqs_come_from_requirements_txt():
    assert lock.helper_reqs() == ["cryptography==50.0.2", "qrcode==8.2"]
