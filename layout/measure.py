"""Measuring the surveyed map: how wide a passage is, how big the space is.

Everything here comes from the occupancy grid alone — the cells the lidar
saw as free floor, wall or nothing at all. No names, no input from anyone:
"corridor" means nothing to this module, but "1.24 m between walls" does.

The width of a passage is a chord: from a point, walk out in one direction
until the floor ends, then the opposite way, and add the two. Across the
direction of travel that is the room the robot has; the shortest chord
through a point in a doorway is the doorway.
"""
from __future__ import annotations

import base64
import math
from collections import deque
from dataclasses import dataclass
from functools import lru_cache

from gate.types import Point

from .site import GridMap

FREE, UNKNOWN, WALL = 0, 1, 2

# A route starts where the robot is and ends where it is going. Either may be
# right up against a wall, or a cell into one when localisation is a few
# centimetres off. Neither says anything about the passages in between.
END_ALLOWANCE = 0.25     # metres
MAX_REACH = 6.0          # metres each way: wider than this is not a passage
DIRECTIONS = 36          # for the shortest chord through a point, every 5°


@dataclass(frozen=True)
class Room:
    """The smallest rectangle, at any angle, around the surveyed floor."""

    length: float          # metres, the longer side
    width: float           # metres, the shorter side
    corners: tuple[tuple[float, float], ...]   # four, in world coordinates
    floor_area: float      # square metres of free floor inside it


@dataclass(frozen=True)
class Chord:
    width: float           # metres
    a: Point               # where the floor ends, one side
    b: Point               # and the other


