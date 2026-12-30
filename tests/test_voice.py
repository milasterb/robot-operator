"""The robot's own microphone: short answers, the hidden token, the direction
check for a spoken yes, and the listening logic on the Pi. No hardware."""
from __future__ import annotations

import asyncio
import math
from array import array

import pytest

import i18n
from host.dialog import Dialog, angle_diff, classify, split_token
from host.turns import Turns, spoken
from host.voice import clean_transcript, read_wav, speakable, write_wav
from onboard.voice.listen import (
    FRAME, RATE, Listener, circular_mean, decimate, pick_channel, rms,
)
from onboard.voice.xvf import parse_numbers

OFFER = ("I can go to the kitchen. Shall I? The person confirms in the panel, "
         "with the Confirm button or by saying yes, within 30 seconds. (token Ab3_x9QZ)")


# ---- short answers ---------------------------------------------------------

@pytest.mark.parametrize("text, kind", [
    ("stůj", "stop"), ("Zastav se!", "stop"), ("STOP.", "stop"),
    ("ano", "yes"), ("Jo, jeď.", "yes"), ("yes please", "yes"),
    ("ne", "no"), ("ne, díky", "no"), ("cancel", "no"),
    ("jeď do kuchyně", None), ("ano, ale jeď do ložnice", None), ("", None),
])
def test_only_whole_short_answers_count(text, kind):
    assert classify(text) == kind


def test_the_token_is_cut_out_for_the_model_and_kept_for_the_panel():
    token, rest = split_token(OFFER)
    assert token == "Ab3_x9QZ"
    assert "Ab3_x9QZ" not in rest and "token" not in rest
    assert rest.endswith("within 30 seconds.")
    assert split_token("No token here.") == (None, "No token here.")


def test_directions_wrap_around():
    assert angle_diff(350, 10) == 20
    assert angle_diff(10, 350) == 20
    assert angle_diff(0, 180) == 180
    assert angle_diff(90, 90) == 0


# ---- who may say yes -------------------------------------------------------

def test_a_yes_in_the_panel_always_counts():
    d = Dialog("strict", 40)
    d.offered("t", "robot", 90)
    assert d.voice_check("panel", None) is None


def test_a_spoken_yes_must_come_from_the_same_direction():
    d = Dialog("strict", 40)
    d.offered("t", "robot", 350)
    assert d.voice_check("robot", 20) is None                       # 30° apart
    assert d.voice_check("robot", 120) == "voice.wrong_direction"   # someone else


def test_without_a_direction_a_spoken_yes_is_refused():
    d = Dialog("strict", 40)
    d.offered("t", "robot", None)
    assert d.voice_check("robot", 90) == "voice.confirm_in_panel"
    d.offered("t", "robot", 90)
    assert d.voice_check("robot", None) == "voice.confirm_in_panel"


def test_a_trip_asked_for_in_the_panel_is_confirmed_in_the_panel():
    d = Dialog("strict", 40)
    d.offered("t", "panel", 90)          # a panel request has no direction
    assert d.pending.doa is None
    assert d.voice_check("robot", 90) == "voice.confirm_in_panel"


def test_the_direction_check_can_be_switched_off():
    d = Dialog("off", 40)
    d.offered("t", "panel")
    assert d.voice_check("robot", None) is None


# ---- turns: one path for every sentence ------------------------------------

class FakeAgent:
    """Says what it is told and offers a trip when asked to go somewhere."""

    def __init__(self) -> None:
        self.heard: list[str] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def say(self, text):
        self.heard.append(text)
        self.started.set()
        await self.release.wait()
        if "kuch" in text or "kitchen" in text:
            yield {"type": "tool_call", "name": "propose_move", "arguments": {"place": "kuchyň"}}
            yield {"type": "tool_result", "name": "propose_move", "text": OFFER,
                   "token": "Ab3_x9QZ"}
            yield {"type": "say", "text": "Můžu jet do kuchyně."}
        else:
            yield {"type": "say", "text": "Rozumím."}


class World:
    def __init__(self) -> None:
        self.agent = FakeAgent()
        self.calls: list[tuple[str, dict]] = []
        self.seen: list[dict] = []
        self.turns = Turns(self.agent, self.operator, self.broadcast, Dialog("strict", 40))

    async def operator(self, action, body):
        self.calls.append((action, body))
        return {"text": {"confirm": "Jedu.", "cancel": "Dobře, zůstávám.",
                         "stop": "Stojím."}[action], "level": "ALLOW"}

    async def broadcast(self, event):
        self.seen.append(event)


def run(coro):
    return asyncio.run(coro)


