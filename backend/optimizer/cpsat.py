"""CP-SAT train precedence & crossing optimiser.

Decision problem, per the section controller's job:

  For every train in the section right now, choose when it enters each
  station-to-station block, i.e. who goes first, who waits in a loop, and for
  how long - so that weighted delay is minimised and the section clears as
  many trains as possible.

Physical model
  * A block is the track between two consecutive stations. It carries two
    running lines, UP and DN, so a block holds at most one train per direction
    at a time; opposite directions do not conflict on plain line.
  * Consecutive same-direction trains on a block are separated by the block's
    headway.
  * Overtaking therefore can only happen where a train can be stood aside -
    at a station - and only if a platform/loop is free. That is enforced by a
    cumulative constraint on platform occupancy.
  * A commercial halt cannot be departed before its booked departure time.
  * Block closures are modelled as fixed occupancy of both running lines; TSRs
    raise the minimum run time of the affected block.

Everything else (timetable, geometry, live positions) is prepared by the
adapter and reaches this module only through OptimizationRequest.
"""
from __future__ import annotations

import logging
import time
from collections import defaultdict
from typing import Any

from ortools.sat.python import cp_model

from .baseline import kpis_from_plans, run_baseline
from .interface import (
    BlockEvent, Decision, OptimizationRequest, OptimizationResult, Optimizer,
    TrainPlan,
)

log = logging.getLogger(__name__)

HOLD_THRESHOLD_MIN = 2      # below this a "hold" is noise, not a recommendation

RELAX_NOTE = {
    1: "Booked departure times had to be relaxed to find a feasible plan.",
    2: "Booked departures and platform capacity had to be relaxed to find a "
       "feasible plan.",
}


