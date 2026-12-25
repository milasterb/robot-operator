from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from i18n import SUPPORTED, language, set_language, t
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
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
# Shared secret for the robot's microphone. The voice client on the same
# machine (the robot, when the host runs there) needs none; from anywhere
# else the voice routes want the header X-Voice-Key, and without a key set
# they refuse: a spoken "yes" sent over the network could confirm a trip.
VOICE_KEY = os.environ.get("VOICE_KEY", "")
LOCAL = {"127.0.0.1", "::1", "localhost"}


@asynccontextmanager
async def lifespan(app: FastAPI):
    # On the robot the panel may start before the server is up: wait for it
    # rather than fail and leave a frightening traceback in the log.
    for attempt in range(60):
        try:
            await agent.start()
            break
        except httpx.HTTPError:
            if attempt == 0:
                print("Waiting for the robot server at 127.0.0.1:8000 ...", flush=True)
            await asyncio.sleep(2.0)
    else:
        await agent.start()
    await sync_language()
    print(f"Connected to {agent.mcp.server_info.get('name')} "
          f"with {len(agent.tools)} tools")
    print(f"Language model: {agent.llm.label}, speaking {language()}")
    yield
    await mcp.aclose()


app = FastAPI(lifespan=lifespan)


# ---- the panel's PIN ----------------------------------------------------------
# When the host runs on the robot, anyone on the same network can open the
# panel, and the panel can confirm trips. PANEL_PIN in .env makes it ask
# first. The model never could confirm a trip; with a PIN, a stranger on the
# school Wi-Fi cannot either.

COOKIE = "robot_operator"
SESSION_HOURS = 12
MAX_TRIES, LOCKOUT = 5, 30.0          # wrong PINs in a row, then seconds of silence
_SECRET = secrets.token_bytes(32)     # new on every start: a restart logs everyone out
_tries: dict[str, tuple[int, float]] = {}


def panel_pin() -> str:
    # systemd hands over "1234  # my pin" whole; cut a trailing comment off
    return re.sub(r"\s+#.*$", "", os.environ.get("PANEL_PIN", "")).strip()


def _session() -> str:
    return hmac.new(_SECRET, b"panel:" + panel_pin().encode(), hashlib.sha256).hexdigest()


def signed_in(cookies) -> bool:
    return not panel_pin() or hmac.compare_digest(cookies.get(COOKIE, ""), _session())


def _login_page(error: str = "") -> HTMLResponse:
    cs = language() == "cs"
    title = "Robot Operator"
    ask = "Zadej PIN panelu" if cs else "Enter the panel's PIN"
    go = "Otevřít" if cs else "Open"
    note = html.escape(error)
    return HTMLResponse(f"""<!doctype html><html lang="{language()}"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>
<style>body{{background:#171a1e;color:#e6e9ed;font:15px system-ui,sans-serif;display:grid;
place-items:center;height:100vh;margin:0}}form{{background:#1e2227;padding:28px 30px;
border-radius:12px;border:1px solid #2c3138;min-width:260px}}h1{{font-size:17px;margin:0 0 4px}}
p{{color:#929ba6;margin:0 0 16px}}input{{width:100%;box-sizing:border-box;font-size:22px;
letter-spacing:.3em;padding:10px;border-radius:8px;border:1px solid #2c3138;background:#14171a;
color:#e6e9ed}}button{{margin-top:12px;width:100%;padding:10px;border-radius:8px;border:0;
background:#5fb87a;color:#14171a;font-weight:600;font-size:15px}}.e{{color:#f08a80;margin-top:10px}}</style>
<form method="post" action="/login"><h1>{title}</h1><p>{ask}</p>
<input name="pin" type="password" inputmode="numeric" autocomplete="current-password" autofocus>
<button>{go}</button>{f'<div class="e">{note}</div>' if note else ''}</form></html>""",
                        status_code=401 if error else 200)


@app.middleware("http")
async def pin_gate(request: Request, call_next):
    path = request.url.path
    # The voice routes have their own rule (_voice_allowed); /login is the way in.
    if signed_in(request.cookies) or path == "/login" or path.startswith("/api/voice"):
        return await call_next(request)
    if path == "/":
        return _login_page()
    return JSONResponse({"error": "PIN"}, status_code=401)


@app.post("/login")
async def login(request: Request) -> Response:
    who = request.client.host if request.client else "?"
    count, until = _tries.get(who, (0, 0.0))
    cs = language() == "cs"
    if time.monotonic() < until:
        return _login_page("Příliš mnoho pokusů, chvíli počkej." if cs
                           else "Too many tries, wait a moment.")
    form = (await request.body()).decode(errors="ignore")
    pin = ""
    for part in form.split("&"):
        key, _, value = part.partition("=")
        if key == "pin":
            from urllib.parse import unquote_plus
            pin = unquote_plus(value).strip()
    if not panel_pin() or not hmac.compare_digest(pin, panel_pin()):
        count += 1
        _tries[who] = (0, time.monotonic() + LOCKOUT) if count >= MAX_TRIES else (count, 0.0)
        return _login_page("Špatný PIN." if cs else "Wrong PIN.")
    _tries.pop(who, None)
    res = RedirectResponse("/", status_code=303)
    res.set_cookie(COOKIE, _session(), max_age=SESSION_HOURS * 3600,
                   httponly=True, samesite="strict")
    return res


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
    if not signed_in(socket.cookies):
        await socket.close(code=4401)    # no PIN, no conversation with the robot
        return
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
    """The voice client on this machine may speak; anyone else needs the key."""
    if VOICE_KEY and hmac.compare_digest(request.headers.get("x-voice-key", ""), VOICE_KEY):
        return True
    return not VOICE_KEY and request.client is not None and request.client.host in LOCAL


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