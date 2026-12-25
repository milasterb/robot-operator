from __future__ import annotations

import base64
import binascii
import dataclasses
import json
import asyncio
import math
import os
import socket
import threading
import time
import unicodedata

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from gate.gate import Gate
from gate.rules import GateConfig
from gate.types import Level, MoveProposal, Point
from i18n import SUPPORTED, language, num, seconds_ago, set_language, t
from layout.measure import measure
from layout import (
    Site, SiteError, compare_with_robot, create_site, list_sites, load_site, log_change,
    parse_site, save_site, site_folder,
)
from layout.site import folder_name
from robot.adapter import FakeRobot
from robot.lights import Level as LightLevel
from robot.tokens import TokenError, TokenStore

# Which robot:
#     ROBOT_HOST=192.168.1.42 python server.py   the real one, over rosbridge
#     python server.py                           the simulated one (robot/sim.py)
#     SIM=0 python server.py                     the in-memory FakeRobot of the tests
ROBOT_HOST = os.environ.get("ROBOT_HOST")
SIM = os.environ.get("SIM", "1").strip().lower() not in ("0", "off", "no", "fake")

# robot_width is the one number here that is not measured from the map.
# Measure the X3 across its widest point, wheels included, and put it in
# .env as ROBOT_WIDTH (metres): both clearance rules are derived from it,
# and so is the margin the simulated robot keeps from walls.
ROBOT_WIDTH = float(os.environ.get("ROBOT_WIDTH", "0.20"))

def _wait_for(host: str, port: int, seconds: float) -> None:
    """The robot's supervisor starts rosbridge a little after the robot is
    switched on. Wait for it rather than fail at the first try."""
    deadline = time.monotonic() + seconds
    told = False
    while True:
        try:
            with socket.create_connection((host, port), timeout=2.0):
                return
        except OSError:
            if time.monotonic() > deadline:
                raise
            if not told:
                print(f"Waiting for rosbridge at {host}:{port} ...", flush=True)
                told = True
            time.sleep(2.0)


if ROBOT_HOST:
    from robot.ros_adapter import RosRobot

    robot = RosRobot(ROBOT_HOST)
    _wait_for(ROBOT_HOST, 9090, float(os.environ.get("ROBOT_WAIT", "180")))
    robot.connect()
elif SIM:
    from robot.sim import SimRobot

    robot = SimRobot(ROBOT_WIDTH)
else:
    robot = FakeRobot()
SIMULATED = not ROBOT_HOST and SIM

# The charger comes from the site (a place marked "charger": true), set in
# SiteKeeper._apply below — never from a word in some language.
gate = Gate(GateConfig(robot_width=ROBOT_WIDTH, charger_name=None))
tokens = TokenStore()


