"""Build the simulated flat: sites/sim-byt/ (map.pgm, map.yaml, site.json).

    python tools/make_sim_map.py

A small flat drawn so that the gate's rules each have somewhere to show:

    obývák → kuchyň        wide doors                    ALLOW
    → koupelna             a 0,25 m bathroom door        LIMIT (narrow)
    → vstupní dveře        a 0,20 m gap by the shoe rack STOP (too tight)
    → ložnice              only through the stairs zone  STOP (zone)

The sofa splits the living room into a north and a south passage. The
planner prefers the north one; the south one runs over the TV cables zone.
Drop a box in the north passage during a trip to the kitchen and the
planner, which like Nav2 knows nothing of zones, re-routes over the cables:
the watch has to stop it. Every number below is in metres.
"""
from __future__ import annotations

import json
from pathlib import Path

RES = 0.05
ORIGIN = (-0.5, -0.5)
W, H = 220, 160                      # 11 x 8 m
FREE, WALL, UNKNOWN = 254, 0, 205
OUT = Path(__file__).resolve().parent.parent / "sites" / "sim-byt"

grid = [[UNKNOWN] * W for _ in range(H)]   # row 0 = top of the image


def fill(x0, y0, x1, y1, value):
    """Cells whose centres lie in [x0, x1) x [y0, y1)."""
    for r in range(H):
        y = ORIGIN[1] + (H - r - 0.5) * RES
        if not (y0 <= y < y1):
            continue
        for c in range(W):
            x = ORIGIN[0] + (c + 0.5) * RES
            if x0 <= x < x1:
                grid[r][c] = value


T = 0.10                                    # wall thickness
fill(-T, -T, 10 + T, 7 + T, WALL)           # outer shell
fill(0, 0, 10, 7, FREE)                     # inside

fill(6.0, 0.0, 6.0 + T, 4.0, WALL)          # living room | kitchen
fill(6.0, 1.6, 6.0 + T, 2.4, FREE)          #   door 0,80
fill(0.0, 4.0, 10.0, 4.0 + T, WALL)         # rooms | hallway
fill(2.4, 4.0, 3.2, 4.0 + T, FREE)          #   living room door 0,80
fill(0.0, 5.0, 10.0, 5.0 + T, WALL)         # hallway | top rooms
fill(0.6, 5.0, 1.4, 5.0 + T, FREE)          #   bedroom door 0,80
fill(5.0, 5.0, 5.25, 5.0 + T, FREE)         #   bathroom door 0,25
fill(7.0, 5.0, 7.8, 5.0 + T, FREE)          #   entrance hall door 0,80
fill(4.0, 5.0, 4.0 + T, 7.0, WALL)          # bedroom | bathroom
fill(6.5, 5.0, 6.5 + T, 7.0, WALL)          # bathroom | entrance hall
fill(9.0, 5.0, 9.0 + T, 7.0, WALL)          # shoe rack
fill(9.0, 6.0, 9.0 + T, 6.2, FREE)          #   gap 0,20 to the front door
fill(3.0, 0.8, 4.2, 3.2, WALL)              # sofa

site = {
    "name": "Simulovaný byt",
    "map": "map.yaml",
    "places": [
        {"name": "nabíječka", "x": 0.7, "y": 3.4, "charger": True},
        {"name": "obývák", "x": 1.6, "y": 1.8},
        {"name": "kuchyň", "x": 8.0, "y": 2.0},
        {"name": "předsíň", "x": 7.8, "y": 6.0},
        {"name": "koupelna", "x": 5.25, "y": 6.1},
        {"name": "ložnice", "x": 2.0, "y": 6.0},
        {"name": "vstupní dveře", "x": 9.55, "y": 6.1},
    ],
    "zones": [
        {"name": "schodiště", "kind": "forbidden",
         "polygon": [[0.0, 4.1], [1.9, 4.1], [1.9, 5.0], [0.0, 5.0]]},
        {"name": "kabely u televize", "kind": "forbidden",
         "polygon": [[3.0, 0.0], [4.2, 0.0], [4.2, 0.8], [3.0, 0.8]]},
    ],
}

OUT.mkdir(parents=True, exist_ok=True)
(OUT / "map.pgm").write_bytes(f"P5\n{W} {H}\n255\n".encode() + bytes(v for row in grid for v in row))
(OUT / "map.yaml").write_text(
    "image: map.pgm\nmode: trinary\nresolution: 0.05\n"
    f"origin: [{ORIGIN[0]}, {ORIGIN[1]}, 0]\nnegate: 0\n"
    "occupied_thresh: 0.65\nfree_thresh: 0.25\n", encoding="utf-8")
from layout.site import load_site, save_site, parse_site  # noqa: E402  (after the map exists)
save_site(parse_site(site, OUT, load_site.__globals__["load_grid"](OUT / "map.yaml")))
print(f"written {OUT}")
