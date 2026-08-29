"""What-if scenarios.

A scenario is a list of changes applied to a *fork* of the live state. The fork
is optimised and compared against the live baseline; only if the controller
applies it do the changes touch the real section.
"""
from __future__ import annotations

import copy
import math
import re
import threading
import uuid
from typing import Any

from ..config import DEFAULT_DWELL_MIN
from ..data import normalize as nz
from ..domain.models import Block, Section
from .state import DAY, RunState, SectionState

VALID_CHANGES = {"ADD_TRAIN", "DISRUPTION", "HOLD", "CANCEL_TRAIN", "RETIME_TRAIN"}


class ScenarioError(ValueError):
    pass


def fork_state(state: SectionState) -> SectionState:
    """A sandbox copy. Track geometry is shared (never mutated); blocks, runs
    and disruptions are copied so the sandbox cannot touch the live section."""
    sec = state.section
    blocks = [Block(id=b.id, index=b.index, from_station=b.from_station,
                    to_station=b.to_station, length_km=b.length_km, tracks=b.tracks,
                    geometry=b.geometry, geometry_source=b.geometry_source,
                    headway_min=b.headway_min, max_speed_kmph=b.max_speed_kmph,
                    closed=b.closed, speed_limit_kmph=b.speed_limit_kmph)
              for b in sec.blocks]
    shadow = Section(id=sec.id + "#whatif", from_station=sec.from_station,
                     to_station=sec.to_station, stations=list(sec.stations),
                     blocks=blocks, trains=[], station_meta=sec.station_meta,
                     built_at=sec.built_at, notes=list(sec.notes))
    fork = SectionState.__new__(SectionState)
    fork.section = shadow
    fork.lock = threading.RLock()
    fork.clock_min = state.clock_min
    fork.speedup = state.speedup
    fork.running = False
    fork.window_min = state.window_min
    fork.created_at = state.created_at
    fork.last_tick = state.last_tick
    fork.runs = {k: copy.deepcopy(v) for k, v in state.runs.items()}
    fork.disruptions = {k: copy.copy(v) for k, v in state.disruptions.items()}
    fork.occupancy = dict(state.occupancy)
    fork.station_occupancy = {k: set(v) for k, v in state.station_occupancy.items()}
    fork.events = []
    fork.version = 0
    fork._blocks = {b.id: b for b in blocks}
    fork._active = set(state._active)
    return fork


def synth_run(state: SectionState, spec: dict[str, Any]) -> RunState:
    """Build a runnable train from a controller's what-if description."""
    sec = state.section
    frm = str(spec.get("from") or sec.stations[0]).upper()
    to = str(spec.get("to") or sec.stations[-1]).upper()
    if frm not in sec.stations or to not in sec.stations:
        raise ScenarioError(f"{frm} and {to} must both be on section {sec.id}")
    i, j = sec.stations.index(frm), sec.stations.index(to)
    if i == j:
        raise ScenarioError("origin and destination must differ")
    stations = sec.stations[i:j + 1] if i < j else list(reversed(sec.stations[j:i + 1]))
    direction = "UP" if i < j else "DN"

    cls = re.sub(r"[^A-Z_]", "", str(spec.get("class") or "FREIGHT").upper()
                 .replace(" ", "_")) or "FREIGHT"
    prio = max(1, min(120, int(spec.get("priority") or nz.priority_of(cls))))
    speed = max(20, min(int(spec.get("max_speed_kmph") or nz.speed_of(cls)), 130))
    number = clean_text(spec.get("number"), "")[:12] or f"W{uuid.uuid4().hex[:4].upper()}"
    entry = _parse_clock(spec.get("entry_time"), state.clock_min)
    halts = {s.upper() for s in (spec.get("halts") or [])} & set(stations)
    halts |= {stations[0], stations[-1]}

    path, run_min, dwell, sched_dep, sched_arr = [], {}, {}, {}, {}
    t = entry
    sched_dep[stations[0]] = int(t) % DAY
    for a, b in zip(stations, stations[1:]):
        bid = f"{a}-{b}" if f"{a}-{b}" in state._blocks else f"{b}-{a}"
        blk = state._blocks[bid]
        rt = max(1, math.ceil(60.0 * blk.length_km / max(15, speed)))
        path.append(bid)
        run_min[bid] = rt
        t += rt
        sched_arr[b] = int(t) % DAY
        d = DEFAULT_DWELL_MIN if b in halts and b != stations[-1] else 0
        dwell[b] = d
        t += d
        if d:
            sched_dep[b] = int(t) % DAY
    dwell.setdefault(stations[0], 0)

    return RunState(
        id=f"{number}", number=number,
        name=clean_text(spec.get("name"), f"What-if {number}"),
        train_class=cls, priority=prio, direction=direction,
        stations=stations, path=path, run_min=run_min, dwell_min=dwell,
        halts=halts, sched_dep=sched_dep, sched_arr=sched_arr,
        scheduled_entry_min=int(entry) % DAY, scheduled_exit_min=int(t) % DAY,
        synthetic=True, ready_min=int(entry) % DAY,
    )