class CpSatOptimizer(Optimizer):
    name = "cp-sat"

    def solve(self, req: OptimizationRequest) -> OptimizationResult:
        """Solve, relaxing soft physical rules only if the strict model has no
        answer at all - a controller needs a plan, not an error."""
        for relax in (0, 1, 2):
            res = self._solve_once(req, relax)
            if res.status != "INFEASIBLE":
                if relax:
                    res.message = (res.message + " " if res.message else "") + \
                        RELAX_NOTE[relax]
                    res.stats["relaxation"] = relax
                return res
        return res

    def _solve_once(self, req: OptimizationRequest, relax: int = 0
                    ) -> OptimizationResult:
        t0 = time.time()
        baseline = run_baseline(req)
        base_kpi = kpis_from_plans(req, baseline)

        if not req.trains:
            return OptimizationResult(
                section_id=req.section_id, status="OPTIMAL", now_min=req.now_min,
                horizon_min=req.horizon_min, objective_value=0.0,
                solve_seconds=round(time.time() - t0, 3), plans=[], decisions=[],
                kpis=base_kpi, baseline_kpis=base_kpi,
                message="no trains in the section over this horizon",
            )

        m = cp_model.CpModel()
        blocks = {b.id: b for b in req.blocks}
        platforms = {s.code: max(1, s.platforms) for s in req.stations}

        t_lo = req.now_min - 120
        t_hi = req.now_min + req.horizon_min + 720

        # ---- variables ------------------------------------------------- #
        # entry[t][j] / exit[t][j] for each block j the train still has to run
        entry: dict[str, list[Any]] = {}
        exitv: dict[str, list[Any]] = {}
        occ_iv: dict[tuple[str, str], list[Any]] = defaultdict(list)   # (block, dir)
        plat_iv: dict[str, list[tuple[Any, int]]] = defaultdict(list)  # station
        n_intervals = 0

        for tr in req.trains:
            legs = list(range(tr.at_index, len(tr.path)))
            if not legs:
                continue
            e_vars, x_vars = [], []
            for k, j in enumerate(legs):
                bid = tr.path[j]
                blk = blocks[bid]
                dur = max(1, int(tr.min_run_min.get(bid, 1)))
                ev = m.NewIntVar(t_lo, t_hi, f"e_{tr.id}_{j}")
                xv = m.NewIntVar(t_lo, t_hi, f"x_{tr.id}_{j}")
                m.Add(xv >= ev + dur)
                # A train may not dawdle on plain line: cap the run at the
                # technical minimum plus a little slack, otherwise "waiting" on
                # a block would be free.
                m.Add(xv <= ev + dur + 2)
                e_vars.append(ev)
                x_vars.append(xv)

                # Block occupancy on the train's running line. A following
                # train may close up to the headway, so the block is reserved
                # for the longer of the run time and the headway - that is the
                # line capacity under automatic block signalling.
                span = m.NewIntVar(1, dur + 2 + blk.headway_min, f"s_{tr.id}_{j}")
                m.AddMaxEquality(span, [xv - ev, blk.headway_min])
                occ_iv[(bid, tr.direction)].append(
                    m.NewIntervalVar(ev, span, m.NewIntVar(t_lo, t_hi + 60,
                                                           f"oe_{tr.id}_{j}"),
                                     f"iv_{tr.id}_{j}"))
                n_intervals += 1

            entry[tr.id] = e_vars
            exitv[tr.id] = x_vars

            # ---- longitudinal chain: dwell at each intermediate station --- #
            for k in range(len(legs) - 1):
                st = tr.stations[legs[k] + 1]
                dwell = max(0, int(tr.min_dwell_min.get(st, 0)))
                m.Add(e_vars[k + 1] >= x_vars[k] + dwell)
                sched_dep = tr.scheduled_dep_min.get(st)
                if relax < 1 and st in tr.halts and sched_dep is not None:
                    # never leave a commercial halt before booked departure
                    m.Add(e_vars[k + 1] >= min(sched_dep, t_hi))
                if dwell > 0:
                    dv = m.NewIntVar(dwell, req.horizon_min + dwell, f"d_{tr.id}_{k}")
                    m.Add(dv == e_vars[k + 1] - x_vars[k])
                    if relax < 2:
                        plat_iv[st].append(
                            (m.NewIntervalVar(x_vars[k], dv, e_vars[k + 1],
                                              f"pv_{tr.id}_{k}"), 1))

            # ---- section entry ------------------------------------------- #
            first_station = tr.stations[legs[0]]
            lb = tr.earliest_entry_min
            if tr.released:
                # It is already on this block: its entry is history and its exit
                # cannot be in the past. Nothing else may be imposed on it.
                m.Add(e_vars[0] >= min(lb, req.now_min))
                m.Add(e_vars[0] <= req.now_min)
                m.Add(x_vars[0] >= req.now_min)
            else:
                lb = max(lb, req.now_min)
                if tr.committed_until_min is not None:
                    lb = max(lb, tr.committed_until_min)
                sched_dep0 = tr.scheduled_dep_min.get(first_station)
                if first_station in tr.halts and sched_dep0 is not None:
                    lb = max(lb, sched_dep0)
                m.Add(e_vars[0] >= min(lb, t_hi))

        # ---- resource constraints ---------------------------------------- #
        # one train at a time per running line, headway included
        for (bid, _dir), ivs in occ_iv.items():
            blk = blocks[bid]
            fixed = [m.NewIntervalVar(cs, max(1, ce - cs), ce, f"cl_{bid}_{cs}")
                     for cs, ce in blk.closed_windows]
            if len(ivs) + len(fixed) > 1:
                m.AddNoOverlap(ivs + fixed)

        # loops/platforms: only so many trains can stand at a station at once
        for st, items in plat_iv.items():
            cap = platforms.get(st, 2)
            if len(items) > cap:
                m.AddCumulative([iv for iv, _ in items],
                                [d for _, d in items], cap)

        # ---- objective ---------------------------------------------------- #
        horizon_end = req.now_min + req.horizon_min
        terms = []
        tardy: dict[str, Any] = {}
        for tr in req.trains:
            if tr.id not in exitv or not exitv[tr.id]:
                continue
            last = exitv[tr.id][-1]
            w = max(1, int(round(tr.priority ** req.objective.priority_gamma)))

            td = m.NewIntVar(0, t_hi, f"td_{tr.id}")
            m.AddMaxEquality(td, [last - tr.scheduled_exit_min, 0])
            tardy[tr.id] = td
            terms.append(int(round(req.objective.delay_weight * w)) * td)

            # time spent inside the section (throughput proxy)
            trav = m.NewIntVar(0, t_hi, f"tv_{tr.id}")
            m.Add(trav == last - entry[tr.id][0])
            terms.append(int(round(req.objective.travel_weight * w)) * trav)

            # clearing the horizon is worth a lot
            late = m.NewBoolVar(f"late_{tr.id}")
            m.Add(last > horizon_end).OnlyEnforceIf(late)
            m.Add(last <= horizon_end).OnlyEnforceIf(late.Not())
            terms.append(int(round(req.objective.throughput_weight)) * late)

        m.Minimize(sum(terms))

        # ---- warm start from the baseline --------------------------------- #
        for tr in req.trains:
            bp = baseline.get(tr.id)
            if not bp or tr.id not in entry:
                continue
            legs = list(range(tr.at_index, len(tr.path)))
            by_block = {ev.block_id: ev for ev in bp.events}
            for k, j in enumerate(legs):
                ev = by_block.get(tr.path[j])
                if ev:
                    m.AddHint(entry[tr.id][k], ev.entry_min)
                    m.AddHint(exitv[tr.id][k], ev.exit_min)

        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = float(req.time_limit_s)
        solver.parameters.num_workers = 8
        solver.parameters.relative_gap_limit = 0.01
        solver.parameters.log_search_progress = False
        status = solver.Solve(m)
        status_name = solver.StatusName(status)

        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return OptimizationResult(
                section_id=req.section_id, status="INFEASIBLE", now_min=req.now_min,
                horizon_min=req.horizon_min, objective_value=None,
                solve_seconds=round(time.time() - t0, 3),
                plans=list(baseline.values()), decisions=[],
                kpis=base_kpi, baseline_kpis=base_kpi,
                stats={"solver_status": status_name, "intervals": n_intervals},
                message=("no conflict-free plan exists under the current "
                         "constraints; showing the unoptimised plan"),
            )

        # ---- read the plan back ------------------------------------------- #
        plans: list[TrainPlan] = []
        by_id: dict[str, TrainPlan] = {}
        for tr in req.trains:
            if tr.id not in entry or not entry[tr.id]:
                continue
            legs = list(range(tr.at_index, len(tr.path)))
            events = []
            for k, j in enumerate(legs):
                blk = blocks[tr.path[j]]
                events.append(BlockEvent(
                    blk.id, blk.from_station, blk.to_station,
                    int(solver.Value(entry[tr.id][k])),
                    int(solver.Value(exitv[tr.id][k]))))
            bp = baseline.get(tr.id)
            plan = TrainPlan(
                train_id=tr.id, number=tr.number, name=tr.name,
                train_class=tr.train_class, priority=tr.priority,
                direction=tr.direction, events=events,
                entry_min=events[0].entry_min, exit_min=events[-1].exit_min,
                scheduled_exit_min=tr.scheduled_exit_min,
                delay_min=events[-1].exit_min - tr.scheduled_exit_min,
                baseline_exit_min=bp.exit_min if bp else None,
                baseline_delay_min=bp.delay_min if bp else None,
            )
            plans.append(plan)
            by_id[tr.id] = plan

        opt_kpi = kpis_from_plans(req, by_id)
        decisions = _extract_decisions(req, by_id, baseline, blocks)

        return OptimizationResult(
            section_id=req.section_id,
            status="OPTIMAL" if status == cp_model.OPTIMAL else "FEASIBLE",
            now_min=req.now_min, horizon_min=req.horizon_min,
            objective_value=float(solver.ObjectiveValue()),
            solve_seconds=round(time.time() - t0, 3),
            plans=plans, decisions=decisions,
            kpis=opt_kpi, baseline_kpis=base_kpi,
            stats={
                "solver_status": status_name,
                "branches": solver.NumBranches(),
                "conflicts": solver.NumConflicts(),
                "wall_time_s": round(solver.WallTime(), 3),
                "intervals": n_intervals,
                "trains_modelled": len(plans),
                "blocks": len(req.blocks),
                "best_bound": solver.BestObjectiveBound(),
            },
        )


