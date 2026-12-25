"""The robot's ears and mouth. Runs on the Raspberry Pi, outside Docker.

    python -m onboard.voice --list            which sound cards the Pi sees
    python -m onboard.voice --test            record 3 s, show each channel's level, beep
    python -m onboard.voice                   listen for the wake word and talk

What happens:

    wake word ("hey jarvis" for now) -> short beep, ring turns blue
    your sentence                    -> sent to the notebook as a WAV, with
                                        the direction it came from
    the notebook answers             -> played through the reSpeaker's speaker

    "stůj" / "stop" / "zastav"       -> the robot stops, at any moment,
                                        without the wake word

The wake word and the stop word are recognised here on the Pi; nothing is
sent anywhere until the wake word is heard (stop sends only the fact that
it was said). Speech recognition, the model, the gate and the voice all run
on the notebook, the same as for the panel.

Settings come from the command line or the environment (an .env file in
the repository root works too):

    VOICE_HOST        http://<notebook>:8080          (required)
    VOICE_KEY         shared secret, if the host has one
    VOICE_DEVICE      part of the sound card's name   (default: finds the reSpeaker)
    VOICE_CHANNEL     input channel number            (default: 0, or 1 on 6-channel firmware)
    WAKE_MODEL        hey_jarvis, or a path to your own .onnx
    WAKE_THRESHOLD    0.5; higher = fewer false wakes, more missed ones
    VOSK_MODEL        folder of a Czech Vosk model, for the stop word
    STOP_WORDS        stůj,stop,zastav
    XVF_HOST          path to Seeed's xvf_host.py, for direction and ring light
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request
import wave

from .listen import RATE, Listener, circular_mean, rms


def _load_env() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass


def wav_bytes(samples) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(samples.tobytes())
    return out.getvalue()


class Host:
    """The notebook's /api/voice routes."""

    def __init__(self, url: str, key: str = "") -> None:
        self.url = url.rstrip("/")
        self.key = key

    def _call(self, path: str, data: bytes | None = None, timeout: float = 60.0) -> dict:
        """GET when data is None, otherwise POST it."""
        headers = {"content-type": "audio/wav"} if data else {}
        if self.key:
            headers["x-voice-key"] = self.key
        req = urllib.request.Request(self.url + path, data=data, headers=headers,
                                     method="GET" if data is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                return json.loads(res.read())
        except urllib.error.HTTPError as e:
            try:
                return {"error": json.loads(e.read()).get("error", str(e))}
            except ValueError:
                return {"error": str(e)}
        except (urllib.error.URLError, OSError, ValueError) as e:
            return {"error": str(e)}

    def status(self) -> dict:
        return self._call("/api/voice", timeout=5.0)

    def utterance(self, samples, doa: float | None) -> dict:
        query = f"?doa={doa:.0f}" if doa is not None else ""
        return self._call("/api/voice/utterance" + query, wav_bytes(samples))

    def stop(self) -> dict:
        return self._call("/api/voice/stop", b"", timeout=5.0)


class DoaSampler:
    """Reads the direction a few times a second while a sentence is spoken,
    then averages it. One reading at the end would often catch the silence
    after the sentence instead of the speaker."""

    def __init__(self, xvf) -> None:
        self.xvf = xvf
        self._angles: list[float] = []
        self._on = threading.Event()
        if xvf:
            threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        while True:
            self._on.wait()
            angle = self.xvf.doa()
            if angle is not None and self._on.is_set():
                self._angles.append(angle)
            time.sleep(0.25)

    def start(self) -> None:
        self._angles = []
        self._on.set()

    def finish(self) -> float | None:
        self._on.clear()
        return circular_mean(self._angles)


class Robot:
    """Wires the pieces together. The audio loop never waits on the network:
    sentences go to a worker thread, stop goes on a thread of its own."""

    STOP_DEBOUNCE = 1.5

    def __init__(self, host: Host, mic, speaker, wake, stop_word, xvf, listener: Listener) -> None:
        self.host, self.mic, self.speaker = host, mic, speaker
        self.wake, self.stop_word, self.xvf = wake, stop_word, xvf
        self.listener = listener
        self.doa = DoaSampler(xvf)
        self._work: queue.Queue = queue.Queue()
        self._last_stop = -10.0
        threading.Thread(target=self._worker, daemon=True).start()

    # ---- the audio loop --------------------------------------------------

    def run(self) -> None:
        print("Listening. Say the wake word, then your sentence. "
              "Say 'stůj' at any time to stop the robot.", flush=True)
        self._ring("idle")
        for frame in self.mic.frames():
            score = self.wake.score(frame) if self.listener.wants_wake else 0.0
            stop = self.stop_word.heard(frame) if self.stop_word else False
            event = self.listener.feed(frame, score, stop)
            if event:
                self._on(event)

    def _on(self, event) -> None:
        kind, audio = event
        if kind == "stop":
            now = time.monotonic()
            if now - self._last_stop < self.STOP_DEBOUNCE:
                return
            self._last_stop = now
            self.doa.finish()
            self.speaker.stop()          # cut off whatever the robot was saying
            threading.Thread(target=self._stop, daemon=True).start()
        elif kind == "wake":
            self.wake.reset()
            self.doa.start()
            self._ring("listening")
            threading.Thread(target=self.speaker.tone, daemon=True).start()
            print("[wake]", flush=True)
        elif kind == "utterance":
            doa = self.doa.finish()
            self.listener.busy = True    # no new wake word until we have answered
            self._ring("thinking")
            print(f"[sentence] {len(audio) / RATE:.1f} s, loudness {rms(audio):.0f}, "
                  f"direction {'?' if doa is None else f'{doa:.0f}°'}", flush=True)
            self._work.put((audio, doa))
        elif kind == "timeout":
            self.doa.finish()
            self._ring("idle")
            print("[nothing said]", flush=True)

    # ---- off the audio loop ----------------------------------------------

    def _worker(self) -> None:
        while True:
            audio, doa = self._work.get()
            try:
                self._answer(self.host.utterance(audio, doa))
            finally:
                self.listener.busy = False
                self._ring("idle")

    def _stop(self) -> None:
        print("[stop]", flush=True)
        self._answer(self.host.stop())

    def _answer(self, reply: dict) -> None:
        if reply.get("error"):
            print(f"[host] {reply['error']}", file=sys.stderr, flush=True)
            self.speaker.tone(330, 0.25)     # low tone: something went wrong
            return
        if reply.get("heard"):
            print(f"[heard] {reply['heard']}", flush=True)
        for line in reply.get("say", []):
            print(f"[robot] {line}", flush=True)
        if reply.get("audio"):
            self.speaker.play_wav(base64.b64decode(reply["audio"]))

    def _ring(self, state: str) -> None:
        if self.xvf:
            threading.Thread(target=self.xvf.ring, args=(state,), daemon=True).start()


# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    _load_env()
    env = os.environ.get
    p = argparse.ArgumentParser(prog="python -m onboard.voice", description=__doc__.split("\n")[0])
    p.add_argument("--list", action="store_true", help="show the sound cards and exit")
    p.add_argument("--test", action="store_true", help="record 3 s, show levels, beep, exit")
    p.add_argument("--host", default=env("VOICE_HOST", ""))
    p.add_argument("--key", default=env("VOICE_KEY", ""))
    p.add_argument("--device", default=env("VOICE_DEVICE", ""))
    p.add_argument("--channel", type=int, default=int(env("VOICE_CHANNEL")) if env("VOICE_CHANNEL") else None)
    p.add_argument("--wake", default=env("WAKE_MODEL", "hey_jarvis"))
    p.add_argument("--wake-threshold", type=float, default=float(env("WAKE_THRESHOLD", "0.5")))
    p.add_argument("--vosk", default=env("VOSK_MODEL", ""))
    p.add_argument("--xvf", default=env("XVF_HOST", ""))
    args = p.parse_args(argv)

    from . import audio

    if args.list:
        print(audio.list_devices())
        return 0

    mic_index, mic_info = audio.find_device(args.device, "input")
    out_index, _ = audio.find_device(args.device, "output")
    if mic_index is None:
        print("No reSpeaker found. Is it plugged in? Devices the Pi sees:\n"
              + audio.list_devices(), file=sys.stderr)
        return 1
    mic = audio.Mic(mic_index, args.channel)
    speaker = audio.Speaker(out_index if out_index is not None else mic_index)
    print(f"Microphone: {mic_info['name']} - {mic.channels} channels at {mic.rate} Hz, "
          f"using channel {mic.channel}", flush=True)

    if args.test:
        print("Recording 3 s, speak now...", flush=True)
        for c, samples in enumerate(mic.record(3.0)):
            print(f"  channel {c}: loudness {rms(samples):7.0f}", flush=True)
        print("The channel the robot should listen to is usually the loudest processed one, "
              "not a raw microphone. Now a beep from the speaker.", flush=True)
        speaker.tone(660, 0.4)
        return 0

    if not args.host:
        print("Say where the notebook is: --host http://<notebook>:8080 or VOICE_HOST.",
              file=sys.stderr)
        return 1
    host = Host(args.host, args.key)
    status = host.status()
    if status.get("error"):
        print(f"Cannot reach the host at {args.host}: {status['error']}", file=sys.stderr)
        return 1
    if not status.get("stt"):
        print(f"The host has no speech recognition: {status.get('stt_problem')}", file=sys.stderr)
        return 1
    if not status.get("tts"):
        print("The host has no Piper voice for this language: answers will be text only.",
              flush=True)

    from .detect import StopWord, WakeWord
    from .xvf import Xvf

    wake = WakeWord(args.wake)
    print(f"Wake word: {args.wake}", flush=True)
    stop_word = None
    if args.vosk:
        stop_word = StopWord(args.vosk)
        print(f"Stop word (no wake word needed): {', '.join(stop_word.words)}", flush=True)
    else:
        print("No VOSK_MODEL: 'stop' works only after the wake word, like any sentence.",
              flush=True)
    xvf = Xvf(args.xvf) if args.xvf else None
    if xvf:
        version = xvf.version()
        print(f"reSpeaker firmware: {version or 'unknown (is xvf_host.py allowed on USB?)'}",
              flush=True)
    else:
        print("No XVF_HOST: no direction, so a spoken 'yes' cannot confirm a trip "
              "(use the panel), and no ring light.", flush=True)

    listener = Listener(wake_threshold=args.wake_threshold)
    try:
        Robot(host, mic, speaker, wake, stop_word, xvf, listener).run()
    except KeyboardInterrupt:
        pass
    return 0
