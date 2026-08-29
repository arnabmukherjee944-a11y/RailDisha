"""Live operational state and the section simulator.

The catalog (DataMeet) and the section geometry (OSM) are static and shared.
Everything that changes while the controller works - where each train actually
is, what is held, what is delayed, which blocks are occupied, which disruptions
are in force - lives here, in one SectionState per open section.
"""
from __future__ import annotations

import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Iterable, Optional

from ..config import DEFAULT_DWELL_MIN
from ..data import normalize as nz
from ..domain.models import Block, Section, SectionTrain

log = logging.getLogger(__name__)

DAY = 1440
IST = timezone(timedelta(hours=5, minutes=30))

SCHEDULED, RUNNING, HELD, DWELLING, ARRIVED, DONE = (
    "SCHEDULED", "RUNNING", "HELD", "DWELLING", "ARRIVED", "DONE")


def now_ist_min() -> float:
    n = datetime.now(IST)
    return n.hour * 60 + n.minute + n.second / 60.0


# --------------------------------------------------------------------------- #


@dataclass
class RunState:
    """One train's run over the section on the current operating day."""
    id: str
    number: str
    name: str
    train_class: str
    priority: int
    direction: str
    stations: list[str]                 # travel order
    path: list[str]                     # block ids, travel order
    run_min: dict[str, int]             # block id -> nominal running time
    dwell_min: dict[str, int]           # station -> booked dwell
    halts: set[str]
    sched_dep: dict[str, int]           # station -> booked departure (min of day)
    sched_arr: dict[str, int]
    scheduled_entry_min: int
    scheduled_exit_min: int
    synthetic: bool = False

    status: str = SCHEDULED
    leg: int = 0                        # index into `path` currently being run
    progress: float = 0.0               # 0..1 along the current block
    entry_actual_min: Optional[float] = None
    exit_actual_min: Optional[float] = None
    delay_min: float = 0.0
    hold_until_min: Optional[float] = None
    hold_reason: str = ""
    ready_min: float = 0.0              # earliest it may start the current leg
    plan: dict[str, tuple[int, int]] = field(default_factory=dict)  # block->(in,out)
    plan_source: str = "timetable"
    lat: Optional[float] = None
    lon: Optional[float] = None
    bearing: float = 0.0
    at_station: Optional[str] = None
    entry_delay_min: int = 0

    @property
    def active(self) -> bool:
        return self.status in (SCHEDULED, RUNNING, HELD, DWELLING)

    @property
    def current_block(self) -> Optional[str]:
        if self.status == RUNNING and self.leg < len(self.path):
            return self.path[self.leg]
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "number": self.number, "name": self.name,
            "class": self.train_class, "priority": self.priority,
            "direction": self.direction, "status": self.status,
            "leg": self.leg, "legs": len(self.path), "progress": round(self.progress, 4),
            "current_block": self.current_block, "at_station": self.at_station,
            "lat": self.lat, "lon": self.lon, "bearing": round(self.bearing, 1),
            "delay_min": round(self.delay_min, 1),
            "entry_station": self.stations[0], "exit_station": self.stations[-1],
            "scheduled_entry": nz.fmt_min(self.scheduled_entry_min),
            "scheduled_exit": nz.fmt_min(self.scheduled_exit_min),
            "entry_actual": nz.fmt_min(int(self.entry_actual_min))
            if self.entry_actual_min is not None else None,
            "hold_until": nz.fmt_min(int(self.hold_until_min))
            if self.hold_until_min is not None else None,
            "hold_reason": self.hold_reason,
            "plan_source": self.plan_source,
            "next_station": (self.stations[self.leg + 1]
                             if self.leg + 1 < len(self.stations) else None),
            "synthetic": self.synthetic,
        }


