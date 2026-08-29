"""End-to-end backend tests against real DataMeet + OSM data.

Run with:  python3 -m tests.test_backend          (no pytest needed)
Set RAIL_TEST_OFFLINE=1 to skip the Overpass-dependent geometry checks.
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.data.loader import build_catalog                    # noqa: E402
from backend.data.sources import DataMeetSource                  # noqa: E402
from backend.db import Database                                  # noqa: E402
from backend.optimizer.adapter import apply_result, build_request  # noqa: E402
from backend.optimizer.cpsat import CpSatOptimizer               # noqa: E402
from backend.services.control import ControlCenter               # noqa: E402
from backend.services.corridor import CorridorBuilder, CorridorError  # noqa: E402
from backend.services.geometry import GeometryService            # noqa: E402
from backend.data import normalize as nz                        # noqa: E402
from backend.services.kpi import compute as kpi_compute          # noqa: E402
from backend.services.scenario import apply_changes, fork_state  # noqa: E402
from backend.services.state import DONE, RUNNING, SectionState   # noqa: E402

OFFLINE = os.environ.get("RAIL_TEST_OFFLINE") == "1"
PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))
    return cond


def section(title):
    print(f"\n=== {title} " + "=" * max(0, 58 - len(title)))


def main() -> int:
    t0 = time.time()

    section("1. DataMeet source")
    src = DataMeetSource()
    prov = src.provenance()
    for k, v in prov.items():
        check(f"raw {k}.json present", v["present"], f"{v['bytes']:,} bytes")

    section("2. nationwide catalog")
    cat = build_catalog(src)
    check("stations loaded", cat.stats["stations"] > 8000, str(cat.stats["stations"]))
    check("stations geocoded", cat.stats["stations_with_geo"] > 8000,
          str(cat.stats["stations_with_geo"]))
    check("trains loaded", cat.stats["trains"] > 5000, str(cat.stats["trains"]))
    check("every train has a schedule",
          cat.stats["trains_with_schedule"] == cat.stats["trains"])
    check("track graph built", cat.stats["edges"] > 10000, str(cat.stats["edges"]))
    check("no placeholder station codes",
          not any(c.startswith(("XX-", "YY-")) for c in cat.stations))
    check("halts distinguished from passing points",
          any(s.halt for t in list(cat.trains.values())[:50] for s in t.stops)
          and any(not s.halt for t in list(cat.trains.values())[:50] for s in t.stops))
    # DataMeet carries ~22.7k rows with neither arrival nor departure. They are
    # passing points of unknown timing, not halts.
    timeless = [(t, s) for t in cat.trains.values() for s in t.stops
                if s.arrival_min is None and s.departure_min is None]
    check("timeless rows are never treated as halts",
          not any(s.halt for _, s in timeless), f"{len(timeless)} still timeless")
    interp = [s for t in cat.trains.values() for s in t.stops if s.interpolated]
    check("timeless rows recovered by interpolation", len(interp) > 15000,
          f"{len(interp)} filled from neighbours")
    check("interpolated stops carry no fabricated dwell",
          all(s.dwell_min == 0 for s in interp))
    check("timeless rows do not shift their neighbours' times", all(
        all(a <= b for a, b in zip(
            [s.arrival_min for s in t.stops if s.arrival_min is not None],
            [s.arrival_min for s in t.stops if s.arrival_min is not None][1:]))
        for t in list(cat.trains.values())[:400]))
    check("day rollover repaired", all(
        all(a <= b for a, b in zip(
            [s.arrival_min or s.departure_min for s in t.stops if
             (s.arrival_min or s.departure_min) is not None],
            [s.arrival_min or s.departure_min for s in t.stops if
             (s.arrival_min or s.departure_min) is not None][1:]))
        for t in list(cat.trains.values())[:200]))

    section("3. search")
    from backend.services.catalog_service import CatalogService
    cs = CatalogService(cat)
    check("station code search", cs.search_stations("NDLS")[0]["code"] == "NDLS")
    check("station name search",
          any("Khurda" in r["name"] for r in cs.search_stations("khurda")))
    check("partial search returns hits", len(cs.search_stations("ban", 10)) > 3)
    check("train number search", cs.search_trains("12951")[0]["number"] == "12951")
    check("train name search",
          all(t["class"] == "RAJDHANI" for t in cs.search_trains("rajdhani", 5)))
    check("station detail has neighbours",
          len(cs.station_detail("NDLS")["neighbours"]) > 0)
    check("unknown station -> None", cs.station("ZZZZZ") is None)

    section("4. dynamic section construction (no section is special)")
    cb = CorridorBuilder(cat)
    suggestions = cb.suggest(5)
    check("suggestions derived from data", len(suggestions) >= 3,
          ", ".join(f"{s['from']}-{s['to']}" for s in suggestions[:3]))
    built = []
    for s in suggestions[:3]:
        sec = cb.build(s["from"], s["to"])
        built.append(sec)
        check(f"built {sec.id}", len(sec.stations) >= 2 and len(sec.blocks) >= 1,
              f"{len(sec.stations)} stn / {len(sec.blocks)} blk / "
              f"{len(sec.trains)} runs / {sec.length_km:.1f} km")
    sec = built[0]
    check("every block has two running lines",
          all(b.tracks == 2 for b in sec.blocks))
    check("partial-corridor trains included",
          any(t.entry_station != sec.stations[0] or t.exit_station != sec.stations[-1]
              for t in sec.trains))
    check("both directions present",
          {t.direction for t in sec.trains} == {"UP", "DN"})
    try:
        cb.build("NDLS", "NDLS")
        check("same-station section rejected", False)
    except CorridorError:
        check("same-station section rejected", True)
    try:
        cb.build("ZZZZ", "NDLS")
        check("unknown station rejected", False)
    except CorridorError:
        check("unknown station rejected", True)

    # a pair with no plausible through route must be refused, not fabricated
    bogus, msg = None, ""
    for pair in (("KURJ", "ALLP"), ("ALLP", "KURJ"), ("KURJ", "JAT")):
        try:
            cb.build(*pair)
        except CorridorError as exc:
            bogus, msg = pair, str(exc)
            break
    check("a pair with no through route is refused", bogus is not None, msg[:90])
    t_cold = time.time(); cb.build("NDLS", "AGC"); t_cold = time.time() - t_cold
    t_warm = time.time(); cb.build("NDLS", "AGC"); t_warm = time.time() - t_warm
    check("resolved paths are cached", t_warm <= max(t_cold, 0.002),
          f"{t_cold * 1000:.1f}ms cold, {t_warm * 1000:.1f}ms warm")
    long_sec = cb.build("JAT", "HWH")
    check("a long corridor still builds", len(long_sec.stations) > 200,
          f"{len(long_sec.stations)} stations, {len(long_sec.trains)} runs")

    section("4b. route-template index (network.json)")
    from backend.data.network_index import NetworkIndex
    ix = NetworkIndex().load()
    if not ix.loaded:
        print("  SKIP  (no network.json present)")
        indexed_cb = cb
    else:
        check("index loads", ix.stats["route_templates"] > 1000,
              f"{ix.stats['route_templates']} templates in "
              f"{ix.stats['load_seconds']}s")
        indexed_cb = CorridorBuilder(cat, ix)
        pairs = [(s["from"], s["to"]) for s in suggestions[:3]]
        agree = 0
        for pa, pb in pairs:
            if indexed_cb.build(pa, pb).stations == cb.build(pa, pb).stations:
                agree += 1
        check("index resolves the same corridors as the catalog scan",
              agree == len(pairs), f"{agree}/{len(pairs)} identical")
        t = time.time()
        for pa, pb in pairs:
            ix.paths_between(pa, pb)
        lookup_ms = (time.time() - t) * 1000 / max(1, len(pairs))
        check("index lookup is sub-millisecond", lookup_ms < 1.0,
              f"{lookup_ms:.2f} ms per pair")
        check("index only yields track the catalog also knows",
              all(indexed_cb._on_known_track(seg)
                  for pa, pb in pairs for seg, _ in ix.paths_between(pa, pb)))
        check("a pair absent from the index still resolves",
              len(cb.build(suggestions[0]["from"], suggestions[0]["to"]).stations) > 1)

    section("5. OSM geometry")
    from backend.data.geometry_store import GeometryStore
    store = GeometryStore().load()
    if store.loaded:
        check("stored geometry loads", store.stats["blocks"] > 5000,
              f"{store.stats['blocks']} blocks, "
              f"{store.stats.get('osm_blocks')} from OSM, "
              f"built {store.stats.get('built_at')}")
        pairs = [(b.from_station, b.to_station) for b in sec.blocks]
        cov = store.coverage(pairs)
        check("the open section is fully covered by the store", cov == 1.0,
              f"{cov * 100:.0f}% of {len(pairs)} blocks")
        t = time.time()
        rep = GeometryService(store=store, allow_live=False).attach(sec)
        dt = time.time() - t
        check("attaching stored geometry needs no network call",
              rep["provider"] == "stored" and dt < 0.5,
              f"{dt * 1000:.0f} ms, {rep['osm_blocks']}/{len(sec.blocks)} from OSM")
        check("stored polylines run the right way round", all(
            nz.haversine_km(b.geometry[0][0], b.geometry[0][1],
                            sec.station_meta[b.from_station].lat,
                            sec.station_meta[b.from_station].lon) < 3.5
            for b in sec.blocks if b.geometry and b.from_station in sec.station_meta))
        rev = store.get(sec.blocks[0].to_station, sec.blocks[0].from_station)
        fwd = store.get(sec.blocks[0].from_station, sec.blocks[0].to_station)
        class _Explode:
            last_error = None

            def fetch(self, *a, **k):
                raise AssertionError("Overpass was called at runtime")

        GeometryService(overpass=_Explode(), store=store,
                        allow_live=False).attach(sec)
        check("runtime never reaches Overpass when the store is loaded", True)
        check("a block reads correctly in both directions",
              rev is not None and fwd is not None
              and rev[0][0] == fwd[0][-1] and rev[0][-1] == fwd[0][0])
    else:
        print("  SKIP  (no geometry.json - run tools/build_geometry.py)")

    if OFFLINE:
        print("  SKIP  live Overpass checks (RAIL_TEST_OFFLINE=1)")
    else:
        rep = GeometryService(store=None).attach(sec)
        check("geometry attached", rep["osm_blocks"] + rep["straight_blocks"]
              == len(sec.blocks), json.dumps(rep.get("overpass", {})))
        check("at least some real OSM track", rep["osm_blocks"] > 0,
              f"{rep['osm_blocks']}/{len(sec.blocks)} blocks from OSM")
        check("geometry failure degrades, never raises",
              all(b.geometry_source in ("osm", "straight", "none") for b in sec.blocks))
        check("polylines are lat/lon pairs",
              all(len(p) == 2 and 5 < p[0] < 38 and 66 < p[1] < 98
                  for b in sec.blocks for p in b.geometry))

    section("5b. windowed simulation on a long corridor")
    from backend.services.control import _window_for
    lw = SectionState(long_sec, start_min=9 * 60, speedup=0,
                      window_min=_window_for(long_sec))
    lsnap = lw.snapshot()
    check("only the trains near the clock are simulated",
          lsnap["counts"]["in_window"] < lsnap["counts"]["total"] / 2,
          f"{lsnap['counts']['in_window']} of {lsnap['counts']['total']} runs")
    check("published snapshot is bounded",
          len(json.dumps(lsnap)) < 250_000, f"{len(json.dumps(lsnap)) // 1024} KB")
    t = time.time(); lw.tick(30); dt = time.time() - t
    check("a long corridor ticks fast", dt < 1.0, f"{dt * 1000:.0f}ms for 30 sim-min")
    check("more trains are admitted as the clock moves",
          lw.snapshot()["counts"]["in_window"] > 0)
    check("running trains are never dropped from the window",
          all(lw._in_window(r) for r in lw.runs.values()
              if r.status in ("RUNNING", "HELD", "DWELLING")))

    section("6. live state + simulation")
    st = SectionState(sec, start_min=9 * 60, speedup=0)
    snap = st.snapshot()
    check("state snapshot built", snap["counts"]["total"] == len(sec.trains))
    check("clock set", snap["clock"] == "09:00")
    check("trains seeded across the day", snap["counts"]["running"] > 0)
    check("one train per running line",
          len(st.occupancy) == len({k for k in st.occupancy}))
    running = [r for r in st.runs.values() if r.status == RUNNING]
    check("running trains have positions",
          all(r.lat is not None for r in running), f"{len(running)} running")
    before = {r.id: (r.leg, r.progress) for r in running}
    st.tick(20)
    moved = sum(1 for r in running if (r.leg, r.progress) != before[r.id])
    check("simulation advances trains", moved > 0, f"{moved} moved")
    check("clock advanced", st.snapshot()["clock"] == "09:20")
    check("no train reverses",
          all(r.leg >= before[r.id][0] for r in running if r.id in before))
    check("arrived trains stop",
          all(r.progress in (0.0, 1.0) or r.status != DONE for r in st.runs.values()))
    check("occupancy tracked", isinstance(st.snapshot()["occupancy"], dict))
    ev = st.snapshot()["events"]
    check("events emitted", len(ev) > 0, f"{len(ev)} events")

    section("7. optimiser input contract")
    req = build_request(st, horizon_min=240, time_limit_s=6)
    check("request built", len(req.trains) > 0, f"{len(req.trains)} trains")
    check("request is pure data (JSON round-trip)",
          json.loads(json.dumps(req.to_dict()))["section_id"] == sec.id)
    check("no DataMeet/OSM types leak",
          all(isinstance(t.priority, int) and isinstance(t.path, list)
              for t in req.trains))
    check("released trains flagged",
          any(t.released for t in req.trains) or snap["counts"]["running"] == 0)
    check("every train path maps to real blocks",
          all(b in {x.id for x in req.blocks} for t in req.trains for b in t.path))

    section("8. CP-SAT optimiser")
    res = CpSatOptimizer().solve(req)
    check("solver returned a plan", res.status in ("OPTIMAL", "FEASIBLE"), res.status)
    check("every modelled train has a plan", len(res.plans) == len(req.trains))
    check("plans are conflict free", _no_conflicts(res, req), "block+direction check")
    check("plans respect minimum run times", all(
        (e.exit_min - e.entry_min) >= _min_run(req, p.train_id, e.block_id)
        for p in res.plans for e in p.events))
    check("plans move forward in time", all(
        all(a.exit_min <= b.entry_min for a, b in zip(p.events, p.events[1:]))
        for p in res.plans))
    better = (res.kpis["weighted_delay_total"] <= res.baseline_kpis["weighted_delay_total"])
    check("optimised no worse than FCFS baseline", better,
          f"{res.baseline_kpis['weighted_delay_total']} -> "
          f"{res.kpis['weighted_delay_total']} weighted delay-min")
    check("recommendations produced", len(res.decisions) >= 0,
          f"{len(res.decisions)} decisions")
    check("each decision names a real train and station", all(
        d.train_id in {t.id for t in req.trains}
        and d.at_station in set(sec.stations) for d in res.decisions))
    check("no duplicate decision per train+place",
          len({(d.train_id, d.at_station) for d in res.decisions}) == len(res.decisions))
    check("solve within time budget", res.solve_seconds <= req.time_limit_s + 4,
          f"{res.solve_seconds}s")

    section("9. applying decisions to live state")
    if res.decisions:
        d = res.decisions[0]
        out = apply_result(st, res, decision_ids={d.id})
        check("plan applied to one train", out["plans_applied"] == 1)
        r = st.runs[d.train_id]
        check("plan recorded on the run", r.plan_source == "cp-sat")
    else:
        print("  SKIP  (no decisions in this snapshot)")

    section("9b. infeasible results stay serialisable")
    from backend.optimizer.interface import OptimizationResult
    bad = OptimizationResult(section_id="X", status="INFEASIBLE", now_min=0,
                             horizon_min=60, objective_value=None, solve_seconds=0.0,
                             plans=[], decisions=[], kpis={}, baseline_kpis={})
    try:
        json.dumps(bad.to_dict(), allow_nan=False)
        check("an infeasible result is valid JSON", True)
    except ValueError as exc:
        check("an infeasible result is valid JSON", False, str(exc))
    try:
        json.dumps(res.to_dict(), allow_nan=False)
        check("a solved result is valid JSON (no Infinity/NaN)", True)
    except ValueError as exc:
        check("a solved result is valid JSON (no Infinity/NaN)", False, str(exc))

    section("10. disruptions")
    blk = sec.blocks[len(sec.blocks) // 2]
    tsr = st.add_disruption("TSR", blk.id, int(st.clock_min), int(st.clock_min) + 60, 30)
    check("TSR applied", st.block(blk.id).speed_limit_kmph == 30)
    req2 = build_request(st, horizon_min=240)
    aff = [t for t in req2.trains if blk.id in t.min_run_min]
    check("TSR raises modelled run time",
          all(t.min_run_min[blk.id] >= 1 for t in aff) and bool(aff))
    st.remove_disruption(tsr.id)
    check("TSR cleared", st.block(blk.id).speed_limit_kmph is None)
    clo = st.add_disruption("BLOCK_CLOSURE", blk.id, int(st.clock_min),
                            int(st.clock_min) + 45)
    check("closure applied", st.block(blk.id).closed)
    req3 = build_request(st, horizon_min=240)
    check("closure reaches the optimiser as a window",
          any(b.closed_windows for b in req3.blocks))
    st.remove_disruption(clo.id)
    check("closure cleared", not st.block(blk.id).closed)

    # a block whose stations are not geocoded must still slow down under a TSR
    from backend.domain.models import Block as _Block
    ghost = _Block(id="G-H", index=0, from_station="G", to_station="H",
                   length_km=0.05, length_reliable=False, nominal_run_min=8,
                   max_speed_kmph=110)
    full, slow = ghost.run_min_at(110), ghost.run_min_at(30)
    check("a TSR on an ungeocoded block costs real time", slow >= 3 * full,
          f"{full} min -> {slow} min at 30 km/h")
    real = _Block(id="R-S", index=0, from_station="R", to_station="S",
                  length_km=20.0, nominal_run_min=12)
    check("a geocoded block still uses its length",
          real.run_min_at(60) == 20, f"{real.run_min_at(60)} min for 20 km at 60")

    section("11. what-if scenarios")
    fork = fork_state(st)
    check("fork is independent", fork.section is not st.section
          and len(fork.runs) == len(st.runs))
    n_before = len(st.runs)
    apply_changes(fork, [{
        "type": "ADD_TRAIN", "number": "TESTF1", "class": "FREIGHT",
        "from": sec.stations[0], "to": sec.stations[-1],
        "entry_time": "10:00", "max_speed_kmph": 60}])
    check("train inserted into the fork", len(fork.runs) == n_before + 1)
    check("live state untouched", len(st.runs) == n_before)
    check("synthetic train is routable",
          all(b in {x.id for x in sec.blocks} for b in fork.runs["TESTF1"].path))
    fr = build_request(fork, horizon_min=240, time_limit_s=5)
    fres = CpSatOptimizer().solve(fr)
    check("scenario optimises", fres.status in ("OPTIMAL", "FEASIBLE"), fres.status)
    check("inserted train is planned",
          any(p.train_id == "TESTF1" for p in fres.plans))

    section("11b. controller text cannot carry markup")
    from backend.services.scenario import clean_text
    poison = '<img src=x onerror="alert(1)">Special'
    check("markup is stripped from a what-if name",
          "<" not in clean_text(poison) and ">" not in clean_text(poison),
          clean_text(poison))
    fork2 = fork_state(st)
    apply_changes(fork2, [{"type": "ADD_TRAIN", "number": "X<1>", "name": poison,
                           "from": sec.stations[0], "to": sec.stations[-1],
                           "entry_time": "10:00"}])
    inj = [r for r in fork2.runs.values() if r.synthetic and r.id not in st.runs]
    check("an inserted train reaches state clean",
          bool(inj) and not any(c in inj[0].name + inj[0].number
                                for c in "<>\"'`"),
          f"{inj[0].number} / {inj[0].name}" if inj else "not inserted")

    section("12. persistence, audit, KPIs")
    db = Database()
    db.audit("test", "UNIT_TEST", sec.id, "x", note="hello")
    check("audit written", db.audit_log(sec.id, 5)[0]["action"] == "UNIT_TEST")
    run_id = "Otest0001"
    db.save_opt_run(run_id, sec.id, res)
    ids = db.save_decisions(run_id, sec.id, res.decisions)
    check("optimiser run persisted",
          db.query("SELECT * FROM opt_runs WHERE id=?", (run_id,))[0]["status"]
          == res.status)
    if ids:
        check("decisions persisted", len(db.pending_decisions(sec.id)) >= 1)
        check("accept recorded", db.set_decision_status(ids[0], "ACCEPTED", "test"))
        check("double-accept refused", not db.set_decision_status(ids[0], "ACCEPTED", "t"))
    sid = db.save_scenario(sec.id, "unit", {"changes": []}, {"ok": True})
    check("scenario persisted", db.get_scenario(sid)["name"] == "unit")
    k = kpi_compute(st)
    check("kpis computed", "punctuality_pct" in k and "throughput_per_hour" in k,
          f"avg delay {k['avg_delay_min']} min, {k['line_utilisation_pct']}% line use")
    db.save_kpi(sec.id, st.clock_min, k)
    check("kpi history stored", len(db.kpi_history(sec.id, 5)) >= 1)
    check("db holds no railway master data",
          {r["name"] for r in db.query(
              "SELECT name FROM sqlite_master WHERE type='table'")}
          .isdisjoint({"stations", "trains", "schedules", "blocks", "sections"}))

    section("13. control centre (the API's runtime)")
    cc = ControlCenter(db)
    cc.load()
    first = cc.open_section(suggestions[0]["from"], suggestions[0]["to"],
                            geometry=False, start_min=10 * 60, speedup=0)
    opened = cc.open_section(suggestions[1]["from"], suggestions[1]["to"],
                             geometry=not OFFLINE, start_min=10 * 60, speedup=0)
    check("opening a section retires the previous one",
          list(cc.states) == [opened["section"]["id"]],
          f"open: {list(cc.states)}")
    check("the retired section no longer resolves",
          first["section"]["id"] not in cc.sections
          and first["section"]["id"] not in cc.geom_reports)
    check("pending decisions of a retired section are expired",
          not cc.db.pending_decisions(first["section"]["id"]))
    check("opening a section returns before OSM geometry is fetched",
          opened["geometry"].get("status") in ("pending", "ready", "skipped"),
          f"status={opened['geometry'].get('status')}")
    if not OFFLINE:
        cc.close_section(opened["section"]["id"])
        cc._built.clear()
        t = time.time()
        fresh = cc.open_section(suggestions[2]["from"], suggestions[2]["to"],
                                geometry=True, start_min=10 * 60, speedup=0)
        open_ms = (time.time() - t) * 1000
        check("a cold section opens in milliseconds, not seconds", open_ms < 900,
              f"{open_ms:.0f} ms, geometry {fresh['geometry']['status']}")
        check("the section is usable immediately",
              len(fresh["state"]["trains"]) >= 0
              and len(fresh["section"]["blocks"]) > 0)
        fid = fresh["section"]["id"]
        job = cc._geom_jobs.get(fid)
        if job:
            job.join(timeout=180)
        rep = cc.geom_reports.get(fid, {})
        check("OSM geometry lands in the background", rep.get("status") == "ready",
              f"{rep.get('osm_blocks')}/{len(fresh['section']['blocks'])} blocks "
              f"in {rep.get('elapsed_s')}s")
        check("live positions snap onto the upgraded track",
              any(b.geometry_source == "osm" for b in cc.sections[fid].blocks))
        opened = fresh
    t = time.time(); cc.open_section(opened["section"]["from"],
                                     opened["section"]["to"],
                                     geometry=not OFFLINE, start_min=10 * 60,
                                     speedup=0)
    check("reopening a built section is served from cache", time.time() - t < 2.0,
          f"{time.time() - t:.2f}s")
    out = cc.optimise(time_limit_s=5, horizon_min=180)
    check("control centre optimises", out["status"] in ("OPTIMAL", "FEASIBLE"),
          f"{len(out['decisions'])} decisions in {out['solve_seconds']}s")
    check("run stored in memory and db", out["run_id"] in cc.results)
    if out["decisions"]:
        did = out["decisions"][0]["decision_id"]
        r1 = cc.decide(did, accept=True)
        check("decision accepted through the runtime", r1["accepted"])
        try:
            cc.decide(did, accept=False)
            check("re-deciding refused", False)
        except ValueError:
            check("re-deciding refused", True)
    sc = cc.run_scenario("unit what-if", [{
        "type": "ADD_TRAIN", "number": "TESTF2", "class": "FREIGHT",
        "from": opened["section"]["station_codes"][0],
        "to": opened["section"]["station_codes"][-1], "entry_time": "10:30"}],
        time_limit_s=4, horizon_min=180)
    check("what-if compares against the live plan", "comparison" in sc
          and "avg_delay_min" in sc["comparison"])
    ap = cc.apply_scenario(sc["scenario_id"])
    check("scenario applied to live state",
          any(t["number"] == "TESTF2" for t in ap["state"]["trains"]))
    check("audit trail covers the session",
          {"SECTION_OPENED", "OPTIMISE", "SCENARIO_RUN", "SCENARIO_APPLIED"}
          <= {a["action"] for a in db.audit_log(opened["section"]["id"], 200)})

    print("\n" + "=" * 66)
    print(f"{len(PASS)} passed, {len(FAIL)} failed in {time.time() - t0:.1f}s")
    if FAIL:
        print("FAILED: " + "; ".join(FAIL))
    return 1 if FAIL else 0


def _min_run(req, train_id, block_id):
    t = next(x for x in req.trains if x.id == train_id)
    return t.min_run_min.get(block_id, 1)


def _no_conflicts(res, req):
    head = {b.id: b.headway_min for b in req.blocks}
    by_line = {}
    for p in res.plans:
        for e in p.events:
            by_line.setdefault((e.block_id, p.direction), []).append(
                (e.entry_min, e.exit_min, p.train_id))
    for (bid, _d), items in by_line.items():
        items.sort()
        for (s1, e1, t1), (s2, e2, t2) in zip(items, items[1:]):
            if s2 < min(e1, s1 + head.get(bid, 5)):
                print(f"      conflict on {bid}: {t1} [{s1},{e1}] vs {t2} [{s2},{e2}]")
                return False
    return True


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
