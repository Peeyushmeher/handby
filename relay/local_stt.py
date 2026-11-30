"""Local speech-to-text: faster-whisper (MIT, github.com/SYSTRAN/faster-whisper) on the CPU.

Used when there is no Deepgram key, or Deepgram stops working (credit used up, bad key, no network).
Whisper is not streaming: the mic is cut into utterances at short pauses and each one is transcribed whole,
so words arrive a moment after each pause instead of while you talk. The model downloads once, on first use.
"""
import array
import asyncio
import math
import os
from pathlib import Path

MODEL = "small"  # ponytail: one size; "base" if a slow PC needs it, "medium" if accuracy does
RATE = 16000
LEVEL = 300          # int16 RMS that counts as speech (ponytail: fixed; a noisy room may need more)
END_SILENCE_S = 0.7  # this much quiet after speech ends an utterance
MAX_S = 20           # an utterance is cut here even without a pause
MIN_SPEECH_S = 0.25  # shorter blips (a click, a cough) are dropped


def rms(pcm: bytes) -> float:
    a = array.array("h", pcm[: len(pcm) // 2 * 2])
    return math.sqrt(sum(x * x for x in a) / len(a)) if a else 0.0


class Segmenter:
    """Feed 16 kHz mono int16 frames; get back whole utterances (bytes) at each pause."""

    def __init__(self):
        self.buf, self.speech_s, self.quiet_s = bytearray(), 0.0, 0.0

    def feed(self, pcm: bytes) -> bytes | None:
        dur = len(pcm) / 2 / RATE
        loud = rms(pcm) >= LEVEL
        if not self.buf and not loud:
            return None  # silence before anyone speaks
        self.buf += pcm
        self.speech_s += dur if loud else 0
        self.quiet_s = 0.0 if loud else self.quiet_s + dur
        if self.quiet_s >= END_SILENCE_S or len(self.buf) / 2 / RATE >= MAX_S:
            return self.flush()
        return None

    def flush(self) -> bytes | None:
        out, enough = bytes(self.buf), self.speech_s >= MIN_SPEECH_S
        self.buf, self.speech_s, self.quiet_s = bytearray(), 0.0, 0.0
        return out if enough else None


class LocalSTT:
    def __init__(self, models_dir: Path):
        self.dir, self._model, self._lock = Path(models_dir) / "whisper", None, asyncio.Lock()

    def _load(self):
        if self._model is None:
            # no Hugging Face telemetry (Handby sends none); quiet its symlink / no-token warnings
            for k, v in (("HF_HUB_DISABLE_TELEMETRY", "1"), ("HF_HUB_DISABLE_SYMLINKS_WARNING", "1"),
                         ("HF_HUB_VERBOSITY", "error"), ("HF_HUB_DISABLE_IMPLICIT_TOKEN", "1")):
                os.environ.setdefault(k, v)
            from faster_whisper import WhisperModel  # heavy import: only when local STT is used
            self._model = WhisperModel(MODEL, device="cpu", compute_type="int8", download_root=str(self.dir))
        return self._model

    def transcribe_sync(self, pcm: bytes) -> str:
        import numpy as np
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        segs, _ = self._load().transcribe(audio, language="en", beam_size=1, vad_filter=False,
                                          condition_on_previous_text=False)
        return " ".join(s.text.strip() for s in segs).strip()

    async def transcribe(self, pcm: bytes) -> str:
        async with self._lock:  # one at a time: utterances stay in order
            return await asyncio.to_thread(self.transcribe_sync, pcm)
