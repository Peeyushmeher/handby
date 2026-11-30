"""2026-11-30 tester report: tapping "Photo or video" did nothing. A PhotosPicker inside a SwiftUI Menu is torn down
when the menu closes, so its sheet never opens. The menu item must only set a flag; .photosPicker presents."""
import re
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "ios" / "BossVoice" / "BossVoiceApp.swift"


def test_photo_picker_is_presented_outside_any_menu():
    src = APP.read_text(encoding="utf-8")
    assert "PhotosPicker(" not in src  # the view form; only the modifier is allowed in this file
    assert re.search(r"\.photosPicker\(isPresented: \$pickingPhoto, selection: \$pick", src)
    assert "Button { pickingPhoto = true }" in src
