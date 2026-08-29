"""REST API. Every route is a thin adapter over ControlCenter."""
from __future__ import annotations

import logging
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..config import OPT_HORIZON_MIN, OPT_TIME_LIMIT_S
from ..services.control import ControlCenter
from ..services.corridor import CorridorError
from ..services.scenario import ScenarioError

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


def cc(request: Request) -> ControlCenter:
    center: ControlCenter = request.app.state.cc
    if not center.ready:
        raise HTTPException(503, "catalog still loading")
    return center


# --------------------------------------------------------------- meta ----- #

@router.get("/health")
def health(request: Request) -> dict[str, Any]:
    center: ControlCenter = request.app.state.cc
    return {
        "status": "ok" if center.ready else "loading",
        "catalog": center.catalog.to_stats() if center.catalog else {},
        "route_template_index": center.index.stats if center.index else {},
        "geometry_store": {**center.geometry_store.stats,
                           "runtime_overpass": center.geometry.allow_live},
        "sources": center.datameet.provenance(),
        "open_sections": list(center.states),
        "active_section": center.active_section,
        "optimizer": center.optimizer.name,
    }


# ------------------------------------------------------------ catalog ----- #

@router.get("/stations/search")
def station_search(request: Request, q: str = Query(..., min_length=1),
                   limit: int = 20, geo_only: bool = False):
    return {"query": q,
            "results": cc(request).catalog_service.search_stations(q, limit, geo_only)}


@router.get("/stations/{code}")
def station_detail(request: Request, code: str):
    d = cc(request).catalog_service.station_detail(code)
    if not d:
        raise HTTPException(404, f"station '{code}' not found")
    return d


@router.get("/stations/{code}/trains")
def station_trains(request: Request, code: str):
    return {"station": code.upper(),
            "trains": cc(request).catalog_service.trains_at(code)}


@router.get("/trains/search")
def train_search(request: Request, q: str = Query(..., min_length=1), limit: int = 20):
    return {"query": q, "results": cc(request).catalog_service.search_trains(q, limit)}


@router.get("/trains/{number}")
def train_detail(request: Request, number: str):
    d = cc(request).catalog_service.train_detail(number)
    if not d:
        raise HTTPException(404, f"train '{number}' not found")
    return d


# ------------------------------------------------------------ section ----- #

class OpenSectionBody(BaseModel):
    from_station: str = Field(..., alias="from")
    to_station: str = Field(..., alias="to")
    via: list[str] = []
    geometry: bool = True
    start_min: Optional[float] = None
    speedup: float = 60.0

    model_config = {"populate_by_name": True}


@router.get("/sections/suggest")
def suggest_sections(request: Request, limit: int = 8):
    """Sections worth opening, derived from the nationwide timetable itself."""
    return {"suggestions": cc(request).corridor.suggest(limit)}


@router.post("/sections/open")
def open_section(request: Request, body: OpenSectionBody):
    try:
        return cc(request).open_section(
            body.from_station, body.to_station, body.via,
            geometry=body.geometry, start_min=body.start_min, speedup=body.speedup)
    except CorridorError as exc:
        raise HTTPException(400, str(exc))


@router.get("/sections")
def list_sections(request: Request):
    center = cc(request)
    return {"active": center.active_section,
            "sections": [{**center.sections[s].to_dict(),
                          "geometry": center.geom_reports.get(s, {})}
                         for s in center.sections]}


@router.get("/sections/{section_id}")
def get_section(request: Request, section_id: str, geometry: bool = False):
    center = cc(request)
    sec = center.sections.get(section_id)
    if not sec:
        raise HTTPException(404, f"section '{section_id}' is not open")
    return {**sec.to_dict(include_geometry=geometry),
            "geometry_report": center.geom_reports.get(section_id, {})}


@router.get("/sections/{section_id}/geometry")
def section_geometry(request: Request, section_id: str):
    center = cc(request)
    sec = center.sections.get(section_id)
    if not sec:
        raise HTTPException(404, f"section '{section_id}' is not open")
    return {
        "section_id": section_id,
        "report": center.geom_reports.get(section_id, {}),
        "status": center.geom_reports.get(section_id, {}).get("status", "ready"),
        "blocks": [{"id": b.id, "from": b.from_station, "to": b.to_station,
                    "source": b.geometry_source, "length_km": round(b.length_km, 3),
                    "coords": b.geometry} for b in sec.blocks],
        "stations": [sec.station_meta[c].to_dict() for c in sec.stations
                     if c in sec.station_meta],
    }


