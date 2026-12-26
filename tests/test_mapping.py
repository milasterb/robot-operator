"""Mapping a room from the panel: the hand-driving guard, the robot-side
supervisor that keeps ROS up, and the simulated robot that maps the flat.
No ROS, no hardware."""
from __future__ import annotations

import base64
import math
import sys
import time
from pathlib import Path

import pytest

from onboard.supervisor import (
    TELEOP_MAX_SPEED, TELEOP_MAX_TURN, Program, Programs, Supervisor, encode_grid, guard,
)

RADIUS = 0.10


def wall(at_angle: float, distance: float, spread: float = 0.6, step: float = 0.05):
    """Lidar returns from a wall in one direction, nothing elsewhere."""
    out = []
    a = -math.pi
    while a < math.pi:
        off = abs((a - at_angle + math.pi) % (2 * math.pi) - math.pi)
        out.append((a, distance if off < spread else 8.0))
        a += step
    return out


# ---- the guard -------------------------------------------------------------

def test_speeds_are_capped():
    vx, vy, wz, blocked = guard(5.0, 0.0, 9.0, wall(0, 8.0), RADIUS)
    assert vx == TELEOP_MAX_SPEED and wz == TELEOP_MAX_TURN and not blocked
    vx, vy, _, _ = guard(1.0, 1.0, 0.0, wall(0, 8.0), RADIUS)
    assert math.hypot(vx, vy) == pytest.approx(TELEOP_MAX_SPEED)


def test_it_will_not_drive_into_a_wall_ahead():
    assert guard(0.15, 0, 0, wall(0, 0.25), RADIUS)[3] is True
    assert guard(0.15, 0, 0, wall(0, 0.25), RADIUS)[:2] == (0.0, 0.0)


def test_it_may_back_away_from_that_wall_and_turn_in_place():
    vx, _, _, blocked = guard(-0.10, 0, 0, wall(0, 0.25), RADIUS)
    assert vx == -0.10 and not blocked
    _, _, wz, blocked = guard(0, 0, 0.3, wall(0, 0.05), RADIUS)
    assert wz == 0.3 and not blocked


def test_strafing_checks_the_side_it_moves_to():
    left_wall = wall(math.pi / 2, 0.25)
    assert guard(0, 0.15, 0, left_wall, RADIUS)[3] is True       # into it
    assert guard(0, -0.15, 0, left_wall, RADIUS)[3] is False     # away from it


def test_the_robots_own_mounts_do_not_block_it():
    # a camera post 6 cm from the lidar, straight ahead: part of the robot
    assert guard(0.12, 0, 0, wall(0, 0.06), RADIUS)[3] is False


def test_missing_or_bogus_returns_do_not_block():
    ranges = [(0.0, float("inf")), (0.0, float("nan")), (0.0, 0.0), (0.0, None)]
    assert guard(0.15, 0, 0, ranges, RADIUS)[3] is False


# ---- the supervisor's programs ---------------------------------------------

SHELL = ["/bin/sh", "-c"]


