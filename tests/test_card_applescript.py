"""hb-mac: the Mac card-fill AppleScripts in relay/card.py must compile. `tell application a` (a variable) loads no
app dictionary, so a Chromium-only term like `active tab` there is a compile error; use the raw codes."""
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from relay import card  # noqa: E402

SCRIPTS = {"BROWSER_URL": card.BROWSER_URL, "TYPE_ON_SITE": card.TYPE_ON_SITE}
VAR_TELL = re.compile(r"\btell application (?!\")\w+")  # tell application <variable>, not "Name"


@pytest.mark.parametrize("name", SCRIPTS)
def test_no_app_only_terms_inside_a_variable_tell(name):
    for line in SCRIPTS[name].splitlines():
        if VAR_TELL.search(line):
            assert "active tab" not in line, f"{name}: {line.strip()!r} won't compile (use «class acTa»)"


@pytest.mark.skipif(sys.platform != "darwin", reason="osacompile is macOS only")
@pytest.mark.parametrize("name", SCRIPTS)
def test_scripts_compile(tmp_path, name):
    src = tmp_path / f"{name}.applescript"
    src.write_text(SCRIPTS[name], encoding="utf-8")
    r = subprocess.run(["osacompile", "-o", str(tmp_path / f"{name}.scpt"), str(src)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def _script_host(url: str) -> str | None:
    """TYPE_ON_SITE's host steps, run line by line in Python: None = the script refuses."""
    lines = [l.strip() for l in card.TYPE_ON_SITE.splitlines()]
    i = lines.index("set h to text item 3 of u")
    h = url.split("/")[2]
    for line in lines[i + 1:]:
        if line == 'if h contains "@" then return "refused:" & a':
            if "@" in h:
                return None
        elif line == "set h to text item 1 of h":
            h = h.split(":")[0]
        elif line.startswith("if not (h is site"):
            return h
    raise AssertionError("no host compare found")


def test_type_on_site_refuses_userinfo_before_the_host_compare():
    """hb-mac (live): https://shop.example:x@evil.example:8443/ was read as host shop.example, so the in-script
    re-check (the guard against a tab switch between Python's check and the keystrokes) would type into evil."""
    assert _script_host("https://shop.example:x@evil.example:8443/") is None
    assert _script_host("https://user@evil.example/") is None
    assert _script_host("https://www.shop.example:443/checkout") == "www.shop.example"
    assert card.on_site("https://shop.example:x@evil.example:8443/", "shop.example") is False  # Python's own check
