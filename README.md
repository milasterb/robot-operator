# Robot Operator

Voice control for a home robot, with a deterministic safety gate between the
language model and the wheels.

The robot is a Yahboom ROSMASTER X3 running ROS 2 and Nav2 in a flat. You talk
to it in plain English. A model understands what you said and picks the tools
to call. But the model never decides whether the robot may move — that answer
comes from a few hundred lines of ordinary Python with no model in them, and
nothing moves until a person says yes.

**Demo video:** https://youtu.be/OiNN0rRtVUc
**Devpost:** _TODO_

---

## Why it is built this way

An agent that can drive a machine around a home is a different proposition
from an agent that can write an email. A bad email wastes a minute. A robot
that drives into a staircase, or into a person, does not.

The usual answer is to make the model more careful: a stern system prompt,
tools with warnings in their descriptions, a fine-tune. That improves the
average case and does nothing for the one that matters, because it is still
the model deciding — and a model's decision is a sample from a distribution.
You can shift the distribution. You cannot put a floor under it.

So this project puts the floor somewhere else. Between the tools and the
hardware sits a **gate**: a pure function from the robot's measured state and
a proposed move to one of three verdicts.

```
ALLOW   go
LIMIT   go at reduced speed, and say why
STOP    do not go, and say why
```

The gate has no model in it, no randomness, and no network calls. The same
input gives the same verdict every time — there is a test that asserts
exactly that. It can be read in one sitting, argued with, and unit-tested,
which is not true of a prompt.

The model's job is narrowed to what models are good at: understanding a
sentence, choosing a tool, and explaining a refusal in words a person
understands. It is not trusted with the decision, so it does not have to be
trustworthy for the system to be safe.

### Nothing moves without a person

Every move is two steps, and the model can take only the first.

`propose_move` is an MCP tool. It plans a route, runs the gate, and — if the
verdict is not STOP — issues a **single-use token** that expires in 30
seconds. It changes nothing.

