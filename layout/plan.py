"""Route planning on the occupancy grid, for the simulated robot.

A stand-in for Nav2's planner, close enough to exercise the gate honestly:
it keeps the robot's half-width away from walls and obstacles, prefers the
middle of a passage, finds a way round a box dropped in the corridor, and
answers "no route" when there is none. Like Nav2's, it knows nothing about
forbidden zones — keeping out of those is the gate's job, which is exactly
what the simulation is for.
"""
from __future__ import annotations

import heapq
import math
from functools import lru_cache

from gate.types import Point

from .site import GridMap

FREE = 0
INF = 1e20
SOFT = 0.45        # metres: closer than this to a wall costs extra
SOFT_WEIGHT = 4.0  # how much extra, at the wall itself
SNAP = 0.35        # metres: a start or goal this close to free floor is moved onto it
SAMPLE = 2         # keep every n-th cell of the route


Obstacle = tuple[float, float, float]   # x, y, radius in metres


def plan_route(grid: GridMap, start: Point, goal: Point, radius: float,
               obstacles: tuple[Obstacle, ...] = ()) -> list[Point]:
    """A route from start to goal, or [] when there is none."""
    dist = clearance_map(grid, obstacles)
    w, h, res = grid.width, grid.height, grid.resolution
    need = radius / res - 1e-9

    def passable(i: int) -> bool:
        return dist[i] >= need

    s = _snap(grid, start, passable)
    g = _snap(grid, goal, passable)
    if s is None or g is None:
        return []

    gr, gc = divmod(g, w)

    def heuristic(i: int) -> float:
        r, c = divmod(i, w)
        dr, dc = abs(r - gr), abs(c - gc)
        return (dr + dc) + (math.sqrt(2) - 2) * min(dr, dc)

    came: dict[int, int] = {}
    cost = {s: 0.0}
    frontier = [(heuristic(s), s)]
    steps = [(-1, 0, 1.0), (1, 0, 1.0), (0, -1, 1.0), (0, 1, 1.0),
             (-1, -1, math.sqrt(2)), (-1, 1, math.sqrt(2)),
             (1, -1, math.sqrt(2)), (1, 1, math.sqrt(2))]
    soft = SOFT / res
    while frontier:
        _, i = heapq.heappop(frontier)
        if i == g:
            break
        r, c = divmod(i, w)
        for dr, dc, step in steps:
            nr, nc = r + dr, c + dc
            if not (0 <= nr < h and 0 <= nc < w):
                continue
            j = nr * w + nc
            if not passable(j):
                continue
            if dr and dc and not (passable(r * w + nc) and passable(nr * w + c)):
                continue                      # no cutting a corner diagonally
            near = max(0.0, (soft - dist[j]) / soft)
            new = cost[i] + step * (1.0 + SOFT_WEIGHT * near)
            if new < cost.get(j, INF):
                cost[j] = new
                came[j] = i
                heapq.heappush(frontier, (new + heuristic(j), j))
    if g not in cost:
        return []

    cells = [g]
    while cells[-1] != s:
        cells.append(came[cells[-1]])
    cells.reverse()
    kept = cells[::SAMPLE]
    if kept[-1] != cells[-1]:
        kept.append(cells[-1])
    route = [start] + [_centre(grid, i) for i in kept[1:-1]] + [goal]
    return route


def clearance_map(grid: GridMap, obstacles: tuple[Obstacle, ...] = ()) -> list[float]:
    """For every cell, the distance in cells to the nearest cell that is not
    free floor (walls, unknown, and the obstacles). 0 inside those."""
    return _clearance(grid, tuple(sorted(obstacles)))


@lru_cache(maxsize=8)
def _clearance(grid: GridMap, obstacles: tuple[Obstacle, ...]) -> list[float]:
    w, h, res = grid.width, grid.height, grid.resolution
    blocked = bytearray(1 if c != FREE else 0 for c in grid.cells)
    for ox, oy, rad in obstacles:
        c0, r0 = _cell(grid, ox - rad, oy + rad)
        c1, r1 = _cell(grid, ox + rad, oy - rad)
        for r in range(max(0, r0), min(h, r1 + 1)):
            for c in range(max(0, c0), min(w, c1 + 1)):
                p = _centre(grid, r * w + c)
                if math.hypot(p.x - ox, p.y - oy) <= rad:
                    blocked[r * w + c] = 1
    return _distance_transform(blocked, w, h)


def _distance_transform(blocked: bytearray, w: int, h: int) -> list[float]:
    """Exact Euclidean distance transform (Felzenszwalb & Huttenlocher): one
    1-D pass down the columns, one along the rows."""
    f = [0.0 if b else INF for b in blocked]
    for c in range(w):
        col = f[c::w]
        if all(v == 0.0 for v in col):
            continue
        f[c::w] = _dt1(col)
    for r in range(h):
        row = f[r * w:(r + 1) * w]
        if all(v == 0.0 for v in row):
            continue
        f[r * w:(r + 1) * w] = _dt1(row)
    return [math.sqrt(v) if v < INF else 1e9 for v in f]


def _dt1(f: list[float]) -> list[float]:
    """Squared distance transform of one line: the lower envelope of a
    parabola rooted at every cell that already has a distance."""
    n = len(f)
    roots = [q for q in range(n) if f[q] < INF]
    if not roots:
        return f[:]
    v = [0] * n
    z = [0.0] * (n + 1)
    k = 0
    v[0], z[0], z[1] = roots[0], -INF, INF
    for q in roots[1:]:
        while True:
            p = v[k]
            s = ((f[q] + q * q) - (f[p] + p * p)) / (2 * q - 2 * p)
            if s > z[k]:
                break
            k -= 1
        k += 1
        v[k], z[k], z[k + 1] = q, s, INF
    out = [0.0] * n
    k = 0
    for q in range(n):
        while z[k + 1] < q:
            k += 1
        p = v[k]
        out[q] = (q - p) ** 2 + f[p]
    return out


def _cell(grid: GridMap, x: float, y: float) -> tuple[int, int]:
    """(column, row from the top) of a world point; may be off the grid."""
    c = math.floor((x - grid.origin[0]) / grid.resolution)
    r = grid.height - 1 - math.floor((y - grid.origin[1]) / grid.resolution)
    return c, r


def _centre(grid: GridMap, i: int) -> Point:
    r, c = divmod(i, grid.width)
    return Point(grid.origin[0] + (c + 0.5) * grid.resolution,
                 grid.origin[1] + (grid.height - r - 0.5) * grid.resolution)


def _snap(grid: GridMap, p: Point, passable) -> int | None:
    """The passable cell under p, or the nearest one within SNAP."""
    c, r = _cell(grid, p.x, p.y)
    w, h = grid.width, grid.height
    reach = int(SNAP / grid.resolution)
    best = None
    for dr in range(-reach, reach + 1):
        for dc in range(-reach, reach + 1):
            rr, cc = r + dr, c + dc
            if 0 <= rr < h and 0 <= cc < w and passable(rr * w + cc):
                d = dr * dr + dc * dc
                if d <= reach * reach and (best is None or d < best[0]):
                    best = (d, rr * w + cc)
    return None if best is None else best[1]
