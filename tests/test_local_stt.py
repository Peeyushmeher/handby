"""Local speech-to-text (O-0135 follow-up): no Deepgram key, or Deepgram failing -> faster-whisper."""
import array
import math
import os

import pytest

from relay import local_stt
from relay.local_stt import RATE, Segmenter


def tone(seconds, amp):
    n = int(seconds * RATE)
    return array.array("h", (int(amp * math.sin(2 * math.pi * 220 * i / RATE)) for i in range(n))).tobytes()


def frames(pcm, ms=20):
    step = RATE * ms // 1000 * 2
    return [pcm[i:i + step] for i in range(0, len(pcm), step)]


def test_segmenter_cuts_at_a_pause_and_drops_blips():
    s, got = Segmenter(), []
    for f in frames(tone(0.5, 0) + tone(1.0, 3000) + tone(1.0, 0) + tone(0.1, 3000) + tone(1.0, 0)):
        if (u := s.feed(f)) is not None:
            got.append(u)
    assert len(got) == 1  # the 1 s of speech; the 0.1 s blip is dropped
    assert 1.0 <= len(got[0]) / 2 / RATE <= 1.0 + local_stt.END_SILENCE_S + 0.05


def test_segmenter_cuts_a_long_utterance_and_flushes_on_mute():
    s = Segmenter()
    outs = [u for f in frames(tone(local_stt.MAX_S + 2, 3000)) if (u := s.feed(f))]
    assert len(outs) == 1 and abs(len(outs[0]) / 2 / RATE - local_stt.MAX_S) < 0.05
    assert s.flush() is not None  # the 2 s still buffered go out when the phone mutes
    assert s.flush() is None


@pytest.mark.skipif(not os.environ.get("HANDBY_LIVE_STT"), reason="downloads the Whisper model; HANDBY_LIVE_STT=1")
def test_live_whisper_hears_kokoro(tmp_path):
    """Kokoro says a sentence, resampled to the phone's 16 kHz, and local Whisper must hear the words."""
    import numpy as np
    from pathlib import Path
    from kokoro_onnx import Kokoro
    m = Path.home() / ".handby" / "models"
    audio, sr = Kokoro(str(m / "kokoro-v1.0.onnx"), str(m / "voices-v1.0.bin")).create(
        "Make a file called hello on the desktop.", voice="af_heart")
    x = np.interp(np.arange(0, len(audio), sr / RATE), np.arange(len(audio)), audio)
    pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()
    text = local_stt.LocalSTT(tmp_path).transcribe_sync(pcm).lower()
    assert "file" in text and "hello" in text and "desktop" in text, text
