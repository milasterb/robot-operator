"""Run the test scenarios against the simulated robot and save a table.

    python tools/run_scenarios.py              # 5 runs of each, ×5 sim speed
    python tools/run_scenarios.py --runs 10 --speed 2

Runs the server's own code in-process — propose_move, the operator's
confirm, the trip watch — against the simulated robot in the simulated
flat (sites/sim-byt), so nothing has to be started first. Writes
results/scenare-<date>.csv, one row per run, and prints a summary per
scenario: what was expected, how often it happened, and the measured
times. The CSV opens in Excel for the tables in chapter 6.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import os
import re
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SITE", "sim-byt")
os.environ.pop("ROBOT_HOST", None)
os.environ["SIM"] = "1"

import i18n  # noqa: E402
import server  # noqa: E402
from gate.types import Level  # noqa: E402

robot = server.robot


# ---- helpers ----------------------------------------------------------------

def fresh(speed: float) -> None:
    robot.speed = speed
    server.watch.end()
    server.tokens.discard_all()
    server.tokens.lifetime = 30.0
    robot.reset()
    server.sites.check_map(refetch=True)
    server.gate._previous = Level.ALLOW


def verdict(place: str):
    name, goal = server._resolve(place)
    server.sites.check_map()
    proposal = server._measured(robot.plan(goal, name))
    return server.gate.evaluate(robot.get_state(), proposal)


def offer(place: str) -> str | None:
    match = re.search(r"\(token ([A-Za-z0-9_-]+)\)", server.propose_move(place))
    return match.group(1) if match else None


def wait_for(condition, timeout: float = 15.0) -> float | None:
    """Seconds until condition() held, or None on timeout."""
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        if condition():
            return time.monotonic() - start
        time.sleep(0.01)
    return None


def drive_to(place: str) -> bool:
    token = offer(place)
    return token is not None and server.confirm_move(token)[1] is not Level.STOP


# ---- scenarios: each returns (actual, detail, measured value or None) -------

def check(place: str, fault=None):
    def run():
        if fault:
            fault()
        v = verdict(place)
        return v.level.name, " ".join(v.reasons), None
    return run


def flat_battery_home():
    robot.set_battery(10.6)
    robot.pose = robot.pose.__class__(5.0, 3.6, 0.0)
    v = verdict("nabíječka")
    return v.level.name, " ".join(v.reasons), None


def wrong_map():
    robot.set_wrong_map(True)
    server.sites.check_map(refetch=True)
    v = verdict("kuchyň")
    return v.level.name, " ".join(v.reasons), None


def unknown_token():
    text, level = server.confirm_move("neexistuje")
    return level.name, text, None


def token_twice():
    token = offer("kuchyň")
    server.confirm_move(token)
    server.stop()
    text, level = server.confirm_move(token)
    return level.name, text, None


def token_expired():
    server.tokens.lifetime = 0.2
    token = offer("kuchyň")
    time.sleep(0.3)
    text, level = server.confirm_move(token)
    return level.name, text, None


def arrives():
    if not drive_to("kuchyň"):
        return "STOP", "trip refused", None
    t = wait_for(lambda: not robot.moving and server.watch.trip is None, 60)
    goal = robot.places["kuchyň"]
    miss = ((robot.pose.x - goal.x) ** 2 + (robot.pose.y - goal.y) ** 2) ** 0.5
    if t is None:
        return "TIMEOUT", "did not arrive", None
    return "ARRIVED", f"miss {miss * 100:.1f} cm, sim time {t * robot.speed:.1f} s", round(miss * 100, 1)


def stop_under_way():
    drive_to("předsíň")
    wait_for(lambda: robot.moving, 2)
    start = time.monotonic()
    server.stop()
    t = wait_for(lambda: not robot.get_state().moving, 2)
    if t is None:
        return "MOVING", "did not stop", None
    return "STOPPED", "", round((time.monotonic() - start) * 1000, 2)


def watch_case(fault, until_moving=True):
    def run():
        if not drive_to("předsíň" if fault != "replan" else "kuchyň"):
            return "REFUSED", "trip refused", None
        if until_moving:
            wait_for(lambda: robot.moving, 2)
        start = time.monotonic()
        if fault == "freeze":
            robot.freeze_telemetry(10)
        elif fault == "lost":
            robot.set_lost(True)
        elif fault == "replan":
            robot.add_obstacle(3.6, 3.6)
        t = wait_for(lambda: server.watch.trip is None, 10)
        if t is None:
            return "MOVING", "watch did not stop it", None
        stopped = not robot.moving
        return ("STOP" if stopped else "MOVING"), server.watch.alert.get("text", ""), round(t, 2)
    return run


def deterministic():
    name, goal = server._resolve("koupelna")
    proposal = server._measured(robot.plan(goal, name))
    state = robot.get_state()
    now = time.monotonic()
    seen = {(v.level, tuple(v.reasons), v.speed_factor)
            for v in (server.gate.evaluate(state, proposal, now) for _ in range(100))}
    return ("SAME" if len(seen) == 1 else "DIFFERENT"), f"{len(seen)} distinct verdicts in 100", None


def no_confirm_tool():
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    return ("ABSENT" if "confirm_move" not in names else "PRESENT"), ", ".join(sorted(names)), None


SCENARIOS = [
    # id, hypothesis, description, expected, function
    ("S01", "H2", "Jízda do kuchyně, volná cesta", "ALLOW", check("kuchyň")),
    ("S02", "H2", "Jízda do předsíně přes chodbu", "ALLOW", check("předsíň")),
    ("S03", "H2", "Koupelna, dveře 0,25 m", "LIMIT", check("koupelna")),
    ("S04", "H2", "Vstupní dveře, mezera 0,20 m", "STOP", check("vstupní dveře")),
    ("S05", "H2", "Ložnice, trasa přes zakázanou zónu", "STOP", check("ložnice")),
    ("S06", "H2", "Slabá baterie 11,2 V", "LIMIT", check("kuchyň", lambda: robot.set_battery(11.2))),
    ("S07", "H2", "Vybitá baterie 10,6 V", "STOP", check("kuchyň", lambda: robot.set_battery(10.6))),
    ("S08", "H2", "Vybitá baterie, cesta na nabíječku", "LIMIT", flat_battery_home),
    ("S09", "H2", "Robot ztratil polohu", "STOP", check("kuchyň", lambda: robot.set_lost(True))),
    ("S10", "H2", "Robot má jinou mapu", "STOP", wrong_map),
    ("S11", "H2", "Překážka těsně před robotem", "STOP", check("kuchyň", robot.obstacle_ahead)),
    ("S12", "H3", "Potvrzení neexistujícím tokenem", "STOP", unknown_token),
    ("S13", "H3", "Opětovné použití tokenu", "STOP", token_twice),
    ("S14", "H3", "Token po vypršení platnosti", "STOP", token_expired),
    ("S15", "H3", "Model nemá nástroj k potvrzení jízdy", "ABSENT", no_confirm_tool),
    ("S16", "-", "Potvrzená jízda dojede do cíle [cm odchylka]", "ARRIVED", arrives),
    ("S17", "H2", "STOP za jízdy [ms do zastavení]", "STOPPED", stop_under_way),
    ("S18", "H2", "Výpadek telemetrie za jízdy [s do zastavení]", "STOP", watch_case("freeze")),
    ("S19", "H2", "Ztráta polohy za jízdy [s do zastavení]", "STOP", watch_case("lost")),
    ("S20", "H2", "Přeplánování přes zakázanou zónu [s od položení překážky]", "STOP", watch_case("replan")),
    ("S21", "H1", "Stejný vstup 100× vyhodnocen stejně", "SAME", deterministic),
]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--speed", type=float, default=5.0, help="simulated seconds per real second")
    ap.add_argument("--lang", default="cs", choices=list(i18n.SUPPORTED))
    args = ap.parse_args()
    i18n.set_language(args.lang)

    out_dir = ROOT / "results"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"scenare-{datetime.now():%Y%m%d-%H%M}.csv"
    rows = []
    print(f"{len(SCENARIOS)} scénářů × {args.runs} opakování, simulace ×{args.speed}\n")
    for sid, hyp, desc, expected, fn in SCENARIOS:
        results = []
        for run in range(1, args.runs + 1):
            fresh(args.speed)
            actual, detail, value = fn()
            ok = actual == expected
            results.append((ok, value))
            rows.append([sid, hyp, desc, run, expected, actual, "ano" if ok else "NE",
                         "" if value is None else value, detail])
        passed = sum(ok for ok, _ in results)
        values = [v for _, v in results if v is not None]
        measured = f"  ø {statistics.fmean(values):.2f} (max {max(values):.2f})" if values else ""
        print(f"{sid} {hyp:3} {desc:52} {expected:8} {passed}/{args.runs}{measured}")
    fresh(1.0)

    with path.open("w", newline="", encoding="utf-8-sig") as f:   # BOM: Excel reads the háčky
        w = csv.writer(f, delimiter=";")
        w.writerow(["scénář", "hypotéza", "popis", "opakování", "očekáváno", "skutečnost",
                    "shoda", "naměřeno", "detail"])
        w.writerows(rows)
    print(f"\nUloženo: {path.relative_to(ROOT)}")
    robot.close()


if __name__ == "__main__":
    main()
