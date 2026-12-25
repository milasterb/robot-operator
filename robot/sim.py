"""A simulated robot: drives, drains its battery, sees walls, gets things wrong.

Same interface as RosRobot, so the server, the gate and the panel cannot
tell the difference. Unlike FakeRobot, which teleports and exists for unit
tests, this one takes time to get anywhere:

  - routes come from an A* planner on the site's map (layout/plan.py),
    keeping half the robot's width off the walls, like Nav2's;
  - it drives along them at up to 0.30 m/s, scaled by the gate's limit;
  - a box dropped on its route makes it plan round, as Nav2 would — and,
    as Nav2 would, it ignores forbidden zones while doing so;
  - the lidar reading is the distance to the nearest wall or box;
  - the battery drains, sags under load and is averaged over 5 s, like
    the real one's /voltage;
  - faults are injected on demand: flat battery, a box in front, lost
    localisation, frozen telemetry, the robot on a different map;
  - it can map: in mapping mode a person drives it by hand (with the same
    guard as the real robot's, onboard/supervisor.py) and a simulated lidar
    reveals the flat cell by cell, the way gmapping builds a map.

The flat itself (walls the lidar hits) is `world`; the map "Nav2" plans on
is `grid`. They are the same until the robot maps the flat and the server
switches to the map it made: then `grid` is that map and `world` is still
the flat, so the robot stays where it is and has to be told where it stands.

SIM_SPEED in .env speeds up the clock: 10 means ten simulated seconds per
real one, for driving and for the battery alike.
"""
from __future__ import annotations

import base64
import math
import os
import random
import threading
import time
from array import array
from collections import deque

from gate.types import MoveProposal, Point, Pose, RobotState
from layout.plan import clearance_map, plan_route
from onboard.supervisor import TELEOP_LIFETIME, TELEOP_MAX_SPEED, TELEOP_MAX_TURN, guard
from robot.lights import Level as LightLevel

TICK = 0.05                 # seconds of real time between updates
MAX_SPEED = 0.30            # m/s at speed factor 1.0
LOOKAHEAD = 0.8             # metres of route checked for new obstacles
FULL, EMPTY = 12.4, 10.2    # volts, open-circuit, 3S pack
DRIVE_HOURS = 1.5           # from full to empty while driving
IDLE_SHARE = 0.25           # standing still drains this share of driving
SAG = 0.25                  # volts lost under load while driving
NOISE = 0.03                # volts, reading-to-reading jitter
VOLTAGE_WINDOW = 5.0        # seconds, like the real adapter's rolling mean
BOX = 0.25                  # radius of a dropped obstacle, metres
SCAN_RANGE = 6.0            # metres the simulated lidar sees while mapping
SCAN_RAYS = 180             # one ray every 2 degrees
SCAN_PERIOD = 0.25          # seconds between map updates
GUARD_RAYS = 72             # one every 5 degrees, for the hand-driving guard
POSE_TOLERANCE = (0.35, math.radians(30))   # how wrong a given start pose may be


