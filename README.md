# Section Controller Decision Support

An intelligent decision-support system for an Indian Railways **section
controller**: it builds any corridor A → B on demand from nationwide open data,
simulates the traffic on it, and uses a CP-SAT optimiser to decide **train
precedence and crossings** — who runs, who waits in a loop, and for how long.

Nothing about any particular section is built in, and **no section is opened on
load**. Pick two stations at the top of the page and the whole system —
corridor, blocks, track geometry, timetable, simulation, optimisation — is
constructed for them. The corridor shortcuts offered on the empty start screen
are ranked from the nationwide timetable at request time
(`GET /api/sections/suggest`), never from a list written into the app.
Opening a section retires the previous one: its state, trains, map layers,
recommendations and pending decisions all go.

```
python3 -m pip install -r requirements.txt
python3 -m uvicorn backend.main:app --port 8000
open http://127.0.0.1:8000
```

First start downloads ~99 MB of DataMeet data into `data/raw/datameet/` and
builds a catalog cache; later starts take under a second.

---

## 1. Data sources

| Source | Owns | Where it lands |
|---|---|---|
| **DataMeet Indian Railways** (CC0) — `stations.json`, `trains.json`, `schedules.json` | stations, trains, timetables, network topology | `data/raw/datameet/` |
| **OpenStreetMap / Overpass** | where the rails physically are | `data/cache/osm/` (per-query cache) |
| **`network.json`** (optional) | precomputed route-template index over the same timetable | repo root |
| **`geometry.json`** (optional) | precomputed OSM track polyline per block | repo root |

Both stay the source of truth for what they own. The database never holds a
copy of the railway; it holds only what the *application* produces.

Loaded from the live dataset: **8 966 stations** (8 697 geocoded), **5 208
trains**, **417 080 schedule rows**, **12 019 station-to-station track links**.

Nothing about the railway is written in code. Train priorities are derived by
classifying DataMeet's free-text `type` field; platform counts (absent from the
source) are inferred from junction degree and traffic and reported as
`platforms_source: "inferred"`; halts are detected structurally — DataMeet lists
every passing point, and a commercial halt is exactly where `arrival` differs
from `departure`.

## 2. Data flow

```
DataMeet JSON ─┐
               ├─ data/sources.py    fetch + disk cache, provenance
               ├─ data/normalize.py  times, classes, codes, geodesy
               └─ data/loader.py     ──► Catalog (immutable, in memory)
                                          stations · trains · stops · track graph
                                                │
OSM / Overpass ─ services/geometry.py           │  services/corridor.py
   rail graph, snap, route, simplify            ▼
                          └──────────────► Section  (stations, blocks, trains)
                                                │
                                                ▼
                                        SectionState   ← live, mutable
                                   positions · delays · occupancy
                                   holds · disruptions · events
                                          │            ▲
                     optimizer/adapter.py │            │ apply_result
                                          ▼            │
                              OptimizationRequest ─► CP-SAT ─► OptimizationResult
                                                                (plans, decisions)
                                                │
                          services/control.py ──┴──► REST + WebSocket ──► browser
                                    │
                                    └──► SQLite: sessions, opt runs, decisions,
                                         scenarios, KPI snapshots, audit
```

Three layers are deliberately kept apart: **raw external data** (`data/raw`),
**normalised domain models** (`backend/domain/models.py`), and **live
application state** (`backend/services/state.py`).

## 3. Section construction

`CorridorBuilder.build(a, b, via=[])`:

1. **Path.** Every train calling at both `a` and `b` contributes the stretch of
   its own route between them; the stretch operated by the most trains wins.
   With no such train, Dijkstra over the nationwide track graph, weighted by
   `length / (1 + 0.35·√trains)` so a busy main line beats a quiet detour.
2. **Blocks.** Each consecutive station pair becomes a block with **two running
   lines, UP and DN**, a length, a headway and a speed ceiling.
3. **Trains.** Every train whose schedule follows the corridor station by
   station for at least one block — including trains that only run *part* of it
   (B → D inside A → G) and trains running the other way.

If no train runs between the two stations, the corridor falls back to a
traffic-weighted shortest path over the nationwide track graph — but only if
the result is a plausible section. A path that runs more than three times the
crow-flies distance, or past 80 stations, is refused with an explanation rather
than fabricated.

