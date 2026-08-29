"""The control centre: one object that owns the whole application runtime.

Holds the (immutable) nationwide catalog, the sections the controller has open,
their live state, the optimiser and the database. Every API route is a thin
call into this class, so the same runtime can be driven from tests or another
front end without going through HTTP.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from typing import Any, Callable, Optional

from ..config import OPT_HORIZON_MIN, OPT_TIME_LIMIT_S, SIM_DEFAULT_SPEEDUP
from ..data import normalize as nz
from ..data.loader import Catalog, build_catalog
from ..data.geometry_store import GeometryStore
from ..data.network_index import NetworkIndex
from ..data.sources import DataMeetSource, OverpassSource
from ..db import Database
from ..domain.models import Section
from ..optimizer.adapter import apply_result, build_request
from ..optimizer.cpsat import CpSatOptimizer
from ..optimizer.interface import Objective, OptimizationResult
from . import kpi as kpi_svc
from . import scenario as scenario_svc
from .catalog_service import CatalogService
from .corridor import CorridorBuilder
from .geometry import GeometryService
from .state import SectionState

log = logging.getLogger(__name__)


class ControlCenter:
    def __init__(self, db: Database | None = None):
        self.db = db or Database()
        self.datameet = DataMeetSource()
        self.overpass = OverpassSource()
        self.catalog: Catalog | None = None
        self.index: NetworkIndex | None = None
        self.catalog_service: CatalogService | None = None
        self.corridor: CorridorBuilder | None = None
        self.geometry_store = GeometryStore()
        self.geometry = GeometryService(self.overpass, self.geometry_store)
        self.optimizer = CpSatOptimizer()

        self.sections: dict[str, Section] = {}
        # Built corridors, keyed by id. Rebuilding a 300-station route means
        # dozens of Overpass calls, so a reopened section is served from here.
        self._built: dict[str, tuple[Section, dict[str, Any]]] = {}
        self.states: dict[str, SectionState] = {}
        self.geom_reports: dict[str, dict[str, Any]] = {}
        self.results: dict[str, OptimizationResult] = {}      # run id -> result
        self.section_runs: dict[str, str] = {}                # section -> latest run
        self.active_section: Optional[str] = None
        self._sim_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._geom_jobs: dict[str, threading.Thread] = {}
        self._subscribers: set[Callable[[dict], Any]] = set()
        self.ready = False

    # ------------------------------------------------------------- startup #
    def load(self) -> dict[str, Any]:
        t0 = time.time()
        self.catalog = build_catalog(self.datameet)
        self.index = NetworkIndex().load()
        self.geometry_store.load()
        # With a stored geometry file the runtime never touches Overpass: a
        # block the offline build could not route stays a straight line until
        # `tools/build_geometry.py` is run again. Only with no store at all do
        # we fall back to fetching track live.
        self.geometry.allow_live = not self.geometry_store.loaded
        self.catalog_service = CatalogService(self.catalog)
        self.corridor = CorridorBuilder(self.catalog, self.index)
        self.ready = True
        self.db.audit("system", "CATALOG_LOADED", **self.catalog.to_stats())
        return {**self.catalog.to_stats(),
                "route_template_index": self.index.stats,
                "geometry_store": self.geometry_store.stats,
                "load_seconds": round(time.time() - t0, 2)}

    # ------------------------------------------------------------ sections #
    def open_section(self, frm: str, to: str, via: list[str] | None = None,
                     geometry: bool = True, start_min: float | None = None,
                     speedup: float = SIM_DEFAULT_SPEEDUP,
                     actor: str = "controller",
                     keep_open: bool = False) -> dict[str, Any]:
        if not self.corridor:
            raise RuntimeError("catalog not loaded")
        probe = self.corridor.build(frm, to, via)
        cached = self._built.get(probe.id)
        if cached is not None and (not geometry or cached[1].get("osm_blocks")):
            section, report = cached
            report = {**report, "cached": True, "status": "ready"}
        else:
            section = probe
            if not geometry:
                report = {"source": "straight", "osm_blocks": 0,
                          "straight_blocks": len(section.blocks),
                          "requested_blocks": len(section.blocks),
                          "missing": 0, "status": "skipped"}
            elif self.geometry_store.loaded:
                # A lookup per block - fast enough to do on the request thread.
                report = self.geometry.attach(section, live=False)
                report["status"] = "pending" if report["missing"] else "ready"
            else:
                # No store: hand the section over on straight lines and fetch
                # the track from Overpass in the background.
                report = {"source": "straight", "osm_blocks": 0,
                          "straight_blocks": len(section.blocks),
                          "requested_blocks": len(section.blocks),
                          "missing": len(section.blocks), "status": "pending"}
            self._built[section.id] = (section, report)
        state = SectionState(section, start_min=start_min, speedup=speedup,
                             window_min=_window_for(section))

        # A controller works one section. Opening a new one retires whatever
        # was open (unless the caller explicitly asked to keep it), so no stale
        # state keeps ticking, broadcasting or answering queries.
        if not keep_open:
            for old_id in [sid for sid in self.states if sid != section.id]:
                self._retire(old_id, actor)
        self.sections[section.id] = section
        self.states[section.id] = state
        self.geom_reports[section.id] = report
        self.active_section = section.id
        self.db.execute(
            "INSERT OR REPLACE INTO sessions(id, section_id, created_at, meta)"
            " VALUES (?,?,?,?)",
            (f"sess-{uuid.uuid4().hex[:8]}", section.id, time.time(),
             '{"actor": "%s"}' % actor))
        self.db.audit(actor, "SECTION_OPENED", section.id, section.id,
                      stations=len(section.stations), trains=len(section.trains),
                      geometry=report.get("source"))
        if report.get("status") == "pending":
            self._start_geometry_job(section)
        return {"section": section.to_dict(), "geometry": report,
                "state": state.snapshot()}

    # ------------------------------------------------------- geometry (bg) #
    def _start_geometry_job(self, section: Section) -> None:
        """Fetch OSM track off the request path and push it when it lands."""
        if section.id in self._geom_jobs and self._geom_jobs[section.id].is_alive():
            return

        def work() -> None:
            t0 = time.time()
            try:
                report = self.geometry.attach(section)
            except Exception as exc:                      # noqa: BLE001
                log.warning("geometry failed for %s: %s", section.id, exc)
                report = {"source": "straight", "error": str(exc), "osm_blocks": 0,
                          "straight_blocks": len(section.blocks)}
            report["status"] = "ready"
            report.setdefault("elapsed_s", round(time.time() - t0, 2))
            self._built[section.id] = (section, report)
            if section.id in self.geom_reports:
                self.geom_reports[section.id] = report
            st = self.states.get(section.id)
            if st is not None:
                with st.lock:
                    for r in st.active_runs:
                        st._refresh_geo(r)          # snap onto the real track
                    st.version += 1
            self.db.audit("system", "GEOMETRY_READY", section.id, section.id,
                          osm_blocks=report.get("osm_blocks"),
                          seconds=report.get("elapsed_s"))
            self._notify({"type": "geometry", "section_id": section.id,
                          "data": report})

        t = threading.Thread(target=work, name=f"geom-{section.id}", daemon=True)
        self._geom_jobs[section.id] = t
        t.start()

    def _notify(self, payload: dict[str, Any]) -> None:
        """Broadcast from a worker thread into the event loop."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            asyncio.run_coroutine_threadsafe(self.broadcast(payload), loop)
        except RuntimeError:                              # loop going away
            pass

    def get_state(self, section_id: str | None = None) -> SectionState:
        sid = section_id or self.active_section
        if not sid or sid not in self.states:
            raise KeyError(f"section '{sid}' is not open")
        return self.states[sid]

    def _retire(self, section_id: str, actor: str) -> None:
        """Drop a section and everything hanging off it."""
        st = self.states.pop(section_id, None)
        if st is not None:
            st.running = False
        self.sections.pop(section_id, None)
        self.geom_reports.pop(section_id, None)
        run_id = self.section_runs.pop(section_id, None)
        if run_id:
            self.results.pop(run_id, None)
        # every outstanding recommendation for this section dies with it,
        # however it was recorded
        self.db.execute(
            "UPDATE decisions SET status='EXPIRED', decided_at=?"
            " WHERE section_id=? AND status='PENDING'",
            (time.time(), section_id))
        self.db.audit(actor, "SECTION_CLOSED", section_id, section_id)

    def close_section(self, section_id: str, actor: str = "controller") -> bool:
        ok = section_id in self.states
        if ok:
            self._retire(section_id, actor)
        if self.active_section == section_id:
            self.active_section = next(iter(self.states), None)
        return ok

    # ---------------------------------------------------------- simulation #
    def set_sim(self, section_id: str | None = None, running: bool | None = None,
                speedup: float | None = None, clock_min: float | None = None,
                actor: str = "controller") -> dict[str, Any]:
        st = self.get_state(section_id)
        with st.lock:
            # reset the reference point so a speed change never back-dates time
            st.last_tick = time.monotonic()
            if running is not None:
                st.running = bool(running)
            if speedup is not None:
                st.speedup = max(0.0, min(3600.0, float(speedup)))
                st.running = st.running and st.speedup > 0
            if clock_min is not None:
                st.reseed(float(clock_min))
        self.db.audit(actor, "SIM_CONTROL", st.section.id,
                      running=st.running, speedup=st.speedup,
                      clock=nz.fmt_min(int(st.clock_min)))
        return st.snapshot()

    def step(self, section_id: str | None = None, minutes: float = 1.0
             ) -> dict[str, Any]:
        st = self.get_state(section_id)
        st.tick(minutes)
        return st.snapshot()

    async def sim_loop(self, tick_s: float = 1.0) -> None:
        """Advance every open section in real time.

        The clock is driven by measured elapsed wall time, not by the nominal
        sleep interval, so `60x` really is sixty simulated seconds per real
        second even when a tick runs long.
        """
        self._loop = asyncio.get_running_loop()
        while True:
            try:
                await asyncio.sleep(tick_s)
                now = time.monotonic()
                payloads = []
                for sid, st in list(self.states.items()):
                    if not st.running:
                        st.last_tick = now
                        continue
                    elapsed = max(0.0, now - st.last_tick)
                    st.last_tick = now
                    st.tick(elapsed * st.speedup / 60.0)
                    payloads.append({"type": "state", "section_id": sid,
                                     "data": st.snapshot()})
                expired = self.db.expire_decisions()
                if expired:
                    payloads.append({"type": "decisions_expired", "count": expired})
                for p in payloads:
                    await self.broadcast(p)
            except asyncio.CancelledError:
                raise
            except Exception:                              # noqa: BLE001
                log.exception("simulation tick failed")

    # ------------------------------------------------------------ optimise #
    def optimise(self, section_id: str | None = None,
                 horizon_min: int = OPT_HORIZON_MIN,
                 time_limit_s: float = OPT_TIME_LIMIT_S,
                 objective: dict[str, float] | None = None,
                 state: SectionState | None = None,
                 scenario_id: str | None = None,
                 persist: bool = True,
                 actor: str = "controller") -> dict[str, Any]:
        st = state or self.get_state(section_id)
        obj = Objective(**objective) if objective else Objective()
        # Solving takes wall-clock time, and an accelerated section clock moves
        # while we think. Plan from where the clock will be when the answer
        # lands, so the first recommendation is still actionable when it arrives.
        with st.lock:
            lead = (time_limit_s * max(1.0, st.speedup) / 60.0) if st.running else 0.0
            req = build_request(st, horizon_min=horizon_min,
                                time_limit_s=time_limit_s, objective=obj,
                                now_min=st.clock_min + min(lead, 60.0))
        result = self.optimizer.solve(req)
        run_id = f"O{uuid.uuid4().hex[:10]}"
        payload = _result_payload(run_id, st, result, self.optimizer.name)
        if persist:
            self.results[run_id] = result
            self.section_runs[st.section.id] = run_id
            self.db.save_opt_run(run_id, st.section.id, result, scenario_id)
            self.db.save_decisions(run_id, st.section.id, result.decisions)
            self.db.audit(actor, "OPTIMISE", st.section.id, run_id,
                          status=result.status, decisions=len(result.decisions),
                          avg_delay_before=result.baseline_kpis.get("avg_delay_min"),
                          avg_delay_after=result.kpis.get("avg_delay_min"),
                          solve_seconds=result.solve_seconds)
        return payload

    def decide(self, decision_id: str, accept: bool, actor: str = "controller",
               note: str = "") -> dict[str, Any]:
        run_id = decision_id.split(":", 1)[0]
        result = self.results.get(run_id)
        if not result:
            raise KeyError(f"optimiser run '{run_id}' is no longer in memory")
        did = decision_id.split(":", 1)[1]
        target = next((d for d in result.decisions if d.id == did), None)
        if not target:
            raise KeyError(f"decision '{decision_id}' not found")
        ok = self.db.set_decision_status(
            decision_id, "ACCEPTED" if accept else "REJECTED", actor, note)
        if not ok:
            raise ValueError("decision is no longer pending")

        section_id = next((sid for sid, rid in self.section_runs.items()
                           if rid == run_id), self.active_section)
        st = self.get_state(section_id)
        applied = {}
        if accept:
            with st.lock:
                applied = apply_result(st, result, decision_ids={did})
        else:
            # controller override: the train keeps its own path, no hold
            st.release_hold(target.train_id)
        self.db.audit(actor, "DECISION_ACCEPTED" if accept else "DECISION_OVERRIDDEN",
                      section_id, decision_id, kind=target.kind,
                      train=target.train_number, at=target.at_station,
                      minutes=target.minutes, note=note)
        return {"decision": target.to_dict(), "accepted": accept,
                "applied": applied, "state": st.snapshot()}

    def accept_all(self, run_id: str, actor: str = "controller") -> dict[str, Any]:
        result = self.results.get(run_id)
        if not result:
            raise KeyError(f"optimiser run '{run_id}' is no longer in memory")
        section_id = next((sid for sid, rid in self.section_runs.items()
                           if rid == run_id), self.active_section)
        st = self.get_state(section_id)
        ids = set()
        for d in result.decisions:
            if self.db.set_decision_status(f"{run_id}:{d.id}", "ACCEPTED", actor, ""):
                ids.add(d.id)
        with st.lock:
            applied = apply_result(st, result, decision_ids=ids if ids else None)
        self.db.audit(actor, "PLAN_ACCEPTED", section_id, run_id,
                      decisions=len(ids))
        return {"run_id": run_id, "accepted": sorted(ids), "applied": applied,
                "state": st.snapshot()}

    # ------------------------------------------------------------ what-ifs #
    def run_scenario(self, name: str, changes: list[dict[str, Any]],
                     section_id: str | None = None, horizon_min: int = OPT_HORIZON_MIN,
                     time_limit_s: float = OPT_TIME_LIMIT_S,
                     actor: str = "controller") -> dict[str, Any]:
        live = self.get_state(section_id)
        with live.lock:
            fork = scenario_svc.fork_state(live)
        change_log = scenario_svc.apply_changes(fork, changes)
        after = self.optimise(state=fork, horizon_min=horizon_min,
                              time_limit_s=time_limit_s, persist=False)
        before = self.optimise(state=live, horizon_min=horizon_min,
                               time_limit_s=time_limit_s, persist=False)
        comparison = kpi_svc.compare(before["kpis"], after["kpis"])
        payload = {"name": name, "changes": change_log,
                   "baseline": before, "whatif": after, "comparison": comparison,
                   "section_id": live.section.id}
        sid = self.db.save_scenario(live.section.id, name,
                                    {"changes": changes,
                                     "horizon_min": horizon_min}, payload)
        payload["scenario_id"] = sid
        self.db.audit(actor, "SCENARIO_RUN", live.section.id, sid, name=name,
                      changes=len(changes))
        return payload

    def apply_scenario(self, scenario_id: str, actor: str = "controller"
                       ) -> dict[str, Any]:
        row = self.db.get_scenario(scenario_id)
        if not row:
            raise KeyError(f"scenario '{scenario_id}' not found")
        st = self.get_state(row["section_id"])
        with st.lock:
            log_ = scenario_svc.apply_changes(st, row["spec"].get("changes", []))
        self.db.update_scenario(scenario_id, applied=True)
        self.db.audit(actor, "SCENARIO_APPLIED", row["section_id"], scenario_id,
                      changes=len(log_))
        return {"scenario_id": scenario_id, "applied": log_,
                "state": st.snapshot()}

    # ----------------------------------------------------------- kpi/audit #
    def kpis(self, section_id: str | None = None, snapshot: bool = False
             ) -> dict[str, Any]:
        st = self.get_state(section_id)
        k = kpi_svc.compute(st)
        if snapshot:
            self.db.save_kpi(st.section.id, st.clock_min, k)
        return k

    # ------------------------------------------------------------- pub/sub #
    def subscribe(self, fn: Callable[[dict], Any]) -> None:
        self._subscribers.add(fn)

    def unsubscribe(self, fn: Callable[[dict], Any]) -> None:
        self._subscribers.discard(fn)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        dead = []
        for fn in list(self._subscribers):
            try:
                await fn(payload)
            except Exception:                              # noqa: BLE001
                dead.append(fn)
        for fn in dead:
            self._subscribers.discard(fn)


def _window_for(section: Section) -> int:
    """How much of the day to simulate at once. A short section can carry its
    whole three-hour neighbourhood; a 300-station route cannot."""
    n = max(1, len(section.blocks))
    return int(max(60, min(180, 1200 / n ** 0.5)))


def _result_payload(run_id: str, st: SectionState, result: OptimizationResult,
                    engine: str) -> dict[str, Any]:
    d = result.to_dict()
    d["run_id"] = run_id
    d["engine"] = engine
    d["section_id"] = st.section.id
    d["clock"] = nz.fmt_min(result.now_min)
    for dec in d["decisions"]:
        dec["decision_id"] = f"{run_id}:{dec['id']}"
        dec["from"] = nz.fmt_min(dec["from_min"])
        dec["until"] = nz.fmt_min(dec["until_min"])
    for p in d["plans"]:
        p["entry"] = nz.fmt_min(p["entry_min"])
        p["exit"] = nz.fmt_min(p["exit_min"])
        p["scheduled_exit"] = nz.fmt_min(p["scheduled_exit_min"])
    d["improvement"] = kpi_svc.compare(result.baseline_kpis, result.kpis)
    return d