@dataclass
class Disruption:
    id: str
    kind: str                 # TSR | BLOCK_CLOSURE | LATE_ENTRY | BREAKDOWN
    target: str               # block id or train run id
    start_min: int
    end_min: int
    value: float = 0.0        # TSR kmph, LATE_ENTRY minutes, BREAKDOWN minutes
    note: str = ""
    active: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "kind": self.kind, "target": self.target,
            "start_min": self.start_min, "end_min": self.end_min,
            "start": nz.fmt_min(self.start_min), "end": nz.fmt_min(self.end_min),
            "value": self.value, "note": self.note, "active": self.active,
        }


# --------------------------------------------------------------------------- #


class SectionState:
    def __init__(self, section: Section, start_min: float | None = None,
                 speedup: float = 60.0, window_min: int = 180):
        self.section = section
        # One writer at a time. FastAPI runs sync handlers in a thread pool
        # while the simulation loop ticks in the event loop; both mutate this
        # object, so every public entry point takes this lock.
        self.lock = threading.RLock()
        self.clock_min: float = (now_ist_min() if start_min is None
                                 else float(start_min) % DAY)
        self.speedup = speedup
        self.running = True
        self.window_min = window_min
        self.created_at = time.time()
        self.last_tick = time.time()
        self.runs: dict[str, RunState] = {}
        self.disruptions: dict[str, Disruption] = {}
        self.occupancy: dict[tuple[str, str], str] = {}      # (block, dir) -> run
        self.station_occupancy: dict[str, set[str]] = {}
        self.events: list[dict[str, Any]] = []
        self.version = 0
        self._blocks = {b.id: b for b in section.blocks}
        self._active: set[str] = set()
        self._build_runs()
        self._seed_positions()
        self._admit()

    # ---------------------------------------------------------------- setup #
    def _build_runs(self) -> None:
        for st in self.section.trains:
            run = self._run_from_section_train(st)
            if run:
                self.runs[run.id] = run

    def _run_from_section_train(self, st: SectionTrain) -> RunState | None:
        stations = [s.station for s in st.stops]
        if len(stations) < 2:
            return None
        path = [f"{a}-{b}" if f"{a}-{b}" in self._blocks else f"{b}-{a}"
                for a, b in zip(stations, stations[1:])]
        if any(p not in self._blocks for p in path):
            return None
        # Running times: never faster than the train can physically go.
        #
        # DataMeet times every passing point to the whole minute, so a 4 km
        # block booked at "1 minute" reads as 240 km/h. Take the technical
        # minimum for each block as the floor, then hand the timetable's spare
        # time back out in proportion to what it booked - so the end-to-end
        # time still matches the timetable while no single block is run at an
        # impossible speed.
        tech: dict[str, int] = {}
        observed: dict[str, int | None] = {}
        for i, bid in enumerate(path):
            blk = self._blocks[bid]
            dep = st.stops[i].departure_min
            arr = st.stops[i + 1].arrival_min
            obs = (arr - dep) if (dep is not None and arr is not None
                                  and 0 < arr - dep <= 240) else None
            ceiling = max(20, min(blk.max_speed_kmph, nz.speed_of(st.train_class)))
            tech[bid] = max(1, blk.run_min_at(ceiling))
            observed[bid] = obs

        timed = [b for b in path if observed[b] is not None]
        run_min: dict[str, int] = dict(tech)
        if timed:
            booked_total = sum(observed[b] for b in timed)
            tech_total = sum(tech[b] for b in timed)
            spare = booked_total - tech_total
            if spare > 0:
                weight = sum(observed[b] for b in timed) or 1
                for b in timed:
                    run_min[b] = max(1, int(round(
                        tech[b] + spare * observed[b] / weight)))
        dwell = {}
        sched_dep, sched_arr = {}, {}
        for s in st.stops:
            if s.departure_min is not None:
                sched_dep[s.station] = s.departure_min % DAY
            if s.arrival_min is not None:
                sched_arr[s.station] = s.arrival_min % DAY
            dwell[s.station] = max(DEFAULT_DWELL_MIN, s.dwell_min) if s.halt else 0
        return RunState(
            id=f"{st.train_number}", number=st.train_number, name=st.name,
            train_class=st.train_class, priority=st.priority, direction=st.direction,
            stations=stations, path=path, run_min=run_min, dwell_min=dwell,
            halts=set(st.halts), sched_dep=sched_dep, sched_arr=sched_arr,
            scheduled_entry_min=st.scheduled_entry_min % DAY,
            scheduled_exit_min=st.scheduled_exit_min % DAY,
            synthetic=st.synthetic,
        )

    def reseed(self, clock_min: float) -> None:
        with self.lock:
            self.clock_min = float(clock_min) % DAY
            self._seed_positions()
            self._admit()

    def _seed_positions(self) -> None:
        """Place every run where it would be at the current clock."""
        for r in self.runs.values():
            total = sum(r.run_min[b] for b in r.path) + sum(
                r.dwell_min.get(s, 0) for s in r.stations[1:-1])
            entry, exit_ = r.scheduled_entry_min, r.scheduled_entry_min + total
            r.ready_min = entry
            if _before(self.clock_min, entry):
                r.status = SCHEDULED
                r.at_station = r.stations[0]
            elif _before(self.clock_min, exit_):
                r.status = RUNNING
                r.entry_actual_min = entry
                t = entry
                for k, bid in enumerate(r.path):
                    rt = r.run_min[bid]
                    if self.clock_min < t + rt:
                        r.leg = k
                        r.progress = max(0.0, min(1.0, (self.clock_min - t) / rt))
                        break
                    t += rt + r.dwell_min.get(r.stations[k + 1], 0)
                else:
                    r.leg = len(r.path) - 1
                    r.progress = 1.0
            else:
                r.status = DONE
                r.at_station = r.stations[-1]
            self._refresh_geo(r)
        self._resolve_seed_conflicts()
        self._rebuild_occupancy()

    def _resolve_seed_conflicts(self) -> None:
        """Two trains cannot share a running line. When the timetable snapshot
        puts several on one, the furthest along keeps the block and the rest are
        stood at the station behind it."""
        by_line: dict[tuple[str, str], list[RunState]] = {}
        for r in self.runs.values():
            if r.status == RUNNING and r.leg < len(r.path):
                by_line.setdefault((r.path[r.leg], r.direction), []).append(r)
        for (bid, _d), group in by_line.items():
            if len(group) < 2:
                continue
            group.sort(key=lambda r: -r.progress)
            for r in group[1:]:
                r.status = DWELLING
                r.progress = 0.0
                r.at_station = r.stations[r.leg]
                r.ready_min = self.clock_min
                r.delay_min = max(r.delay_min, 0.0)
                self._refresh_geo(r)

    def _in_window(self, r: RunState) -> bool:
        """A long corridor can carry a thousand runs a day. Only the ones near
        the current clock are simulated and published; the rest stay on the
        register until their time comes."""
        if r.status in (RUNNING, HELD, DWELLING):
            return True
        if r.status == DONE:
            return r.exit_actual_min is not None and \
                abs(_wrapped_diff(self.clock_min, r.exit_actual_min)) <= 30
        return abs(_wrapped_diff(r.scheduled_entry_min + r.entry_delay_min,
                                 self.clock_min)) <= self.window_min

    def _admit(self) -> None:
        self._active = {rid for rid, r in self.runs.items() if self._in_window(r)}

    @property
    def active_runs(self) -> list[RunState]:
        return [self.runs[i] for i in self._active if i in self.runs]

    # -------------------------------------------------------------- helpers #
    def block(self, bid: str) -> Block | None:
        return self._blocks.get(bid)

    def _rebuild_occupancy(self) -> None:
        self.occupancy.clear()
        self.station_occupancy = {c: set() for c in self.section.stations}
        for r in self.active_runs:
            if r.status == RUNNING and r.current_block:
                self.occupancy[(r.current_block, r.direction)] = r.id
            elif r.status in (HELD, DWELLING) and r.at_station:
                self.station_occupancy.setdefault(r.at_station, set()).add(r.id)

    def _refresh_geo(self, r: RunState) -> None:
        if r.status in (SCHEDULED, DONE) or r.leg >= len(r.path):
            st = self.section.station_meta.get(r.at_station or r.stations[0])
            if st and st.has_geo:
                r.lat, r.lon = st.lat, st.lon
            return
        blk = self._blocks[r.path[r.leg]]
        coords = blk.geometry
        if not coords or len(coords) < 2:
            a = self.section.station_meta.get(r.stations[r.leg])
            b = self.section.station_meta.get(r.stations[r.leg + 1])
            if not (a and b and a.has_geo and b.has_geo):
                return
            coords = [[a.lat, a.lon], [b.lat, b.lon]]
        # block geometry is stored from block.from_station -> block.to_station;
        # flip it when the train runs the other way round
        if blk.from_station != r.stations[r.leg]:
            coords = list(reversed(coords))
        r.lat, r.lon, r.bearing = _along(coords, r.progress)

    # ------------------------------------------------------------ live edit #
    def apply_hold(self, run_id: str, until_min: float, reason: str = "") -> bool:
        with self.lock:
            r = self.runs.get(run_id)
            if not r or not r.active:
                return False
            r.hold_until_min = float(until_min) % DAY
            r.hold_reason = reason
            if r.status in (SCHEDULED, DWELLING):
                r.status = HELD
            self.version += 1
            return True

    def release_hold(self, run_id: str) -> bool:
        with self.lock:
            r = self.runs.get(run_id)
            if not r:
                return False
            r.hold_until_min = None
            r.hold_reason = ""
            if r.status == HELD:
                r.status = SCHEDULED if r.entry_actual_min is None else DWELLING
            self.version += 1
            return True

    def set_plan(self, run_id: str, events: Iterable[dict[str, Any]],
                 source: str = "cp-sat") -> None:
        with self.lock:
            r = self.runs.get(run_id)
            if not r:
                return
            r.plan = {e["block_id"]: (int(e["entry_min"]), int(e["exit_min"]))
                      for e in events}
            r.plan_source = source

    def add_disruption(self, kind: str, target: str, start_min: int, end_min: int,
                       value: float = 0.0, note: str = "") -> Disruption:
        with self.lock:
            d = Disruption(id=f"X{uuid.uuid4().hex[:8]}", kind=kind.upper(),
                           target=target, start_min=int(start_min) % DAY,
                           end_min=int(end_min), value=value, note=note)
            self.disruptions[d.id] = d
            self._apply_disruption(d)
            self.version += 1
            return d

    def remove_disruption(self, did: str) -> bool:
        with self.lock:
            d = self.disruptions.pop(did, None)
            if not d:
                return False
            self._unapply_disruption(d)
            self.version += 1
            return True

    def _apply_disruption(self, d: Disruption) -> None:
        if d.kind == "TSR":
            blk = self._blocks.get(d.target)
            if blk:
                blk.speed_limit_kmph = int(d.value)
        elif d.kind == "BLOCK_CLOSURE":
            blk = self._blocks.get(d.target)
            if blk:
                blk.closed = True
        elif d.kind == "LATE_ENTRY":
            r = self.runs.get(d.target)
            if r and r.status == SCHEDULED:
                r.entry_delay_min = int(d.value)
                r.ready_min = (r.scheduled_entry_min + int(d.value)) % DAY
                r.delay_min = float(d.value)
        elif d.kind == "BREAKDOWN":
            r = self.runs.get(d.target)
            if r:
                self.apply_hold(r.id, self.clock_min + d.value,
                                d.note or "rolling stock failure")

    def _unapply_disruption(self, d: Disruption) -> None:
        if d.kind == "TSR":
            blk = self._blocks.get(d.target)
            if blk:
                blk.speed_limit_kmph = None
        elif d.kind == "BLOCK_CLOSURE":
            blk = self._blocks.get(d.target)
            if blk:
                blk.closed = False
        elif d.kind == "BREAKDOWN":
            self.release_hold(d.target)

    def add_run(self, run: RunState) -> RunState:
        with self.lock:
            self.runs[run.id] = run
            run.ready_min = run.scheduled_entry_min
            run.status = SCHEDULED
            self._refresh_geo(run)
            if self._in_window(run):
                self._active.add(run.id)
            self.version += 1
            return run

    # ------------------------------------------------------------ simulate #
    def tick(self, sim_minutes: float) -> list[dict[str, Any]]:
        """Advance the world by `sim_minutes` of simulated time."""
        if sim_minutes <= 0:
            return []
        with self.lock:
            events: list[dict[str, Any]] = []
            step = 0.5
            remaining = min(float(sim_minutes), 240.0)
            while remaining > 1e-6:
                dt = min(step, remaining)
                remaining -= dt
                self.clock_min = (self.clock_min + dt) % DAY
                events.extend(self._advance(dt))
            self._admit()
            self._rebuild_occupancy()
            self.version += 1
            self.events = (self.events + events)[-500:]
            return events

    def _advance(self, dt: float) -> list[dict[str, Any]]:
        ev: list[dict[str, Any]] = []
        now = self.clock_min
        # release expired holds
        for r in self.active_runs:
            if r.hold_until_min is not None and not _before(now, r.hold_until_min):
                r.hold_until_min = None
                r.hold_reason = ""
                if r.status == HELD:
                    r.status = SCHEDULED if r.entry_actual_min is None else DWELLING
                ev.append(_ev(now, "HOLD_EXPIRED", r.id, f"{r.number} released"))

        order = sorted(self.active_runs, key=lambda r: (-r.priority, r.id))
        for r in order:
            if not r.active:
                continue
            if r.hold_until_min is not None:
                r.status = HELD
                continue
            if r.status in (SCHEDULED, DWELLING):
                start = r.plan.get(r.path[r.leg], (None, None))[0]
                due = start if start is not None else _leg_due(r)
                if _before(now, due % DAY):
                    continue
                bid = r.path[r.leg]
                blk = self._blocks[bid]
                if blk.closed:
                    continue
                holder = self.occupancy.get((bid, r.direction))
                if holder and holder != r.id:
                    continue
                r.status = RUNNING
                r.progress = 0.0
                self.occupancy[(bid, r.direction)] = r.id
                if r.entry_actual_min is None:
                    r.entry_actual_min = now
                    ev.append(_ev(now, "SECTION_ENTRY", r.id,
                                  f"{r.number} entered at {r.stations[0]}"))
                else:
                    ev.append(_ev(now, "DEPART", r.id,
                                  f"{r.number} departed {r.stations[r.leg]}"))
            if r.status == RUNNING:
                bid = r.path[r.leg]
                blk = self._blocks[bid]
                rt = self._effective_run_min(r, blk)
                r.progress += dt / max(0.5, rt)
                if r.progress >= 1.0:
                    r.progress = 1.0
                    nxt = r.stations[r.leg + 1]
                    self.occupancy.pop((bid, r.direction), None)
                    r.at_station = nxt
                    sched = r.sched_arr.get(nxt)
                    if sched is not None:
                        r.delay_min = _wrapped_diff(now, sched)
                    if r.leg + 1 >= len(r.path):
                        r.status = DONE
                        r.exit_actual_min = now
                        ev.append(_ev(now, "SECTION_EXIT", r.id,
                                      f"{r.number} cleared at {nxt} "
                                      f"({r.delay_min:+.0f} min)"))
                    else:
                        r.leg += 1
                        r.progress = 0.0
                        r.status = DWELLING
                        r.ready_min = (now + r.dwell_min.get(nxt, 0)) % DAY
                        ev.append(_ev(now, "ARRIVE", r.id,
                                      f"{r.number} arrived {nxt}"))
                else:
                    r.at_station = None
            self._refresh_geo(r)
        return ev

    def _effective_run_min(self, r: RunState, blk: Block) -> float:
        base = r.run_min.get(blk.id, 2)
        if blk.speed_limit_kmph:
            return max(base, blk.run_min_at(blk.speed_limit_kmph, floor=base))
        return base

    # --------------------------------------------------------------- output #
    def snapshot(self, include_done: bool = False) -> dict[str, Any]:
        with self.lock:
            return self._snapshot(include_done)

    def _snapshot(self, include_done: bool = False) -> dict[str, Any]:
        pool = self.runs.values() if include_done else self.active_runs
        runs = [r for r in pool if include_done or r.status != DONE]
        runs.sort(key=lambda r: (r.status == DONE, r.scheduled_entry_min))
        occ = {}
        for (bid, d), rid in self.occupancy.items():
            occ.setdefault(bid, {})[d] = rid
        return {
            "section_id": self.section.id,
            "clock_min": round(self.clock_min, 3),
            "clock": nz.fmt_min(int(self.clock_min)),
            "running": self.running, "speedup": self.speedup,
            "version": self.version,
            "trains": [r.to_dict() for r in runs],
            "occupancy": occ,
            "station_occupancy": {k: sorted(v) for k, v in
                                  self.station_occupancy.items() if v},
            "disruptions": [d.to_dict() for d in self.disruptions.values()],
            "window_min": self.window_min,
            "counts": {
                "total": len(self.runs),
                "in_window": len(self._active),
                "running": sum(1 for r in self.runs.values() if r.status == RUNNING),
                "held": sum(1 for r in self.runs.values() if r.status == HELD),
                "scheduled": sum(1 for r in self.runs.values() if r.status == SCHEDULED),
                "done": sum(1 for r in self.runs.values() if r.status == DONE),
                "delayed": sum(1 for r in self.runs.values()
                               if r.active and r.delay_min > 5),
            },
            "events": self.events[-40:],
        }


