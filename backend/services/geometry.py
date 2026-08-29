"""OSM/Overpass track geometry for a dynamically built section.

DataMeet gives us the topology (which stations, in which order); OSM gives us
where the rails actually are. We snap each corridor station onto the OSM rail
graph and route between consecutive stations, producing one real polyline per
block. Any failure degrades to the straight line already on the block.
"""
from __future__ import annotations

import heapq
import logging
from concurrent.futures import ThreadPoolExecutor
import math
import time
from typing import Any

from ..config import OVERPASS_TIMEOUT_S
from ..data import normalize as nz
from ..data.geometry_store import GeometryStore
from ..data.sources import OverpassSource
from ..domain.models import Section

log = logging.getLogger(__name__)

CHUNK_POINTS = 8           # stations per Overpass bbox query
OVERPASS_CONCURRENCY = 4   # parallel chunk fetches
BBOX_PAD_DEG = 0.02        # ~2 km padding around each chunk
SNAP_MAX_KM = 3.0          # station -> rail node snap radius
DETOUR_FACTOR = 3.5        # reject a routed path this much longer than crow-flies


class RailGraph:
    """Undirected graph of OSM rail nodes."""

    def __init__(self) -> None:
        self.nodes: dict[int, tuple[float, float]] = {}
        self.adj: dict[int, list[tuple[int, float]]] = {}
        self._grid: dict[tuple[int, int], list[int]] = {}

    def add_way(self, node_ids: list[int]) -> None:
        for u, v in zip(node_ids, node_ids[1:]):
            if u not in self.nodes or v not in self.nodes or u == v:
                continue
            la1, lo1 = self.nodes[u]
            la2, lo2 = self.nodes[v]
            w = nz.haversine_km(la1, lo1, la2, lo2)
            self.adj.setdefault(u, []).append((v, w))
            self.adj.setdefault(v, []).append((u, w))

    def stitch(self, max_m: float = 40.0) -> int:
        """OSM rail is split into many ways that do not always share a node at
        their ends (and chunked Overpass queries add their own seams). Join
        dangling endpoints that are effectively the same point."""
        ends = [n for n, e in self.adj.items() if len(e) <= 1]
        grid: dict[tuple[int, int], list[int]] = {}
        for n in ends:
            la, lo = self.nodes[n]
            grid.setdefault((int(la * 2000), int(lo * 2000)), []).append(n)
        joined = 0
        max_km = max_m / 1000.0
        for n in ends:
            la, lo = self.nodes[n]
            gy, gx = int(la * 2000), int(lo * 2000)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    for m in grid.get((gy + dy, gx + dx), ()):
                        if m == n or any(v == m for v, _ in self.adj.get(n, ())):
                            continue
                        d = nz.haversine_km(la, lo, *self.nodes[m])
                        if d <= max_km:
                            self.adj.setdefault(n, []).append((m, d))
                            self.adj.setdefault(m, []).append((n, d))
                            joined += 1
        return joined

    def index(self) -> None:
        self._grid.clear()
        for nid in self.adj:
            la, lo = self.nodes[nid]
            self._grid.setdefault((int(la * 50), int(lo * 50)), []).append(nid)

    def nearest(self, lat: float, lon: float, max_km: float = SNAP_MAX_KM) -> int | None:
        best, bestd = None, max_km
        gy, gx = int(lat * 50), int(lon * 50)
        for r in range(0, 4):
            cells = [(gy + dy, gx + dx)
                     for dy in range(-r, r + 1) for dx in range(-r, r + 1)
                     if max(abs(dy), abs(dx)) == r]
            for c in cells:
                for nid in self._grid.get(c, ()):
                    la, lo = self.nodes[nid]
                    d = nz.haversine_km(lat, lon, la, lo)
                    if d < bestd:
                        best, bestd = nid, d
            if best is not None and r >= 1:
                break
        return best

    def route(self, src: int, dst: int, limit_km: float) -> list[int] | None:
        if src == dst:
            return [src]
        dist = {src: 0.0}
        prev: dict[int, int] = {}
        pq = [(0.0, src)]
        seen: set[int] = set()
        while pq:
            d, u = heapq.heappop(pq)
            if u in seen:
                continue
            seen.add(u)
            if u == dst:
                break
            if d > limit_km:
                return None
            for v, w in self.adj.get(u, ()):
                nd = d + w
                if nd < dist.get(v, float("inf")):
                    dist[v] = nd
                    prev[v] = u
                    heapq.heappush(pq, (nd, v))
        if dst not in dist:
            return None
        path = [dst]
        while path[-1] != src:
            path.append(prev[path[-1]])
        return list(reversed(path))


