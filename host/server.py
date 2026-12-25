from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from i18n import SUPPORTED, language, set_language, t
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .agent import Agent
from .mcp_client import MCPClient
from .turns import Turns, spoken
from .voice import Ears, Mouth, read_wav

MCP_URL = "http://127.0.0.1:8000/mcp"
# The operator's own routes on the same server: the map and its fences.
# Not part of MCP, so the agent has no way to reach them.
OPERATOR_URL = "http://127.0.0.1:8000/operator"
STATIC = Path(__file__).parent / "static"

mcp = MCPClient(MCP_URL)
agent = Agent(mcp)

# Every open panel. What the robot hears and says is shown in all of them.
clients: set[WebSocket] = set()
_running: set[asyncio.Task] = set()   # turns started from a panel, kept alive


async def broadcast(event: dict) -> None:
    for socket in list(clients):
        try:
            await socket.send_json(event)
        except Exception:
            clients.discard(socket)


async def operator_call(action: str, body: dict) -> dict:
    """Confirm, cancel or stop, straight at the robot server. Never the model."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            res = await http.post(f"{OPERATOR_URL}/{action}", json=body)
        out = res.json()
    except (httpx.HTTPError, ValueError):
        return {"text": t("voice.not_understood"), "level": "STOP"}
    if "text" not in out:
        return {"text": out.get("error", ""), "level": "STOP"}
    return out


turns = Turns(agent, operator_call, broadcast)
ears = Ears()
mouth = Mouth()
# Shared secret for the robot's microphone, if set: the voice routes then
# need the header X-Voice-Key. The host has to listen on the network for the
# robot to reach it, so on any network you do not trust, set this.
VOICE_KEY = os.environ.get("VOICE_KEY", "")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await agent.start()
    await sync_language()
    print(f"Connected to {agent.mcp.server_info.get('name')} "
          f"with {len(agent.tools)} tools")
    print(f"Language model: {agent.llm.label}, speaking {language()}")
    yield
    await mcp.aclose()


app = FastAPI(lifespan=lifespan)


async def sync_language() -> str:
    """Take the language from the MCP server, which owns the robot.

    The robot's sentences are written there, so the system prompt must
    match it. Asked before every utterance: if the robot server restarted
    with another ROBOT_LANG, the conversation starts over in that one.
    """
    try:
        async with httpx.AsyncClient(timeout=3.0) as http:
            code = (await http.get(f"{OPERATOR_URL}/language")).json()["lang"]
    except (httpx.HTTPError, KeyError, ValueError):
        return language()
    if code in SUPPORTED and code != language():
        set_language(code)
        agent.reset()
    return language()


@app.get("/api/scene")
async def scene():
    """Map data for the panel: robot, places, zones, current path."""
    raw = await mcp.call_tool("get_scene", {})
    data = json.loads(raw)
    data["conversation"] = agent.conversation
    return data


@app.post("/api/language")
async def switch_language(request: Request) -> Response:
    """The panel's CZ / EN switch. The robot server decides; this follows."""
    async with httpx.AsyncClient(timeout=5.0) as http:
        res = await http.post(f"{OPERATOR_URL}/language", content=await request.body(),
                              headers={"content-type": "application/json"})
    if res.status_code == 200:
        code = res.json()["lang"]
        if code != language():
            set_language(code)
        agent.reset()   # half a conversation in each language confuses small models
    return Response(res.content, status_code=res.status_code,
                    media_type="application/json")


@app.post("/api/reset")
async def new_conversation() -> dict:
    """The panel's New chat button."""
    agent.reset()
    return {"conversation": agent.conversation}