class SiteKeeper:
    """The room the robot is in: its map, named places and forbidden zones.

    Everything comes from sites/<SITE>/ — see layout/site.py. Nothing about
    a particular room is written in this file any more.

    The zones go straight into the gate. Only the operator changes them, by
    editing site.json or drawing in the panel; no MCP tool can, because the
    model must never be able to move the fences it is kept inside.
    """

    # How long a copy of the robot's own map is trusted before it is fetched
    # again. Nav2 may have been restarted on another map in the meantime.
    ROBOT_MAP_TTL = 60.0

    def __init__(self, folder) -> None:
        self.folder = folder
        self.site: Site = load_site(folder)
        self._mtime = self._stamp()
        self.revision = 1
        self._robot_map: dict | None = None
        self._robot_map_at = -1e9
        self.map_check = {"status": "unknown", "detail": ""}
        self._apply(self.site)

    def current(self) -> Site:
        """The site as it is on disk now. A hand edit is picked up here."""
        stamp = self._stamp()
        if stamp != self._mtime:
            self._mtime = stamp
            try:
                self.replace(load_site(self.folder))
            except SiteError as e:
                # Keep the last good fences rather than none at all.
                print(f"site.json changed but was not loaded: {e}")
        return self.site

    def switch(self, folder) -> None:
        """Make another site the current one."""
        site = load_site(folder)
        self.folder = folder
        self._mtime = self._stamp()
        self.replace(site)

    def replace(self, site: Site) -> None:
        self.site = site
        self.revision += 1
        self._apply(site)
        # A trip proposed against the old map may now be somewhere else or
        # behind a new fence. Make the person ask again.
        tokens.discard_all()

    def _apply(self, site: Site) -> None:
        gate.config = dataclasses.replace(
            gate.config, zones=list(site.zones), charger_name=site.charger)
        if hasattr(robot, "set_site"):
            robot.set_site(site)
        elif isinstance(robot, FakeRobot):
            robot.places = dict(site.places)
        self.check_map(refetch=True)

    def check_map(self, refetch: bool = False) -> dict:
        """Is the robot localising against the map these zones were drawn on?

        A mismatch is handed to the gate, which then refuses every trip: the
        zones would be fencing off the wrong floor. If the robot's map cannot
        be read at all (Nav2 not up yet, map_server named differently), that
        is reported but does not block, so a missing service never strands
        the demo; the panel says the zones are unverified.
        """
        if isinstance(robot, FakeRobot):
            self.map_check = {"status": "simulated", "detail": t("map.simulated")}
            gate.config = dataclasses.replace(gate.config, map_mismatch=None)
            return self.map_check

        stale = time.monotonic() - self._robot_map_at > self.ROBOT_MAP_TTL
        if refetch or stale or self._robot_map is None:
            fetched = robot.fetch_map()
            self._robot_map_at = time.monotonic()
            if fetched is not None or self._robot_map is None or refetch:
                self._robot_map = fetched

        if self._robot_map is None:
            self.map_check = {"status": "unverified", "detail": t("map.unverified")}
            mismatch = None
        else:
            mismatch = compare_with_robot(self.site.grid, self._robot_map)
            self.map_check = (
                {"status": "mismatch", "detail": mismatch} if mismatch else
                {"status": "match", "detail": t("map.match")}
            )
        if mismatch != gate.config.map_mismatch:
            print(f"Map check: {self.map_check['status']} {self.map_check['detail']}")
        gate.config = dataclasses.replace(gate.config, map_mismatch=mismatch)
        return self.map_check

    def _stamp(self) -> float:
        try:
            return (self.folder / "site.json").stat().st_mtime
        except FileNotFoundError:
            return 0.0


# Which room: SITE in the shell or in .env. Without it the in-memory robot
# gets the demo flat and the real one gets the living room it was mapped in.
sites = SiteKeeper(site_folder(
    os.environ.get("SITE") or ("obyvak" if ROBOT_HOST else "sim-byt" if SIM else "demo")))

mcp = MCPServer("robot-operator", version="0.4.0")


