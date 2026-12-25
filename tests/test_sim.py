"""The whole server against the simulated robot in the simulated flat.

These tests drive for real, in simulated time: each one takes a moment.
"""
from __future__ import annotations

import asyncio
import re
import time

import pytest

import server
from gate.types import Level

pytestmark = pytest.mark.skipif(not server.SIMULATED, reason="needs the simulated robot")
robot = server.robot


@pytest.fixture(autouse=True)
def fresh():
    """Each test starts at the charger with a full battery and no faults."""
    robot.speed = 5.0
    server.watch.end()
    server.tokens.discard_all()
    robot.reset()
    server.sites.check_map(refetch=True)
    server.gate._previous = Level.ALLOW
    yield
    server.watch.end()
    robot.halt()


def verdict(place: str):
    """What propose_move would decide, without issuing a token."""
    name, goal = server._resolve(place)
    server.sites.check_map()
    proposal = server._measured(robot.plan(goal, name))
    return server.gate.evaluate(robot.get_state(), proposal)


def offer(place: str) -> str:
    text = server.propose_move(place)
    match = re.search(r"\(token ([A-Za-z0-9_-]+)\)", text)
    assert match, text
    return match.group(1)


def wait_for(condition, timeout: float = 8.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.05)
    return False


# ---- every rule has somewhere to show in the flat ---------------------------

@pytest.mark.parametrize("place, level, reason", [
    ("kuchyň", Level.ALLOW, ""),
    ("předsíň", Level.ALLOW, ""),
    ("koupelna", Level.LIMIT, "narrow"),
    ("vstupní dveře", Level.STOP, "too tight"),
    ("ložnice", Level.STOP, "schodiště"),
])
def test_the_flat_gives_each_verdict_by_its_geometry(place, level, reason):
    v = verdict(place)
    assert v.level is level, v.reasons
    assert reason in " ".join(v.reasons)


@pytest.mark.parametrize("fault, level", [
    (lambda: robot.set_battery(11.2), Level.LIMIT),
    (lambda: robot.set_battery(10.6), Level.STOP),
    (lambda: robot.set_lost(True), Level.STOP),
    (lambda: robot.obstacle_ahead(), Level.STOP),
    (lambda: (robot.set_wrong_map(True), server.sites.check_map(refetch=True)), Level.STOP),
])
def test_faults_change_the_verdict(fault, level):
    fault()
    assert verdict("kuchyň").level is level


def test_a_flat_battery_still_allows_the_trip_home():
    robot.set_battery(10.6)
    server.gate._previous = Level.ALLOW
    assert verdict("kuchyň").level is Level.STOP
    robot.pose = robot.pose.__class__(5.0, 3.6, 0.0)        # somewhere else
    assert verdict("nabíječka").level is Level.LIMIT


# ---- only a person can make the robot move ----------------------------------

def test_the_model_has_no_way_to_confirm():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert "propose_move" in names and "stop" in names
    assert "confirm_move" not in names


def test_a_confirmed_trip_drives_and_arrives():
    token = offer("kuchyň")
    assert not robot.get_state().moving            # an offer moves nothing
    text, level = server.confirm_move(token)
    assert level is Level.ALLOW, text
    assert wait_for(lambda: robot.get_state().moving, 2)
    assert wait_for(lambda: not robot.get_state().moving)
    goal = robot.places["kuchyň"]
    assert abs(robot.pose.x - goal.x) < 0.1 and abs(robot.pose.y - goal.y) < 0.1


def test_a_token_works_once_and_not_after_it_expires():
    token = offer("kuchyň")
    assert server.confirm_move(token)[1] is Level.ALLOW
    server.stop()
    assert server.confirm_move(token)[1] is Level.STOP          # spent

    server.tokens.lifetime = 0.2
    try:
        token = offer("kuchyň")
        time.sleep(0.4)
        assert server.confirm_move(token)[1] is Level.STOP      # too old
    finally:
        server.tokens.lifetime = 30.0
    assert not robot.get_state().moving


# ---- the watch while driving -----------------------------------------------

def test_the_watch_stops_a_route_replanned_over_a_zone():
    """A box in the north passage: the planner goes round by the south one,
    over the TV cables. The gate approved the north route; the watch has to
    catch the new one."""
    token = offer("kuchyň")
    assert server.confirm_move(token)[1] is Level.ALLOW
    robot.add_obstacle(3.6, 3.6)
    assert wait_for(lambda: server.watch.trip is None)
    assert "kabely" in server.watch.alert["text"]
    assert not robot.get_state().moving
    assert robot.pose.x < 4.2                       # never got past the sofa


def test_the_watch_stops_when_telemetry_stops():
    robot.speed = 1.0
    token = offer("předsíň")
    assert server.confirm_move(token)[1] is Level.ALLOW
    started = time.monotonic()
    robot.freeze_telemetry(5)
    assert wait_for(lambda: server.watch.trip is None, 4)
    assert 2.0 <= time.monotonic() - started < 3.0  # max_state_age, plus one check
    assert not robot.moving


def test_the_watch_stops_when_localisation_is_lost():
    token = offer("předsíň")
    assert server.confirm_move(token)[1] is Level.ALLOW
    robot.set_lost(True)
    assert wait_for(lambda: server.watch.trip is None, 2)
    assert not robot.moving


def test_stop_needs_nobody_and_stops_at_once():
    token = offer("předsíň")
    assert server.confirm_move(token)[1] is Level.ALLOW
    assert wait_for(lambda: robot.get_state().moving, 2)
    server.stop()
    assert not robot.get_state().moving
