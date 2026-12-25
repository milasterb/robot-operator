"""Speech in and out for the robot's own microphone and speaker.

The robot (onboard/voice) listens for the wake word itself and sends only
the sentence that follows, as a short WAV. Here on the notebook:

    Ears   WAV -> text     faster-whisper (runs on the GPU if there is one)
    Mouth  text -> WAV     Piper, a Czech or English neural voice

Both are optional. Without them the panel works exactly as before; only the
robot's microphone needs them. Install on the notebook:

    pip install -r requirements-voice.txt

and download a Piper voice (two files, .onnx and .onnx.json), for example
cs_CZ-jirka-medium, then point PIPER_VOICE_CS at the .onnx file.

    STT_MODEL        small (default), medium, large-v3 ... larger = better Czech
    STT_DEVICE       auto (default), cuda or cpu
    STT_COMPUTE      auto (default): the fastest the hardware has, int8 on a Pi
    PIPER_VOICE_CS   path to the Czech .onnx voice
    PIPER_VOICE_EN   path to the English .onnx voice
"""
from __future__ import annotations

import io
import os
import re
import threading
import wave
from array import array

RATE = 16000

# Whisper's well-known inventions on near-silence, mostly from subtitled
# training data. A sentence that is only one of these was not said.
PHANTOMS = (
    "titulky vytvořil", "titulky", "děkuji za pozornost", "děkuji za sledování",
    "thank you for watching", "thanks for watching", "subtitles by",
)

# A token must never be spoken, even if a model slipped and repeated one.
_TOKEN = re.compile(r"\(?\btoken(?:em)?\s+[A-Za-z0-9_-]{6,}\)?", re.IGNORECASE)


def read_wav(data: bytes) -> array:
    """16-bit mono samples at 16 kHz from a WAV file, or ValueError."""
    try:
        with wave.open(io.BytesIO(data)) as w:
            if w.getsampwidth() != 2 or w.getnchannels() != 1 or w.getframerate() != RATE:
                raise ValueError("expected 16 kHz mono 16-bit")
            samples = array("h")
            samples.frombytes(w.readframes(w.getnframes()))
            return samples
    except (wave.Error, EOFError) as e:
        raise ValueError(str(e)) from e


def write_wav(samples: bytes, rate: int, channels: int = 1) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples)
    return out.getvalue()


def clean_transcript(text: str) -> str:
    text = " ".join(text.split()).strip()
    bare = text.lower().strip(" .!?…")
    if not bare or any(bare == p or bare.startswith(p) for p in PHANTOMS):
        return ""
    return text


def speakable(text: str) -> str:
    return " ".join(_TOKEN.sub("", text).split())


class Ears:
    """Speech to text. The model loads on first use, not at startup."""

    def __init__(self) -> None:
        self.size = os.environ.get("STT_MODEL", "small")
        self.device = os.environ.get("STT_DEVICE", "auto")
        self.compute = os.environ.get("STT_COMPUTE", "auto")
        self._model = None
        self._lock = threading.Lock()
        self.problem: str | None = None
        try:
            import faster_whisper  # noqa: F401
        except ImportError as e:
            self.problem = f"faster-whisper ({e})"

    @property
    def available(self) -> bool:
        return self.problem is None

    def _load(self):
        if self._model is None:
            from faster_whisper import WhisperModel

            self._model = WhisperModel(self.size, device=self.device, compute_type=self.compute)
        return self._model

    def transcribe(self, samples: array, language: str, hint: str = "") -> str:
        """Text of one utterance. hint (place names) nudges the spelling."""
        import numpy as np

        audio = np.frombuffer(samples.tobytes(), dtype=np.int16).astype(np.float32) / 32768.0
        with self._lock:   # one GPU, one utterance at a time
            segments, _ = self._load().transcribe(
                audio, language=language, beam_size=5, vad_filter=True,
                condition_on_previous_text=False, initial_prompt=hint or None,
            )
            text = " ".join(s.text for s in segments)
        return clean_transcript(text)


class Mouth:
    """Text to speech with Piper. Returns WAV bytes, or None if no voice."""

    def __init__(self) -> None:
        self.paths = {
            "cs": os.environ.get("PIPER_VOICE_CS", ""),
            "en": os.environ.get("PIPER_VOICE_EN", ""),
        }
        self._voices: dict[str, object] = {}
        self._lock = threading.Lock()

    def available(self, language: str) -> bool:
        return bool(self.paths.get(language)) and os.path.exists(self.paths[language])

    def _voice(self, language: str):
        if language not in self._voices:
            try:
                from piper_tts import PiperVoice      # piper-tts 1.4 and newer
            except ImportError:
                from piper import PiperVoice

            self._voices[language] = PiperVoice.load(self.paths[language])
        return self._voices[language]

    def wav(self, text: str, language: str) -> bytes | None:
        text = speakable(text)
        if not text or not self.available(language):
            return None
        with self._lock:
            voice = self._voice(language)
            out = io.BytesIO()
            with wave.open(out, "wb") as w:
                # piper-tts 1.3+ names it synthesize_wav; older releases synthesize
                if hasattr(voice, "synthesize_wav"):
                    voice.synthesize_wav(text, w)
                else:
                    voice.synthesize(text, w)
            return out.getvalue()
