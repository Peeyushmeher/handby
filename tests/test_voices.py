"""O-0146 voice picker: 5 free local Kokoro voices (2 women, 2 men, a butler blend), a snippet each, chosen on the
phone (topic `control`), saved on the computer."""
import asyncio
import json

import numpy as np

from relay import voices
from test_approvals import packet, wiring


class FakeKokoro:
    def get_voice_style(self, name):
        return {"bm_george": np.full((2, 3), 1.0, np.float32), "bm_daniel": np.full((2, 3), 2.0, np.float32)}[name]


def test_five_voices_two_women_two_men_and_a_butler():
    kinds = [v["kind"] for v in voices.VOICES]
    assert len(voices.VOICES) == 5 and kinds.count("woman") == 2 and kinds.count("man") == 2 and "butler" in kinds
    assert len({v["id"] for v in voices.VOICES}) == 5
    for v in voices.VOICES:
        assert abs(sum(v["blend"].values()) - 1) < 1e-9 and v["label"] in voices.snippet(v["id"])


def test_style_is_a_name_or_a_weighted_blend():
    assert voices.style(FakeKokoro(), "heart") == "af_heart"
    s = voices.style(FakeKokoro(), "butler")  # George 0.6 + Daniel 0.4 (the owner's pick)
    assert s.shape == (2, 3) and np.allclose(s, 0.6 * 1.0 + 0.4 * 2.0)


def test_choice_is_saved_and_falls_back_to_the_config_voice(tmp_path):
    assert voices.current(tmp_path, "af_heart") == "heart"  # config default maps onto the list
    assert voices.current(tmp_path, "bm_lewis") is None  # a custom config voice stays as it is
    voices.choose(tmp_path, "butler")
    assert voices.current(tmp_path, "af_heart") == "butler"
    (tmp_path / "voice.json").write_text('{"voice": "nope"}', encoding="utf-8")
    assert voices.current(tmp_path, "af_heart") == "heart"


def test_phone_preview_and_choose(tmp_path):
    async def run():
        w = wiring(tmp_path)
        w.phone_identity = "phone-dev1"
        w.store.add = None
        w.is_phone = lambda ident: ident == "phone-dev1"
        w.voice_id, w.preview_styles = "heart", {}
        w.kokoro = FakeKokoro()
        msg = lambda d: packet(d, "phone-dev1", "control")  # noqa: E731
        await w._on_control(msg({"action": "voice", "voice": "butler", "preview": True}))
        assert w.spoken == [voices.snippet("butler")] and w.voice_id == "heart"  # a preview changes nothing
        assert w.preview_styles[voices.snippet("butler")] is not None
        await w._on_control(msg({"action": "voice", "voice": "fenrir"}))
        assert w.voice_id == "fenrir" and json.loads((tmp_path / "voice.json").read_text())["voice"] == "fenrir"
        await w._on_control(msg({"action": "voice", "voice": "../evil"}))
        assert w.voice_id == "fenrir"
        await w._on_control(packet({"action": "voice", "voice": "bella"}, "someone-else", "control"))
        assert w.voice_id == "fenrir"  # only the paired phone
    asyncio.run(run())


def test_phone_list_matches_the_relay():
    """The iPhone's Settings list (VoiceSession.swift assistantVoices) uses the relay's ids, in the same order."""
    import re
    from pathlib import Path
    swift = (Path(__file__).resolve().parents[1] / "ios" / "BossVoice" / "VoiceSession.swift").read_text(encoding="utf-8")
    block = swift.split("let assistantVoices")[1].split("]\n")[0]
    assert re.findall(r'\("(\w+)", "', block) == [v["id"] for v in voices.VOICES]