**Speed.** If `network.json` is present it is used as the resolver: a station →
route-template index turns A → B into a set intersection and a slice, answering
in under a millisecond. It is an index, not a second source of truth — every
sequence it returns is checked against the catalog's own track graph before use,
and the catalog scan still answers for anything it does not cover, so deleting
the file changes nothing but speed.

**Track geometry is precomputed, not fetched at runtime.**
`tools/build_geometry.py` runs once, offline: it fetches OSM rail for every
2° cell the nationwide network touches, assembles **one national rail graph**,
snaps every station onto it, routes every station-to-station block and writes
`geometry.json`. At runtime attaching geometry to a section is a dictionary
lookup per block — no Overpass call, no routing, no graph in memory.

Building the graph nationally rather than per section also fixes the
disconnected blocks: when geometry was fetched per corridor in chunked bounding
boxes, a block whose track ran out of the chunk had nothing to route along and
fell back to a straight line. One graph has no such seams.

```
python3 -m tools.build_geometry            # incremental, reuses the Overpass cache
python3 -m tools.build_geometry --refetch  # ignore the cache and refetch
```

If `geometry.json` is absent the service falls back to live Overpass exactly as
before, so the file is an optimisation, not a dependency. Either way
`POST /api/sections/open` returns straight away: with the store the geometry is
already in the response; without it the section arrives with straight lines and
`geometry.status: "pending"` while Overpass runs on a background thread, and the
finished track is pushed over the WebSocket as `{"type": "geometry"}` — the map
upgrades in place without moving the view and live train positions snap onto the
real rails.

`GET /api/sections/suggest` ranks candidate sections from the data itself
(busiest stations × most heavily used contiguous corridor). It is offered as a
one-click shortcut on the empty start screen; nothing is opened automatically.

## 4. The optimiser

`backend/optimizer/` is self-contained: it imports nothing from the API, the
database, DataMeet or OSM. It receives an `OptimizationRequest` (pure data,
JSON-serialisable) and returns an `OptimizationResult`.

**Model** (`cpsat.py`, Google OR-Tools CP-SAT). For every train still to run,
an integer entry and exit time per remaining block:

- **Run time** — `exit ≥ entry + min_run`, and at most `min_run + 2`, so waiting
  on plain line is not free. `min_run` is 85 % of the booked time (the recovery
  margin a timetable carries), raised to the technically possible time under a
  speed restriction.
- **Line occupancy** — `AddNoOverlap` per **(block, direction)**: one train at a
  time on a running line, reserved for `max(run time, headway)`.
- **Dwell and booked departures** — minimum dwell at every halt, and a
  commercial halt is never left before its booked departure.
- **Platform capacity** — `AddCumulative` over dwell intervals at each station.
  This is what makes overtaking physical: a train can only be passed where a
  loop or platform is free to stand it in.
- **Trains already running** — entry fixed in the past, exit not before now.
- **Block closures** — fixed intervals on both running lines.
- **Objective** — minimise `Σ priorityᵣ·(tardiness + 0.05·time-in-section)`
  plus a large penalty per train that fails to clear the horizon.

Seeded with a greedy FCFS solution (`baseline.py`), which also supplies the
"before" KPIs. If the strict model is infeasible the solver relaxes booked
departures, then platform capacity, and says so — a controller needs a plan,
not an error.

