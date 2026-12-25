"""When to listen, and when a sentence has ended. Pure Python, no hardware.

Audio arrives in frames of 80 ms (1280 samples at 16 kHz). For every frame
the client also passes two verdicts from the detectors: how sure the wake
word model is (0..1) and whether the stop word was heard. The Listener turns
that stream into a few events:

    ("stop", None)          the stop word, at any time, wake word or not
    ("wake", None)          the wake word: start recording a sentence
    ("utterance", samples)  the sentence after it has ended
    ("timeout", None)       woken, but nobody said anything

Nothing here imports numpy or sounddevice, so it can be tested anywhere.
"""
from __future__ import annotations

import math
from array import array

RATE = 16000
FRAME = 1280                      # 80 ms, what openWakeWord expects
FRAME_SECONDS = FRAME / RATE


def rms(frame: array) -> float:
    """Loudness of one frame (root mean square of the samples)."""
    if not frame:
        return 0.0
    return math.sqrt(sum(s * s for s in frame) / len(frame))


def pick_channel(interleaved: array, channels: int, index: int) -> array:
    """One channel out of interleaved multichannel samples."""
    if channels == 1:
        return interleaved
    return interleaved[index::channels]


def decimate(samples: array, factor: int) -> array:
    """Lower the sample rate by a whole factor (48 kHz -> 16 kHz is 3).

    Averaging each group of samples is a crude low-pass filter, but speech
    has little energy above 8 kHz and both detectors only look below it.
    """
    if factor == 1:
        return samples
    usable = len(samples) - len(samples) % factor
    return array("h", (
        int(sum(samples[i:i + factor]) / factor) for i in range(0, usable, factor)
    ))


def circular_mean(angles: list[float]) -> float | None:
    """Average direction in degrees: 350° and 10° average to 0°, not 180°."""
    if not angles:
        return None
    s = sum(math.sin(math.radians(a)) for a in angles)
    c = sum(math.cos(math.radians(a)) for a in angles)
    if abs(s) < 1e-9 and abs(c) < 1e-9:
        return None
    return round(math.degrees(math.atan2(s, c)), 6) % 360.0


class Listener:
    IDLE = "idle"
    LISTENING = "listening"

    def __init__(
        self,
        wake_threshold: float = 0.5,
        start_timeout: float = 4.0,    # woken, but silence this long: give up
        end_silence: float = 0.8,      # this much quiet after speech ends a sentence
        max_length: float = 10.0,      # a sentence is never longer than this
        min_speech: float = 0.25,      # less voiced audio than this is not a sentence
        cooldown: float = 1.0,         # ignore the wake word right after an event
        min_level: float = 300.0,      # never treat anything quieter as speech
    ) -> None:
        self.wake_threshold = wake_threshold
        self.start_timeout = start_timeout
        self.end_silence = end_silence
        self.max_length = max_length
        self.min_speech = min_speech
        self.cooldown = cooldown
        self.min_level = min_level

        self.state = self.IDLE
        # Set by the client while it waits for the host or plays an answer:
        # the wake word is ignored then, the stop word never is.
        self.busy = False
        self.noise = min_level / 2.5   # running estimate of the room's quiet
        self._clock = 0.0
        self._quiet_until = 0.0
        self._reset_sentence()

    # ------------------------------------------------------------------ #

    @property
    def wants_wake(self) -> bool:
        """Whether the wake word model needs to run on this frame at all."""
        return self.state == self.IDLE and not self.busy and self._clock >= self._quiet_until

    @property
    def speech_level(self) -> float:
        return max(self.noise * 2.5, self.min_level)

    def feed(self, frame: array, wake_score: float = 0.0, stop: bool = False):
        """One 80 ms frame in, at most one event out."""
        self._clock += FRAME_SECONDS
        level = rms(frame)

        if stop:
            self.state = self.IDLE
            self._reset_sentence()
            self._quiet_until = self._clock + self.cooldown
            return ("stop", None)

        if self.state == self.IDLE:
            self._learn_noise(level)
            if self.wants_wake and wake_score >= self.wake_threshold:
                self.state = self.LISTENING
                self._reset_sentence()
                return ("wake", None)
            return None

        return self._record(frame, level)

    # ------------------------------------------------------------------ #

    def _learn_noise(self, level: float) -> None:
        # Follow the room quickly downwards and slowly upwards, so one loud
        # sentence nearby does not make the robot deaf for a minute.
        rate = 0.05 if level < self.noise else 0.005
        self.noise += rate * (level - self.noise)

    def _reset_sentence(self) -> None:
        self._audio = array("h")
        self._elapsed = 0.0
        self._voiced = 0.0
        self._last_voice: float | None = None

    def _record(self, frame: array, level: float):
        self._audio.extend(frame)
        self._elapsed += FRAME_SECONDS
        if level >= self.speech_level:
            self._voiced += FRAME_SECONDS
            self._last_voice = self._elapsed

        spoke = self._voiced >= self.min_speech
        if spoke and self._elapsed - self._last_voice >= self.end_silence:
            return self._finish()
        if self._elapsed >= self.max_length:
            return self._finish() if spoke else self._give_up()
        if not spoke and self._elapsed >= self.start_timeout:
            return self._give_up()
        return None

    def _finish(self):
        # Keep a little of the silence after the last word, cut the rest.
        keep = int((self._last_voice + 0.3) * RATE)
        audio = self._audio[:keep]
        self.state = self.IDLE
        self._reset_sentence()
        self._quiet_until = self._clock + self.cooldown
        return ("utterance", audio)

    def _give_up(self):
        self.state = self.IDLE
        self._reset_sentence()
        self._quiet_until = self._clock + self.cooldown
        return ("timeout", None)
