"""Microphone and speaker: the reSpeaker as the Pi sees it, a USB sound card.

Which USB port it sits in does not matter. ALSA names the card after the
device, so it is found by name ("reSpeaker", "XVF", "XMOS"), or by whatever
VOICE_DEVICE says. `python -m onboard.voice --list` shows what the Pi sees.

Depending on the firmware the card offers 2 or 6 input channels, at 16 or
48 kHz. We open it the way it is, take one channel (VOICE_CHANNEL) and bring
it down to 16 kHz mono, which is what both detectors and Whisper want.
"""
from __future__ import annotations

import io
import queue
import wave
from array import array

from .listen import FRAME, RATE, decimate, pick_channel

NAMES = ("respeaker", "xvf", "xmos")


def find_device(want: str = "", kind: str = "input"):
    """(index, info) of the reSpeaker, or of the device whose name contains
    `want`. kind is 'input' or 'output'."""
    import sounddevice as sd

    needles = [want.lower()] if want else list(NAMES)
    key = "max_input_channels" if kind == "input" else "max_output_channels"
    for index, info in enumerate(sd.query_devices()):
        if info[key] > 0 and any(n in info["name"].lower() for n in needles):
            return index, info
    return None, None


def list_devices() -> str:
    import sounddevice as sd

    lines = []
    for index, info in enumerate(sd.query_devices()):
        mark = "  <- reSpeaker" if any(n in info["name"].lower() for n in NAMES) else ""
        lines.append(f"{index:3}  in:{info['max_input_channels']} out:{info['max_output_channels']}"
                     f"  {int(info['default_samplerate'])} Hz  {info['name']}{mark}")
    return "\n".join(lines)


def _rate_for(device: int, channels: int, kind: str) -> int:
    """16 kHz if the card takes it, otherwise its own default rate."""
    import sounddevice as sd

    check = sd.check_input_settings if kind == "input" else sd.check_output_settings
    try:
        check(device=device, channels=channels, samplerate=RATE, dtype="int16")
        return RATE
    except Exception:
        return int(sd.query_devices(device)["default_samplerate"])


def default_channel(channels: int) -> int:
    """The channel to listen to when VOICE_CHANNEL does not say.

    Both USB firmwares put the signal processed for speech recognition (ASR)
    on channel 1: the 2-channel one as 0 conference / 1 ASR, the 6-channel one
    as 0 conference / 1 ASR / 2-5 raw microphones. A card with one channel
    has only channel 0."""
    return 1 if channels >= 2 else 0


class Mic:
    """Yields 16 kHz mono frames of 80 ms from one channel of the card."""

    def __init__(self, device: int, channel: int | None = None) -> None:
        import sounddevice as sd

        info = sd.query_devices(device)
        self.device = device
        self.channels = int(info["max_input_channels"])
        self.channel = channel if channel is not None else default_channel(self.channels)
        self.rate = _rate_for(device, self.channels, "input")
        if self.rate % RATE:
            raise RuntimeError(f"the card runs at {self.rate} Hz, which is not a multiple "
                               f"of 16 kHz; set a 16 or 48 kHz firmware")
        self.factor = self.rate // RATE
        self._queue: queue.Queue[bytes] = queue.Queue(maxsize=200)
        # No stream here. PortAudio opens the card when a stream is created,
        # not when it starts, and an ALSA hw device takes one client at a
        # time: a stream made here would hold the card, and record() (--test)
        # would then fail with "Device unavailable".

    def _open(self):
        import sounddevice as sd

        return sd.InputStream(
            device=self.device, channels=self.channels, samplerate=self.rate, dtype="int16",
            blocksize=FRAME * self.factor, callback=self._callback,
        )

    def _callback(self, data, frames, time, status) -> None:
        try:
            self._queue.put_nowait(bytes(data))
        except queue.Full:   # the loop fell behind: drop audio, never block the card
            pass

    def frames(self):
        pending = array("h")
        with self._open():
            while True:
                block = array("h")
                block.frombytes(self._queue.get())
                mono = decimate(pick_channel(block, self.channels, self.channel), self.factor)
                pending.extend(mono)
                while len(pending) >= FRAME:
                    yield pending[:FRAME]
                    del pending[:FRAME]

    def record(self, seconds: float):
        """All channels for a few seconds, for --test: list of arrays."""
        import sounddevice as sd

        data = sd.rec(int(seconds * self.rate), samplerate=self.rate,
                      channels=self.channels, dtype="int16", device=self.device)
        sd.wait()
        flat = array("h")
        flat.frombytes(data.tobytes())
        return [pick_channel(flat, self.channels, c) for c in range(self.channels)]


class Speaker:
    def __init__(self, device: int) -> None:
        import sounddevice as sd

        info = sd.query_devices(device)
        self.device = device
        self.channels = min(2, int(info["max_output_channels"]))
        self.rate = _rate_for(device, self.channels, "output")

    def play_wav(self, data: bytes) -> None:
        with wave.open(io.BytesIO(data)) as w:
            rate, channels = w.getframerate(), w.getnchannels()
            raw = w.readframes(w.getnframes())
        self.play(raw, rate, channels)

    def play(self, raw: bytes, rate: int, channels: int = 1) -> None:
        """Blocks until played, or until stop() is called from elsewhere."""
        import numpy as np
        import sounddevice as sd

        audio = np.frombuffer(raw, dtype=np.int16).reshape(-1, channels).mean(axis=1)
        if rate != self.rate:   # Piper speaks at 22.05 kHz; the card may not
            n = int(len(audio) * self.rate / rate)
            audio = np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio)
        out = np.repeat(audio.astype(np.int16)[:, None], self.channels, axis=1)
        sd.play(out, self.rate, device=self.device)
        sd.wait()

    def tone(self, freq: float = 880.0, seconds: float = 0.12, volume: float = 0.3) -> None:
        import numpy as np

        t = np.arange(int(self.rate * seconds)) / self.rate
        fade = np.minimum(1.0, np.minimum(t, seconds - t) / 0.01)   # no clicks
        wave_ = (np.sin(2 * np.pi * freq * t) * fade * volume * 32767).astype(np.int16)
        self.play(wave_.tobytes(), self.rate, 1)

    @staticmethod
    def stop() -> None:
        import sounddevice as sd

        sd.stop()