class Measurements:
    def __init__(self, grid: GridMap) -> None:
        self.grid = grid

    # ---- the grid -----------------------------------------------------

    def _free(self, x: float, y: float) -> bool | None:
        """True on surveyed floor, False in a wall, None unsurveyed/off map."""
        g = self.grid
        c = math.floor((x - g.origin[0]) / g.resolution)
        r = g.height - 1 - math.floor((y - g.origin[1]) / g.resolution)
        if not (0 <= c < g.width and 0 <= r < g.height):
            return None
        cell = g.cells[r * g.width + c]
        return True if cell == FREE else None if cell == UNKNOWN else False

    def _reach(self, x: float, y: float, dx: float, dy: float) -> float:
        """How far the floor goes from (x, y) in a direction. Unsurveyed
        floor ends it too: the robot cannot count on what nobody saw."""
        step = self.grid.resolution / 4
        d = 0.0
        while d < MAX_REACH:
            if not self._free(x + dx * (d + step), y + dy * (d + step)):
                return d
            d += step
        return MAX_REACH

    def chord(self, x: float, y: float, angle: float) -> Chord | None:
        """The free floor through a point along one line. None unless the
        point itself is on surveyed floor."""
        if not self._free(x, y):
            return None
        dx, dy = math.cos(angle), math.sin(angle)
        fwd, back = self._reach(x, y, dx, dy), self._reach(x, y, -dx, -dy)
        return Chord(fwd + back, Point(x + dx * fwd, y + dy * fwd),
                     Point(x - dx * back, y - dy * back))

    def width_at(self, x: float, y: float) -> Chord | None:
        """The shortest chord through a point: in a doorway, the doorway."""
        best = None
        for k in range(DIRECTIONS // 2):          # a chord and its reverse are one
            c = self.chord(x, y, math.pi * k / (DIRECTIONS // 2))
            if c is not None and (best is None or c.width < best.width):
                best = c
        return best

    # ---- a route ------------------------------------------------------

    def narrowest_on(self, path: list[Point]) -> tuple[float, Point] | None:
        """The least room across the route: (width in metres, where).

        The route is walked in steps of one cell, so a doorway between two of
        the planner's waypoints is not skipped, and at each step the floor is
        measured across the direction of travel. A step inside a wall counts
        as no room at all; unsurveyed cells and the first and last
        END_ALLOWANCE are passed over. None when nothing could be measured.
        """
        step = self.grid.resolution
        samples: list[tuple[Point, float, float]] = []    # point, heading, distance along
        along = 0.0
        for a, b in zip(path, path[1:]):
            seg = math.hypot(b.x - a.x, b.y - a.y)
            if seg == 0:
                continue
            heading = math.atan2(b.y - a.y, b.x - a.x)
            n = max(1, math.ceil(seg / step))
            for k in range(n):
                f = k / n
                samples.append((Point(a.x + (b.x - a.x) * f, a.y + (b.y - a.y) * f),
                                heading, along + seg * f))
            along += seg
        total = along

        best: tuple[float, Point] | None = None
        for p, heading, s in samples:
            if s < END_ALLOWANCE or total - s < END_ALLOWANCE:
                continue
            free = self._free(p.x, p.y)
            if free is None:
                continue
            width = self.chord(p.x, p.y, heading + math.pi / 2).width if free else 0.0
            if best is None or width < best[0]:
                best = (width, p)
        return best

    # ---- the whole space ----------------------------------------------

    @property
    def room(self) -> Room | None:
        return _room(self.grid)

    def to_json(self) -> dict:
        """For the panel: the grid itself (one byte per cell, rows top to
        bottom like the map image) and the size of the space. The panel
        measures chords under the cursor the same way as above."""
        room = self.room
        return {
            "resolution": self.grid.resolution,
            "origin": list(self.grid.origin),
            "size": [self.grid.width, self.grid.height],
            "cells": base64.b64encode(self.grid.cells).decode("ascii"),
            "room": None if room is None else {
                "length": room.length, "width": room.width,
                "corners": [list(c) for c in room.corners],
                "floor_area": room.floor_area,
            },
        }


@lru_cache(maxsize=4)
def measure(grid: GridMap) -> Measurements:
    return Measurements(grid)


# --------------------------------------------------------------------------- #
# the room
# --------------------------------------------------------------------------- #

@lru_cache(maxsize=4)
def _room(g: GridMap) -> Room | None:
    """Minimum-area rectangle around the largest connected stretch of floor.

    The largest one, because lidar returns through a gap or a window leave
    islands of "free" cells outside the room. Through an open door the room
    and the corridor are one stretch, and then this is the size of both.
    """
    w, h = g.width, g.height
    cells = g.cells
    seen = bytearray(w * h)
    best: list[int] = []
    for start in range(w * h):
        if cells[start] != FREE or seen[start]:
            continue
        part = [start]
        seen[start] = 1
        queue = deque([start])
        while queue:
            i = queue.popleft()
            r, c = divmod(i, w)
            for j in (i - w if r else -1, i + w if r < h - 1 else -1,
                      i - 1 if c else -1, i + 1 if c < w - 1 else -1):
                if j >= 0 and not seen[j] and cells[j] == FREE:
                    seen[j] = 1
                    part.append(j)
                    queue.append(j)
        if len(part) > len(best):
            best = part
    if len(best) < 4:
        return None

    # Every cell lies on a row between that row's outermost cells, so the
    # outline of those outermost corners is the outline of the whole floor.
    res = g.resolution
    ends: dict[int, list[int]] = {}
    for i in best:
        r, c = divmod(i, w)
        e = ends.setdefault(r, [c, c])
        e[0] = min(e[0], c)
        e[1] = max(e[1], c)
    pts = []
    for r, (c0, c1) in ends.items():
        for c in (c0, c1 + 1):            # cell edges, not centres
            for rr in (r, r + 1):
                pts.append((g.origin[0] + c * res, g.origin[1] + (h - rr) * res))
    hull = _hull(pts)

    best_rect = None
    for a, b in zip(hull, hull[1:] + hull[:1]):
        ang = math.atan2(b[1] - a[1], b[0] - a[0])
        ca, sa = math.cos(ang), math.sin(ang)
        us = [x * ca + y * sa for x, y in hull]
        vs = [-x * sa + y * ca for x, y in hull]
        area = (max(us) - min(us)) * (max(vs) - min(vs))
        if best_rect is None or area < best_rect[0]:
            best_rect = (area, ca, sa, min(us), max(us), min(vs), max(vs))
    _, ca, sa, u0, u1, v0, v1 = best_rect
    corners = tuple(
        (round(u * ca - v * sa, 3), round(u * sa + v * ca, 3))
        for u, v in ((u0, v0), (u1, v0), (u1, v1), (u0, v1))
    )
    sides = sorted((u1 - u0, v1 - v0))
    return Room(length=round(sides[1], 2), width=round(sides[0], 2),
                corners=corners, floor_area=round(len(best) * res * res, 1))


def _hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Convex hull, Andrew's monotone chain, counter-clockwise."""
    pts = sorted(set(points))
    if len(pts) < 3:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]