# --------------------------------------------------------------------------- #
# Turning a schedule into controller-readable recommendations
# --------------------------------------------------------------------------- #


def _precedence_reason(yielding, passing, at: str, line: str, saved: float) -> str:
    why = ("higher priority" if passing.priority > yielding.priority
           else "it is closer to the block and would otherwise be stopped behind"
           if passing.priority == yielding.priority
           else "letting it through costs the network fewer weighted minutes")
    tail = (f" Net gain {saved:.0f} train-min." if saved > 0 else "")
    return (f"Hold {yielding.number} ({yielding.train_class.title().replace('_',' ')}) "
            f"at {at}; give the {line} line to {passing.number} "
            f"({passing.train_class.title().replace('_',' ')}) - {why}.{tail}")


def _extract_decisions(req: OptimizationRequest,
                       opt: dict[str, TrainPlan],
                       base: dict[str, TrainPlan],
                       blocks: dict[str, Any]) -> list[Decision]:
    trains = {t.id: t for t in req.trains}
    decisions: list[Decision] = []
    seq = 0

    # 1. precedence changes: who now enters a running line before whom
    base_order: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    opt_order: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    for src, dest in ((base, base_order), (opt, opt_order)):
        for tid, p in src.items():
            for ev in p.events:
                dest[(ev.block_id, p.direction)].append((ev.entry_min, tid))
    for key in opt_order:
        opt_seq = [t for _, t in sorted(opt_order[key])]
        bas_seq = [t for _, t in sorted(base_order.get(key, []))]
        if opt_seq == bas_seq or len(opt_seq) < 2:
            continue
        bpos = {t: i for i, t in enumerate(bas_seq)}
        for i, tid in enumerate(opt_seq):
            for other in opt_seq[i + 1:]:
                if other in bpos and tid in bpos and bpos[other] < bpos[tid]:
                    # `other` used to go first, now `tid` does -> `other` yields
                    o_plan, t_plan = opt.get(other), opt.get(tid)
                    if not o_plan or not t_plan:
                        continue
                    bid = key[0]
                    at = blocks[bid].from_station
                    ev = next((e for e in o_plan.events if e.block_id == bid), None)
                    ready = next((e.exit_min for e in o_plan.events
                                  if e.to_station == at), o_plan.entry_min)
                    if ev is None or ev.entry_min - ready < HOLD_THRESHOLD_MIN:
                        continue
                    seq += 1
                    saved = ((base[other].delay_min if other in base else 0)
                             + (base[tid].delay_min if tid in base else 0)
                             - o_plan.delay_min - t_plan.delay_min)
                    decisions.append(Decision(
                        id=f"D{seq:04d}", kind="PRECEDENCE",
                        train_id=other, train_number=o_plan.number,
                        train_name=o_plan.name, at_station=at,
                        from_min=ready, until_min=ev.entry_min,
                        yields_to=tid, yields_to_number=t_plan.number,
                        minutes=ev.entry_min - ready,
                        reason=_precedence_reason(o_plan, t_plan, at, key[1], saved),
                        delta_delay_min=round(float(saved), 1),
                    ))
                    break

    # 2. plain holds the optimiser introduces that are not a precedence swap
    covered = {(d.train_id, d.at_station) for d in decisions}
    for tid, p in opt.items():
        tr = trains.get(tid)
        if not tr:
            continue
        for k, ev in enumerate(p.events):
            prev_free = (p.events[k - 1].exit_min if k else tr.earliest_entry_min)
            at = ev.from_station
            dwell = tr.min_dwell_min.get(at, 0)
            sched = tr.scheduled_dep_min.get(at)
            floor = max(prev_free + (dwell if k else 0), sched or 0)
            hold = ev.entry_min - floor
            if hold >= HOLD_THRESHOLD_MIN and (tid, at) not in covered:
                bev = None
                bp = base.get(tid)
                if bp:
                    bev = next((e for e in bp.events if e.block_id == ev.block_id), None)
                if bev and ev.entry_min <= bev.entry_min:
                    continue     # not the optimiser's doing
                seq += 1
                decisions.append(Decision(
                    id=f"D{seq:04d}", kind="HOLD",
                    train_id=tid, train_number=p.number, train_name=p.name,
                    at_station=at, from_min=floor, until_min=ev.entry_min,
                    minutes=hold,
                    reason=(f"Hold {p.number} at {at} for {hold} min to keep the "
                            f"{ev.block_id} {p.direction} line conflict-free."),
                    delta_delay_min=round(float(
                        (base[tid].delay_min if tid in base else 0) - p.delay_min), 1),
                ))
                covered.add((tid, at))

    # one recommendation per train per location - keep the binding one
    best: dict[tuple[str, str], Decision] = {}
    for d in decisions:
        k = (d.train_id, d.at_station)
        if k not in best or d.minutes > best[k].minutes:
            best[k] = d
    out = sorted(best.values(), key=lambda d: (d.until_min, -d.minutes))
    for i, d in enumerate(out, 1):
        d.id = f"D{i:04d}"
    return out
