"""DataMeet raw -> normalised nationwide catalog (built once, read-only after).

The catalog is the immutable static railway. Live state lives elsewhere
(services/state.py) and never writes back here.
"""
from __future__ import annotations

import logging
import pickle
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from ..config import CACHE_DIR
from ..domain.models import Station, Stop, Train
from . import normalize as nz
from .sources import DataMeetSource

log = logging.getLogger(__name__)
CACHE_VERSION = 6


@dataclass
class Edge:
    """An observed station-to-station hop in the nationwide timetable."""
    a: str
    b: str
    trains: set[str] = field(default_factory=set)
    run_times: list[int] = field(default_factory=list)   # minutes, observed
    length_km: float = 0.0

    @property
    def weight(self) -> float:
        return self.length_km or 1.0

    @property
    def median_run_min(self) -> int | None:
        if not self.run_times:
            return None
        rt = sorted(self.run_times)
        return rt[len(rt) // 2]


class Catalog:
    """Nationwide normalised railway data."""

    def __init__(self) -> None:
        self.stations: dict[str, Station] = {}
        self.trains: dict[str, Train] = {}
        self.adjacency: dict[str, dict[str, Edge]] = defaultdict(dict)
        self.station_trains: dict[str, set[str]] = defaultdict(set)
        self.stats: dict[str, Any] = {}
        self.built_at: float = 0.0

    # -- queries ----------------------------------------------------------- #
    def edge(self, a: str, b: str) -> Edge | None:
        return self.adjacency.get(a, {}).get(b)

    def neighbours(self, code: str) -> Iterable[str]:
        return self.adjacency.get(code, {}).keys()

    def degree(self, code: str) -> int:
        return len(self.adjacency.get(code, {}))

    def to_stats(self) -> dict[str, Any]:
        return dict(self.stats)


# --------------------------------------------------------------------------- #


def _cache_path(src: DataMeetSource) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    sig = []
    for k in ("stations", "trains", "schedules"):
        p = src.path(k)
        sig.append(f"{p.name}:{p.stat().st_size if p.exists() else 0}")
    import hashlib
    h = hashlib.sha1("|".join(sig).encode()).hexdigest()[:12]
    return CACHE_DIR / f"catalog_v{CACHE_VERSION}_{h}.pkl"


def build_catalog(src: DataMeetSource | None = None, use_cache: bool = True) -> Catalog:
    src = src or DataMeetSource()
    src.ensure_all()
    cache = _cache_path(src)
    if use_cache and cache.exists():
        try:
            t0 = time.time()
            cat: Catalog = pickle.loads(cache.read_bytes())
            log.info("catalog loaded from cache in %.1fs", time.time() - t0)
            cat.stats["loaded_from_cache"] = True
            return cat
        except Exception as exc:  # noqa: BLE001
            log.warning("catalog cache unreadable (%s), rebuilding", exc)

    t0 = time.time()
    cat = Catalog()
    _load_stations(cat, src)
    _load_trains(cat, src)
    _load_schedules(cat, src)
    _build_graph(cat)
    _infer_platforms(cat)
    cat.built_at = time.time()
    cat.stats.update({
        "stations": len(cat.stations),
        "stations_with_geo": sum(1 for s in cat.stations.values() if s.has_geo),
        "trains": len(cat.trains),
        "trains_with_schedule": sum(1 for t in cat.trains.values() if t.stops),
        "edges": sum(len(v) for v in cat.adjacency.values()) // 2,
        "build_seconds": round(time.time() - t0, 2),
        "loaded_from_cache": False,
        "source": "DataMeet Indian Railways (CC0)",
    })
    try:
        cache.write_bytes(pickle.dumps(cat, protocol=pickle.HIGHEST_PROTOCOL))
    except Exception as exc:  # noqa: BLE001
        log.warning("could not persist catalog cache: %s", exc)
    log.info("catalog built: %s", cat.stats)
    return cat


def _load_stations(cat: Catalog, src: DataMeetSource) -> None:
    doc = src.load("stations")
    for feat in doc.get("features", []):
        props = feat.get("properties") or {}
        code = nz.normalise_code(props.get("code"))
        if not code:
            continue
        geom = feat.get("geometry") or {}
        lat = lon = None
        if geom.get("type") == "Point" and geom.get("coordinates"):
            lon, lat = geom["coordinates"][0], geom["coordinates"][1]
            if not (6.0 <= lat <= 37.5 and 67.0 <= lon <= 98.0):   # outside India
                lat = lon = None
        cat.stations[code] = Station(
            code=code,
            name=nz.normalise_name(props.get("name")) or code,
            lat=lat, lon=lon,
            state=props.get("state") or None,
            zone=props.get("zone") or None,
            address=props.get("address") or None,
        )


def _load_trains(cat: Catalog, src: DataMeetSource) -> None:
    doc = src.load("trains")
    for feat in doc.get("features", []):
        p = feat.get("properties") or {}
        num = str(p.get("number") or "").strip()
        if not num:
            continue
        name = nz.normalise_name(p.get("name"))
        cls = nz.classify_train(p.get("type"), name, num)
        dist = p.get("distance")
        cat.trains[num] = Train(
            number=num, name=name or num,
            raw_type=str(p.get("type") or "").strip() or "Unknown",
            train_class=cls, priority=nz.priority_of(cls),
            from_station=nz.normalise_code(p.get("from_station_code")) or "",
            to_station=nz.normalise_code(p.get("to_station_code")) or "",
            distance_km=float(dist) if isinstance(dist, (int, float)) else None,
            zone=p.get("zone") or None,
        )


def _load_schedules(cat: Catalog, src: DataMeetSource) -> None:
    rows = src.load("schedules")
    by_train: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        num = str(r.get("train_number") or "").strip()
        if num:
            by_train[num].append(r)

    for num, raw in by_train.items():
        train = cat.trains.get(num)
        if train is None:
            # schedule for a train missing from trains.json - keep it, classify
            # from the schedule's own train_name.
            name = nz.normalise_name(raw[0].get("train_name"))
            cls = nz.classify_train(None, name, num)
            train = Train(number=num, name=name or num, raw_type="Unknown",
                          train_class=cls, priority=nz.priority_of(cls))
            cat.trains[num] = train

        raw.sort(key=lambda r: (int(r.get("day") or 1), r.get("id") or 0))
        stops: list[Stop] = []
        prev_abs = -1
        day_offset = 0
        for i, r in enumerate(raw):
            code = nz.normalise_code(r.get("station_code"))
            if not code:
                continue
            day = int(r.get("day") or 1)
            base = (day - 1) * 1440
            arr = nz.parse_hhmmss(r.get("arrival"))
            dep = nz.parse_hhmmss(r.get("departure"))
            a = None if arr is None else base + arr + day_offset
            d = None if dep is None else base + dep + day_offset
            # Repair midnight rollovers the source encodes only via `day`.
            ref = a if a is not None else d
            if ref is not None and prev_abs >= 0 and ref < prev_abs:
                bump = ((prev_abs - ref) // 1440 + 1) * 1440
                day_offset += bump
                a = None if a is None else a + bump
                d = None if d is None else d + bump
            if a is not None and d is not None and d < a:
                d += 1440
            if a is not None or d is not None:
                prev_abs = max(x for x in (a, d, prev_abs) if x is not None)
            # DataMeet lists every passing point. A commercial halt is where
            # arrival differs from departure. ~22.7k rows carry no time at all
            # (both fields "None", no day); those are unknown-timing passing
            # points - inventing a halt there fabricates dwell, so they stay
            # timeless and are interpolated later from their neighbours.
            timed = a is not None or d is not None
            halt = timed and (a is None or d is None or d > a)
            stops.append(Stop(station=code, arrival_min=a, departure_min=d,
                              day=day, seq=len(stops), halt=halt))
            cat.station_trains[code].add(num)

        # collapse consecutive duplicate station calls
        dedup: list[Stop] = []
        for s in stops:
            if dedup and dedup[-1].station == s.station:
                prev = dedup[-1]
                dedup[-1] = Stop(prev.station, prev.arrival_min,
                                 s.departure_min or prev.departure_min,
                                 prev.day, prev.seq, prev.halt or s.halt)
                continue
            dedup.append(Stop(s.station, s.arrival_min, s.departure_min, s.day,
                              len(dedup), s.halt))
        _interpolate_missing_times(dedup)
        if dedup:
            for edge_stop in (dedup[0], dedup[-1]):
                if edge_stop.arrival_min is not None or edge_stop.departure_min is not None:
                    object.__setattr__(edge_stop, "halt", True)
        train.stops = dedup
        if dedup:
            train.from_station = train.from_station or dedup[0].station
            train.to_station = train.to_station or dedup[-1].station


def _interpolate_missing_times(stops: list[Stop]) -> None:
    """Give timeless passing points a time, evenly spaced between the nearest
    timed stops either side. Stops that cannot be bracketed keep None and are
    skipped by the section builder rather than being dropped from the route."""
    known = [i for i, s in enumerate(stops)
             if s.arrival_min is not None or s.departure_min is not None]
    if len(known) < 2:
        return
    for lo, hi in zip(known, known[1:]):
        gap = hi - lo
        if gap < 2:
            continue
        t0 = stops[lo].departure_min if stops[lo].departure_min is not None \
            else stops[lo].arrival_min
        t1 = stops[hi].arrival_min if stops[hi].arrival_min is not None \
            else stops[hi].departure_min
        if t0 is None or t1 is None or t1 < t0:
            continue
        step = (t1 - t0) / gap
        for k in range(1, gap):
            t = int(round(t0 + step * k))
            s = stops[lo + k]
            object.__setattr__(s, "arrival_min", t)
            object.__setattr__(s, "departure_min", t)
            object.__setattr__(s, "halt", False)
            object.__setattr__(s, "interpolated", True)


def _build_graph(cat: Catalog) -> None:
    for train in cat.trains.values():
        stops = train.stops
        for i in range(len(stops) - 1):
            a, b = stops[i].station, stops[i + 1].station
            if a == b or a not in cat.stations or b not in cat.stations:
                continue
            e = cat.adjacency[a].get(b)
            if e is None:
                sa, sb = cat.stations[a], cat.stations[b]
                e = Edge(a=a, b=b,
                         length_km=nz.haversine_km(sa.lat, sa.lon, sb.lat, sb.lon))
                cat.adjacency[a][b] = e
                cat.adjacency[b][a] = e          # same object, undirected
            e.trains.add(train.number)
            dep, arr = stops[i].departure_min, stops[i + 1].arrival_min
            if dep is not None and arr is not None and 0 < arr - dep <= 600:
                e.run_times.append(arr - dep)


def _infer_platforms(cat: Catalog) -> None:
    """DataMeet has no platform counts. Infer a plausible number from junction
    degree and traffic; exposed as `platforms` with `inferred` provenance."""
    for code, st in cat.stations.items():
        deg = cat.degree(code)
        traffic = len(cat.station_trains.get(code, ()))
        p = 1 + max(0, deg - 1) + traffic // 45
        cat.stations[code] = Station(
            code=st.code, name=st.name, lat=st.lat, lon=st.lon, state=st.state,
            zone=st.zone, address=st.address, platforms=max(1, min(16, p)),
        )
