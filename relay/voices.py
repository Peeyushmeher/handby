"""O-0146 voice picker: five free local Kokoro voices. The phone's Settings plays a snippet of each and picks one
(topic `control`: {"action": "voice", "voice": id, "preview": bool}); the choice is saved in <home>/voice.json.
ponytail: the owner's butler pick is a fixed blend (George 0.6 + Daniel 0.4, O-0105); more voices = more rows here.
"""
from __future__ import annotations

import json
from pathlib import Path

VOICES = [
    {"id": "heart", "label": "Heart", "kind": "woman", "blend": {"af_heart": 1.0}},
    {"id": "bella", "label": "Bella", "kind": "woman", "blend": {"af_bella": 1.0}},
    {"id": "michael", "label": "Michael", "kind": "man", "blend": {"am_michael": 1.0}},
    {"id": "fenrir", "label": "Fenrir", "kind": "man", "blend": {"am_fenrir": 1.0}},
    {"id": "butler", "label": "Butler", "kind": "butler", "blend": {"bm_george": 0.6, "bm_daniel": 0.4}},
]
BY_ID = {v["id"]: v for v in VOICES}


def snippet(vid: str) -> str:
    return f"Hi, I'm {BY_ID[vid]['label']}. Tell me what you need, and I'll take care of it."


def style(kokoro, vid: str):
    """A Kokoro voice name, or a blended style array (Kokoro.create accepts both)."""
    blend = BY_ID[vid]["blend"]
    if len(blend) == 1:
        return next(iter(blend))
    return sum(kokoro.get_voice_style(name) * w for name, w in blend.items())


def current(home: Path, config_voice: str) -> str | None:
    """The saved pick; else the list entry matching the config's voice; None = a custom config voice, keep it."""
    try:
        vid = json.loads((Path(home) / "voice.json").read_text(encoding="utf-8")).get("voice")
        if vid in BY_ID:
            return vid
    except (OSError, ValueError, AttributeError):
        pass
    return next((v["id"] for v in VOICES if v["blend"] == {config_voice: 1.0}), None)


def choose(home: Path, vid: str) -> None:
    if vid not in BY_ID:
        raise ValueError(f"voice is one of {', '.join(BY_ID)}")
    (Path(home) / "voice.json").write_text(json.dumps({"voice": vid}) + "\n", encoding="utf-8")