**Recommendations** come from diffing the optimised plan against that baseline:
a changed order on a running line becomes a `PRECEDENCE` card ("hold 12910 at
ST; give the DN line to 12215 — net gain 9 train-min"), an added wait becomes a
`HOLD` card. Each carries its window, its size in minutes and its net effect,
and is accepted or overridden by the controller.

Because solving takes wall-clock time while the section clock runs, the request
is built from the clock as it *will be* when the answer lands — recommendations
arrive still actionable.

Measured on this dataset (10 s budget, 240 min horizon, 8-core):

| Section | Stations | Runs | Modelled | Status | Solve | Avg delay |
|---|---|---|---|---|---|---|
| ST–KSB | 8 | 212 | 27 trains, 188 intervals | OPTIMAL | 3.5 s | 4.78 → 3.33 min |
| BRC–BH | 14 | 213 | 35 trains, 383 intervals | FEASIBLE | 10 s | 10.51 → 6.51 min |
| NDLS–AGC | 29 | 353 | 105 trains, 989 intervals | FEASIBLE | 10 s | 64.45 → 53.69 min |
| BCT–BRC | 80 | 256 | 63 trains, 2 337 intervals | FEASIBLE | 10 s | 47.90 → 35.14 min |

## 4b. Running times and speed

DataMeet times every passing point to the whole minute. On a 4 km block that
quantisation reads as 240 km/h, and up to **474 km/h** was observed. So a block's
run time is never taken from the timetable alone:

1. Each block gets a technical minimum from its length and the lower of the
   sectional speed limit (130 km/h by default) and the train class's permitted
   maximum (75 km/h freight → 160 km/h Vande Bharat).
2. The timetable's spare time over that minimum is handed back out in
   proportion to what it booked for each block.

End-to-end time therefore still matches the timetable while no single block is
run at an impossible speed. Measured after the change: median 72–89 km/h,
maximum 129 km/h, nothing above 160 (previously 10–22 % of block runs were over
160 km/h), and end-to-end times within a minute of booked.

## 5. Simulation and state

`SectionState` seeds every train where the timetable says it would be at the
current clock, resolves any two trains seeded onto one running line, then
advances in half-minute steps: claim the block ahead if the line is clear and
no hold is in force, run, arrive, dwell, repeat. Positions are interpolated
along the block's OSM polyline with a bearing, which is what the map draws.

The clock is driven by **measured elapsed wall time**, not by the nominal tick
interval, so `60x` really is sixty simulated seconds per real second even when a
tick runs long (measured error under 1 %).

A 2 000 km corridor such as JAT–HWH carries ~955 runs a day, which is far more
than a controller's screen or a solver needs at any instant. Only the runs
**inside an admission window** around the clock are simulated and published; the
rest stay on the register until their time comes, and are admitted as the clock
moves. The window scales with corridor length (180 min for a short section,
~68 min for a 305-block route), which takes the pushed snapshot from 336 KB to
~100 KB. A running train is never dropped from the window.

Every public entry point on `SectionState` takes a re-entrant lock: FastAPI runs
synchronous handlers in a thread pool while the simulation loop ticks in the
event loop, and both mutate the same object.

Disruptions: `TSR` (speed limit on a block), `BLOCK_CLOSURE`, `LATE_ENTRY`,
`BREAKDOWN`. All are visible to the optimiser through the request.

What-if: `scenario.fork_state` copies the state (sharing only immutable
geometry), applies changes — insert a train, add a disruption, hold, cancel,
retime — optimises the fork *and* the live section, and returns both KPI sets
side by side. Applying the scenario replays those changes onto the live state.

## 6. API

Meta — `GET /api/health`

Catalog — `GET /api/stations/search?q=` · `GET /api/stations/{code}` ·
`GET /api/stations/{code}/trains` · `GET /api/trains/search?q=` ·
`GET /api/trains/{number}`

Sections — `GET /api/sections/suggest` · `POST /api/sections/open` ·
`GET /api/sections` · `GET /api/sections/{id}` ·
`GET /api/sections/{id}/geometry` · `GET /api/sections/{id}/schedule` ·
`DELETE /api/sections/{id}`

State & simulation — `GET /api/state` · `POST /api/sim` · `POST /api/sim/step` ·
`POST /api/state/hold` · `POST /api/state/release`

Disruptions — `GET|POST /api/disruptions` · `DELETE /api/disruptions/{id}`

Optimisation — `POST /api/optimize` · `GET /api/optimize/input` (the exact
normalised problem handed to the optimiser) · `GET /api/optimize/{run_id}` ·
`GET /api/recommendations` · `POST /api/recommendations/decide` ·
`POST /api/recommendations/accept_all`

What-if — `POST /api/scenarios` · `GET /api/scenarios` ·
`GET /api/scenarios/{id}` · `POST /api/scenarios/{id}/apply`

KPIs & audit — `GET /api/kpis` · `GET /api/kpis/history` · `GET /api/audit` ·
`GET /api/history/decisions`

**WebSocket `/ws`** — server pushes `hello`, `state` (every tick), `geometry`
(when background OSM track is ready), `optimize`, `decision`,
`decisions_expired`, `error`; client sends `subscribe`, `snapshot`,
`sim`, `step`, `optimize`, `decide`, `hold`. The UI falls back to 2-second REST
polling whenever the socket is down and reconnects with backoff.

## 5b. The controller's screen

Three columns, both side panels collapsible so the map can take the full width:

* **Left panel** (☰) — recommendations, trains, what-if, KPIs, audit. When it is
  shut the count of open recommendations moves onto the hamburger.
* **Centre** — the map, the section picker, and the controls: section clock,
  real-time clock (IST, flagged amber when the section has drifted from it),
  play/pause, simulation rate, *Sync to now*, *Optimise now*.
* **Right panel** (›) — every read-out: running, held, average delay,
  punctuality, throughput per hour, line use, trains in section, cleared, active
  disruptions, and the connection status.

The simulation rate is typed, not picked from a list: any integer **0–255**
(an unsigned byte). 0 pauses, 1 is real time, 60 is a minute of section time per
real second. Out-of-range input is flagged and not sent, and snaps back to the
nearest valid value when the field loses focus. Both panel states persist across
reloads.

## 6b. Performance on long corridors

Building a 305-block corridor means dozens of Overpass calls. Three caches keep
that off the critical path: resolved corridor paths are memoised per station
pair, Overpass responses are cached on disk per query, and built sections —
geometry included — are held in the control centre, so reopening one is
instant (0.04 s against 119 s cold). Chunk fetches run four at a time.

## 7. Database

SQLite (WAL) at `data/app.db` — `sessions`, `opt_runs`, `decisions` (with
`PENDING / ACCEPTED / REJECTED / EXPIRED` and who decided), `scenarios`,
`kpi_snapshots`, `audit`. No table holds stations, trains, schedules or
geometry; a test asserts this.

## 8. Plugging in a live feed

Add a class beside `DataMeetSource` / `OverpassSource` in
`backend/data/sources.py` and register it in the loader. Everything downstream
speaks `Station` / `Train` / `Stop`, so nothing else changes. Live *positions*
would replace `SectionState._seed_positions` and the tick; the optimiser
contract is untouched.

## 9. Tests

```
python3 -m tests.test_backend     # 125 checks against real DataMeet + OSM
python3 -m tests.test_frontend    # 117 checks driving Chromium (server must be up)
```

Backend covers source provenance, catalog integrity, search, section
construction on three data-chosen corridors, OSM geometry and its fallback,
simulation invariants, the optimiser contract, conflict-freedom and
minimum-run-time verification of every produced plan, improvement over the FCFS
baseline, disruptions, scenario isolation, persistence, KPIs and audit.
It also covers the timeless-row handling, route-existence refusal, path and
section caching, windowed simulation on a 306-station corridor, JSON validity of
an infeasible result, TSR cost on an ungeocoded block, markup stripping, and
section retirement. Frontend covers the empty first load, the shell, clock, the
MapLibre GL map and train movement, simulation controls and clock-rate fidelity,
the full accept/override/expire recommendation workflow, the train pane,
what-if including an injection attempt, KPIs, audit, the section picker with
autocomplete, complete isolation when switching sections, WebSocket loss and
recovery, error surfacing, and responsive layout.

`RAIL_TEST_OFFLINE=1` skips the Overpass-dependent checks.

## 10. Known limitations of the data

- **No platform counts.** DataMeet has none. They are inferred from junction
  degree and traffic and flagged as such; the number feeds the platform
  capacity constraint, so a wrong inference makes overtaking easier or harder
  than reality at that station.
- **No track-doubling or signalling data.** Every block is modelled as double
  line (UP + DN) per the problem statement. Genuinely single-line sections will
  be modelled optimistically; opposite-direction crossing conflicts are not
  represented.
- **Schedules are one static timetable.** No running days, no year, no live
  running information. Times below a minute do not exist, and DataMeet's
  passing-point times are interpolated at 1-minute granularity, so short
  suburban blocks carry rounding noise.
- **No freight.** The dataset is passenger only. Freight and maintenance blocks
  can be introduced through the what-if API, which is how the UI demonstrates
  them.
- **269 stations have no coordinates**, and OSM rail coverage varies. Geometry
  is per block: blocks that route on OSM get real track, the rest fall back to a
  straight line, drawn dashed and reported in the geometry response
  (7/7 blocks on ST–KSB, 27/28 on NDLS–AGC, 16/24 on KUR–BAM).
- **Overpass is rate-limited.** Responses are cached on disk by query; a failure
  degrades the section to straight-line geometry and never blocks it.
- **TSR windows are simplified.** A speed restriction overlapping the horizon is
  applied to the whole horizon rather than only inside its window.
- **22 689 schedule rows carry no time at all** (both `arrival` and `departure`
  are `"None"`, across 659 trains). They are passing points of unknown timing,
  not halts: 19 644 are recovered by interpolating between the nearest timed
  stops either side, and the remaining 2 940 belong to trains with no usable
  time anywhere, which are kept in the catalog but cannot be simulated.
