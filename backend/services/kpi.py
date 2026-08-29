"""KPIs computed from live state - punctuality, delay, throughput, utilisation."""
from __future__ import annotations

from typing import Any

from ..data import normalize as nz
from ..services.state import DAY, DONE, HELD, RUNNING, SectionState


def compute(state: SectionState) -> dict[str, Any]:
    runs = list(state.runs.values())
    active = [r for r in runs if r.active]
    done = [r for r in runs if r.status == DONE and r.exit_actual_min is not None]
    delays = [max(0.0, r.delay_min) for r in active + done]
    lines = 0
    for b in state.section.blocks:
        lines += b.tracks
    occupied = len(state.occupancy)

    total_km = state.section.length_km
    train_km = 0.0
    for r in runs:
        if r.entry_actual_min is None:
            continue
        train_km += sum(state.block(b).length_km for b in r.path[:int(r.leg)]) \
            + (state.block(r.path[min(r.leg, len(r.path) - 1)]).length_km
               * (r.progress if r.status == RUNNING else 0))

    on_time = sum(1 for d in delays if d <= 5)
    return {
        "clock": nz.fmt_min(int(state.clock_min)),
        "clock_min": round(state.clock_min, 2),
        "section_id": state.section.id,
        "section_length_km": round(total_km, 1),
        "trains_total": len(runs),
        "trains_active": len(active),
        "trains_running": sum(1 for r in runs if r.status == RUNNING),
        "trains_held": sum(1 for r in runs if r.status == HELD),
        "trains_cleared": len(done),
        "avg_delay_min": round(sum(delays) / len(delays), 2) if delays else 0.0,
        "max_delay_min": round(max(delays), 1) if delays else 0.0,
        "punctuality_pct": round(100.0 * on_time / len(delays), 1) if delays else 100.0,
        "delayed_trains": sum(1 for d in delays if d > 5),
        "throughput_per_hour": round(_throughput(state), 2),
        "line_utilisation_pct": round(100.0 * occupied / max(1, lines), 1),
        "occupied_lines": occupied,
        "total_lines": lines,
        "train_km": round(train_km, 1),
        "disruptions_active": sum(1 for d in state.disruptions.values() if d.active),
        "blocks_closed": sum(1 for b in state.section.blocks if b.closed),
        "tsr_active": sum(1 for b in state.section.blocks if b.speed_limit_kmph),
    }


def _throughput(state: SectionState, window_min: int = 60) -> float:
    now = state.clock_min
    n = 0
    for r in state.runs.values():
        if r.exit_actual_min is None:
            continue
        d = (now - r.exit_actual_min) % DAY
        if d <= window_min:
            n += 1
    return n * (60.0 / window_min)


def compare(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    keys = ("avg_delay_min", "max_delay_min", "punctuality_pct", "throughput",
            "on_time_pct", "weighted_delay", "total_travel_min", "avg_travel_min")
    out = {}
    for k in keys:
        if k in before and k in after:
            out[k] = {"before": before[k], "after": after[k],
                      "delta": round(after[k] - before[k], 2)}
    return out