def test_a_spoken_yes_from_the_same_person_confirms_without_the_model():
    w = World()

    async def go():
        await w.turns.run("jeď do kuchyně", "robot", doa=100)
        return await w.turns.run("ano", "robot", doa=110)

    events = run(go())
    assert w.calls == [("confirm", {"token": "Ab3_x9QZ"})]
    assert w.agent.heard == ["jeď do kuchyně"]           # the model never saw the yes
    assert spoken(events) == ["Jedu."]
    assert w.turns.dialog.pending is None


def test_a_yes_from_across_the_room_does_not_confirm():
    w = World()

    async def go():
        await w.turns.run("jeď do kuchyně", "robot", doa=100)
        return await w.turns.run("ano", "robot", doa=280)

    events = run(go())
    assert w.calls == []
    assert w.turns.dialog.pending is not None              # still waiting for the right yes
    i18n.set_language(i18n.language())
    assert spoken(events) == [i18n.t("voice.wrong_direction")]


def test_no_cancels_and_a_yes_without_an_offer_goes_to_the_model():
    w = World()

    async def go():
        await w.turns.run("jeď do kuchyně", "panel")
        await w.turns.run("ne", "panel")
        await w.turns.run("ano", "panel")

    run(go())
    assert w.calls == [("cancel", {"token": "Ab3_x9QZ"})]
    assert w.agent.heard == ["jeď do kuchyně", "ano"]


def test_the_token_never_reaches_the_panel_events_as_a_field():
    w = World()
    run(w.turns.run("jeď do kuchyně", "panel"))
    assert all("token" not in e for e in w.seen)
    assert any(e.get("text") == OFFER for e in w.seen)    # the panel still gets the text


def test_stop_does_not_wait_for_a_turn_that_is_still_thinking():
    w = World()

    async def go():
        w.agent.release.clear()                           # the model is slow
        slow = asyncio.create_task(w.turns.run("řekni mi vtip", "panel"))
        await w.agent.started.wait()
        await asyncio.wait_for(w.turns.run("stůj", "robot"), timeout=1.0)
        stopped_first = w.calls == [("stop", {})] and not slow.done()
        w.agent.release.set()
        await slow
        return stopped_first

    assert run(go())


def test_every_event_says_where_it_came_from():
    w = World()
    run(w.turns.run("ahoj", "robot", doa=10))
    assert {e["source"] for e in w.seen} == {"robot"}
    assert w.seen[0] == {"type": "heard", "text": "ahoj", "source": "robot"}


# ---- the agent keeps the token from the model ------------------------------

def test_the_agent_hands_the_model_the_offer_without_its_token():
    from host.agent import Agent
    from host.llm import Reply, ToolCall

    class LLM:
        label = "fake"

        def __init__(self):
            self.results = []
            self.steps = 0

        def add_user(self, text): pass
        def reset(self): pass

        async def step(self, system, tools):
            self.steps += 1
            if self.steps == 1:
                return Reply(text="", calls=[ToolCall(id="1", name="propose_move",
                                                      arguments={"place": "kuchyň"})])
            return Reply(text="Můžu jet.", calls=[])

        def add_results(self, results):
            self.results.extend(results)

    class MCP:
        async def call_tool(self, name, arguments):
            return OFFER

    llm = LLM()
    agent = Agent(MCP(), llm)

    async def go():
        return [e async for e in agent.say("jeď do kuchyně")]

    events = run(go())
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["token"] == "Ab3_x9QZ" and result["text"] == OFFER
    assert all("Ab3_x9QZ" not in text for _, text in llm.results)


# ---- audio helpers on the host ---------------------------------------------

def test_wav_round_trip_and_wrong_formats_are_refused():
    samples = array("h", [0, 1000, -1000, 32767])
    assert list(read_wav(write_wav(samples.tobytes(), RATE))) == list(samples)
    with pytest.raises(ValueError):
        read_wav(write_wav(samples.tobytes(), 44100))
    with pytest.raises(ValueError):
        read_wav(b"not a wav")


def test_whispers_inventions_on_silence_are_dropped():
    assert clean_transcript(" Titulky vytvořil JohnyX ") == ""
    assert clean_transcript("...") == ""
    assert clean_transcript("  jeď   do kuchyně ") == "jeď do kuchyně"


def test_a_token_is_never_spoken():
    assert "Ab3_x9QZ" not in speakable("Můžu jet (token Ab3_x9QZ).")


# ---- the listener on the Pi ------------------------------------------------

def tone(amplitude: float, seconds: float) -> list[array]:
    """Frames of a 300 Hz tone; amplitude 0 is silence."""
    frames, n = [], int(seconds / (FRAME / RATE))
    for k in range(n):
        frames.append(array("h", (
            int(amplitude * math.sin(2 * math.pi * 300 * (k * FRAME + i) / RATE))
            for i in range(FRAME))))
    return frames