class GeometryService:
    """Attach track geometry to a section.

    Preferred path is the precomputed store: a dictionary lookup per block, no
    network call and no routing. Live Overpass routing remains as a fallback
    for blocks the store does not cover (or when there is no store at all).
    """

    def __init__(self, overpass: OverpassSource | None = None,
                 store: "GeometryStore | None" = None,
                 allow_live: bool = True):
        self.overpass = overpass or OverpassSource()
        self.store = store
        self.allow_live = allow_live

    # ------------------------------------------------------------------ #
    def _query(self, points: list[tuple[float, float]]) -> str:
        """Bounding-box query for one chunk of the corridor. Overpass handles a
        bbox far more cheaply than a long `around` linestring, and a padded bbox
        of consecutive stations covers every rail between them."""
        lats = [p[0] for p in points]
        lons = [p[1] for p in points]
        s, w = min(lats) - BBOX_PAD_DEG, min(lons) - BBOX_PAD_DEG
        n, e = max(lats) + BBOX_PAD_DEG, max(lons) + BBOX_PAD_DEG
        return (
            f'[out:json][timeout:{OVERPASS_TIMEOUT_S}];'
            f'way["railway"~"^(rail|light_rail|narrow_gauge)$"]'
            f'["service"!~"^(yard|siding|spur)$"]'
            f'({s:.5f},{w:.5f},{n:.5f},{e:.5f});'
            f'(._;>;);out body;'
        )

    def _fetch_graph(self, points: list[tuple[float, float]],
                     use_cache: bool = True) -> tuple[RailGraph, dict[str, Any]]:
        g = RailGraph()
        meta: dict[str, Any] = {"queries": 0, "ways": 0, "nodes": 0, "errors": []}
        queries = [self._query(points[i:i + CHUNK_POINTS + 1])
                   for i in range(0, len(points), CHUNK_POINTS)
                   if len(points[i:i + CHUNK_POINTS + 1]) >= 2]
        meta["queries"] = len(queries)
        # A long corridor is dozens of chunks; run a few at a time so a
        # 300-station route does not take minutes. Kept low deliberately -
        # Overpass is a shared free service and answers 429 if pushed.
        with ThreadPoolExecutor(max_workers=OVERPASS_CONCURRENCY) as pool:
            docs = list(pool.map(
                lambda q: self.overpass.fetch(q, use_cache=use_cache), queries))
        for doc in docs:
            if not doc:
                meta["errors"].append(self.overpass.last_error or "overpass unavailable")
                continue
            ways = []
            for el in doc.get("elements", []):
                if el.get("type") == "node":
                    g.nodes[el["id"]] = (el["lat"], el["lon"])
                elif el.get("type") == "way":
                    ways.append(el.get("nodes") or [])
            for w in ways:
                g.add_way(w)
            meta["ways"] += len(ways)
        meta["nodes"] = len(g.nodes)
        meta["stitched"] = g.stitch()
        g.index()
        return g, meta

    # ------------------------------------------------------------------ #
    def attach(self, section: Section, use_cache: bool = True,
               live: bool = True) -> dict[str, Any]:
        """Fill section.blocks[*].geometry with real OSM track where possible.

        `live=False` restricts this to the precomputed store, so it is a pure
        lookup and safe to call on a request thread.
        """
        t0 = time.time()
        if self.store is not None and self.store.loaded:
            report = self._attach_from_store(section)
            report["elapsed_s"] = round(time.time() - t0, 3)
            if report["missing"] == 0 or not (live and self.allow_live):
                return report
            log.info("%s: %d block(s) not in the store, falling back to Overpass",
                     section.id, report["missing"])
        if not (live and self.allow_live):
            return {"section": section.id, "requested_blocks": len(section.blocks),
                    "osm_blocks": 0, "straight_blocks": len(section.blocks),
                    "missing": len(section.blocks), "source": "straight",
                    "provider": "none", "elapsed_s": 0.0}
        return self._attach_live(section, use_cache, t0)

    def _attach_from_store(self, section: Section) -> dict[str, Any]:
        osm = straight = missing = 0
        for blk in section.blocks:
            hit = self.store.get(blk.from_station, blk.to_station)
            if hit is None:
                missing += 1
                continue
            coords, source, km = hit
            blk.geometry = coords
            blk.geometry_source = source
            if source == "osm" and km > 0:
                blk.length_km = km
                blk.length_reliable = True
                osm += 1
            else:
                straight += 1
        return {
            "section": section.id, "requested_blocks": len(section.blocks),
            "osm_blocks": osm, "straight_blocks": straight, "missing": missing,
            "source": "osm" if osm and not straight and not missing
                      else "straight" if not osm else "mixed",
            "provider": "stored",
        }

    def _attach_live(self, section: Section, use_cache: bool,
                     t0: float) -> dict[str, Any]:
        pts = [(s.lat, s.lon) for c in section.stations
               if (s := section.station_meta.get(c)) and s.has_geo]
        result: dict[str, Any] = {
            "section": section.id, "requested_blocks": len(section.blocks),
            "osm_blocks": 0, "straight_blocks": 0, "missing": 0,
            "source": "osm", "provider": "overpass",
        }
        if len(pts) < 2:
            result["source"] = "straight"
            result["error"] = "not enough station coordinates in DataMeet"
            result["straight_blocks"] = len(section.blocks)
            return result

        graph, meta = self._fetch_graph(pts, use_cache=use_cache)
        result["overpass"] = meta
        if not graph.adj:
            result["source"] = "straight"
            result["error"] = meta["errors"][0] if meta["errors"] else "no rail ways returned"
            result["straight_blocks"] = len(section.blocks)
            return result

        snap: dict[str, int | None] = {}
        for code in section.stations:
            st = section.station_meta.get(code)
            snap[code] = graph.nearest(st.lat, st.lon) if st and st.has_geo else None

        for blk in section.blocks:
            if blk.geometry_source == "osm":
                result["osm_blocks"] += 1        # already served from the store
                continue
            u, v = snap.get(blk.from_station), snap.get(blk.to_station)
            crow = blk.length_km or 1.0
            path = graph.route(u, v, limit_km=max(6.0, crow * DETOUR_FACTOR)) \
                if (u is not None and v is not None) else None
            if path and len(path) > 1:
                coords = [[graph.nodes[n][0], graph.nodes[n][1]] for n in path]
                run = nz.polyline_km(coords)
                if run <= max(6.0, crow * DETOUR_FACTOR):
                    blk.geometry = _simplify(coords)
                    blk.geometry_source = "osm"
                    blk.length_km = round(run, 3)
                    result["osm_blocks"] += 1
                    continue
            # fall back to the straight line already present
            blk.geometry_source = "straight" if blk.geometry else "none"
            result["straight_blocks"] += 1

        result["elapsed_s"] = round(time.time() - t0, 2)
        if result["osm_blocks"] == 0:
            result["source"] = "straight"
        elif result["straight_blocks"]:
            result["source"] = "mixed"
        return result


def _simplify(coords: list[list[float]], tol_m: float = 8.0) -> list[list[float]]:
    """Ramer-Douglas-Peucker so the wire stays small without visible loss."""
    if len(coords) < 3:
        return coords
    tol = tol_m / 111_320.0

    def rdp(pts: list[list[float]]) -> list[list[float]]:
        if len(pts) < 3:
            return pts
        (y1, x1), (y2, x2) = pts[0], pts[-1]
        dy, dx = y2 - y1, x2 - x1
        den = math.hypot(dy, dx) or 1e-12
        worst, wi = 0.0, 0
        for i in range(1, len(pts) - 1):
            y, x = pts[i]
            d = abs(dx * (y1 - y) - (x1 - x) * dy) / den
            if d > worst:
                worst, wi = d, i
        if worst <= tol:
            return [pts[0], pts[-1]]
        return rdp(pts[:wi + 1])[:-1] + rdp(pts[wi:])

    import sys
    old = sys.getrecursionlimit()
    sys.setrecursionlimit(max(old, len(coords) * 2 + 100))
    try:
        return rdp(coords)
    finally:
        sys.setrecursionlimit(old)
