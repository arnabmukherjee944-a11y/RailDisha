"""Baseline plan: what happens with no optimisation.

A greedy first-come-first-served simulation of the same request - each train
runs as early as its timetable and the block/platform resources allow, resolved
strictly in scheduled order. This is the "what the section does today" against
which the CP-SAT plan is measured, and it also seeds the solver.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from .interface import BlockEvent, OptimizationRequest, TrainPlan


def _free_at(busy: list[tuple[int, int]], earliest: int, dur: int) -> int:
    """Earliest start >= earliest such that [start, start+dur) hits no busy window."""
    t = earliest
    changed = True
    while changed:
        changed = False
        for s, e in busy:
            if t < e and s < t + dur:
                t = e
                changed = True
    return t


def run_baseline(req: OptimizationRequest) -> dict[str, TrainPlan]:
    block_busy: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
    plat_busy: dict[str, list[tuple[int, int]]] = defaultdict(list)
    platforms = {s.code: max(1, s.platforms) for s in req.stations}
    blocks = {b.id: b for b in req.blocks}

    plans: dict[str, TrainPlan] = {}
    for tr in sorted(req.trains, key=lambda t: (t.earliest_entry_min, -t.priority, t.id)):
        t_now = max(tr.earliest_entry_min, req.now_min if not tr.released else tr.earliest_entry_min)
        if tr.committed_until_min is not None:
            t_now = max(t_now, tr.committed_until_min)
        events: list[BlockEvent] = []
        entry_min = None
        for j in range(tr.at_index, len(tr.path)):
            bid = tr.path[j]
            blk = blocks[bid]
            dur = max(1, tr.min_run_min.get(bid, 1))
            key = (bid, tr.direction)
            dep_floor = tr.scheduled_dep_min.get(tr.stations[j], 0)
            span = max(dur, blk.headway_min)
            start = _free_at(block_busy[key], max(t_now, dep_floor), span)
            for cs, ce in blk.closed_windows:
                if start < ce and cs < start + dur:
                    start = _free_at(block_busy[key], ce, span)
            end = start + dur
            block_busy[key].append((start, start + span))
            events.append(BlockEvent(bid, blk.from_station, blk.to_station, start, end))
            if entry_min is None:
                entry_min = start
            nxt = tr.stations[j + 1]
            dwell = tr.min_dwell_min.get(nxt, 0)
            t_now = end + dwell
            if dwell > 0:
                cap = platforms.get(nxt, 2)
                occ = plat_busy[nxt]
                while sum(1 for s, e in occ if s < t_now + dwell and end < e) >= cap:
                    end = min((e for s, e in occ if e > end), default=end + 1)
                    t_now = end + dwell
                plat_busy[nxt].append((end, t_now))
        if entry_min is None:
            continue
        exit_min = events[-1].exit_min
        plans[tr.id] = TrainPlan(
            train_id=tr.id, number=tr.number, name=tr.name,
            train_class=tr.train_class, priority=tr.priority, direction=tr.direction,
            events=events, entry_min=entry_min, exit_min=exit_min,
            scheduled_exit_min=tr.scheduled_exit_min,
            delay_min=exit_min - tr.scheduled_exit_min,
        )
    return plans


def kpis_from_plans(req: OptimizationRequest, plans: dict[str, TrainPlan]
                    ) -> dict[str, Any]:
    if not plans:
        return {"trains": 0, "avg_delay_min": 0.0, "weighted_delay": 0.0,
                "max_delay_min": 0, "on_time_pct": 100.0, "throughput": 0,
                "total_travel_min": 0, "avg_travel_min": 0.0}
    horizon_end = req.now_min + req.horizon_min
    delays = [max(0, p.delay_min) for p in plans.values()]
    weighted = sum(max(0, p.delay_min) * p.priority for p in plans.values())
    travel = [p.exit_min - p.entry_min for p in plans.values()]
    done = [p for p in plans.values() if p.exit_min <= horizon_end]
    on_time = sum(1 for d in delays if d <= 5)
    return {
        "trains": len(plans),
        "avg_delay_min": round(sum(delays) / len(delays), 2),
        "weighted_delay": round(weighted / max(1, sum(p.priority for p in plans.values())), 3),
        "weighted_delay_total": weighted,
        "max_delay_min": max(delays),
        "on_time_pct": round(100.0 * on_time / len(delays), 1),
        "throughput": len(done),
        "total_travel_min": sum(travel),
        "avg_travel_min": round(sum(travel) / len(travel), 2),
    }