class SimRobot:
    def __init__(self, robot_width: float = 0.20, speed: float | None = None) -> None:
        self.radius = robot_width / 2
        self.speed = speed if speed is not None else float(os.environ.get("SIM_SPEED", "1") or 1)
        self._lock = threading.RLock()
        self._rand = random.Random(7)

        self.grid = None                    # the map "Nav2" has
        self.world = None                   # the flat itself: what the lidar hits
        self.places: dict[str, Point] = {}
        self.home = Point(0.0, 0.0)
        self.pose = Pose(0.0, 0.0, 0.0)
        self.light: LightLevel | None = None

        self.v_oc = FULL
        self._volts: deque[tuple[float, float]] = deque()
        self.moving = False
        self.goal: Point | None = None
        self._route: list[Point] = []
        self.speed_factor = 1.0
        self.obstacles: list[tuple[float, float, float]] = []
        self._planned_with: set = set()     # boxes the current route already avoids
        self.lost = False
        self.wrong_map = False
        self._frozen: RobotState | None = None
        self._frozen_until = 0.0
        self.events: deque[tuple[float, str]] = deque(maxlen=20)

        # mapping and hand driving
        self.mode = "navigation"
        self._score: array | None = None    # per cell: <0 seen free, >0 seen wall
        self._start: Pose | None = None     # where mapping began
        self._mapped: tuple | None = None   # the last map saved, to recognise it
        self._cmd = (0.0, 0.0, 0.0)
        self._cmd_until = 0.0
        self._last_scan = 0.0

        self._running = True
        self._thread = threading.Thread(target=self._loop, name="sim", daemon=True)
        self._thread.start()

    # ---- set-up -------------------------------------------------------

    def set_site(self, site) -> None:
        """The site changed. A new map starts over at the charger; new places
        or zones drawn on the same map leave the robot where it is.

        The exception is the map this robot has just made: the flat has not
        changed, only "Nav2" now plans on the new map. The robot stays put,
        and is lost until someone tells it where it stands."""
        with self._lock:
            same_map = self.grid is not None and site.grid == self.grid
            ours = site.grid is not None and self._mapped == _signature(site.grid)
            self.grid = site.grid
            self.places = dict(site.places)
            self.home = site.places.get(site.charger) if site.charger else None
            if self.home is None:
                self.home = next(iter(site.places.values()), Point(0.0, 0.0))
            if ours:
                if not same_map:
                    self.lost = True
                    self._event("new map: where am I?")
                return
            self.world = site.grid
        if not same_map:
            self.reset()

    def reset(self) -> None:
        """Back to the charger, full battery, no faults, no boxes."""
        with self._lock:
            self.pose = Pose(self.home.x, self.home.y, 0.0)
            self.v_oc = FULL
            self._volts.clear()
            self.moving = False
            self.goal = None
            self._route = []
            self.obstacles = []
            self.lost = False
            self.wrong_map = False
            self._frozen = None
            self._frozen_until = 0.0
            self._event("reset")

    # ---- the adapter interface ----------------------------------------

    def get_state(self) -> RobotState:
        with self._lock:
            now = time.monotonic()
            if self._frozen is not None and now < self._frozen_until:
                return self._frozen            # telemetry stuck: same old snapshot
            self._frozen = None
            readings = [v for _, v in self._volts] or [self.v_oc]
            return RobotState(
                voltage=sum(readings) / len(readings),
                voltage_raw=readings[-1],
                pose=self.pose,
                nearest_obstacle=self._lidar(),
                moving=self.moving,
                localized=not self.lost,
                timestamp=now,
            )

    def plan(self, goal: Point, goal_name: str | None) -> MoveProposal:
        with self._lock:
            start = Point(self.pose.x, self.pose.y)
            # Nav2 runs only in navigation mode; otherwise there is no route.
            path = self._route_to(start, goal) if self.mode == "navigation" else []
        return MoveProposal(goal=goal, goal_name=goal_name, path=path)

    def drive(self, proposal: MoveProposal, speed_factor: float) -> None:
        with self._lock:
            self.goal = proposal.goal
            self._route = list(proposal.path)
            self.speed_factor = speed_factor
            self.moving = bool(self._route)
            self._event("drive")

    def halt(self) -> None:
        with self._lock:
            self.moving = False
            self.goal = None
            self._route = []
            self.speed_factor = 0.0
            self._event("halt")

    def set_light(self, level: LightLevel) -> None:
        self.light = level

    @property
    def current_path(self) -> list[Point]:
        with self._lock:
            return list(self._route)

    def fetch_map(self, timeout: float = 5.0) -> dict | None:
        """The map "Nav2" is running, as an OccupancyGrid. With the wrong-map
        fault, the same map half a metre off: what a robot started on a map
        from another mapping run looks like."""
        g = self.grid
        if g is None:
            return None
        data = []
        for row in range(g.height):                # row 0 at the origin
            line = g.cells[(g.height - 1 - row) * g.width:(g.height - row) * g.width]
            data.extend({0: 0, 1: -1, 2: 100}[c] for c in line)
        shift = 0.5 if self.wrong_map else 0.0
        return {"resolution": g.resolution, "width": g.width, "height": g.height,
                "origin": (g.origin[0] + shift, g.origin[1]), "data": data}

    def close(self) -> None:
        self._running = False

    # ---- mapping, hand driving, telling it where it is ----------------

    def mode_status(self) -> dict:
        with self._lock:
            # Where the pose arrow starts: where mapping began, or else the
            # charger, where the simulated robot starts its day.
            start = self._start or Pose(self.home.x, self.home.y, 0.0)
            return {
                "mode": self.mode,
                "simulated": True,
                "lidar": True,
                "programs": [],
                "teleop": {"max_speed": TELEOP_MAX_SPEED, "max_turn": TELEOP_MAX_TURN},
                "start": {"x": round(start.x, 3), "y": round(start.y, 3),
                          "yaw": round(start.yaw, 3)},
            }

    def set_mode(self, mode: str, map_name: str | None = None) -> None:
        if mode not in ("idle", "mapping", "navigation"):
            raise ValueError(mode)
        self.halt()
        with self._lock:
            self._cmd_until = 0.0
            if mode == "mapping":
                g = self.world
                if g is None:
                    raise ValueError("no flat to map")
                self._score = array("b", bytes(g.width * g.height))
                self._start = self.pose
                self.lost = False               # gmapping localises as it goes
                self._scan()
            self.mode = mode
            self._event(mode)

    def teleop(self, vx: float, vy: float, wz: float) -> dict:
        with self._lock:
            if self.mode != "mapping":
                raise ValueError("hand driving only while mapping")
            gx, gy, gw, blocked = guard(vx, vy, wz, self._ranges(GUARD_RAYS), self.radius)
            self._cmd = (gx, gy, gw)
            self._cmd_until = time.monotonic() + TELEOP_LIFETIME
            return {"vx": gx, "vy": gy, "wz": gw, "blocked": blocked}

    def live_map(self) -> dict | None:
        with self._lock:
            if self.mode != "mapping" or self._score is None:
                return None
            g = self.world
            return {"width": g.width, "height": g.height, "resolution": g.resolution,
                    "origin": list(g.origin),
                    "cells": base64.b64encode(self._cells()).decode()}

    def save_map(self, name: str) -> dict:
        """What map_saver_cli would write: a trinary PGM and its YAML."""
        with self._lock:
            if self.mode != "mapping" or self._score is None:
                raise ValueError("save a map while mapping")
            g = self.world
            cells = self._cells()
            self._mapped = (g.width, g.height, g.resolution, tuple(g.origin), cells)
        shade = {0: 254, 1: 205, 2: 0}
        pgm = f"P5\n{g.width} {g.height}\n255\n".encode() + bytes(shade[c] for c in cells)
        yaml = (f"image: {name}.pgm\nmode: trinary\nresolution: {g.resolution}\n"
                f"origin: [{g.origin[0]}, {g.origin[1]}, 0.0]\nnegate: 0\n"
                f"occupied_thresh: 0.65\nfree_thresh: 0.25\n")
        return {"name": name, "yaml": yaml, "pgm_base64": base64.b64encode(pgm).decode()}

    def set_initial_pose(self, x: float, y: float, yaw: float) -> None:
        """AMCL is told where the robot stands. Close enough to the truth and
        it localises; too far off and it stays lost, and the gate says so."""
        with self._lock:
            d = math.hypot(x - self.pose.x, y - self.pose.y)
            turn = abs((yaw - self.pose.yaw + math.pi) % (2 * math.pi) - math.pi)
            ok = d <= POSE_TOLERANCE[0] and turn <= POSE_TOLERANCE[1]
            self.lost = not ok
            self._event("initial pose accepted" if ok else "initial pose is not where I am")

    # ---- faults, for the panel and the scenario runner ----------------

    def set_battery(self, volts: float) -> None:
        """Set the pack's voltage now, averaging window included."""
        with self._lock:
            self.v_oc = float(volts)
            now = time.monotonic()
            self._volts = deque([(now, self.v_oc)])
            self._event(f"battery {volts:.1f} V")

    def add_obstacle(self, x: float, y: float, radius: float = BOX) -> None:
        with self._lock:
            self.obstacles.append((round(x, 3), round(y, 3), radius))
            self._event("obstacle")

    def obstacle_ahead(self, distance: float = 0.40) -> None:
        """A box right in front of the robot, nearer than the gate allows."""
        with self._lock:
            x = self.pose.x + math.cos(self.pose.yaw) * distance
            y = self.pose.y + math.sin(self.pose.yaw) * distance
        self.add_obstacle(x, y, 0.15)

    def obstacle_on_route(self, distance: float = 1.0) -> bool:
        """A box on the route ahead, if there is a route. True if placed."""
        with self._lock:
            p = self._point_along(distance)
        if p is None:
            return False
        self.add_obstacle(p.x, p.y)
        return True

    def clear_obstacles(self) -> None:
        with self._lock:
            self.obstacles = []
            self._event("obstacles cleared")

    def set_lost(self, lost: bool) -> None:
        with self._lock:
            self.lost = lost
            self._event("lost" if lost else "localised")

    def freeze_telemetry(self, seconds: float = 5.0) -> None:
        """The robot keeps going; its reports stop arriving."""
        with self._lock:
            self._frozen = self.get_state()
            self._frozen_until = time.monotonic() + seconds
            self._event(f"telemetry frozen {seconds:.0f} s")

    def set_wrong_map(self, wrong: bool) -> None:
        with self._lock:
            self.wrong_map = wrong
            self._event("wrong map" if wrong else "right map")

    def status(self) -> dict:
        """For the panel's simulation box and the scene."""
        with self._lock:
            return {
                "speed": self.speed,
                "battery": round(self.v_oc, 2),
                "obstacles": [{"x": x, "y": y, "r": r} for x, y, r in self.obstacles],
                "lost": self.lost,
                "frozen": time.monotonic() < self._frozen_until,
                "wrong_map": self.wrong_map,
                "events": [e for _, e in list(self.events)[-5:]],
            }

    # ---- the clock ----------------------------------------------------

    def _loop(self) -> None:
        last = time.monotonic()
        while self._running:
            time.sleep(TICK)
            now = time.monotonic()
            real = now - last
            dt = real * self.speed
            last = now
            with self._lock:
                self._drain(dt, now)
                if self.moving:
                    self._advance(dt)
                if self.mode == "mapping":
                    self._hand_drive(real, now)

    def _drain(self, dt: float, now: float) -> None:
        per_second = (FULL - EMPTY) / (DRIVE_HOURS * 3600)
        self.v_oc = max(EMPTY - 0.5, self.v_oc - per_second * dt * (1 if self.moving else IDLE_SHARE))
        reading = self.v_oc - (SAG if self.moving else 0.0) + self._rand.uniform(-NOISE, NOISE)
        self._volts.append((now, reading))
        while self._volts and now - self._volts[0][0] > VOLTAGE_WINDOW:
            self._volts.popleft()

    def _advance(self, dt: float) -> None:
        if self._blocked_ahead():
            start = Point(self.pose.x, self.pose.y)
            route = self._route_to(start, self.goal) if self.goal else []
            if route:
                self._route = route
                self._event("replanned")
            else:
                self.moving = False
                self._route = []
                self._event("aborted: no route")
                return

        left = MAX_SPEED * self.speed_factor * dt
        x, y, yaw = self.pose.x, self.pose.y, self.pose.yaw
        while left > 0 and self._route:
            target = self._route[0]
            d = math.hypot(target.x - x, target.y - y)
            if d <= left:
                if d > 1e-6:
                    yaw = math.atan2(target.y - y, target.x - x)
                x, y = target.x, target.y
                left -= d
                self._route.pop(0)
            else:
                yaw = math.atan2(target.y - y, target.x - x)
                x += (target.x - x) / d * left
                y += (target.y - y) / d * left
                left = 0
        self.pose = Pose(x, y, yaw)
        if not self._route:
            self.moving = False
            self.goal = None
            self._event("arrived")

    # ---- helpers ------------------------------------------------------

    def _route_to(self, start: Point, goal: Point) -> list[Point]:
        self._planned_with = set(self.obstacles)
        if self.grid is None:
            return [start, goal]               # no map: open floor
        return plan_route(self.grid, start, goal, self.radius, tuple(self.obstacles))

    def _blocked_ahead(self) -> bool:
        """Does a box the route was not planned around sit on its next
        stretch? Boxes it already avoids are not news."""
        new = [o for o in self.obstacles if o not in self._planned_with]
        if not new:
            return False
        travelled, prev = 0.0, Point(self.pose.x, self.pose.y)
        for p in self._route:
            travelled += math.hypot(p.x - prev.x, p.y - prev.y)
            for ox, oy, r in new:
                if math.hypot(p.x - ox, p.y - oy) < r + self.radius:
                    return True
            if travelled > LOOKAHEAD:
                break
            prev = p
        return False

    def _point_along(self, distance: float) -> Point | None:
        travelled, prev = 0.0, Point(self.pose.x, self.pose.y)
        for p in self._route:
            seg = math.hypot(p.x - prev.x, p.y - prev.y)
            if travelled + seg >= distance and seg > 0:
                f = (distance - travelled) / seg
                return Point(prev.x + (p.x - prev.x) * f, prev.y + (p.y - prev.y) * f)
            travelled += seg
            prev = p
        return None

    def _lidar(self) -> float:
        """Distance from the robot's centre to the nearest wall or box."""
        best = 12.0                             # RPLIDAR A1 range
        g = self.world
        if g is not None:
            dist = clearance_map(g)
            c = math.floor((self.pose.x - g.origin[0]) / g.resolution)
            r = g.height - 1 - math.floor((self.pose.y - g.origin[1]) / g.resolution)
            if 0 <= c < g.width and 0 <= r < g.height:
                best = min(best, max(0.0, dist[r * g.width + c] * g.resolution - g.resolution / 2))
        for ox, oy, rad in self.obstacles:
            best = min(best, max(0.0, math.hypot(self.pose.x - ox, self.pose.y - oy) - rad))
        return best

    def _event(self, text: str) -> None:
        self.events.append((time.monotonic(), text))

    # ---- mapping helpers ----------------------------------------------

    def _hand_drive(self, dt: float, now: float) -> None:
        """Hand driving runs on the real clock: a person is steering."""
        if now < self._cmd_until:
            vx, vy, wz, _ = guard(*self._cmd, self._ranges(GUARD_RAYS), self.radius)
            c, s = math.cos(self.pose.yaw), math.sin(self.pose.yaw)
            x = self.pose.x + (vx * c - vy * s) * dt
            y = self.pose.y + (vx * s + vy * c) * dt
            yaw = (self.pose.yaw + wz * dt + math.pi) % (2 * math.pi) - math.pi
            if self._free(x, y):
                self.pose = Pose(x, y, yaw)
            else:
                self.pose = Pose(self.pose.x, self.pose.y, yaw)
        if now - self._last_scan >= SCAN_PERIOD:
            self._scan()

    def _wall_at(self, x: float, y: float) -> bool | None:
        """True for a wall or box, False for floor, None outside the flat."""
        g = self.world
        c = math.floor((x - g.origin[0]) / g.resolution)
        r = g.height - 1 - math.floor((y - g.origin[1]) / g.resolution)
        if not (0 <= c < g.width and 0 <= r < g.height):
            return None
        if g.cells[r * g.width + c] == 2:
            return True
        return any(math.hypot(x - ox, y - oy) <= rad for ox, oy, rad in self.obstacles)

    def _free(self, x: float, y: float) -> bool:
        for k in range(8):
            a = k * math.pi / 4
            if self._wall_at(x + math.cos(a) * self.radius, y + math.sin(a) * self.radius):
                return False
        return self._wall_at(x, y) is False

    def _ray(self, angle: float, reach: float):
        """Walk out from the robot: (distance, cells passed, cell hit)."""
        g = self.world
        step = g.resolution / 2
        dx, dy = math.cos(angle) * step, math.sin(angle) * step
        x, y = self.pose.x, self.pose.y
        passed, last = [], None
        for i in range(1, int(reach / step) + 1):
            x += dx
            y += dy
            c = math.floor((x - g.origin[0]) / g.resolution)
            r = g.height - 1 - math.floor((y - g.origin[1]) / g.resolution)
            if not (0 <= c < g.width and 0 <= r < g.height):
                return reach, passed, None
            idx = r * g.width + c
            if g.cells[idx] == 2 or any(math.hypot(x - ox, y - oy) <= rad
                                        for ox, oy, rad in self.obstacles):
                return i * step, passed, idx
            if idx != last:
                passed.append(idx)
                last = idx
        return reach, passed, None

    def _ranges(self, rays: int, reach: float = 1.0) -> list[tuple[float, float]]:
        """A lidar scan in the robot's frame: (angle, distance). The guard
        only cares about the next metre, so that is all it looks at."""
        out = []
        for k in range(rays):
            rel = k * 2 * math.pi / rays - math.pi
            d, _, _ = self._ray(self.pose.yaw + rel, reach)
            out.append((rel, d))
        return out

    def _scan(self) -> None:
        """One lidar sweep into the growing map, like gmapping's update."""
        self._last_scan = time.monotonic()
        score = self._score
        if score is None:
            return
        for k in range(SCAN_RAYS):
            _, passed, hit = self._ray(k * 2 * math.pi / SCAN_RAYS, SCAN_RANGE)
            for idx in passed:
                if score[idx] > -10:
                    score[idx] -= 1
            if hit is not None:
                score[hit] = min(10, score[hit] + 3)

    def _cells(self) -> bytes:
        """The growing map in the site format: 0 floor, 1 unknown, 2 wall."""
        return bytes(2 if v >= 2 else 0 if v <= -1 else 1 for v in self._score)


def _signature(g) -> tuple:
    return (g.width, g.height, g.resolution, tuple(g.origin), g.cells)