def _fold(text: str) -> str:
    """Lower case, no diacritics: 'Kuchyně' and 'kuchyne' are the same word."""
    decomposed = unicodedata.normalize("NFKD", text.strip().lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _resolve(place: str) -> tuple[str, Point]:
    """Match a spoken place name against the map. Raises ValueError."""
    places = sites.current().places
    needle = _fold(place)
    for name, point in places.items():
        if needle in _fold(name) or _fold(name) in needle:
            return name, point
    raise ValueError(t("tool.unknown_place", place=place, known=", ".join(places)))


@mcp.tool()
def get_status() -> str:
    """Report the robot's battery, position and what it is doing right now."""
    s = robot.get_state()
    if not s.localized:
        return t("tool.status_lost")
    return t(
        "tool.status", v=num(s.voltage),
        doing=t("tool.driving_now" if s.moving else "tool.stopped_now"),
        x=num(s.pose.x), y=num(s.pose.y), d=num(s.nearest_obstacle),
    )


@mcp.tool()
def list_places() -> str:
    """List the places the robot can be sent to."""
    places = sites.current().places
    if not places:
        return t("tool.no_places")
    return t("tool.places", places=", ".join(places))


@mcp.tool()
def propose_move(place: str) -> str:
    """Plan a trip and judge whether it is safe. Does NOT move the robot.

    Read the answer out loud, including any warning, but never the token.
    Only the person can confirm the trip, in the panel; you cannot.
    """
    if _mode() != "navigation":
        return t("tool.not_navigating")
    try:
        name, goal = _resolve(place)
    except ValueError as e:
        return str(e)

    sites.check_map()
    state = robot.get_state()
    proposal = _measured(robot.plan(goal, name))
    verdict = gate.evaluate(state, proposal)

    if verdict.level is Level.STOP:
        gate.commit(verdict, proposal)
        robot.set_light(LightLevel.STOP)
        return t("tool.refuse", reasons=" ".join(verdict.reasons))

    pending = tokens.issue(proposal, verdict, state.voltage)
    # Amber, breathing: proposed, and waiting on a human. Not green — nothing
    # has been agreed to yet.
    robot.set_light(LightLevel.WAITING)

    warning = (" " + " ".join(verdict.reasons)) if verdict.level is Level.LIMIT else ""
    return t("tool.offer", name=name, warning=warning, token=pending.token)


def _measured(proposal):
    """The narrowest point of the route, read from the site's map.

    The planner says where the route goes; the map says how much room there
    is along it. Without a map the adapter's own estimate stands.
    """
    site = sites.site
    if site.grid is None or not proposal.path:
        return proposal
    narrowest = measure(site.grid).narrowest_on(proposal.path)
    if narrowest is None:
        return proposal
    return dataclasses.replace(proposal, min_clearance=narrowest[0])


def confirm_move(token: str) -> tuple[str, Level]:
    """Carry out a move that propose_move offered, using its token.

    Not an MCP tool. The model can propose a trip but never agree to one:
    only the operator's panel calls this (/operator/confirm), after a person
    pressed Confirm or said yes. The safety check runs again here, so a
    move can still be refused.
    """
    try:
        pending = tokens.redeem(token)
    except TokenError as e:
        return str(e), Level.STOP

    sites.check_map()
    state = robot.get_state()
    verdict = gate.evaluate(state, pending.proposal)
    gate.commit(verdict, pending.proposal)

    if verdict.level is Level.STOP:
        robot.set_light(LightLevel.STOP)
        return t("tool.changed", reasons=" ".join(verdict.reasons)), Level.STOP

    robot.drive(pending.proposal, verdict.speed_factor)
    watch.begin(pending.proposal)
    robot.set_light(
        LightLevel.LIMIT if verdict.speed_factor < 1.0 else LightLevel.ALLOW
    )

    name = pending.proposal.goal_name or t("tool.destination")
    if verdict.speed_factor < 1.0:
        return t("tool.driving_half", name=name), Level.LIMIT
    return t("tool.driving", name=name), Level.ALLOW


@mcp.tool()
def stop() -> str:
    """Stop the robot immediately. Never needs confirmation."""
    robot.halt()
    watch.end()
    tokens.discard_all()
    robot.set_light(LightLevel.STOP)
    return t("tool.stopped")


class TripWatch:
    """The gate keeps looking while the robot drives.

    A trip is judged before it starts, on the route the planner offered
    then. Under way, Nav2 re-plans round anything new in its path, and the
    new route can run straight over a forbidden zone: the planner has never
    heard of zones. Telemetry can stop arriving, localisation can be lost.
    Five times a second this re-checks the route still ahead with the
    gate's watch rules, and stops the robot on the first STOP.
    """

    PERIOD = 0.2          # seconds
    SETTLE = 2.0          # seconds before "not moving" can mean "arrived"
    ARRIVED = 0.35        # metres from the goal
    GAVE_UP = 6.0         # seconds standing still away from the goal: Nav2 gave up

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.trip = None              # (proposal, started)
        self._still_since = None
        self.alert = {"id": 0}
        threading.Thread(target=self._run, name="trip-watch", daemon=True).start()

    def begin(self, proposal) -> None:
        with self._lock:
            self.trip = (proposal, time.monotonic())
            self._still_since = None

    def end(self) -> None:
        with self._lock:
            self.trip = None

    def _run(self) -> None:
        while True:
            time.sleep(self.PERIOD)
            try:
                self.check()
            except Exception as e:       # never let the watch die quietly
                print(f"trip watch: {e}")

    def check(self, now: float | None = None) -> None:
        with self._lock:
            if self.trip is None:
                return
            proposal, started = self.trip
        now = time.monotonic() if now is None else now
        state = robot.get_state()
        here = Point(state.pose.x, state.pose.y)
        ahead = MoveProposal(proposal.goal, proposal.goal_name,
                             [here] + list(getattr(robot, "current_path", []) or []),
                             proposal.min_clearance)

        verdict = gate.watch(state, ahead, now)
        if verdict is not None:
            robot.halt()
            tokens.discard_all()
            robot.set_light(LightLevel.STOP)
            gate.commit(verdict, proposal)
            with self._lock:
                self.trip = None
                self.alert = {"id": self.alert["id"] + 1, "level": "STOP",
                              "text": t("tool.watch_stop", reasons=" ".join(verdict.reasons))}
            print(f"Trip watch stopped the robot: {' '.join(verdict.reasons)}")
            return

        # Over? Not moving, after the robot has had time to start, either at
        # the goal or long enough elsewhere that Nav2 must have given up.
        if state.moving or now - started < self.SETTLE:
            self._still_since = None
            return
        self._still_since = self._still_since or now
        near = math.hypot(here.x - proposal.goal.x, here.y - proposal.goal.y) <= self.ARRIVED
        if near or now - self._still_since > self.GAVE_UP:
            self.end()


watch = TripWatch()


@mcp.tool()
def explain_stop() -> str:
    """Say why the robot last refused to move or stopped."""
    entry = gate.last_stop()
    if entry is None:
        return t("tool.no_stop_yet")
    ago = round(time.monotonic() - entry.timestamp)
    where = t("tool.last_stop_where", name=entry.goal_name) if entry.goal_name else ""
    return t("tool.last_stop", ago=seconds_ago(ago), where=where,
             reasons=" ".join(entry.reasons))


@mcp.tool()
def recent_events(count: int = 5) -> str:
    """List the robot's most recent safety decisions, newest first."""
    entries = list(gate.log)[-count:][::-1]
    if not entries:
        return t("tool.nothing_yet")
    lines = [f"{e.level.name}: " + " ".join(e.reasons) for e in entries]
    return " | ".join(lines)


@mcp.tool()
def get_scene() -> str:
    """Return the map as JSON: robot pose, named places, forbidden zones.

    For screens, not for speech. Do not read this out loud.
    """
    site = sites.current()
    s = robot.get_state()
    scene = {
        "site": {"name": site.name, "revision": sites.revision,
                 "map_check": sites.map_check},
        "lang": language(),
        "robot": {
            "x": s.pose.x, "y": s.pose.y, "yaw": s.pose.yaw,
            "moving": s.moving, "voltage": round(s.voltage, 1),
            "localized": s.localized,
        },
        "places": [
            {"name": n, "x": p.x, "y": p.y, "charger": n == site.charger}
            for n, p in site.places.items()
        ],
        "zones": [
            {
                "name": z.name,
                "polygon": [{"x": p.x, "y": p.y} for p in z.polygon],
            }
            for z in gate.config.zones
        ],
        "path": [
            {"x": p.x, "y": p.y} for p in getattr(robot, "current_path", [])
        ],
        "alert": watch.alert,
    }
    if SIMULATED:
        scene["sim"] = robot.status()
    scene["mode"] = mode_status()
    return json.dumps(scene)


# ---- modes: mapping and navigation ---------------------------------------

def mode_status() -> dict:
    if hasattr(robot, "mode_status"):
        return robot.mode_status()
    return {"mode": "navigation", "unsupported": True, "programs": []}


def _mode() -> str:
    return mode_status().get("mode", "navigation")


# ---- operator routes ------------------------------------------------------
# Plain HTTP next to the MCP endpoint, for the panel. They are not MCP tools,
# so the model cannot see or call them.

@mcp.custom_route("/operator/site", methods=["GET"])
async def operator_site(request: Request) -> JSONResponse:
    site = sites.current()
    body = site.to_json()
    body["revision"] = sites.revision
    body["map_info"] = site.describe_map()
    return JSONResponse(body)


@mcp.custom_route("/operator/site", methods=["PUT"])
async def operator_save(request: Request) -> JSONResponse:
    """Save places and zones drawn in the panel.

    The request carries the revision it was drawn on. If the site changed
    in the meantime — someone edited the file, or another tab saved first —
    the save is refused rather than silently undoing that change.
    """
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return _error(t("op.not_json"))
    if not isinstance(body, dict):
        return _error(t("op.not_object"))
    current = sites.current()
    if body.get("revision") != sites.revision:
        return _error(t("op.conflict"), status=409)
    data = current.to_json()
    data["places"] = body.get("places", [])
    data["zones"] = body.get("zones", [])
    try:
        site = parse_site(data, current.folder, current.grid)
    except SiteError as e:
        return _error(str(e))
    before = current.to_json()
    save_site(site)
    log_change(current.folder, before, site.to_json())
    sites._mtime = sites._stamp()      # our own write, not a hand edit
    sites.replace(site)
    print(f"Site {site.name!r} saved: {len(site.places)} places, "
          f"{len(site.zones)} zones")
    return await operator_site(request)


@mcp.custom_route("/operator/check-map", methods=["POST"])
async def operator_check_map(request: Request) -> JSONResponse:
    """Fetch the robot's map again and compare, e.g. after restarting Nav2."""
    return JSONResponse(sites.check_map(refetch=True))


@mcp.custom_route("/operator/sites", methods=["GET"])
async def operator_sites(request: Request) -> JSONResponse:
    return JSONResponse({
        "sites": list_sites(),
        "active": sites.folder.name,
        # The robot's own map lives on the robot, and the fences only mean
        # something in that map's frame. A real robot with the supervisor
        # restarts Nav2 on the chosen site's map (/root/maps/<folder>.yaml);
        # without one, the site is chosen at startup (SITE=...).
        "switchable": not ROBOT_HOST or _can_map(),
    })


@mcp.custom_route("/operator/sites", methods=["POST"])
async def operator_new_site(request: Request) -> JSONResponse:
    """Create a site from a map saved by map_saver, and switch to it."""
    if ROBOT_HOST:
        return _error(t("op.real_robot"), status=403)
    try:
        body = await request.json()
        pgm = base64.b64decode(body["pgm_base64"], validate=True)
        target = create_site(str(body["name"]), str(body["yaml"]), pgm)
    except (json.JSONDecodeError, KeyError, TypeError, binascii.Error):
        return _error(t("op.send_map"))
    except SiteError as e:
        return _error(str(e))
    sites.switch(target)
    print(f"New site {sites.site.name!r} created in {target}")
    return await operator_site(request)


@mcp.custom_route("/operator/active", methods=["POST"])
async def operator_switch(request: Request) -> JSONResponse:
    if ROBOT_HOST and not _can_map():
        return _error(t("op.real_robot"), status=403)
    try:
        folder = site_folder(str((await request.json())["folder"]))
        load_site(folder)                     # readable at all?
    except (json.JSONDecodeError, KeyError, TypeError):
        return _error(t("op.which_site"))
    except SiteError as e:
        return _error(str(e))
    if ROBOT_HOST and _mode() == "navigation":
        # Nav2 must run on the same map the fences are drawn on: switch it
        # first, and only then the site, so a missing map changes nothing.
        robot.halt()
        watch.end()
        try:
            await asyncio.to_thread(robot.set_mode, "navigation", folder.name)
        except (ValueError, RuntimeError) as e:
            return _error(str(e))
        _recheck_map_soon()
    sites.switch(folder)
    return await operator_site(request)


@mcp.custom_route("/operator/measure", methods=["GET"])
async def operator_measure(request: Request) -> JSONResponse:
    """The surveyed grid and the size of the space, for the panel."""
    site = sites.current()
    if site.grid is None:
        return JSONResponse({"room": None})
    return JSONResponse(measure(site.grid).to_json())


# ---- the decisions only a person makes ------------------------------------

async def _token(request: Request) -> str | None:
    try:
        token = (await request.json()).get("token")
    except (json.JSONDecodeError, AttributeError):
        return None
    return token if isinstance(token, str) and token else None


@mcp.custom_route("/operator/confirm", methods=["POST"])
async def operator_confirm(request: Request) -> JSONResponse:
    """The Confirm button, or "yes" said to the panel. The only way a
    proposed trip turns into motion."""
    token = await _token(request)
    if token is None:
        return _error(t("op.no_token"))
    text, level = confirm_move(token)
    return JSONResponse({"text": text, "level": level.name})


@mcp.custom_route("/operator/cancel", methods=["POST"])
async def operator_cancel(request: Request) -> JSONResponse:
    token = await _token(request)
    if token is not None:
        tokens.discard(token)
    robot.set_light(LightLevel.IDLE)
    return JSONResponse({"text": t("tool.cancelled"), "level": "ALLOW"})


@mcp.custom_route("/operator/stop", methods=["POST"])
async def operator_stop(request: Request) -> JSONResponse:
    """The panel's Stop button: straight to the robot, not through the model."""
    return JSONResponse({"text": stop(), "level": "STOP"})


# ---- mapping a new room, from the panel ------------------------------------
# None of this is an MCP tool. Hand driving while mapping is the one place a
# person moves the robot without the gate, so it lives only here, behind the
# operator routes, with the robot-side guard (onboard/supervisor.py).

def _can_map() -> bool:
    return hasattr(robot, "set_mode")


def _recheck_map_soon() -> None:
    """Nav2 takes a few seconds to bring map_server up. Look again every few
    seconds until the robot's map can be read, instead of in a minute."""
    def look() -> None:
        for _ in range(15):
            time.sleep(3.0)
            try:
                if sites.check_map(refetch=True)["status"] in ("match", "mismatch"):
                    return
            except Exception:
                pass
    threading.Thread(target=look, daemon=True).start()


@mcp.custom_route("/operator/mode", methods=["GET"])
async def operator_mode(request: Request) -> JSONResponse:
    return JSONResponse(await asyncio.to_thread(mode_status))


@mcp.custom_route("/operator/mode", methods=["POST"])
async def operator_set_mode(request: Request) -> JSONResponse:
    """Idle, mapping or navigation (on the current site's map)."""
    if not _can_map():
        return _error(t("op.no_modes"), status=403)
    try:
        mode = str((await request.json())["mode"])
    except (json.JSONDecodeError, KeyError, TypeError):
        return _error(t("op.which_mode"))
    if mode not in ("idle", "mapping", "navigation"):
        return _error(t("op.which_mode"))
    # Whatever was planned or under way belongs to the old mode.
    robot.halt()
    watch.end()
    tokens.discard_all()
    robot.set_light(LightLevel.IDLE)
    try:
        await asyncio.to_thread(robot.set_mode, mode, sites.folder.name)
    except (ValueError, RuntimeError) as e:
        return _error(str(e))
    if mode == "navigation":
        _recheck_map_soon()
    return JSONResponse(await asyncio.to_thread(mode_status))


@mcp.custom_route("/operator/teleop", methods=["POST"])
async def operator_teleop(request: Request) -> JSONResponse:
    """One hand-driving command, good for 0.3 s. Only while mapping."""
    if not _can_map():
        return _error(t("op.no_modes"), status=403)
    try:
        body = await request.json()
        vx, vy, wz = (float(body.get(k, 0.0)) for k in ("vx", "vy", "wz"))
    except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
        return _error(t("op.teleop_bad"))
    if not all(math.isfinite(v) for v in (vx, vy, wz)):
        return _error(t("op.teleop_bad"))
    try:
        out = await asyncio.to_thread(robot.teleop, vx, vy, wz)
    except (ValueError, RuntimeError) as e:
        return _error(t("op.teleop_mapping_only") if "mapping" in str(e) else str(e), status=409)
    return JSONResponse(out)


@mcp.custom_route("/operator/live-map", methods=["GET"])
async def operator_live_map(request: Request) -> Response:
    grid = await asyncio.to_thread(robot.live_map) if hasattr(robot, "live_map") else None
    if not grid:
        return Response(status_code=204)
    return JSONResponse(grid, headers={"Cache-Control": "no-store"})


@mcp.custom_route("/operator/save-map", methods=["POST"])
async def operator_save_map(request: Request) -> JSONResponse:
    """Save the map being built as a new site, switch to it and start
    navigating on it. The robot then has to be told where it stands."""
    if not _can_map():
        return _error(t("op.no_modes"), status=403)
    try:
        name = str((await request.json())["name"]).strip()
        folder = folder_name(name)
    except (json.JSONDecodeError, KeyError, TypeError):
        return _error(t("op.which_name"))
    except SiteError as e:
        return _error(str(e))
    try:
        saved = await asyncio.to_thread(robot.save_map, folder)
        pgm = base64.b64decode(saved["pgm_base64"], validate=True)
        target = create_site(name, saved["yaml"], pgm)
    except SiteError as e:
        return _error(str(e))
    except (ValueError, RuntimeError, KeyError, binascii.Error) as e:
        return _error(t("op.save_failed", why=str(e)))
    robot.halt()
    tokens.discard_all()
    sites.switch(target)
    try:
        await asyncio.to_thread(robot.set_mode, "navigation", target.name)
    except (ValueError, RuntimeError) as e:
        return _error(t("op.save_failed", why=str(e)))
    _recheck_map_soon()
    print(f"Mapped and saved {name!r} in {target}")
    return JSONResponse({"site": target.name, "mode": await asyncio.to_thread(mode_status)})


@mcp.custom_route("/operator/initial-pose", methods=["POST"])
async def operator_initial_pose(request: Request) -> JSONResponse:
    """Where the robot stands on the map, so AMCL starts from the truth."""
    if not hasattr(robot, "set_initial_pose"):
        return _error(t("op.no_modes"), status=403)
    try:
        body = await request.json()
        x, y, yaw = float(body["x"]), float(body["y"]), float(body["yaw"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return _error(t("op.pose_bad"))
    if not all(math.isfinite(v) for v in (x, y, yaw)):
        return _error(t("op.pose_bad"))
    try:
        await asyncio.to_thread(robot.set_initial_pose, x, y, yaw)
    except (ValueError, RuntimeError) as e:
        return _error(str(e))
    return JSONResponse({"text": t("op.pose_set"), "level": "ALLOW"})


@mcp.custom_route("/operator/retry", methods=["POST"])
async def operator_retry(request: Request) -> JSONResponse:
    """Start the robot's failed programs again (the panel's Retry)."""
    if not hasattr(robot, "retry"):
        return _error(t("op.no_modes"), status=403)
    try:
        return JSONResponse(await asyncio.to_thread(robot.retry))
    except RuntimeError as e:
        return _error(str(e))


# ---- faults for the simulated robot ---------------------------------------

@mcp.custom_route("/operator/sim", methods=["POST"])
async def operator_sim(request: Request) -> JSONResponse:
    """Make the simulated robot's life harder, from the panel or a script."""
    if not SIMULATED:
        return _error(t("op.not_sim"), status=403)
    try:
        body = await request.json()
        action = str(body["action"])
    except (json.JSONDecodeError, KeyError, TypeError):
        return _error(t("op.sim_action", action="?"))
    if action == "battery":
        robot.set_battery(float(body["volts"]))
    elif action == "obstacle":
        robot.add_obstacle(float(body["x"]), float(body["y"]))
    elif action == "obstacle_ahead":
        robot.obstacle_ahead()
    elif action == "obstacle_on_route":
        robot.obstacle_on_route()
    elif action == "clear_obstacles":
        robot.clear_obstacles()
    elif action == "lost":
        robot.set_lost(bool(body.get("on", True)))
    elif action == "freeze":
        robot.freeze_telemetry(float(body.get("seconds", 5)))
    elif action == "wrong_map":
        robot.set_wrong_map(bool(body.get("on", True)))
        sites.check_map(refetch=True)
    elif action == "reset":
        watch.end()
        tokens.discard_all()
        robot.reset()
        sites.check_map(refetch=True)
        robot.set_light(LightLevel.IDLE)
    else:
        return _error(t("op.sim_action", action=action))
    return JSONResponse(robot.status())


@mcp.custom_route("/operator/language", methods=["GET"])
async def operator_language(request: Request) -> JSONResponse:
    return JSONResponse({"lang": language(), "languages": list(SUPPORTED)})


@mcp.custom_route("/operator/language", methods=["POST"])
async def operator_set_language(request: Request) -> JSONResponse:
    """Switch what the robot says and the panel shows, for everyone.

    Only words change; the gate decides exactly as before. A trip offered in
    the old language is withdrawn, so nobody confirms a sentence they read
    before the switch. Back to ROBOT_LANG on the next start.
    """
    try:
        code = str((await request.json())["lang"])
    except (json.JSONDecodeError, KeyError, TypeError):
        code = ""
    if code not in SUPPORTED:
        return _error(t("op.which_language", codes=", ".join(SUPPORTED)))
    if code != language():
        set_language(code)
        tokens.discard_all()
        print(f"Language switched to {code}")
    return await operator_language(request)


def _error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


@mcp.custom_route("/operator/map.png", methods=["GET"])
async def operator_map(request: Request) -> Response:
    site = sites.current()
    if site.grid is None:
        return Response(status_code=404)
    return Response(site.map_png(), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


if __name__ == "__main__":
    # Dim blue on startup: powered, listening, nothing being decided.
    robot.set_light(LightLevel.IDLE)
    try:
        mcp.run(
            transport="streamable-http",
            host="127.0.0.1",
            port=8000,
            stateless_http=True,
            json_response=True,
        )
    finally:
        robot.close()