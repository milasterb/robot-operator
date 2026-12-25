"""One place where every sentence is handled, wherever it was heard.

A sentence can arrive typed or spoken in the panel, or spoken to the
robot's own microphone. All of them go through Turns.run, so a "yes" means
the same thing everywhere, and every open panel sees what the robot heard
and what it answered.

Order of checks for each sentence:

1. "stop" (and friends): the robot stops at once. This does not wait for
   the model or for a turn that is still running, and needs no offer.
2. "yes" / "no" while a trip is waiting: confirm or cancel it through the
   operator routes, never through the model. A yes from the robot's
   microphone must pass Dialog.voice_check (same direction as the request).
3. Anything else goes to the model.
"""
from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable

from i18n import t

from .dialog import Dialog, classify

Event = dict[str, Any]
# Calls one of the robot server's operator routes: (path, body) -> {"text", "level"}.
OperatorCall = Callable[[str, dict], Awaitable[dict]]
Broadcast = Callable[[Event], Awaitable[None]]


class Turns:
    def __init__(self, agent, operator: OperatorCall, broadcast: Broadcast,
                 dialog: Dialog | None = None) -> None:
        self.agent = agent
        self.operator = operator
        self.broadcast = broadcast
        self.dialog = dialog or Dialog()
        # One model conversation, so one turn at a time. Stop skips the queue.
        self._lock = asyncio.Lock()

    async def run(self, text: str, source: str = "panel",
                  doa: float | None = None) -> list[Event]:
        """Handle one sentence. Returns the events it produced, which were
        also broadcast to every open panel."""
        events: list[Event] = []

        async def emit(event: Event) -> None:
            event = {**event, "source": source}
            events.append(event)
            await self.broadcast(event)

        kind = classify(text)
        if kind == "stop":
            await emit({"type": "heard", "text": text})
            await self.stop(emit)
            await emit({"type": "done"})
            return events

        async with self._lock:
            await emit({"type": "heard", "text": text})
            if kind == "yes" and self.dialog.pending:
                refusal = self.dialog.voice_check(source, doa)
                if refusal:
                    await emit({"type": "say", "text": t(refusal)})
                else:
                    await self._operator(emit, "confirm", {"token": self.dialog.take()})
            elif kind == "no" and self.dialog.pending:
                await self._operator(emit, "cancel", {"token": self.dialog.take()})
            else:
                await self._ask_model(emit, text, source, doa)
            await emit({"type": "done"})
        return events

    async def stop(self, emit: Callable[[Event], Awaitable[None]] | None = None,
                   source: str = "robot") -> list[Event]:
        """Stop now. Used for "stop" in any sentence and by the robot's
        always-on stop word, which needs no wake word."""
        events: list[Event] = []
        if emit is None:
            async def emit(event: Event) -> None:
                event = {**event, "source": source}
                events.append(event)
                await self.broadcast(event)
        self.dialog.clear()
        await self._operator(emit, "stop", {})
        return events

    async def _operator(self, emit, action: str, body: dict) -> None:
        out = await self.operator(action, body)
        await emit({"type": "operator", "action": action,
                    "text": out.get("text", ""), "level": out.get("level", "STOP")})

    async def _ask_model(self, emit, text: str, source: str, doa: float | None) -> None:
        try:
            async for event in self.agent.say(text):
                if event["type"] == "tool_result" and event.get("token"):
                    self.dialog.offered(event["token"], source, doa)
                if event["type"] == "tool_call" and event.get("name") == "stop":
                    self.dialog.clear()
                await emit({k: v for k, v in event.items() if k != "token"})
        except Exception as e:  # keep the panel alive on a bad turn
            await emit({"type": "error", "text": str(e)})


def spoken(events: list[Event]) -> list[str]:
    """What the robot should say out loud for these events."""
    return [e["text"] for e in events
            if e["type"] in ("say", "operator") and e.get("text")]