_TEXT_MAX = 80


def clean_text(v: Any, fallback: str = "") -> str:
    """Controller-typed text ends up in a state snapshot that is broadcast to
    every connected client, so strip anything that could be read as markup."""
    s = " ".join(str(v if v is not None else "").split())
    s = re.sub(r"[<>&\"'`\\]", "", s)
    return s[:_TEXT_MAX] or fallback


def _parse_clock(v: Any, default: float) -> float:
    if v is None or v == "":
        return default + 5
    if isinstance(v, (int, float)):
        return float(v) % DAY
    m = nz.parse_hhmmss(v)
    if m is None:
        raise ScenarioError(f"cannot read time '{v}' - use HH:MM")
    return float(m)


def apply_changes(state: SectionState, changes: list[dict[str, Any]]
                  ) -> list[dict[str, Any]]:
    """Apply a scenario's changes to `state` (live or forked). Returns a log."""
    log: list[dict[str, Any]] = []
    for ch in changes:
        kind = str(ch.get("type") or "").upper()
        if kind not in VALID_CHANGES:
            raise ScenarioError(f"unknown change type '{kind}'")
        if kind == "ADD_TRAIN":
            run = synth_run(state, ch)
            if run.id in state.runs:
                run.id = f"{run.id}-{uuid.uuid4().hex[:3]}"
            state.add_run(run)
            log.append({"type": kind, "train": run.number, "direction": run.direction,
                        "from": run.stations[0], "to": run.stations[-1],
                        "entry": nz.fmt_min(run.scheduled_entry_min)})
        elif kind == "DISRUPTION":
            start = int(_parse_clock(ch.get("start"), state.clock_min))
            dur = int(ch.get("duration_min") or 30)
            d = state.add_disruption(
                kind=str(ch.get("disruption") or "TSR"),
                target=str(ch.get("target") or ""),
                start_min=start, end_min=start + dur,
                value=float(ch.get("value") or 0), note=clean_text(ch.get("note")))
            log.append({"type": kind, **d.to_dict()})
        elif kind == "HOLD":
            rid = str(ch.get("train") or "")
            until = _parse_clock(ch.get("until"), state.clock_min + 10)
            ok = state.apply_hold(rid, until, clean_text(ch.get("note"), "what-if hold"))
            log.append({"type": kind, "train": rid, "until": nz.fmt_min(int(until)),
                        "ok": ok})
        elif kind == "CANCEL_TRAIN":
            rid = str(ch.get("train") or "")
            r = state.runs.pop(rid, None)
            log.append({"type": kind, "train": rid, "ok": r is not None})
        elif kind == "RETIME_TRAIN":
            rid = str(ch.get("train") or "")
            r = state.runs.get(rid)
            if r:
                shift = int(ch.get("minutes") or 0)
                r.scheduled_entry_min = (r.scheduled_entry_min + shift) % DAY
                r.scheduled_exit_min = (r.scheduled_exit_min + shift) % DAY
                r.sched_dep = {k: (v + shift) % DAY for k, v in r.sched_dep.items()}
                r.sched_arr = {k: (v + shift) % DAY for k, v in r.sched_arr.items()}
                r.ready_min = r.scheduled_entry_min
            log.append({"type": kind, "train": rid, "minutes": ch.get("minutes"),
                        "ok": r is not None})
    state.version += 1
    return log
