"""Bridge between live section state and the optimisation module.

state -> OptimizationRequest  (build_request)
OptimizationResult -> state   (apply_result)

The optimiser depends on nothing else; this file is the only place that knows
both sides.
"""
from __future__ import annotations

import math
from typing import Any, Optional

from ..config import OPT_HORIZON_MIN, OPT_TIME_LIMIT_S
from ..data import normalize as nz
from ..services.state import DAY, DONE, RUNNING, RunState, SectionState
from .interface import (
    Objective, OptBlock, OptStation, OptTrain, OptimizationRequest,
    OptimizationResult,
)


def unwrap(t: float, now: float) -> int:
    """Map a minutes-of-day value onto the linear timeline around `now`."""
    d = (t - now) % DAY
    if d > 720:
        d -= DAY
    return int(round(now + d))


def build_request(state: SectionState, horizon_min: int = OPT_HORIZON_MIN,
                  time_limit_s: float = OPT_TIME_LIMIT_S,
                  objective: Objective | None = None,
                  only: set[str] | None = None,
                  now_min: float | None = None) -> OptimizationRequest:
    sec = state.section
    now = int(round(state.clock_min if now_min is None else now_min))
    horizon_end = now + horizon_min

    stations = [OptStation(code=c, index=i,
                           platforms=(sec.station_meta[c].platforms
                                      if c in sec.station_meta else 2))
                for i, c in enumerate(sec.stations)]

    blocks: list[OptBlock] = []
    for b in sec.blocks:
        windows: list[tuple[int, int]] = []
        for d in state.disruptions.values():
            if d.kind == "BLOCK_CLOSURE" and d.target == b.id and d.active:
                s = unwrap(d.start_min, now)
                windows.append((s, s + max(1, int(d.end_min - d.start_min))))
        blocks.append(OptBlock(
            id=b.id, index=b.index, from_station=b.from_station,
            to_station=b.to_station, length_km=b.length_km, tracks=b.tracks,
            headway_min=b.headway_min, max_speed_kmph=b.max_speed_kmph,
            closed_windows=windows, speed_limit_kmph=b.speed_limit_kmph,
        ))
    sec_blocks = {b.id: b for b in sec.blocks}

    trains: list[OptTrain] = []
    for r in state.runs.values():
        if r.status == DONE or (only and r.id not in only):
            continue
        at = r.leg if r.entry_actual_min is not None else 0
        if at >= len(r.path):
            continue
        entry_due = unwrap(_due(r), now)
        if entry_due > horizon_end:
            continue                              # not our problem this round
        released = r.status == RUNNING
        if released:
            # freeze the leg it is physically on
            rt = r.run_min.get(r.path[at], 2)
            earliest = int(round(now - r.progress * rt))
        else:
            earliest = max(now, entry_due)

        committed: Optional[int] = None
        if r.hold_until_min is not None:
            committed = unwrap(r.hold_until_min, now)

        min_run: dict[str, int] = {}
        for bid in r.path[at:]:
            blk = sec_blocks[bid]
            speed = min(blk.max_speed_kmph, nz.speed_of(r.train_class))
            if blk.speed_limit_kmph:
                speed = min(speed, blk.speed_limit_kmph)
            tech = blk.run_min_at(speed)
            booked = max(1, r.run_min.get(bid, tech))
            # A timetable carries recovery margin; allow the optimiser to use up
            # to 15% of it, but never less than the technically possible time
            # once a speed restriction is in force.
            floor_ = max(1, math.ceil(0.85 * booked))
            min_run[bid] = max(floor_, tech) if blk.speed_limit_kmph else floor_

        trains.append(OptTrain(
            id=r.id, number=r.number, name=r.name, train_class=r.train_class,
            priority=r.priority, direction=r.direction,
            path=list(r.path), stations=list(r.stations),
            min_run_min=min_run,
            min_dwell_min={s: r.dwell_min.get(s, 0) for s in r.stations},
            halts=sorted(r.halts),
            earliest_entry_min=earliest,
            scheduled_entry_min=unwrap(r.scheduled_entry_min, now),
            scheduled_exit_min=unwrap(r.scheduled_exit_min, now),
            scheduled_dep_min={s: unwrap(v, now) for s, v in r.sched_dep.items()},
            scheduled_arr_min={s: unwrap(v, now) for s, v in r.sched_arr.items()},
            released=released, at_index=at, committed_until_min=committed,
            entry_delay_min=r.entry_delay_min, synthetic=r.synthetic,
        ))

    return OptimizationRequest(
        section_id=sec.id, now_min=now, horizon_min=horizon_min,
        stations=stations, blocks=blocks, trains=trains,
        objective=objective or Objective(), time_limit_s=time_limit_s,
    )


def _due(r: RunState) -> float:
    if r.entry_actual_min is None:
        return (r.scheduled_entry_min + r.entry_delay_min) % DAY
    st = r.stations[r.leg]
    return r.sched_dep.get(st, r.ready_min)


def apply_result(state: SectionState, result: OptimizationResult,
                 decision_ids: set[str] | None = None) -> dict[str, Any]:
    """Commit an optimiser plan (or a subset of its decisions) to live state."""
    applied: list[str] = []
    now = int(round(state.clock_min))
    wanted = ({d.train_id for d in result.decisions if d.id in decision_ids}
              if decision_ids is not None else None)

    for plan in result.plans:
        if wanted is not None and plan.train_id not in wanted:
            continue
        state.set_plan(plan.train_id, [
            {"block_id": e.block_id, "entry_min": e.entry_min % DAY,
             "exit_min": e.exit_min % DAY} for e in plan.events], source="cp-sat")
        applied.append(plan.train_id)

    for d in result.decisions:
        if decision_ids is not None and d.id not in decision_ids:
            continue
        if d.until_min > now:
            state.apply_hold(d.train_id, d.until_min % DAY, d.reason)
    state.version += 1
    return {"plans_applied": len(applied), "trains": applied}
