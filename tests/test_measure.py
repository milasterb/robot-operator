from __future__ import annotations

from pathlib import Path

import pytest

from gate.types import Point
from layout.measure import measure
from layout.site import GridMap, load_grid

RES = 0.05


def corridor(width_cells: int, length_cells: int = 60, pinch_at: int | None = None,
             pinch_cells: int | None = None) -> GridMap:
    """A straight corridor along x with one-cell walls, optionally narrower
    for a few cells somewhere along it."""
    w, h = length_cells, width_cells + 2
    cells = bytearray([2]) * (w * h)
    for c in range(w):
        free = width_cells
        if pinch_at is not None and pinch_at <= c < pinch_at + 3:
            free = pinch_cells
        top = 1 + (width_cells - free) // 2
        for r in range(top, top + free):
            cells[r * w + c] = 0
    return GridMap(RES, (0.0, 0.0), w, h, bytes(cells))


def middle(g: GridMap) -> float:
    return g.height * RES / 2


def test_the_width_of_a_corridor_is_read_from_the_map():
    g = corridor(24)                                  # 24 cells = 1.20 m
    m = measure(g)
    assert m.width_at(1.5, middle(g)).width == pytest.approx(1.20, abs=RES)
    # off-centre, hugging one wall, the corridor is still 1.20 m across
    assert m.width_at(1.5, 0.12).width == pytest.approx(1.20, abs=RES)


def test_the_narrowest_point_of_a_route_is_found_ahead_of_the_robot():
    """The old estimate looked only around the robot's start. A doorway half
    way along the route is what decides whether it fits."""
    g = corridor(24, pinch_at=30, pinch_cells=6)      # a 0.30 m gap at x = 1.5 m
    y = middle(g)
    route = [Point(0.2, y), Point(2.8, y)]            # two waypoints, gap between
    width, where = measure(g).narrowest_on(route)
    assert width == pytest.approx(0.30, abs=RES)
    assert 1.45 <= where.x <= 1.70


def test_a_route_through_a_wall_has_no_room():
    g = corridor(10)
    row, col = 5, 30                                  # one wall cell mid-corridor
    i = row * g.width + col
    g = GridMap(g.resolution, g.origin, g.width, g.height, g.cells[:i] + b"\x02" + g.cells[i + 1:])
    y = (g.height - 1 - row + 0.5) * RES
    route = [Point(0.5, y), Point(2.5, y)]
    width, _ = measure(g).narrowest_on(route)
    assert width == 0.0


def test_ends_against_a_wall_do_not_count():
    """The robot may be localised a cell into a wall, and a place may sit
    right against one. Neither says anything about the passage between."""
    g = corridor(24)
    y = middle(g)
    route = [Point(0.5, 0.02), Point(0.5, y), Point(2.5, y), Point(2.5, 0.02)]
    width, _ = measure(g).narrowest_on(route)
    assert width > 1.0


def test_the_living_room_has_a_size():
    grid = load_grid(Path(__file__).resolve().parent.parent / "sites" / "obyvak" / "map.yaml")
    room = measure(grid).room
    assert 7.5 < room.length < 9.0 and 2.5 < room.width < 3.8
    assert room.floor_area > 5
    assert len(room.corners) == 4


def test_the_gate_sees_the_doorway_not_the_start():
    from gate.gate import Gate
    from gate.rules import GateConfig
    from gate.types import Level, MoveProposal, Pose, RobotState

    g = corridor(24, pinch_at=30, pinch_cells=4)      # 0.20 m: the robot will not fit
    y = middle(g)
    path = [Point(0.2, y), Point(2.8, y)]
    width, _ = measure(g).narrowest_on(path)
    state = RobotState(12.0, 12.0, Pose(0.2, y, 0), 2.0, False, True, timestamp=0.0)
    trip = MoveProposal(Point(2.8, y), "end", path, min_clearance=width)
    assert Gate(GateConfig(robot_width=0.25)).evaluate(state, trip, now=0.0).level is Level.STOP