def feed(listener, frames, wake=0.0, stop=False):
    events = []
    for f in frames:
        e = listener.feed(f, wake, stop)
        if e:
            events.append(e)
    return events


def test_wake_then_a_sentence_then_silence_makes_one_utterance():
    lis = Listener()
    feed(lis, tone(50, 1.0))                                   # quiet room
    assert feed(lis, tone(50, 0.08), wake=0.9) == [("wake", None)]
    events = feed(lis, tone(4000, 1.2) + tone(50, 1.0))
    assert [k for k, _ in events] == ["utterance"]
    audio = events[0][1]
    assert 1.2 <= len(audio) / RATE <= 1.6                     # speech plus a little tail
    assert lis.state == Listener.IDLE


def test_woken_but_nothing_said_times_out():
    lis = Listener(start_timeout=2.0)
    feed(lis, tone(50, 0.08), wake=0.9)
    assert [k for k, _ in feed(lis, tone(50, 2.5))] == ["timeout"]


def test_a_low_wake_score_does_not_wake():
    lis = Listener(wake_threshold=0.5)
    assert feed(lis, tone(50, 1.0), wake=0.3) == []


def test_stop_wins_at_any_moment_even_while_busy():
    lis = Listener()
    lis.busy = True
    assert feed(lis, tone(50, 0.08), wake=0.9) == []           # busy: no wake word
    assert feed(lis, tone(50, 0.08), stop=True) == [("stop", None)]
    lis.busy = False
    feed(lis, tone(50, 1.5))                                   # past the cooldown
    feed(lis, tone(50, 0.08), wake=0.9)
    assert lis.state == Listener.LISTENING
    feed(lis, tone(4000, 0.3))                                 # someone is talking...
    assert feed(lis, tone(4000, 0.08), stop=True) == [("stop", None)]
    assert lis.state == Listener.IDLE                          # the sentence is dropped


def test_a_sentence_never_runs_longer_than_the_limit():
    lis = Listener(max_length=3.0)
    feed(lis, tone(50, 0.08), wake=0.9)
    events = feed(lis, tone(4000, 5.0))
    assert [k for k, _ in events] == ["utterance"]
    assert len(events[0][1]) / RATE <= 3.4


def test_the_wake_word_does_not_fire_twice_in_a_row():
    lis = Listener(cooldown=1.0)
    feed(lis, tone(50, 0.08), wake=0.9)
    assert [k for k, _ in feed(lis, tone(50, 4.4))] == ["timeout"]
    assert feed(lis, tone(50, 0.08), wake=0.9) == []           # still cooling down


def test_audio_helpers():
    assert rms(array("h", [3, -3, 3, -3])) == 3
    stereo = array("h", [1, 10, 2, 20, 3, 30])
    assert list(pick_channel(stereo, 2, 1)) == [10, 20, 30]
    assert list(decimate(array("h", [3, 3, 3, 6, 6, 6, 9]), 3)) == [3, 6]
    assert circular_mean([350, 10]) == pytest.approx(0.0, abs=1e-6)
    assert circular_mean([80, 100]) == pytest.approx(90.0)
    assert circular_mean([]) is None


def test_the_respeaker_answers_are_parsed():
    assert parse_numbers("DOA_VALUE: [135]") == [135.0]
    assert parse_numbers("VERSION: [2, 0, 7]") == [2.0, 0.0, 7.0]
    assert parse_numbers("error") == []


# What Seeed's xvf_host.py really prints (firmware 2.1.1): a debug line with the
# raw USB payload, then the answer. The payload starts with a status byte 0.
REAL_DOA = ("ReadCMD: cmdid: 146, resid: 20, payload: [0, 101, 0, 0, 0]\n"
            "DOA_VALUE: [101, 0]\nDone!\n")
REAL_VERSION = ("ReadCMD: cmdid: 128, resid: 48, payload: [0, 2, 1, 1]\n"
                "VERSION: [2, 1, 1]\nDone!\n")


def test_the_direction_is_read_from_the_answer_not_the_debug_line():
    assert parse_numbers(REAL_DOA, "DOA_VALUE") == [101.0, 0.0]
    assert parse_numbers(REAL_VERSION, "VERSION") == [2.0, 1.0, 1.0]
    assert parse_numbers("ReadCMD: payload: [0, 1]\nError: no device", "DOA_VALUE") == []


def test_xvf_doa_and_version_from_the_real_script_output(monkeypatch):
    from onboard.voice import xvf as xvf_mod
    x = xvf_mod.Xvf("xvf_host.py")
    answers = {"DOA_VALUE": REAL_DOA, "VERSION": REAL_VERSION}
    monkeypatch.setattr(x, "_run", lambda *args: answers.get(args[0]))
    assert x.doa() == 101.0          # not 0: the status byte of the payload
    assert x.version() == "2.1.1"


