"""scripts/build_release.py: the zip a user double-clicks from."""
import importlib.util
import shutil
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("build_release", ROOT / "scripts" / "build_release.py")
br = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(br)


def test_zip_has_wrappers_on_top_with_exec_bits(tmp_path):
    src = tmp_path / "src"
    (src / "scripts").mkdir(parents=True)
    (src / "bin").mkdir()
    (src / "install.sh").write_bytes(b"#!/bin/bash\r\necho hi\r\n")  # what a Windows autocrlf checkout holds
    (src / "bin" / "handby.py").write_text("", encoding="utf-8")
    (src / "untracked.txt").write_text("", encoding="utf-8")
    for w in br.WRAPPERS:
        shutil.copy(ROOT / "scripts" / w, src / "scripts" / w)
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    subprocess.run(["git", "-C", str(src), "add", "install.sh", "bin", "scripts"], check=True)
    z = br.build(src, "9.9.9", tmp_path / "out")
    with zipfile.ZipFile(z) as zf:
        modes = {i.filename: (i.external_attr >> 16) & 0o777 for i in zf.infolist()}
    top = "handby-v9.9.9/"
    assert modes[top + "Install Handby.command"] == 0o755 and modes[top + "install.sh"] == 0o755
    assert modes[top + "Install Handby.cmd"] == 0o644 and modes[top + "bin/handby.py"] == 0o644
    assert modes[top + "Uninstall Handby.command"] == 0o755 and modes[top + "Uninstall Handby.cmd"] == 0o644
    assert top + "untracked.txt" not in modes
    with zipfile.ZipFile(z) as zf:
        assert b"\r" not in zf.read(top + "install.sh") and b"\r" not in zf.read(top + "Install Handby.command")
    sums = (tmp_path / "out" / "SHA256SUMS").read_text(encoding="utf-8")
    assert sums.endswith("  handby-v9.9.9.zip\n") and sums.count("\n") == 1
    br.build(src, "9.9.9", tmp_path / "out")  # rebuild replaces its line, never duplicates it
    assert (tmp_path / "out" / "SHA256SUMS").read_text(encoding="utf-8").count("\n") == 1


def test_one_click_uninstallers_offer_the_choices():
    """O-0117: double-click to remove; asks first: Handby only / + Tailscale / + Claude / everything / cancel.
    They look for the program where the installers put it."""
    win = (ROOT / "scripts" / "Uninstall Handby.cmd").read_text(encoding="utf-8")
    mac = (ROOT / "scripts" / "Uninstall Handby.command").read_text(encoding="utf-8")
    assert "%LOCALAPPDATA%" in win and "Join-Path $env:LOCALAPPDATA $AppName" in (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert 'Library/Application Support/$APP' in mac and 'Library/Application Support/$APP_NAME' in (ROOT / "install.sh").read_text(encoding="utf-8")
    for text in (win, mac):
        assert "uninstall --purge" in text and "--also tailscale" in text and "--also claude" in text
        assert "Cancel" in text and "Nothing removed" in text
    assert b"\r" not in (ROOT / "scripts" / "Uninstall Handby.command").read_bytes()


def test_one_line_bootstrap_and_no_question_wrappers():
    """O-0117: `irm <url>/get.ps1 | iex` / `curl -fsSL <url>/get.sh | sh` downloads the release zip, checks its
    SHA-256 against SHA256SUMS, unpacks it and runs the installer with defaults (no questions)."""
    ps = (ROOT / "get.ps1").read_text(encoding="utf-8")
    sh = (ROOT / "get.sh").read_text(encoding="utf-8")
    for text in (ps, sh):
        assert "SHA256SUMS" in text and "HANDBY_RELEASE_URL" in text and "--non-interactive" in text
    assert "Get-FileHash" in ps and "install.ps1" in ps and "-Yes" in ps
    assert "shasum -a 256" in sh and "install.sh" in sh and "--yes" in sh
    assert b"\r" not in (ROOT / "get.sh").read_bytes()
    win = (ROOT / "scripts" / "Install Handby.cmd").read_text(encoding="utf-8")
    mac = (ROOT / "scripts" / "Install Handby.command").read_text(encoding="utf-8")
    assert "-Yes --non-interactive" in win and "--yes --non-interactive" in mac