@app.api_route("/api/operator/{path:path}", methods=["GET", "PUT", "POST"])
async def operator(path: str, request: Request) -> Response:
    """Pass the map editor's requests through to the MCP server's operator
    routes: the site, its map image, saving, new maps, switching."""
    async with httpx.AsyncClient(timeout=30.0) as http:
        res = await http.request(
            request.method, f"{OPERATOR_URL}/{path}",
            content=await request.body(),
            headers={"content-type": request.headers.get("content-type", "application/json")},
        )
    if request.method == "POST" and path in ("confirm", "cancel", "stop"):
        # A button in one panel: the pending trip is gone, and every panel
        # (and the log) should hear what happened.
        turns.dialog.clear()
        try:
            out = res.json()
        except ValueError:
            out = {}
        await broadcast({"type": "operator", "action": path, "source": "panel",
                         "text": out.get("text") or out.get("error", ""),
                         "level": out.get("level", "STOP")})
    return Response(res.content, status_code=res.status_code,
                    media_type=res.headers.get("content-type"),
                    headers={"Cache-Control": "no-store"})


@app.get("/api/llm")
async def llm() -> dict:
    """Which model is answering, for the panel's status strip."""
    return {"label": agent.llm.label, "lang": await sync_language(),
            "languages": list(SUPPORTED), "conversation": agent.conversation}


@app.websocket("/ws")
async def ws(socket: WebSocket) -> None:
    await socket.accept()
    clients.add(socket)
    try:
        while True:
            text = (await socket.receive_text()).strip()
            if not text:
                continue
            await sync_language()
            # Not awaited inline: a "stop" typed while the model is still
            # thinking must not wait behind it.
            task = asyncio.create_task(turns.run(text, "panel"))
            _running.add(task)
            task.add_done_callback(_running.discard)
    except WebSocketDisconnect:
        pass
    finally:
        clients.discard(socket)


# ---- the robot's own microphone (onboard/voice) ----------------------------

_places_hint = {"at": 0.0, "text": ""}


async def places_hint() -> str:
    """Place names for the speech recogniser, so "koupelna" is spelled the
    way the map spells it. Refreshed at most once a minute."""
    if time.monotonic() - _places_hint["at"] > 60:
        try:
            scene = json.loads(await mcp.call_tool("get_scene", {}))
            names = ", ".join(p["name"] for p in scene.get("places", []))
            _places_hint["text"] = (("Místa: " if language() == "cs" else "Places: ")
                                    + names + ".") if names else ""
        except Exception:
            pass
        _places_hint["at"] = time.monotonic()
    return _places_hint["text"]


def _voice_allowed(request: Request) -> bool:
    return not VOICE_KEY or request.headers.get("x-voice-key") == VOICE_KEY


async def _answer(heard: str, events: list[dict]) -> dict:
    words = spoken(events)
    audio = await asyncio.to_thread(mouth.wav, " ".join(words), language())
    return {"heard": heard, "say": words,
            "audio": base64.b64encode(audio).decode() if audio else None}


@app.get("/api/voice")
async def voice_status() -> dict:
    """What the robot's voice client checks when it starts."""
    return {"stt": ears.available, "stt_problem": ears.problem,
            "tts": mouth.available(language()), "lang": await sync_language(),
            "key_required": bool(VOICE_KEY)}


@app.post("/api/voice/utterance")
async def voice_utterance(request: Request, doa: float | None = None) -> Response:
    """One sentence said after the wake word: WAV in, answer (and its
    audio) out. doa is the direction it came from, in degrees."""
    if not _voice_allowed(request):
        return JSONResponse({"error": "X-Voice-Key"}, status_code=401)
    if not ears.available:
        return JSONResponse({"error": t("voice.no_stt", why=ears.problem)}, status_code=503)
    try:
        samples = read_wav(await request.body())
    except ValueError:
        return JSONResponse({"error": t("voice.bad_audio")}, status_code=400)

    await sync_language()
    text = await asyncio.to_thread(ears.transcribe, samples, language(), await places_hint())
    if not text:
        return JSONResponse(await _answer("", [{"type": "say",
                                                "text": t("voice.not_understood")}]))
    events = await turns.run(text, "robot", doa)
    return JSONResponse(await _answer(text, events))


@app.post("/api/voice/stop")
async def voice_stop(request: Request) -> Response:
    """The robot heard its stop word. No wake word needed, no model asked."""
    if not _voice_allowed(request):
        return JSONResponse({"error": "X-Voice-Key"}, status_code=401)
    await broadcast({"type": "heard", "text": "stop", "source": "robot"})
    events = await turns.stop(source="robot")
    return JSONResponse(await _answer("stop", events))


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")