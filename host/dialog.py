"""Short answers, and the one trip that is waiting for a yes.

The panel used to recognise "yes", "no" and "stop" itself, in JavaScript.
Now the robot has its own microphone, so the same rules live here, on the
host, where both the panel and the robot send what they hear. One set of
words, one behaviour, whichever way the sentence arrived.

Two things this file adds on top of that:

* The host remembers the pending trip's token and **keeps it from the
  model**: the tool result the model reads has the token cut out. The model
  had no tool to confirm a trip anyway; now it does not even know the token.

* A spoken "yes" heard by the robot only counts when it comes from the same
  direction as the request that produced the offer. The reSpeaker reports
  the direction of arrival (DoA) of every utterance. Someone else in the
  room saying "yes" from across the table does not confirm a trip. If the
  direction is unknown, the voice yes is refused and the panel is the way
  to confirm: unknown means no, as everywhere else in this project.
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass

# Whole answers only: "go to the kitchen" while an offer is open is a new
# request, not a yes. Same lists the panel had.
YES = frozenset({
    "ano", "jo", "jasně", "jeď", "jed", "potvrzuji", "potvrzuju", "potvrď",
    "potvrdit", "souhlasím", "ok", "okay", "prosím", "yes", "yeah", "yep", "sure",
    "go", "ahead", "confirm", "please", "do", "it",
})
NO = frozenset({
    "ne", "nejezdi", "nejeď", "zruš", "zrušit", "to", "díky", "no", "nope",
    "cancel", "don't", "dont", "thanks",
})
HALT = frozenset({"stop", "stůj", "stuj", "zastav", "se", "halt"})
MAX_WORDS = 4

_PUNCT = re.compile(r"[.,!?;:„“\"'()…-]")

# "(token Ab3_x9)" at the end of an offer. The panel needs it for its
# Confirm button; the model must not see it.
TOKEN_RE = re.compile(r"\s*\(token(?:em)? ([A-Za-z0-9_-]+)\)")


def words(text: str) -> list[str]:
    return _PUNCT.sub(" ", text.lower()).split()


def _only(ws: list[str], allowed: frozenset[str]) -> bool:
    return 0 < len(ws) <= MAX_WORDS and all(w in allowed for w in ws)


def classify(text: str) -> str | None:
    """'stop', 'yes', 'no', or None for anything that is a real sentence.

    Stop is checked first and needs no open offer: it always works.
    """
    ws = words(text)
    if _only(ws, HALT):
        return "stop"
    if _only(ws, YES):
        return "yes"
    if _only(ws, NO):
        return "no"
    return None


def split_token(text: str) -> tuple[str | None, str]:
    """(token, the same text without it). Token is None if there is none."""
    match = TOKEN_RE.search(text)
    if not match:
        return None, text
    return match.group(1), TOKEN_RE.sub("", text, count=1)


def angle_diff(a: float, b: float) -> float:
    """Smallest difference between two directions in degrees, 0..180."""
    d = abs(a - b) % 360.0
    return 360.0 - d if d > 180.0 else d


def _doa_policy() -> str:
    value = os.environ.get("VOICE_DOA", "strict").strip().lower()
    return "off" if value in ("off", "0", "no", "false") else "strict"


def _doa_tolerance() -> float:
    try:
        return float(os.environ.get("VOICE_DOA_TOLERANCE", "40"))
    except ValueError:
        return 40.0


@dataclass(frozen=True)
class Pending:
    token: str
    source: str            # "panel" or "robot": where the request was made
    doa: float | None      # direction of the request, robot only
    at: float


class Dialog:
    """The one trip waiting for a yes. There is never more than one."""

    def __init__(self, policy: str | None = None, tolerance: float | None = None) -> None:
        self.policy = policy or _doa_policy()
        self.tolerance = _doa_tolerance() if tolerance is None else tolerance
        self.pending: Pending | None = None

    def offered(self, token: str, source: str, doa: float | None = None) -> None:
        self.pending = Pending(token, source, doa if source == "robot" else None,
                               time.monotonic())

    def clear(self) -> None:
        self.pending = None

    def take(self) -> str | None:
        token = self.pending.token if self.pending else None
        self.pending = None
        return token

    def voice_check(self, source: str, doa: float | None) -> str | None:
        """None if this yes may confirm the pending trip, else the i18n key
        of the reason it may not.

        The panel is the operator's own console: a yes typed or said there
        counts. A yes heard by the robot's microphone must come from the
        direction the request came from.
        """
        if self.pending is None or source != "robot" or self.policy == "off":
            return None
        if self.pending.source != "robot":
            return "voice.confirm_in_panel"
        if self.pending.doa is None or doa is None:
            return "voice.confirm_in_panel"
        if angle_diff(self.pending.doa, doa) > self.tolerance:
            return "voice.wrong_direction"
        return None