# --------------------------------------------------------------------------- #


def _ev(now: float, kind: str, run: str, text: str) -> dict[str, Any]:
    return {"t": nz.fmt_min(int(now)), "t_min": round(now, 2), "kind": kind,
            "run": run, "text": text}


def _leg_due(r: RunState) -> float:
    st = r.stations[r.leg]
    if r.leg == 0:
        return (r.scheduled_entry_min + r.entry_delay_min) % DAY
    sched = r.sched_dep.get(st)
    return sched if sched is not None else r.ready_min


def _before(a: float, b: float, window: float = 720.0) -> bool:
    """True if clock `a` is before `b`, treating times as a 24 h circle."""
    d = (b - a) % DAY
    return 0 < d <= window


def _wrapped_diff(actual: float, scheduled: float) -> float:
    d = (actual - scheduled) % DAY
    return d - DAY if d > 720 else d


def _along(coords: list[list[float]], frac: float) -> tuple[float, float, float]:
    """Interpolate a point and bearing at `frac` along a polyline."""
    if len(coords) < 2:
        return coords[0][0], coords[0][1], 0.0
    segs = []
    total = 0.0
    for i in range(len(coords) - 1):
        d = nz.haversine_km(coords[i][0], coords[i][1],
                            coords[i + 1][0], coords[i + 1][1]) or 1e-6
        segs.append(d)
        total += d
    target = max(0.0, min(1.0, frac)) * total
    acc = 0.0
    for i, d in enumerate(segs):
        if acc + d >= target or i == len(segs) - 1:
            u = (target - acc) / d if d else 0.0
            la = coords[i][0] + (coords[i + 1][0] - coords[i][0]) * u
            lo = coords[i][1] + (coords[i + 1][1] - coords[i][1]) * u
            br = math.degrees(math.atan2(
                math.sin(math.radians(coords[i + 1][1] - coords[i][1]))
                * math.cos(math.radians(coords[i + 1][0])),
                math.cos(math.radians(coords[i][0])) * math.sin(math.radians(coords[i + 1][0]))
                - math.sin(math.radians(coords[i][0])) * math.cos(math.radians(coords[i + 1][0]))
                * math.cos(math.radians(coords[i + 1][1] - coords[i][1]))))
            return la, lo, (br + 360) % 360
        acc += d
    return coords[-1][0], coords[-1][1], 0.0