def wait(condition, seconds=8.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_a_program_that_complains_at_start_is_restarted(tmp_path):
    """Says 'IMU is in free fall' twice, then starts properly."""
    counter = tmp_path / "n"
    script = (f"n=$(cat {counter} 2>/dev/null || echo 0); n=$((n+1)); echo $n > {counter}; "
              f"if [ $n -le 2 ]; then echo 'IMU is in free fall'; sleep 5; "
              f"else echo ready; sleep 30; fi")
    p = Program("bringup", script, SHELL, restart_on=["free fall"], backoff=0.1)
    p.start()
    try:
        assert wait(lambda: p.restarts == 2 and "ready" in p.log)
        assert p.state in ("restarting", "running")
        assert "free fall" in p.reason
    finally:
        p.stop()
    assert p.state == "stopped"


def test_it_gives_up_after_five_restarts():
    p = Program("bringup", "echo crash; exit 3", SHELL, max_restarts=5, backoff=0.05)
    p.start()
    assert wait(lambda: p.state == "failed")
    assert p.restarts == 5 and "code 3" in p.reason


def test_complaints_after_the_start_window_do_not_restart(tmp_path):
    p = Program("bringup", "sleep 0.5; echo 'IMU is in free fall'; sleep 30", SHELL,
                restart_on=["free fall"], complaint_window=0.2, backoff=0.05)
    p.start()
    try:
        assert wait(lambda: "IMU is in free fall" in p.log)
        time.sleep(0.3)
        assert p.restarts == 0
    finally:
        p.stop()


def test_stopping_kills_the_whole_group():
    p = Program("launch", "sleep 60 & sleep 60; wait", SHELL)
    p.start()
    proc = p.proc
    time.sleep(0.3)
    p.stop()
    assert proc.poll() is not None


def config(tmp_path) -> dict:
    return {
        "shell": SHELL, "maps_dir": str(tmp_path), "stagger": 0, "backoff": 0.05,
        "base": [{"name": "driver", "cmd": "sleep 30"}],
        "modes": {"idle": [], "mapping": [{"name": "gmapping", "cmd": "sleep 30"}],
                  "navigation": [{"name": "nav2", "cmd": "echo {map}; sleep 30"}]},
    }


def test_modes_swap_their_programs_and_navigation_needs_a_real_map(tmp_path):
    progs = Programs(config(tmp_path))
    try:
        progs.set_mode("mapping")
        assert [p.name for p in progs.current] == ["gmapping"]
        with pytest.raises(ValueError):
            progs.set_mode("navigation", "skola")             # no such map yet
        with pytest.raises(ValueError):
            progs.set_mode("navigation", "../../etc/passwd")  # never a path
        (tmp_path / "skola.yaml").write_text("image: skola.pgm\n")
        progs.set_mode("navigation", "skola")
        assert [p.name for p in progs.current] == ["nav2"]
        assert progs.current[0].cmd == f"echo {tmp_path}/skola.yaml; sleep 30"
        assert progs.status()["map"] == "skola"
    finally:
        progs.stop_all()


def test_the_http_side_refuses_hand_driving_outside_mapping(tmp_path):
    sup = Supervisor(config(tmp_path))       # no rclpy here: ROS parts absent
    try:
        assert sup.handle("POST", "/teleop", {"vx": 0.1})[0] == 409
        assert sup.handle("POST", "/mode", {"mode": "flying"})[0] == 400
        assert sup.handle("POST", "/mode", {"mode": "mapping"})[0] == 200
        assert sup.handle("POST", "/teleop", {"vx": 0.1})[0] == 503   # no lidar, no driving
        status = sup.handle("GET", "/status", {})[1]
        assert status["mode"] == "mapping" and status["ros"] is False
    finally:
        sup.programs.stop_all()


def test_an_occupancy_grid_becomes_the_panels_cells():
    # 2x2, bottom row first as ROS sends it: [free, wall] then [unknown, 50]
    grid = encode_grid(2, 2, 0.05, (1.0, 2.0), [0, 100, -1, 50])
    cells = base64.b64decode(grid["cells"])
    assert list(cells) == [1, 1, 0, 2]       # top row first now
    assert grid["origin"] == [1.0, 2.0]


# ---- the simulated robot maps the flat -------------------------------------

@pytest.fixture
def sim():
    from layout import load_site, site_folder
    from robot.sim import SimRobot

    robot = SimRobot(0.20, speed=1.0)
    robot.set_site(load_site(site_folder("sim-byt")))
    yield robot
    robot.close()


def drive(robot, vx, vy, wz, seconds):
    end = time.monotonic() + seconds
    out = None
    while time.monotonic() < end:
        out = robot.teleop(vx, vy, wz)
        time.sleep(0.1)
    return out


def test_mapping_reveals_the_flat_and_hand_driving_moves_the_robot(sim):
    with pytest.raises(ValueError):
        sim.teleop(0.1, 0, 0)                        # not mapping yet
    start = sim.pose
    sim.set_mode("mapping")
    first = base64.b64decode(sim.live_map()["cells"])
    seen_first = sum(1 for c in first if c != 1)
    assert seen_first > 0 and any(c == 2 for c in first)   # walls around the charger
    drive(sim, 0.15, 0, 0, 1.5)
    moved = math.hypot(sim.pose.x - start.x, sim.pose.y - start.y)
    assert moved > 0.1
    time.sleep(0.4)
    later = base64.b64decode(sim.live_map()["cells"])
    assert sum(1 for c in later if c != 1) >= seen_first
    assert sim.mode_status()["start"]["x"] == pytest.approx(start.x, abs=1e-3)


def test_the_robot_stops_on_its_own_when_commands_stop(sim):
    sim.set_mode("mapping")
    drive(sim, 0.15, 0, 0, 0.5)
    time.sleep(0.8)                                  # longer than a command lives
    here = sim.pose
    time.sleep(0.5)
    assert (sim.pose.x, sim.pose.y) == (here.x, here.y)


def test_hand_driving_never_goes_through_a_wall(sim):
    sim.set_mode("mapping")
    out = drive(sim, 0, 0.15, 0, 6.0)                # strafe left for a long time
    assert sim._free(sim.pose.x, sim.pose.y)
    assert out["blocked"] is True                    # it ended up refusing


def test_no_trips_while_mapping(sim):
    from gate.types import Point

    sim.set_mode("mapping")
    assert sim.plan(Point(8, 2), "kuchyň").path == []


def test_a_saved_map_reads_back_as_the_same_grid_and_the_robot_stays_put(sim, tmp_path,
                                                                         monkeypatch):
    import layout.site as site_mod
    from layout import load_site

    monkeypatch.setattr(site_mod, "SITES_DIR", tmp_path)
    sim.set_mode("mapping")
    drive(sim, 0.15, 0, 0, 1.0)
    saved = sim.save_map("muj-byt")
    target = site_mod.create_site("Můj byt", saved["yaml"],
                                  base64.b64decode(saved["pgm_base64"]))
    site = load_site(target)
    assert site.grid.cells == sim._mapped[4]         # nothing lost on the way
    here = sim.pose
    sim.set_site(site)
    sim.set_mode("navigation", target.name)
    assert (sim.pose.x, sim.pose.y) == (here.x, here.y)
    assert sim.get_state().localized is False        # it must be told where it is

    sim.set_initial_pose(here.x + 2.0, here.y, here.yaw)   # wrong place
    assert sim.get_state().localized is False
    sim.set_initial_pose(here.x + 0.1, here.y, here.yaw + 0.1)   # close enough
    assert sim.get_state().localized is True


# ---- the whole server: mapping through the operator routes -----------------

class FakeRequest:
    def __init__(self, body=None):
        self._body = body or {}

    async def json(self):
        return self._body


def call(route, body=None):
    import json as _json

    res = asyncio.run(route(FakeRequest(body)))
    return res.status_code, (_json.loads(res.body) if res.body else None)


import asyncio  # noqa: E402


def test_mapping_a_room_through_the_server(tmp_path, monkeypatch):
    import layout.site as site_mod
    import server

    if not server.SIMULATED:
        pytest.skip("needs the simulated robot")
    monkeypatch.setattr(site_mod, "SITES_DIR", tmp_path)
    robot = server.robot
    home = server.sites.folder
    try:
        # no hand driving outside mapping
        assert call(server.operator_teleop, {"vx": 0.1})[0] == 409
        assert call(server.operator_set_mode, {"mode": "mapping"})[0] == 200
        # the model cannot send the robot anywhere while it maps
        assert server.propose_move("kuchyň") == server.t("tool.not_navigating")
        status, out = call(server.operator_teleop, {"vx": 0.15})
        assert status == 200 and out["vx"] == pytest.approx(0.12)   # capped
        time.sleep(0.6)
        status, out = call(server.operator_save_map, {"name": "Nový byt"})
        assert status == 200, out
        assert out["mode"]["mode"] == "navigation"
        assert server.sites.folder.parent == tmp_path
        assert robot.get_state().localized is False
        here = robot.pose
        status, out = call(server.operator_initial_pose,
                           {"x": here.x, "y": here.y, "yaw": here.yaw})
        assert status == 200 and robot.get_state().localized is True
    finally:
        robot.set_mode("navigation")
        server.sites.switch(home)
        robot.reset()


# ---- the real robot's adapter talks to the supervisor ----------------------

def test_every_robot_that_can_map_offers_the_whole_interface():
    """These methods once ended up nested inside a module-level helper in
    ros_adapter.py: present in the file, absent from the class."""
    from robot.ros_adapter import RosRobot
    from robot.sim import SimRobot

    needed = ("mode_status", "set_mode", "teleop", "live_map", "save_map", "set_initial_pose")
    for cls in (RosRobot, SimRobot):
        missing = [m for m in needed if not callable(getattr(cls, m, None))]
        assert not missing, f"{cls.__name__} lacks {missing}"


def test_the_ros_adapter_switches_modes_through_a_real_supervisor(tmp_path):
    import threading
    from http.server import ThreadingHTTPServer

    from onboard.supervisor import make_handler
    from robot.ros_adapter import RosRobot, SupervisorError

    sup = Supervisor(config(tmp_path))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(sup))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    robot = RosRobot("127.0.0.1")                  # not connected to rosbridge: not needed here
    robot._supervisor = f"http://127.0.0.1:{httpd.server_address[1]}"
    robot.halt = lambda: None
    try:
        status = robot.mode_status()
        assert status["mode"] == "idle" and status["start"] == {"x": 0.0, "y": 0.0, "yaw": 0.0}
        robot.set_mode("mapping")
        assert robot.mode_status()["mode"] == "mapping"
        with pytest.raises(SupervisorError):
            robot.set_mode("navigation", "nonexistent")
        with pytest.raises(ValueError):
            robot.teleop(0.1, 0, 0)                # no ROS here, so no hand driving
    finally:
        httpd.shutdown()
        sup.programs.stop_all()