@router.get("/sections/{section_id}/schedule")
def section_schedule(request: Request, section_id: str, limit: int = 500):
    sec = cc(request).sections.get(section_id)
    if not sec:
        raise HTTPException(404, f"section '{section_id}' is not open")
    return {"section_id": section_id,
            "trains": [t.to_dict() for t in sec.trains[:limit]],
            "total": len(sec.trains)}


@router.delete("/sections/{section_id}")
def close_section(request: Request, section_id: str):
    return {"closed": cc(request).close_section(section_id)}


# -------------------------------------------------------------- state ----- #

@router.get("/state")
def get_state(request: Request, section_id: Optional[str] = None,
              include_done: bool = False):
    try:
        return cc(request).get_state(section_id).snapshot(include_done)
    except KeyError as exc:
        raise HTTPException(404, str(exc))


class SimBody(BaseModel):
    section_id: Optional[str] = None
    running: Optional[bool] = None
    speedup: Optional[float] = None
    clock_min: Optional[float] = None


@router.post("/sim")
def sim_control(request: Request, body: SimBody):
    try:
        return cc(request).set_sim(body.section_id, body.running, body.speedup,
                                   body.clock_min)
    except KeyError as exc:
        raise HTTPException(404, str(exc))


@router.post("/sim/step")
def sim_step(request: Request, section_id: Optional[str] = None,
             minutes: float = Body(1.0, embed=True)):
    try:
        return cc(request).step(section_id, minutes)
    except KeyError as exc:
        raise HTTPException(404, str(exc))


class HoldBody(BaseModel):
    section_id: Optional[str] = None
    train: str
    until: Optional[str] = None
    minutes: Optional[float] = None
    reason: str = "controller hold"


@router.post("/state/hold")
def hold_train(request: Request, body: HoldBody):
    from ..data import normalize as nz
    center = cc(request)
    st = center.get_state(body.section_id)
    if body.until:
        m = nz.parse_hhmmss(body.until)
        if m is None:
            raise HTTPException(400, "until must be HH:MM")
        until = float(m)
    else:
        until = st.clock_min + float(body.minutes or 10)
    from ..services.scenario import clean_text
    if not st.apply_hold(body.train, until, clean_text(body.reason, "controller hold")):
        raise HTTPException(404, f"train '{body.train}' is not active here")
    center.db.audit("controller", "MANUAL_HOLD", st.section.id, body.train,
                    until=nz.fmt_min(int(until)), reason=body.reason)
    return st.snapshot()


@router.post("/state/release")
def release_train(request: Request, section_id: Optional[str] = None,
                  train: str = Body(..., embed=True)):
    center = cc(request)
    st = center.get_state(section_id)
    if not st.release_hold(train):
        raise HTTPException(404, f"train '{train}' not found")
    center.db.audit("controller", "MANUAL_RELEASE", st.section.id, train)
    return st.snapshot()


# -------------------------------------------------------- disruptions ----- #

class DisruptionBody(BaseModel):
    section_id: Optional[str] = None
    kind: str                      # TSR | BLOCK_CLOSURE | LATE_ENTRY | BREAKDOWN
    target: str
    start_min: Optional[float] = None
    duration_min: int = 30
    value: float = 0.0
    note: str = ""


@router.post("/disruptions")
def add_disruption(request: Request, body: DisruptionBody):
    center = cc(request)
    st = center.get_state(body.section_id)
    start = int(body.start_min if body.start_min is not None else st.clock_min)
    from ..services.scenario import clean_text
    d = st.add_disruption(body.kind, body.target, start, start + body.duration_min,
                          body.value, clean_text(body.note))
    center.db.audit("controller", "DISRUPTION_ADDED", st.section.id, d.id,
                    **d.to_dict())
    return {"disruption": d.to_dict(), "state": st.snapshot()}


@router.get("/disruptions")
def list_disruptions(request: Request, section_id: Optional[str] = None):
    st = cc(request).get_state(section_id)
    return {"disruptions": [d.to_dict() for d in st.disruptions.values()]}


@router.delete("/disruptions/{did}")
def remove_disruption(request: Request, did: str, section_id: Optional[str] = None):
    center = cc(request)
    st = center.get_state(section_id)
    if not st.remove_disruption(did):
        raise HTTPException(404, f"disruption '{did}' not found")
    center.db.audit("controller", "DISRUPTION_CLEARED", st.section.id, did)
    return {"removed": did, "state": st.snapshot()}


# --------------------------------------------------------- optimisation --- #

