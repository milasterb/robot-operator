"""The two things the robot listens for all the time.

WakeWord   openWakeWord. Until our own word is trained, a ready-made English
           model ("hey_jarvis"). A custom model is a single .onnx file:
           WAKE_MODEL=/path/to/hej_rosie.onnx and nothing else changes.

StopWord   Vosk with a tiny grammar: the recogniser may only choose between a
           few stop words and "something else". That makes it a keyword
           spotter that runs offline on the Pi and needs no wake word.
           A false "stop" just stops the robot, which is the safe mistake.
           Needs a Czech Vosk model, e.g. vosk-model-small-cs-0.4-rhasspy,
           unpacked somewhere and named in VOSK_MODEL.
"""
from __future__ import annotations

import inspect
import json
import os
from array import array

DEFAULT_STOP_WORDS = ("stůj", "stop", "zastav")


class WakeWord:
    def __init__(self, name: str = "hey_jarvis", vad_threshold: float = 0.5) -> None:
        import numpy as np
        import openwakeword
        from openwakeword.model import Model

        self._np = np
        is_file = name.endswith((".onnx", ".tflite"))
        params = inspect.signature(Model.__init__).parameters
        if "wakeword_models" in params:            # openWakeWord 0.5 and newer
            if not is_file:
                from openwakeword.utils import download_models

                try:
                    download_models(model_names=[name])
                except TypeError:
                    download_models([name])
            framework = "tflite" if name.endswith(".tflite") else "onnx"
            self.model = Model(wakeword_models=[name], inference_framework=framework,
                               vad_threshold=vad_threshold)
        else:                                      # 0.4: models ship inside the package
            path = name if is_file else openwakeword.models[name]["model_path"]
            self.model = Model(wakeword_model_paths=[path], vad_threshold=vad_threshold)
        self.name = name

    def score(self, frame: array) -> float:
        """How sure the model is that the wake word just ended, 0..1."""
        scores = self.model.predict(self._np.frombuffer(frame.tobytes(), dtype=self._np.int16))
        return max(scores.values()) if scores else 0.0

    def reset(self) -> None:
        """Forget the last second of audio, so one wake word fires once."""
        if hasattr(self.model, "reset"):
            self.model.reset()


def stop_words() -> tuple[str, ...]:
    raw = os.environ.get("STOP_WORDS", "")
    words = tuple(w.strip().lower() for w in raw.split(",") if w.strip())
    return words or DEFAULT_STOP_WORDS


class StopWord:
    def __init__(self, model_path: str, words: tuple[str, ...] | None = None) -> None:
        from vosk import KaldiRecognizer, Model, SetLogLevel

        SetLogLevel(-1)
        self.words = words or stop_words()
        grammar = json.dumps(list(self.words) + ["[unk]"], ensure_ascii=False)
        self._rec = KaldiRecognizer(Model(model_path), 16000, grammar)

    def heard(self, frame: array) -> bool:
        if self._rec.AcceptWaveform(frame.tobytes()):
            text = json.loads(self._rec.Result()).get("text", "")
        else:
            # Partial results react sooner. They may flicker, and a flicker
            # through "stop" stops the robot: acceptable, it is the safe side.
            text = json.loads(self._rec.PartialResult()).get("partial", "")
        if any(w in self.words for w in text.split()):
            self._rec.Reset()
            return True
        return False