# ---- the panel's PIN, and who may use the voice routes ----------------------

@pytest.fixture
def panel(monkeypatch):
    from fastapi.testclient import TestClient

    import host.server as hs

    monkeypatch.setenv("PANEL_PIN", "4821")
    hs._tries.clear()
    return TestClient(hs.app)        # no lifespan: no robot server needed


def test_without_the_pin_the_panel_shows_only_the_login(panel):
    page = panel.get("/")
    assert page.status_code == 200 and 'name="pin"' in page.text
    assert panel.get("/api/scene").status_code == 401
    assert panel.post("/api/operator/confirm", json={"token": "x"}).status_code == 401


def test_the_right_pin_opens_it_and_a_wrong_one_does_not(panel):
    assert panel.post("/login", data={"pin": "0000"}, follow_redirects=False).status_code == 401
    res = panel.post("/login", data={"pin": "4821"}, follow_redirects=False)
    assert res.status_code == 303 and "robot_operator" in res.cookies
    page = panel.get("/")
    assert 'name="pin"' not in page.text and "Robot Operator" in page.text


def test_too_many_wrong_pins_lock_the_door_for_a_while(panel):
    for _ in range(5):
        panel.post("/login", data={"pin": "1111"})
    res = panel.post("/login", data={"pin": "4821"}, follow_redirects=False)
    assert res.status_code == 401                     # even the right one, for now


def test_the_websocket_needs_the_pin_too(panel):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with panel.websocket_connect("/ws") as ws:
            ws.receive_text()


def test_voice_from_the_network_needs_the_key(panel, monkeypatch):
    import host.server as hs

    monkeypatch.setattr(hs, "VOICE_KEY", "")
    wav = write_wav(array("h", [0] * 1600).tobytes(), RATE)
    # TestClient is not on this machine: without a key set, refused.
    assert panel.post("/api/voice/utterance?doa=90", content=wav).status_code == 401
    assert panel.post("/api/voice/stop").status_code == 401
    monkeypatch.setattr(hs, "VOICE_KEY", "s3cret")
    assert panel.post("/api/voice/stop", headers={"x-voice-key": "nope"}).status_code == 401


# ---- the card: one client at a time, like an ALSA hw device ----------------

class FakeCard:
    """Stands in for sounddevice. Like an ALSA hw device it takes one client
    at a time, and like PortAudio it opens the card when a stream is
    created, not when it starts."""

    class Busy(Exception):
        pass

    def __init__(self, channels: int = 2) -> None:
        self.channels = channels
        self.open = 0
        self.opened = 0

    def _take(self) -> None:
        if self.open:
            raise FakeCard.Busy("Device unavailable [PaErrorCode -9985]")
        self.open += 1
        self.opened += 1

    def query_devices(self, device=None):
        return {"name": "reSpeaker XVF3800 4-Mic Array", "max_input_channels": self.channels,
                "max_output_channels": 2, "default_samplerate": 16000}

    def check_input_settings(self, **kw) -> None:
        pass

    def InputStream(self, **kw):
        card = self
        card._take()

        class Stream:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                card.open -= 1

        return Stream()

    def rec(self, frames, samplerate, channels, dtype, device):
        import numpy as np
        self._take()
        self.open -= 1
        return np.zeros((frames, channels), dtype=np.int16)

    def wait(self) -> None:
        pass


@pytest.fixture
def card(monkeypatch):
    import sys
    fake = FakeCard()
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    return fake


def test_making_a_mic_does_not_hold_the_card(card):
    from onboard.voice.audio import Mic
    mic = Mic(1)
    assert card.open == 0                  # nothing held yet
    channels = mic.record(0.1)             # --test: this used to fail as busy
    assert len(channels) == 2 and card.open == 0


def test_listening_opens_the_card_once_and_lets_it_go(card):
    from onboard.voice.audio import Mic
    mic = Mic(1)
    mic._queue.put(bytes(FRAME * 2 * 2))   # one frame of silence, 2 channels
    frames = mic.frames()
    next(frames)
    assert card.open == 1 and card.opened == 1
    frames.close()
    assert card.open == 0


@pytest.mark.parametrize("channels, expected", [(1, 0), (2, 1), (6, 1)])
def test_the_default_channel_is_the_asr_one(channels, expected):
    from onboard.voice.audio import default_channel
    assert default_channel(channels) == expected


def test_voice_channel_still_wins(card):
    from onboard.voice.audio import Mic
    assert Mic(1, channel=0).channel == 0
    assert Mic(1).channel == 1
