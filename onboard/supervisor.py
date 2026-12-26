"""The robot's own caretaker: starts and watches ROS, so nobody has to type.

Runs inside the `rosmaster` container, started by the robot-operator
service on the Pi (see onboard/install.sh). It does three jobs:

1. **Starts ROS and keeps it up.** The base programs (driver and lidar,
   rosbridge, plan_relay) start with it. A program that dies, or prints one
   of its known start-up complaints ("IMU is in free fall"), is restarted, at
   most five times; then it is reported as failed instead of being retried
   for ever. Complaints only count in the first seconds after a start: the
   same text in the middle of a mapping run must not restart the driver and
   wreck the map.

2. **Switches the robot between modes**, one at a time:
       idle         only the base programs
       mapping      + gmapping: the panel shows the map growing, and a
                      person drives the robot by hand
       navigation   + Nav2 with a saved map: trips through the gate
   Only a fixed list of commands (onboard/robot.json) can ever run. Nothing
   arriving over the network is ever passed to a shell.

3. **Hand driving while mapping, with its own safety rules.** This is the
   one place a person moves the robot without the gate, so:
       - only in mapping mode;
       - every command lives 0.6 s: if the panel stops sending (key let go,
         tab closed, Wi-Fi gone), this process sends zero itself. Many
         drivers keep the last speed they were given, so silence alone
         would not stop the robot;
       - speed is capped;
       - the lidar blocks moving towards anything closer than a margin.

HTTP on port 8765 (SUPERVISOR_KEY, if set, must come as X-Supervisor-Key):

    GET  /status                 modes, programs, restarts, last log lines
    POST /mode     {mode, map}   idle / mapping / navigation (map = name in maps_dir)
    POST /teleop   {vx, vy, wz}  m/s, m/s, rad/s in the robot's frame
    GET  /map                    the map gmapping is building, for the panel
    POST /save     {name}        map_saver_cli, then the .yaml and .pgm back
    POST /initialpose {x, y, yaw}
    POST /retry                  start failed base programs again

Written for the container's Python 3.8: no newer syntax at runtime.
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("SUPERVISOR_PORT", "8765"))
# Where the supervisor and rosbridge listen. 127.0.0.1 when the server runs
# on the robot too (nobody on the network can drive it then); 0.0.0.0 when
# the server runs on a notebook and has to reach them over Wi-Fi.
BIND = os.environ.get("SUPERVISOR_BIND", "")
KEY = os.environ.get("SUPERVISOR_KEY", "")
CONFIG = Path(os.environ.get("SUPERVISOR_CONFIG", Path(__file__).with_name("robot.json")))

MODES = ("idle", "mapping", "navigation")

# Hand driving, in the robot's own frame (x forward, y left).
# Seconds a command is good for. The panel sends ten a second, through the
# host and the server; 0.3 s let one slow hop stop the robot, so it drove in
# jerks (and jerks make wheels slip, which smears the map). 0.6 s rides over
# Wi-Fi hiccups and still stops the robot quickly once the key is let go.
TELEOP_LIFETIME = 0.6
# Slow on purpose: gmapping with an RPLIDAR A1 (about 7 scans a second) and
# mecanum wheels, which slip most when turning, smears the map at speed.
# robot.json's "teleop" can change both.
TELEOP_MAX_SPEED = 0.12        # m/s, either axis and combined
TELEOP_MAX_TURN = 0.35         # rad/s, about 20 degrees a second
STOP_MARGIN = 0.12             # metres of free space kept in front of the body
LOOK_AHEAD = 0.5               # seconds of travel added to the margin
SECTOR = math.radians(35)      # half-width of the cone checked in the direction of travel


# --------------------------------------------------------------------------- #
# The guard: what a hand-driving command may actually do. Pure function,
# shared with the simulated robot so both follow exactly the same rule.
# --------------------------------------------------------------------------- #

def guard(vx: float, vy: float, wz: float, ranges, radius: float,
          max_speed: float = TELEOP_MAX_SPEED, max_turn: float = TELEOP_MAX_TURN):
    """(vx, vy, wz, blocked) after the speed caps and the obstacle check.

    ranges: iterable of (angle in the robot's frame, distance) from the
    lidar; angle 0 is straight ahead, positive to the left.
    """
    vx = max(-max_speed, min(max_speed, float(vx)))
    vy = max(-max_speed, min(max_speed, float(vy)))
    wz = max(-max_turn, min(max_turn, float(wz)))
    speed = math.hypot(vx, vy)
    if speed > max_speed:
        vx, vy = vx / speed * max_speed, vy / speed * max_speed
        speed = max_speed
    if speed < 1e-6:
        return vx, vy, wz, False       # turning on the spot: the round body sweeps nothing new
    heading = math.atan2(vy, vx)
    room = radius + STOP_MARGIN + speed * LOOK_AHEAD
    for angle, distance in ranges:
        if distance is None or not math.isfinite(distance) or distance <= radius * 0.8:
            continue                   # no echo, or the robot's own body and mounts
        off = abs((angle - heading + math.pi) % (2 * math.pi) - math.pi)
        if off <= SECTOR and distance < room:
            return 0.0, 0.0, wz, True
    return vx, vy, wz, False


# --------------------------------------------------------------------------- #
# Programs: start, watch, restart, give up.
# --------------------------------------------------------------------------- #

class Program:
    """One long-running command, e.g. `ros2 launch ...`."""

    def __init__(self, name: str, cmd: str, shell: list, restart_on=(), complaint_window=20.0,
                 max_restarts: int = 5, backoff: float = 2.0) -> None:
        self.name = name
        self.cmd = cmd
        self.shell = list(shell)
        self.patterns = [re.compile(p, re.IGNORECASE) for p in restart_on]
        self.complaint_window = complaint_window
        self.max_restarts = max_restarts
        self.backoff = backoff
        self.proc = None
        self.state = "stopped"         # starting, running, restarting, failed, stopped
        self.restarts = 0
        self.reason = ""
        self.log = deque(maxlen=200)
        self.started_at = 0.0
        self._wanted = False
        self._lock = threading.RLock()

    # -- control --

    def start(self) -> None:
        with self._lock:
            self._wanted = True
            self.restarts = 0
            self.reason = ""
            self._spawn()

    def stop(self) -> None:
        with self._lock:
            self._wanted = False
            proc = self.proc
            self.state = "stopped"
        _terminate(proc)

    def status(self) -> dict:
        with self._lock:
            # A quiet program that is still alive after a few seconds is up.
            if self.state in ("starting", "restarting") and self.proc is not None and \
                    self.proc.poll() is None and time.monotonic() - self.started_at > 3.0:
                self.state = "running"
            return {"name": self.name, "state": self.state, "restarts": self.restarts,
                    "reason": self.reason, "log": list(self.log)[-15:]}

    # -- inside --

    def _spawn(self) -> None:
        self.state = "starting" if self.restarts == 0 else "restarting"
        self.started_at = time.monotonic()
        self.proc = subprocess.Popen(
            self.shell + [self.cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, text=True, bufsize=1, start_new_session=True,
        )
        threading.Thread(target=self._watch, args=(self.proc,), daemon=True).start()

    def _watch(self, proc) -> None:
        """Read the program's output until it ends; restart if it should."""
        complaint = None
        for line in proc.stdout:
            line = line.rstrip()
            self.log.append(line)
            with self._lock:
                if proc is not self.proc:
                    break
                if self.state in ("starting", "restarting") and \
                        time.monotonic() - self.started_at > 3.0:
                    self.state = "running"
                young = time.monotonic() - self.started_at < self.complaint_window
                if young and any(p.search(line) for p in self.patterns):
                    complaint = line
                    break
        if complaint is not None:
            _terminate(proc)
        code = proc.wait()
        with self._lock:
            if proc is not self.proc or not self._wanted:
                return
            why = f"said: {complaint}" if complaint else f"ended with code {code}"
            if self.restarts >= self.max_restarts:
                self.state = "failed"
                self.reason = why
                self._wanted = False
                return
            self.restarts += 1
            self.reason = why
            self.state = "restarting"
        time.sleep(self.backoff)
        with self._lock:
            if self._wanted and proc is self.proc:
                self._spawn()


def _terminate(proc, grace: float = 5.0) -> None:
    """Stop a whole process group the way Ctrl+C would, then harder."""
    if proc is None or proc.poll() is not None:
        return
    for sig, wait in ((signal.SIGINT, grace), (signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


class Programs:
    """The base programs plus the ones of the current mode."""

    def __init__(self, config: dict) -> None:
        self.config = config
        self.shell = config.get("shell", ["bash", "-i", "-c"])
        self.maps_dir = Path(config.get("maps_dir", "/root/maps"))
        self.bind = BIND or config.get("bind", "127.0.0.1")
        self.base = [self._program(p) for p in config.get("base", [])]
        self.mode = "idle"
        self.map = None
        self.current = []
        self._lock = threading.Lock()

    def _program(self, spec: dict, **values) -> Program:
        cmd = spec["cmd"].format(bind=self.bind, **values)
        return Program(spec["name"], cmd, self.shell, spec.get("restart_on", ()),
                       float(spec.get("complaint_window", 20)),
                       int(self.config.get("max_restarts", 5)),
                       float(self.config.get("backoff", 2.0)))

    def start_base(self) -> None:
        for p in self.base:
            p.start()
            time.sleep(float(self.config.get("stagger", 2.0)))

    def retry_failed(self) -> None:
        for p in self.base + self.current:
            if p.state == "failed":
                p.start()

    def map_path(self, name: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name or ""):
            raise ValueError("map names are letters, digits, - and _")
        return self.maps_dir / f"{name}.yaml"

    def set_mode(self, mode: str, map_name: str | None = None) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        values = {}
        if mode == "navigation":
            path = self.map_path(map_name)
            if not path.exists():
                raise ValueError(f"the robot has no map {path}")
            values["map"] = str(path)
        with self._lock:
            for p in self.current:
                p.stop()
            self.current = [self._program(s, **values)
                            for s in self.config.get("modes", {}).get(mode, [])]
            for p in self.current:
                p.start()
            self.mode = mode
            self.map = map_name if mode == "navigation" else None

    def stop_all(self) -> None:
        for p in self.current + self.base:
            p.stop()

    def status(self) -> dict:
        return {"mode": self.mode, "map": self.map,
                "programs": [p.status() for p in self.base + self.current]}


# --------------------------------------------------------------------------- #
# ROS: the lidar, the growing map, hand driving, the initial pose.
# --------------------------------------------------------------------------- #

class RosLink:
    """Everything that needs rclpy. Missing rclpy (tests, a laptop) is fine:
    the programs part still works, these parts report themselves absent."""

    def __init__(self, scan_offset_deg: float = 0.0, radius: float = 0.12,
                 max_speed: float = TELEOP_MAX_SPEED, max_turn: float = TELEOP_MAX_TURN) -> None:
        self.available = False
        self.radius = radius
        self.limits = (max_speed, max_turn)
        self.scan_offset = math.radians(scan_offset_deg)
        self._scan = None
        self._map = None
        self._map_json = None
        self._cmd = (0.0, 0.0, 0.0)
        self._cmd_until = 0.0
        self._zeros_left = 0
        self._lock = threading.Lock()
        try:
            self._start_ros()
            self.available = True
        except Exception as e:   # no ROS here
            print(f"[supervisor] ROS not available: {e}", flush=True)

    def _start_ros(self) -> None:
        import rclpy
        from geometry_msgs.msg import PoseWithCovarianceStamped, Twist
        from nav_msgs.msg import OccupancyGrid
        from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy, qos_profile_sensor_data
        from sensor_msgs.msg import LaserScan

        rclpy.init()
        self._Twist = Twist
        self._Pose = PoseWithCovarianceStamped
        node = rclpy.create_node("operator_supervisor")
        self.node = node
        node.create_subscription(LaserScan, "/scan", self._on_scan, qos_profile_sensor_data)
        latched = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL,
                             reliability=ReliabilityPolicy.RELIABLE)
        node.create_subscription(OccupancyGrid, "/map", self._on_map, latched)
        self._cmd_pub = node.create_publisher(Twist, "/cmd_vel", 10)
        self._pose_pub = node.create_publisher(PoseWithCovarianceStamped, "/initialpose", 10)
        node.create_timer(0.1, self._drive_tick)
        threading.Thread(target=rclpy.spin, args=(node,), daemon=True).start()

    # -- callbacks --

    def _on_scan(self, msg) -> None:
        with self._lock:
            self._scan = msg

    def _on_map(self, msg) -> None:
        with self._lock:
            self._map = msg
            self._map_json = None      # encode lazily, when someone asks

    def ranges(self):
        with self._lock:
            msg = self._scan
        if msg is None:
            return None
        out = []
        for i, d in enumerate(msg.ranges):
            if msg.range_min <= d <= msg.range_max:
                out.append((msg.angle_min + i * msg.angle_increment + self.scan_offset, d))
        return out

    # -- hand driving --

    def teleop(self, vx: float, vy: float, wz: float) -> dict:
        ranges = self.ranges()
        if ranges is None:
            # No lidar, no hand driving: refusing is the only safe answer.
            return {"vx": 0.0, "vy": 0.0, "wz": 0.0, "blocked": True, "reason": "no lidar"}
        gx, gy, gw, blocked = guard(vx, vy, wz, ranges, self.radius, *self.limits)
        with self._lock:
            self._cmd = (gx, gy, gw)
            self._cmd_until = time.monotonic() + TELEOP_LIFETIME
        return {"vx": gx, "vy": gy, "wz": gw, "blocked": blocked}

    def halt(self) -> None:
        with self._lock:
            self._cmd = (0.0, 0.0, 0.0)
            self._cmd_until = 0.0
            self._zeros_left = 5

    def _drive_tick(self) -> None:
        """10 Hz. Publishes only while hand driving, plus a few zeros after,
        so it never fights Nav2 for /cmd_vel in navigation mode."""
        with self._lock:
            live = time.monotonic() < self._cmd_until
            if live:
                cmd = self._cmd
                # Re-check the obstacle rule on every tick, not only when a
                # command arrives: the robot moves between commands.
                self._zeros_left = 5
            elif self._zeros_left > 0:
                cmd = (0.0, 0.0, 0.0)
                self._zeros_left -= 1
            else:
                return
        if live and any(cmd[:2]):
            ranges = self.ranges() or []
            cmd = guard(*cmd, ranges, self.radius, *self.limits)[:3]
        msg = self._Twist()
        msg.linear.x, msg.linear.y, msg.angular.z = cmd
        self._cmd_pub.publish(msg)

    # -- the map --

    def live_map(self) -> dict | None:
        with self._lock:
            msg, cached = self._map, self._map_json
        if msg is None:
            return None
        if cached is None:
            cached = encode_grid(msg.info.width, msg.info.height, msg.info.resolution,
                                 (msg.info.origin.position.x, msg.info.origin.position.y),
                                 msg.data)
            with self._lock:
                if self._map is msg:
                    self._map_json = cached
        return cached

    def initial_pose(self, x: float, y: float, yaw: float) -> None:
        msg = self._Pose()
        msg.header.frame_id = "map"
        msg.header.stamp = self.node.get_clock().now().to_msg()
        msg.pose.pose.position.x = float(x)
        msg.pose.pose.position.y = float(y)
        msg.pose.pose.orientation.z = math.sin(yaw / 2)
        msg.pose.pose.orientation.w = math.cos(yaw / 2)
        cov = [0.0] * 36
        cov[0] = cov[7] = 0.25 ** 2          # x, y: a quarter of a metre
        cov[35] = math.radians(15) ** 2      # yaw: fifteen degrees
        msg.pose.covariance = cov
        for _ in range(3):                   # AMCL sometimes misses the first one
            self._pose_pub.publish(msg)
            time.sleep(0.1)


def encode_grid(width: int, height: int, resolution: float, origin, data) -> dict:
    """An OccupancyGrid in the panel's format: one byte per cell, 0 free,
    1 unknown, 2 wall, top row first (OccupancyGrid starts at the bottom)."""
    cells = bytearray(width * height)
    for row in range(height):
        src = (height - 1 - row) * width
        dst = row * width
        for col in range(width):
            v = data[src + col]
            cells[dst + col] = 1 if v < 0 else (2 if v >= 65 else (0 if v <= 25 else 1))
    return {"width": width, "height": height, "resolution": resolution,
            "origin": [origin[0], origin[1]], "cells": base64.b64encode(bytes(cells)).decode()}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

class Supervisor:
    def __init__(self, config: dict) -> None:
        self.programs = Programs(config)
        teleop = config.get("teleop", {})
        self.ros = RosLink(float(config.get("scan_offset_deg", 0)),
                           float(config.get("robot_radius", 0.12)),
                           float(teleop.get("max_speed", TELEOP_MAX_SPEED)),
                           float(teleop.get("max_turn", TELEOP_MAX_TURN)))

    def save_map(self, name: str) -> dict:
        """map_saver_cli writes <maps_dir>/<name>.yaml and .pgm; both come back."""
        if self.programs.mode != "mapping":
            raise ValueError("save a map while mapping")
        path = self.programs.map_path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        stem = str(path.with_suffix(""))
        done = subprocess.run(self.programs.shell + [
            f"ros2 run nav2_map_server map_saver_cli -f {stem} --ros-args -p save_map_timeout:=10.0"],
            capture_output=True, text=True, timeout=40)
        yaml_file, pgm_file = Path(stem + ".yaml"), Path(stem + ".pgm")
        if not (yaml_file.exists() and pgm_file.exists()):
            raise ValueError("map_saver wrote no map: " + (done.stdout + done.stderr)[-300:])
        return {"name": name, "yaml": yaml_file.read_text(),
                "pgm_base64": base64.b64encode(pgm_file.read_bytes()).decode()}

    def handle(self, method: str, path: str, body: dict):
        """(status, json) for one request. Separate from HTTP for testing."""
        p, ros = self.programs, self.ros
        if method == "GET" and path == "/status":
            return 200, {**p.status(), "ros": ros.available,
                         "lidar": ros.available and ros.ranges() is not None,
                         "teleop": {"max_speed": ros.limits[0], "max_turn": ros.limits[1]}}
        if method == "GET" and path == "/map":
            grid = ros.live_map() if ros.available else None
            return (200, grid) if grid else (404, {"error": "no map yet"})
        if method != "POST":
            return 404, {"error": "unknown route"}
        try:
            if path == "/mode":
                ros.halt() if ros.available else None
                p.set_mode(str(body.get("mode")), body.get("map"))
                return 200, p.status()
            if path == "/teleop":
                if p.mode != "mapping":
                    return 409, {"error": "hand driving only while mapping"}
                if not ros.available:
                    return 503, {"error": "no ROS"}
                return 200, ros.teleop(float(body.get("vx", 0)), float(body.get("vy", 0)),
                                       float(body.get("wz", 0)))
            if path == "/save":
                return 200, self.save_map(str(body.get("name", "")))
            if path == "/initialpose":
                if not ros.available:
                    return 503, {"error": "no ROS"}
                ros.initial_pose(float(body["x"]), float(body["y"]), float(body["yaw"]))
                return 200, {"ok": True}
            if path == "/retry":
                p.retry_failed()
                return 200, p.status()
        except (ValueError, KeyError, TypeError) as e:
            return 400, {"error": str(e)}
        except subprocess.TimeoutExpired:
            return 504, {"error": "map_saver took too long"}
        return 404, {"error": "unknown route"}


def make_handler(supervisor: Supervisor):
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, data) -> None:
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _serve(self, method: str) -> None:
            if KEY and self.headers.get("x-supervisor-key") != KEY:
                return self._reply(401, {"error": "X-Supervisor-Key"})
            body = {}
            length = int(self.headers.get("content-length") or 0)
            if length:
                try:
                    body = json.loads(self.rfile.read(length))
                except ValueError:
                    return self._reply(400, {"error": "send JSON"})
            self._reply(*supervisor.handle(method, self.path.split("?")[0], body))

        def do_GET(self) -> None:
            self._serve("GET")

        def do_POST(self) -> None:
            self._serve("POST")

        def log_message(self, *args) -> None:   # no line per teleop command
            pass

    return Handler


def main() -> int:
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    supervisor = Supervisor(config)
    bind = supervisor.programs.bind
    server = ThreadingHTTPServer((bind, PORT), make_handler(supervisor))
    threading.Thread(target=supervisor.programs.start_base, daemon=True).start()
    print(f"[supervisor] on {bind}:{PORT}, config {CONFIG}", flush=True)

    def bye(*_):
        supervisor.programs.stop_all()
        os._exit(0)

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
