"""The contract between the backend and the optimisation module.

Everything the optimiser needs arrives as an OptimizationRequest built from the
normalised domain model; everything it decides leaves as an OptimizationResult.
The optimiser never sees DataMeet rows, OSM elements, HTTP requests or the
database, so it can be swapped, tested or run out-of-process on its own.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Optional

# --------------------------------------------------------------------------- #
# Inputs
# --------------------------------------------------------------------------- #


@dataclass
class OptBlock:
    id: str
    index: int
    from_station: str
    to_station: str
    length_km: float
    tracks: int = 2                     # UP + DN running lines
    headway_min: int = 5
    max_speed_kmph: int = 110
    closed_windows: list[tuple[int, int]] = field(default_factory=list)
    speed_limit_kmph: Optional[int] = None      # TSR in force over the horizon


@dataclass
class OptStation:
    code: str
    index: int
    platforms: int = 2


@dataclass
class OptTrain:
    """One train run over the section, already restricted to the corridor."""
    id: str                             # unique run id (train number + suffix)
    number: str
    name: str
    train_class: str
    priority: int                       # higher = more important
    direction: str                      # "UP" | "DN"
    path: list[str]                     # block ids, in travel order
    stations: list[str]                 # station codes, in travel order (len = path+1)
    min_run_min: dict[str, int]         # block id -> technical minimum run time
    min_dwell_min: dict[str, int]       # station code -> minimum dwell
    halts: list[str]                    # stations where the train must stop
    earliest_entry_min: int             # cannot enter the section before this
    scheduled_entry_min: int
    scheduled_exit_min: int
    scheduled_dep_min: dict[str, int] = field(default_factory=dict)
    scheduled_arr_min: dict[str, int] = field(default_factory=dict)
    # live state
    released: bool = False              # already running inside the section
    at_index: int = 0                   # index into `path` it is up to
    committed_until_min: Optional[int] = None   # locked by an accepted decision
    entry_delay_min: int = 0            # delay carried in at the section entry
    synthetic: bool = False             # what-if / controller inserted


@dataclass
class Objective:
    delay_weight: float = 1.0           # weighted tardiness at section exit
    travel_weight: float = 0.05         # total time in section
    throughput_weight: float = 500.0    # penalty per train not clearing horizon
    priority_gamma: float = 1.0         # exponent applied to train priority


@dataclass
class OptimizationRequest:
    section_id: str
    now_min: int
    horizon_min: int
    stations: list[OptStation]
    blocks: list[OptBlock]
    trains: list[OptTrain]
    objective: Objective = field(default_factory=Objective)
    time_limit_s: float = 12.0
    seed_solution: dict[str, dict[str, list[int]]] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Outputs
# --------------------------------------------------------------------------- #


@dataclass
class BlockEvent:
    block_id: str
    from_station: str
    to_station: str
    entry_min: int
    exit_min: int


@dataclass
class TrainPlan:
    train_id: str
    number: str
    name: str
    train_class: str
    priority: int
    direction: str
    events: list[BlockEvent]
    entry_min: int
    exit_min: int
    scheduled_exit_min: int
    delay_min: int                      # vs. timetable at the section exit
    baseline_exit_min: Optional[int] = None
    baseline_delay_min: Optional[int] = None
    holds: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Decision:
    """A single controller-facing recommendation."""
    id: str
    kind: str                           # HOLD | PRECEDENCE | PLATFORM | REROUTE_WAIT
    train_id: str
    train_number: str
    train_name: str
    at_station: str
    from_min: int
    until_min: int
    yields_to: Optional[str] = None     # train id that goes first
    yields_to_number: Optional[str] = None
    minutes: int = 0
    reason: str = ""
    delta_delay_min: float = 0.0        # network delay saved vs. baseline
    confidence: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OptimizationResult:
    section_id: str
    status: str                         # OPTIMAL | FEASIBLE | INFEASIBLE | ERROR
    now_min: int
    horizon_min: int
    objective_value: Optional[float]      # None when no plan could be proved
    solve_seconds: float
    plans: list[TrainPlan]
    decisions: list[Decision]
    kpis: dict[str, Any]
    baseline_kpis: dict[str, Any]
    stats: dict[str, Any] = field(default_factory=dict)
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Optimizer:
    """Interface every optimisation backend implements."""

    name = "abstract"

    def solve(self, request: OptimizationRequest) -> OptimizationResult:
        raise NotImplementedError