class OptimiseBody(BaseModel):
    section_id: Optional[str] = None
    horizon_min: int = OPT_HORIZON_MIN
    time_limit_s: float = OPT_TIME_LIMIT_S
    objective: Optional[dict[str, float]] = None


@router.post("/optimize")
def optimise(request: Request, body: OptimiseBody = Body(default=OptimiseBody())):
    center = cc(request)
    try:
        return center.optimise(body.section_id, body.horizon_min,
                               body.time_limit_s, body.objective)
    except KeyError as exc:
        raise HTTPException(404, str(exc))


@router.get("/optimize/input")
def optimise_input(request: Request, section_id: Optional[str] = None,
                   horizon_min: int = OPT_HORIZON_MIN):
    """The exact normalised problem handed to the optimisation module."""
    from ..optimizer.adapter import build_request
    st = cc(request).get_state(section_id)
    return build_request(st, horizon_min=horizon_min).to_dict()


@router.get("/optimize/{run_id}")
def optimise_result(request: Request, run_id: str):
    center = cc(request)
    res = center.results.get(run_id)
    if not res:
        rows = center.db.query("SELECT * FROM opt_runs WHERE id=?", (run_id,))
        if not rows:
            raise HTTPException(404, f"run '{run_id}' not found")
        return rows[0]
    from ..services.control import _result_payload
    sid = next((s for s, r in center.section_runs.items() if r == run_id), None)
    return _result_payload(run_id, center.get_state(sid), res, center.optimizer.name)


@router.get("/recommendations")
def recommendations(request: Request, section_id: Optional[str] = None):
    center = cc(request)
    sid = section_id or center.active_section
    center.db.expire_decisions()
    return {"section_id": sid, "pending": center.db.pending_decisions(sid),
            "latest_run": center.section_runs.get(sid)}


class DecisionBody(BaseModel):
    decision_id: str
    accept: bool
    actor: str = "controller"
    note: str = ""


@router.post("/recommendations/decide")
def decide(request: Request, body: DecisionBody):
    try:
        return cc(request).decide(body.decision_id, body.accept, body.actor, body.note)
    except KeyError as exc:
        raise HTTPException(404, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))


@router.post("/recommendations/accept_all")
def accept_all(request: Request, run_id: str = Body(..., embed=True)):
    try:
        return cc(request).accept_all(run_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc))


# ------------------------------------------------------------ scenarios --- #

class ScenarioBody(BaseModel):
    name: str = "what-if"
    section_id: Optional[str] = None
    changes: list[dict[str, Any]] = []
    horizon_min: int = OPT_HORIZON_MIN
    time_limit_s: float = OPT_TIME_LIMIT_S


@router.post("/scenarios")
def run_scenario(request: Request, body: ScenarioBody):
    try:
        return cc(request).run_scenario(body.name, body.changes, body.section_id,
                                        body.horizon_min, body.time_limit_s)
    except ScenarioError as exc:
        raise HTTPException(400, str(exc))
    except KeyError as exc:
        raise HTTPException(404, str(exc))


@router.get("/scenarios")
def list_scenarios(request: Request, section_id: Optional[str] = None):
    return {"scenarios": cc(request).db.list_scenarios(section_id)}


@router.get("/scenarios/{sid}")
def get_scenario(request: Request, sid: str):
    row = cc(request).db.get_scenario(sid)
    if not row:
        raise HTTPException(404, f"scenario '{sid}' not found")
    return row


@router.post("/scenarios/{sid}/apply")
def apply_scenario(request: Request, sid: str):
    try:
        return cc(request).apply_scenario(sid)
    except KeyError as exc:
        raise HTTPException(404, str(exc))


# ------------------------------------------------------------ kpi/audit --- #

@router.get("/kpis")
def kpis(request: Request, section_id: Optional[str] = None, snapshot: bool = False):
    try:
        return cc(request).kpis(section_id, snapshot)
    except KeyError as exc:
        raise HTTPException(404, str(exc))


@router.get("/kpis/history")
def kpi_history(request: Request, section_id: Optional[str] = None, limit: int = 200):
    center = cc(request)
    sid = section_id or center.active_section
    return {"section_id": sid, "history": center.db.kpi_history(sid, limit)}


@router.get("/audit")
def audit(request: Request, section_id: Optional[str] = None, limit: int = 200):
    return {"entries": cc(request).db.audit_log(section_id, limit)}


@router.get("/history/decisions")
def decision_history(request: Request, section_id: Optional[str] = None,
                     limit: int = 200):
    center = cc(request)
    sid = section_id or center.active_section
    return {"section_id": sid, "decisions": center.db.decision_history(sid, limit)}