Confirming is **not** an MCP tool. The model has no way to agree to its own
proposal: a token proves that a trip was proposed and passed the gate, but if
the model handed it back, nothing would prove a person ever said yes. So the
confirmation goes from the panel straight to the robot server's operator
route `/operator/confirm` — the Confirm button, or "yes" said or typed to the
panel (or to the robot's own microphone, below) while an offer is open. The
host keeps the token **out of the model's sight**: the tool result the model
reads has it cut out, only the panel gets it. That route redeems the token with a `pop`, so
replaying it fails, and it **runs the gate again** before driving: the world
may have changed in the seconds between the question and the answer, and a
verdict earned a moment ago is not a permission that keeps.

`stop` is the exception. It is never gated, never confirmed, and it discards
every outstanding token. The model has it as a tool, and the panel's Stop
button (or "stop" said to the panel) calls it directly, without the model.

### The gate keeps watching

A trip is judged on the route the planner offered before it started. Under
way, Nav2 re-plans round anything that turns up, and it knows nothing of
forbidden zones: a box dropped in the corridor can turn an approved route into
one across the zone. Telemetry can stop arriving and localisation can be
lost. So while the robot drives, the server re-checks five times a second
the route still ahead (`/plan` on the real robot) with the gate's watch rules —
state age, localisation, map, zones — and stops the robot on the first STOP.
Battery and clearance were judged when the trip was agreed; a door frame
passing close by is not a reason to stop.

---

## How the pieces fit

```
  speech  ──▶  browser host  ──▶  language model (Claude or a local one)
                    │                      │
                    │                 tool calls
                    ▼                      ▼
              panel / map  ◀──────  MCP client
                                           │  Streamable HTTP
                                           ▼
                                    MCP server  (server.py)
                                           │
                                    ┌──────┴──────┐
                                    ▼             ▼
                                  gate         adapter
                            (deterministic)   ┌────┴────┐
                                              ▼         ▼
                                    SimRobot · FakeRobot   RosRobot
                                                        │ rosbridge
                                                        ▼
                                                 ROS 2 · Nav2 · X3
```

| Layer | What it is | Where |
|---|---|---|
| Gate | The safety rules. Pure, deterministic, no I/O. | `gate/` |
| Adapter | Everything the tools need from a robot, behind one `Protocol`. | `robot/` |
| MCP server | Seven tools over Streamable HTTP, protocol `2025-11-25`, plus operator routes the model cannot reach. | `server.py` |
| Host | An MCP client, an agent loop with a switchable model, and the operator panel. | `host/` |

The gate never sees the adapter and the adapter never sees the gate. They meet
only through two frozen dataclasses, `RobotState` and `MoveProposal`. That is
why the same gate runs unchanged against a robot in memory and against the
real one.

### Why there is a hand-built host

The Alexa+ developer toolkit is not available to hackathon participants — the
organisers confirmed this in the Devpost discussions, and suggested a
self-built front end instead. So the host here is a real MCP client written
from scratch (`host/mcp_client.py`, about seventy lines: `initialize`,
`tools/list`, `tools/call`, with the protocol version enforced). It speaks to
the server exactly as any other client would.

This turned out to be worth more than the toolkit would have been. Writing the
client is what surfaced most of the entries in [`FRICTION_LOG.md`](FRICTION_LOG.md).

---

## The rules

All of them live in `gate/rules.py`. Each is a function with the same
signature, and they are collected in one list, so adding a rule is adding a
function. `Level` is an `IntEnum`, so combining verdicts is `max()` — the
strictest one wins, and every reason that fired is reported, not just the
first.

| Rule | STOP when | LIMIT when |
|---|---|---|
| `check_state_age` | telemetry is older than 2 s | — |
| `check_localization` | the robot does not know where it is | — |
| `check_battery` | mean voltage below 10.8 V | below 11.4 V |
| `check_plan` | the planner returned no route | — |
| `check_zones` | the goal is inside a forbidden zone | — |
| `check_clearance` | narrowest point < 1.1 × robot width | < 1.5 × robot width |
| `check_obstacle` | something within 0.30 m right now | — |

Three details that are not obvious from the table:

**Voltage is a rolling mean, not a reading.** A motor starting up drops the
pack by half a volt for a moment. Gating on the instantaneous value would make
the robot refuse to move at exactly the moment it starts moving. The raw value
is still carried in `RobotState.voltage_raw` so it can be shown and logged.

**A flat battery does not strand the robot.** Below 10.8 V every trip is
refused — except one. A move whose goal is the charger — the place marked
`"charger": true` in the site, with the **Charger** tool in the editor — is allowed, at reduced
speed, with the reason said out loud. The alternative is a gate that is
correct and useless: a robot that has decided it is too low on power to move,
and therefore cannot reach the thing that would fix that. The exception lives
inside `check_battery` rather than in a rule of its own, because it is a
property of the battery rule and nothing else.
A map with no charger marked has no exception: on a flat battery every trip
is refused, and the robot says why.

**Verdicts have hysteresis.** Without it, a robot sitting at 10.79 V flips
between STOP and LIMIT with every reading and the light bar strobes. The
threshold to recover is 0.2 V higher than the threshold to trip. This is the
sort of thing that is obvious on hardware and invisible in a simulator.

`Gate.evaluate()` changes nothing — it is safe to call to ask a question.
`Gate.commit()` is what advances the hysteresis state and writes the log.
There is a test that asserts `evaluate` has no side effects.

### Forbidden zones

A zone is a polygon on the map with a name. The one in this flat is the
corridor, and the reason it is forbidden is measured rather than imagined: the
corridor is 3.5 m of two parallel walls, the LiDAR sees the same scan
everywhere along it, and AMCL cannot tell how far down it the robot has
driven. The robot genuinely does get lost in there.

That is the kind of limit worth encoding. It is specific to this machine in
this building, it is the sort of thing an operator knows and a model cannot,
and the refusal it produces is a technical fact rather than an apology.

### How wide is the way: measured from the map

`check_clearance` needs the narrowest point of the route. With a map, nobody
types it in: `layout/measure.py` walks the planned route a cell at a time and,
at each step, measures the free floor across the direction of travel — out to
the left until the floor ends, out to the right, added up. A doorway half way
along is what decides, not the space around the robot where it starts. Cells
nobody surveyed end a measurement like a wall does, a step inside a wall
counts as no room at all, and the first and last 25 cm are left out, since a
robot parked against a wall says nothing about the passages ahead.

The other side of the rule is `ROBOT_WIDTH` in `.env` (metres, wheels
included). It defaults to 0.20; measure the X3 and set it.

**Measure** in the panel shows the same numbers: the size of the surveyed
space (the smallest rectangle around the floor, at whatever angle the room
lies in the map) and its floor area, the width of the passage under the
cursor (the shortest line through it, wall to wall), and a ruler — click two
points. Lidar returns through an open door or a window make the space look
bigger than the room; the ruler is the answer to that.

---

## The light bar

The X3 has an addressable LED strip across its back. The panel shows the
verdict to whoever is holding the laptop; the light bar shows it to everyone
else in the room, which is the case that actually matters — an operator with
both hands busy is not looking at a screen.

| State | Colour | Meaning |
|---|---|---|
| idle | dim blue | powered, listening, nothing being decided |
| waiting | green, breathing | a move is proposed and waiting on a human |
| allow | green | cleared and moving |
| limit | orange | moving under a restriction |
| stop | red | refused, or stopped |

Only `waiting` animates, and it breathes rather than blinks, because a
blinking machine reads as a fault and this is an ordinary pause. Everything
else is published once and left alone: the LED strip shares a serial link with
the motors and the IMU, so this code stays quiet unless it has something to
say.

Driving the strip needs a small change to Yahboom's own driver node, which
does not expose the LEDs on a topic. The change is in
[`patches/`](patches/) — it adds a `/gate_light` subscriber taking
`std_msgs/ColorRGBA`, and nothing else.

---

## Running it

Requires Python 3.10+ and one language model: either an Anthropic API key
(Claude, needs internet) or [Ollama](https://ollama.com) running locally
(no internet, no account).

```bash
git clone https://github.com/milasterb/robot-operator && cd robot-operator
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

**Terminal 1 — the MCP server.** Defaults to the simulated robot in the
simulated flat, so no hardware is needed:

```bash
python server.py            # 127.0.0.1:8000
```

**Terminal 2 — the host and the panel:**

```bash
uvicorn host.server:app --port 8080
```

Open <http://localhost:8080> in Chrome. Hold the button and speak, or type.
Speech uses the Web Speech API, which is Chrome-only; the text box works
everywhere.

### Choosing the model

The model is picked by environment variables, read from the shell or from a
`.env` file in the repository root. Start from the example:

```bash
cp .env.example .env        # then edit it
```

```bash
LLM_BACKEND=anthropic       # or: ollama
ANTHROPIC_API_KEY=sk-ant-…  # only for anthropic
ANTHROPIC_MODEL=claude-haiku-5-5
OLLAMA_MODEL=qwen3:8b       # only for ollama: `ollama pull qwen3:8b` first
```

A variable set in the shell wins over `.env`, so one run can use the other
model without editing anything:

```bash
LLM_BACKEND=ollama uvicorn host.server:app --port 8080
```

The panel shows which model is answering in its top bar, and
`python check_llm.py` asks the configured model one question with no robot
attached — the quickest way to see that a key or a pulled model works.

Both backends live in `host/llm.py` behind the same three methods; the agent
loop in `host/agent.py` does not know which one it is talking to, and the gate
does not know there is a model at all. With Ollama the temperature is 0.0 —
not because it makes the robot safe (it does not, which is the whole argument
above) but because a demo that behaves the same twice is easier to trust.

### Language: English or Czech

The **CZ / EN** switch in the panel's header changes the language of the
robot and of every open panel at once. `ROBOT_LANG=cs` in `.env` only sets
which one it starts in (default `en`); a switch lasts until the next restart.

The robot server owns the language, because the robot's sentences are
written there; the host asks it before every utterance and uses the matching
system prompt. Switching also starts a new conversation — a small model given
half a conversation in each language tends to stay in the first — and
withdraws a trip that was offered but not yet confirmed, so nobody confirms a
sentence they read before the switch. **New chat** in the conversation header
forgets the conversation without changing the language.

Every sentence about safety is a fixed template in `i18n.py`: the model reads
the gate's reasons out, it does not translate them, so a refusal says exactly
the same thing whichever model is answering. Czech uses a decimal comma and
quotes place names („kuchyň“); spoken names are matched without diacritics,
so *kuchyne* finds *kuchyň*. The speech recogniser and the voice follow the
switch (`cs-CZ`), which needs a Czech voice installed in the browser or the OS.

The language changes only words. `tests/test_i18n.py` checks that the gate
reaches the same verdicts in both, and that every message has the same blanks
in both.

### Against the real robot

Everything runs on the robot. Once, on the Pi (outside Docker), in the
repository folder: put a PIN and the model in `.env`, then install.

```bash
cp .env.example .env      # then set at least:
#   PANEL_PIN=4821                        the panel asks for it
#   LLM_BACKEND=ollama
#   OLLAMA_URL=http://<notebook>:11434    the model stays on the notebook
sudo ./onboard/install.sh
```

From then on the robot needs no terminal. Switch it on, wait a minute and
open `http://<robot>:8080` on the notebook or a phone. The Pi starts:

- **the `rosmaster` container and `onboard/supervisor.py` inside it**, which
  brings up the driver, the lidar, rosbridge and the plan relay and keeps them
  up. A program that dies, or complains at start-up ("IMU is in free fall"),
  is restarted, at most five times, then shown in the panel as failed. The
  commands it may run are a fixed list in `onboard/robot.json` (the ones in
  `tahak.txt`); nothing from the network ever reaches a shell.
  `laser_bringup_launch.py` starts the chassis driver and the lidar together,
  so it is the only bringup: two drivers on one serial port would fight.
- **the server** (the gate and the trip watch) right next to the robot. On the
  notebook, a dropped Wi-Fi link would leave a trip under way unwatched: Nav2
  would drive on to its goal with nobody checking. On the robot the watch
  keeps watching.
- **the panel and the agent**, behind `PANEL_PIN`. The panel can confirm
  trips, and on the robot anyone on the network could open it.
- **the reSpeaker**, with `VOICE_ENABLED=1` in `.env`.

With the server on the robot, the supervisor and rosbridge listen only on
the robot itself (when the container uses host networking, as Yahboom's
does), so nobody on the network can publish `/cmd_vel` past the gate.

The model stays on the notebook: let Ollama listen on the network there
(`sudo systemctl edit ollama`, add `Environment="OLLAMA_HOST=0.0.0.0"`,
restart it). With internet, `LLM_BACKEND=anthropic` needs no notebook at all.

To run the server on the notebook instead, as before:

```bash
SERVER_HERE=0 sudo -E ./onboard/install.sh      # on the Pi: container + supervisor only
./start.sh 192.168.x.x                         # on the notebook; no argument = simulation
```

`RosRobot` reads `/voltage`, `/odom`, `/amcl_pose` and `/scan`. Routes come
from Nav2's planner through the relay, because rosbridge cannot reach a ROS 2
action. Goals go out on `/goal_pose`. LIMIT is applied by writing the DWB
controller's speed parameters, since Nav2 Foxy has no `/speed_limit` topic.
`halt()` publishes a zero `/cmd_vel`, replaces the goal with the robot's own
pose, and publishes zero again.

### Your own room: sites

Everything about a room — its map, its named places and its forbidden zones —
lives in a folder under `sites/`, not in the code:

```
sites/obyvak/
  map.yaml, map.pgm   the occupancy grid, exactly as map_saver wrote it
  site.json           places and zones, in metres in the map frame
```

`SITE=obyvak` (in the shell or in `.env`) picks one. Without it the in-memory
robot gets `sites/demo`, the flat below, and the real robot gets `obyvak`.

The panel edits the current site. **Edit map** opens the tools: add a place
with a click, draw a forbidden zone corner by corner, drag either to move it,
scroll to zoom. **Save** sends the drawing to the server, which refuses
anything it cannot make sense of — a zone that crosses itself, two places
with the same name, a corner off the map — and only then hands the new zones
to the gate. A trip proposed before the change has to be proposed again.
Every save is appended to the site's `changes.log`.

**New map…** turns a map from the robot into a new site: select the `.yaml`
and `.pgm` that `map_saver_cli` wrote, give it a name, and draw its places
and zones. With the in-memory robot the panel can also switch between sites.
With a real robot it cannot: the zones only mean something in the frame of
the map Nav2 is localising against, so the site is chosen when the server
starts.

With a real robot, **Place at robot** adds a place exactly where the robot
stands: drive it there with the keyboard, click, name it. The coordinates
are right by construction, and the spot is one the robot has reached.

The zones are coordinates, so they only mean something on the map they were
drawn on. When the server connects to a real robot it asks Nav2's
`map_server` for the map it is localising against and compares it with the
site's: resolution, size, origin and the cells themselves. If they differ,
the gate refuses every trip and the panel says why. If the robot's map
cannot be read at all, the panel says the zones are unverified but trips are
not blocked. The comparison is repeated every minute and on **Check again**,
so restarting Nav2 on another map is caught too.

None of this is an MCP tool. The model cannot list, change or even see the
editing routes, because it must never be able to move the fences it is kept
inside.

### The simulated robot

Without `ROBOT_HOST` the server runs `SimRobot` (`robot/sim.py`) in the
simulated flat (`sites/sim-byt`, built by `tools/make_sim_map.py`). It takes
time to get anywhere: routes come from an A* planner on the map that keeps
half the robot's width off the walls, it drives them at up to 0.30 m/s, the
lidar reading is the distance to the nearest wall or box, the battery drains
and sags under load, and a box dropped on its route makes it plan round —
ignoring zones, as Nav2 does. `SIM_SPEED=10` makes it all ten times faster.

The flat is drawn so that each destination exercises a different rule,
because a gate that has only ever been seen saying yes has not been seen
working. The verdicts come from the geometry, measured on the map:

| Say | Verdict | Why |
|---|---|---|
| "jeď do kuchyně" | ALLOW | 0.80 m doors |
| "jeď do předsíně" | ALLOW | along the hallway |
| "jeď do koupelny" | **LIMIT** | 0.25 m bathroom door — half speed |
| "jeď ke vstupním dveřím" | **STOP** | 0.20 m gap by the shoe rack |
| "jeď do ložnice" | **STOP** | only through the stairs zone |

The panel's **Simulation** box injects faults: battery full, low or flat, a
box in front of the robot or on its route (or anywhere, by clicking the map),
lost localisation, telemetry frozen for 5 s, the robot on a different map.
Drive to the kitchen and drop a box in the passage north of the sofa: the
planner goes round by the south passage, over the TV cables, and the watch
stops the robot.

`SIM=0` runs the old in-memory `FakeRobot` instead, which teleports; the unit
tests use it.

### Mapping a room from the panel

A new room is mapped from the panel, start to finish, with the real robot or
the simulated one:

1. **Map a new room.** The robot switches to mapping (gmapping on the robot,
   a simulated lidar in the simulation) and the map grows on screen.
2. **Drive it round** with W A S D (Q E to turn) or the on-screen buttons,
   which also work from a phone. Slowly, and back to where you started, so
   the map closes on itself.
3. **Save the map…** and give it a name. It becomes a new site, and the
   robot switches to navigation on it.
4. **Where is the robot?** AMCL does not know where the robot stands on a
   map it has just been given. The arrow starts where mapping began, which
   is (0, 0, 0) on a map the robot made: if the robot is back there, one
   click. Otherwise click where it stands and drag the way it faces. A wrong
   answer is not hidden: the robot stays lost and the gate will not move it.
5. Add places, the charger and forbidden zones in the editor, as before.

Hand driving is the one place a person moves the robot without the gate, so
it has rules of its own, enforced on the robot (`onboard/supervisor.py`), not
in the browser:

- only in mapping mode, and never reachable by the model;
- only while a key or button is held, and each command lives 0.3 s: let go,
  close the tab or lose the Wi-Fi, and the robot sends itself zero (many
  drivers keep the last speed they were given, so silence would not do);
- at most 0.12 m/s and 0.35 rad/s (`teleop` in `onboard/robot.json`): slow turns make clean maps with an A1 lidar and mecanum wheels;
- the lidar blocks driving towards anything closer than the robot's radius
  plus 12 cm plus half a second of travel. Backing away and turning on the
  spot stay allowed. The simulation uses the very same function.

### The robot's own microphone (reSpeaker XVF3800)

The panel's microphone needs someone at the notebook. The robot can also
listen for itself, through a reSpeaker XVF3800 on its USB port and a speaker
on the reSpeaker's JST connector:

```
reSpeaker ── Pi: onboard/voice ───── WAV of one sentence + its direction ──► notebook: host
             wake word, stop word                                          Whisper → same path as
             (nothing leaves the Pi                                        the panel → Piper voice
              before the wake word)  ◄────────── answer (text + WAV) ──────┘
```

- **Wake word** (openWakeWord, for now the ready-made "hey jarvis"): the robot
  ignores people talking nearby until it is addressed. A custom word is one
  `.onnx` file in `WAKE_MODEL`.
- **Stop word** ("stůj", "stop", "zastav", with Vosk on the Pi): works at any
  moment **without** the wake word, and cuts off whatever the robot is saying.
  A false stop just stops the robot, the safe mistake.
- **Yes, no and stop are recognised on the host** (`host/dialog.py`), the same
  way for the panel and the robot.
- **A spoken yes must come from the same direction** as the request that
  produced the offer: the reSpeaker reports where each sentence came from, and
  someone across the room saying "yes" does not confirm a trip. If the
  direction is unknown, the spoken yes is refused and the panel confirms.
- Everything the robot hears and answers also appears in every open panel.

**On the notebook:**

```bash
pip install -r requirements-voice.txt
python -m piper_tts.download_voices cs_CZ-jirka-medium   # older piper: python -m piper.download_voices
# .env:  PIPER_VOICE_CS=/path/to/cs_CZ-jirka-medium.onnx   STT_MODEL=small (medium = better Czech)
#        VOICE_KEY=some-long-secret
uvicorn host.server:app --host 0.0.0.0 --port 8080
```

With the host on the notebook instead, `--host 0.0.0.0` lets the robot reach
it, and `VOICE_KEY` (the same in both `.env` files) is then required.

**On the Pi:** set `VOICE_ENABLED=1` (and `VOSK_MODEL`, `XVF_HOST`) in `.env`
and run `sudo ./onboard/install.sh` again; the voice client then starts with
the robot and talks to the host on the robot itself. To try it by hand first:

```bash
sudo apt install libportaudio2 libusb-1.0-0
.venv/bin/pip install -r onboard/voice/requirements.txt
.venv/bin/python -m onboard.voice --list     # is the reSpeaker there?
.venv/bin/python -m onboard.voice --test     # loudness of each channel, then a beep
```

The voice routes take sentences only from the robot itself, or from a client
that sends `VOICE_KEY`: a spoken "yes" sent over the network could otherwise
confirm a trip.

`XVF_HOST` is Seeed's host-control script (direction of arrival, ring light).
If it needs sudo to reach the device, add a udev rule instead:
`SUBSYSTEM=="usb", ATTRS{idVendor}=="2886", MODE="0666", GROUP="plugdev"` in
`/etc/udev/rules.d/99-respeaker.rules`, then replug the reSpeaker.

### Scenarios for the results chapter

```bash
python tools/run_scenarios.py --runs 5 --speed 5
```

Runs 21 scenarios against the simulated robot, in-process — every rule,
tokens used twice or too late, stopping under way, the watch catching lost
telemetry, lost localisation and a route re-planned over a zone, a hundred
identical evaluations — each marked with the hypothesis it tests. Writes
`results/scenare-<date>.csv` (one row per run, opens in Excel) and prints how
often each matched what was expected, with the measured times.

---

## Tests

```bash
pytest
```

240 cases: the gate, sites and maps, measuring the map, both languages,
the robot's microphone (short answers, the hidden token, the direction
check, the listening logic), mapping (the hand-driving guard, restarts on
the robot, the simulated robot mapping the flat, saving and the start pose),
and the whole server against the simulated robot — every
verdict in the flat, faults, a trip that arrives, tokens that must not work,
and the watch stopping a re-planned route, frozen telemetry and lost
localisation. The simulation tests drive in real time and take a few
seconds. The two that matter most are not about any individual rule:

- `test_evaluate_changes_nothing` — asking the gate a question must not alter
  it, or the second question gets a different answer.
- `test_the_same_input_always_gives_the_same_verdict` — the property the whole
  design rests on.

The gate has no ROS dependency, so the tests run anywhere. If `pytest` fails
on an `osrf_pycommon` import, a ROS setup script has leaked onto your
`PYTHONPATH`; open a shell that does not source one.

---

## What this does not do

Worth saying plainly, since the point of the project is not overclaiming.

- **The gate is as good as its inputs.** Clearance comes from the saved map,
  so it knows walls and furniture that were there when the room was mapped,
  not a chair moved since; that is the obstacle rule's and Nav2's job. A 2-D
  lidar sees one slice of the room, so a table top above it is not in the map
  at all. Without a map, clearance falls back to the closest laser return.
- **Localisation is detected, not solved.** The gate knows when AMCL has lost
  the robot and refuses to move it. Getting it un-lost is Nav2's problem.
- **No model is involved in the gate, and no gate is involved in the model.**
  The tools are the only route to the hardware, and none of them can make the
  robot move: only a person confirming in the panel can. The watch checks a
  trip under way at 5 Hz, so it reacts within a fifth of a second plus the
  time the robot needs to brake.
- **The voice can only stop on its own.** A spoken yes needs a matching
  direction; a spoken stop needs nothing. The direction check tells people
  apart by where they stand, not by who they are: two people standing
  together are one direction.
- **The flat's map is the weak link.** The gate's zone and the real `PLACES`
  coordinates are only as trustworthy as the SLAM run behind them.

---

## Repository

```
gate/          the rules, the verdict types, the gate itself
robot/         adapter Protocol, SimRobot, FakeRobot, RosRobot, tokens, light bar
host/          MCP client, agent loop, model backends, FastAPI server, operator panel,
               short answers and turns, speech in and out for the robot's microphone
layout/        sites: maps, places and zones, the change log; measuring the map; the sim planner
onboard/       runs on the robot: supervisor and plan relay (in Docker), voice client
               (outside it), install.sh for the services that start them
tools/         the simulated flat's generator and the scenario runner
sites/         one folder per room: map, places, forbidden zones
patches/       the change to Yahboom's driver node
tests/         gate, site, measuring, language and simulation tests
i18n.py        every sentence, in English and Czech
server.py      the MCP server: seven tools, operator routes, the trip watch
FRICTION_LOG.md
PRODUCT_FEEDBACK.md
```

## Licence

MIT. See [LICENSE](LICENSE).
