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

SCRIPTS = {"BROWSER_URL": card.BROWSER_URL}  # O-0221: typing is the JXA card call now (test_desktop checks it)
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
