"""Build the stored OSM track geometry file - run once, offline.

    python3 -m tools.build_geometry            # incremental, uses the disk cache
    python3 -m tools.build_geometry --refetch  # ignore the Overpass cache

Fetches OpenStreetMap rail for every 2 degree cell the nationwide network
touches, assembles ONE national rail graph (so there are no seams between
separately fetched areas - that is what left blocks disconnected when geometry
was built per section at runtime), snaps every station onto it, routes every
station-to-station block, and writes the result to `geometry.json`.

The application then never calls Overpass: it looks a block up in that file.
"""
from __future__ import annotations

import argparse
import array
import heapq
import json
import logging
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.config import OVERPASS_TIMEOUT_S, ROOT              # noqa: E402
from backend.data import normalize as nz                         # noqa: E402
from backend.data.loader import build_catalog                    # noqa: E402
from backend.data.sources import OverpassSource                  # noqa: E402

log = logging.getLogger("build-geometry")

OUT = ROOT / "geometry.json"
CELL_DEG = 2.0
MIN_CELL_DEG = 0.5        # a failed cell is split down to this
PAD_DEG = 0.06            # ~6 km overlap so a cell edge never cuts a way
CONCURRENCY = 2           # Overpass refuses connections above this
SNAP_MAX_KM = 3.0
DETOUR_FACTOR = 3.5       # reject a route this much longer than crow-flies
STITCH_M = 40.0
SIMPLIFY_M = 8.0
COORD_DP = 5              # ~1 m, keeps the file small


# --------------------------------------------------------------------------- #
# 1. which cells to fetch
# --------------------------------------------------------------------------- #

def cells_for(catalog) -> list[tuple[float, float]]:
    seen: set[tuple[int, int]] = set()
    for a, nbrs in catalog.adjacency.items():
        sa = catalog.stations.get(a)
        if not sa or not sa.has_geo:
            continue
        for b in nbrs:
            sb = catalog.stations.get(b)
            if not sb or not sb.has_geo:
                continue
            for k in range(11):                 # sample along the block
                u = k / 10.0
                la = sa.lat + (sb.lat - sa.lat) * u
                lo = sa.lon + (sb.lon - sa.lon) * u
                seen.add((int(la // CELL_DEG), int(lo // CELL_DEG)))
    return sorted((y * CELL_DEG, x * CELL_DEG) for y, x in seen)


def query(south: float, west: float, deg: float = CELL_DEG) -> str:
    n, e = south + deg + PAD_DEG, west + deg + PAD_DEG
    s, w = south - PAD_DEG, west - PAD_DEG
    return (f'[out:json][timeout:{OVERPASS_TIMEOUT_S}];'
            f'way["railway"~"^(rail|light_rail|narrow_gauge)$"]'
            f'["service"!~"^(yard|siding|spur)$"]'
            f'({s:.4f},{w:.4f},{n:.4f},{e:.4f});'
            f'(._;>;);out body;')


# --------------------------------------------------------------------------- #
# 2. one national rail graph, stored compactly (CSR)
# --------------------------------------------------------------------------- #

class NationalGraph:
    def __init__(self) -> None:
        self.ids: dict[int, int] = {}          # osm node id -> compact index
        self.lat = array.array("d")
        self.lon = array.array("d")
        self.eu = array.array("i")             # edge endpoints, both directions
        self.ev = array.array("i")
        self.indptr: array.array | None = None
        self.nbr: array.array | None = None

    def node(self, osm_id: int, lat: float, lon: float) -> int:
        i = self.ids.get(osm_id)
        if i is None:
            i = len(self.lat)
            self.ids[osm_id] = i
            self.lat.append(lat)
            self.lon.append(lon)
        return i

    def link(self, u: int, v: int) -> None:
        if u != v:
            self.eu.append(u); self.ev.append(v)
            self.eu.append(v); self.ev.append(u)

    # -- stitching ---------------------------------------------------------- #
    def stitch(self) -> int:
        deg = [0] * len(self.lat)
        for u in self.eu:
            deg[u] += 1
        ends = [i for i, d in enumerate(deg) if d <= 1]
        grid: dict[tuple[int, int], list[int]] = {}
        for i in ends:
            grid.setdefault((int(self.lat[i] * 2000), int(self.lon[i] * 2000)), []).append(i)
        joined = 0
        lim = STITCH_M / 1000.0
        for i in ends:
            gy, gx = int(self.lat[i] * 2000), int(self.lon[i] * 2000)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    for j in grid.get((gy + dy, gx + dx), ()):
                        if j <= i:
                            continue
                        if nz.haversine_km(self.lat[i], self.lon[i],
                                           self.lat[j], self.lon[j]) <= lim:
                            self.link(i, j)
                            joined += 1
        return joined

    # -- finalise ----------------------------------------------------------- #
    def build_csr(self) -> None:
        n = len(self.lat)
        counts = array.array("i", [0]) * 0
        counts = array.array("i", bytes(4 * (n + 1)))
        for u in self.eu:
            counts[u + 1] += 1
        for i in range(1, n + 1):
            counts[i] += counts[i - 1]
        self.indptr = counts
        nbr = array.array("i", bytes(4 * len(self.eu)))
        cursor = array.array("i", counts[:n])
        for k in range(len(self.eu)):
            u, v = self.eu[k], self.ev[k]
            nbr[cursor[u]] = v
            cursor[u] += 1
        self.nbr = nbr
        self.eu = array.array("i")
        self.ev = array.array("i")

    # -- spatial index ------------------------------------------------------ #
    def index(self) -> None:
        self.grid: dict[tuple[int, int], list[int]] = {}
        for i in range(len(self.lat)):
            if self.indptr[i + 1] > self.indptr[i]:
                self.grid.setdefault((int(self.lat[i] * 50),
                                      int(self.lon[i] * 50)), []).append(i)

    def nearest(self, lat: float, lon: float, max_km: float = SNAP_MAX_KM) -> int:
        best, bestd = -1, max_km
        gy, gx = int(lat * 50), int(lon * 50)
        for r in range(4):
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1):
                    if max(abs(dy), abs(dx)) != r:
                        continue
                    for i in self.grid.get((gy + dy, gx + dx), ()):
                        d = nz.haversine_km(lat, lon, self.lat[i], self.lon[i])
                        if d < bestd:
                            best, bestd = i, d
            if best >= 0 and r >= 1:
                break
        return best

    # -- routing ------------------------------------------------------------ #
    def route(self, src: int, dst: int, limit_km: float) -> list[int] | None:
        if src < 0 or dst < 0:
            return None
        if src == dst:
            return [src]
        dist = {src: 0.0}
        prev: dict[int, int] = {}
        pq = [(0.0, src)]
        seen: set[int] = set()
        lat, lon, indptr, nbr = self.lat, self.lon, self.indptr, self.nbr
        while pq:
            d, u = heapq.heappop(pq)
            if u in seen:
                continue
            seen.add(u)
            if u == dst:
                break
            if d > limit_km:
                return None
            ula, ulo = lat[u], lon[u]
            for k in range(indptr[u], indptr[u + 1]):
                v = nbr[k]
                nd = d + nz.haversine_km(ula, ulo, lat[v], lon[v])
                if nd < dist.get(v, 1e18):
                    dist[v] = nd
                    prev[v] = u
                    heapq.heappush(pq, (nd, v))
        if dst not in dist:
            return None
        path = [dst]
        while path[-1] != src:
            path.append(prev[path[-1]])
        path.reverse()
        return path


# --------------------------------------------------------------------------- #

def simplify(coords: list[list[float]], tol_m: float = SIMPLIFY_M) -> list[list[float]]:
    if len(coords) < 3:
        return coords
    tol = tol_m / 111_320.0
    keep = [False] * len(coords)
    keep[0] = keep[-1] = True
    stack = [(0, len(coords) - 1)]
    while stack:
        lo, hi = stack.pop()
        if hi - lo < 2:
            continue
        (y1, x1), (y2, x2) = coords[lo], coords[hi]
        dy, dx = y2 - y1, x2 - x1
        den = math.hypot(dy, dx) or 1e-12
        worst, wi = 0.0, lo
        for i in range(lo + 1, hi):
            y, x = coords[i]
            d = abs(dx * (y1 - y) - (x1 - x) * dy) / den
            if d > worst:
                worst, wi = d, i
        if worst > tol:
            keep[wi] = True
            stack.append((lo, wi))
            stack.append((wi, hi))
    return [c for c, k in zip(coords, keep) if k]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refetch", action="store_true",
                    help="ignore the Overpass disk cache")
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--no-merge", action="store_true",
                    help="do not keep blocks a previous build routed better")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(message)s")

    t0 = time.time()
    cat = build_catalog()
    cells = cells_for(cat)
    log.info("network covers %d cells of %g deg", len(cells), CELL_DEG)

    ov = OverpassSource()
    graph = NationalGraph()
    fetched = failed = ways = 0

    def fetch(job):
        south, west, deg = job
        doc = ov.fetch(query(south, west, deg), use_cache=not args.refetch)
        return job, doc, ov.last_error

    def absorb(doc) -> int:
        local: dict[int, int] = {}
        for el in doc["elements"]:
            if el["type"] == "node":
                local[el["id"]] = graph.node(el["id"], el["lat"], el["lon"])
        n_ways = 0
        for el in doc["elements"]:
            if el["type"] != "way":
                continue
            ns = [local.get(i, graph.ids.get(i)) for i in (el.get("nodes") or [])]
            ns = [i for i in ns if i is not None]
            for u, v in zip(ns, ns[1:]):
                graph.link(u, v)
            n_ways += 1
        return n_ways

    # A dense 2 degree cell can be too big for Overpass to answer. When one
    # fails, split it into quarters and try those instead, down to MIN_CELL_DEG.
    queue = [(s_, w_, CELL_DEG) for s_, w_ in cells]
    done = 0
    while queue:
        batch, queue = queue, []
        with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            for (south, west, deg), doc, err in pool.map(fetch, batch):
                done += 1
                if doc:
                    fetched += 1
                    ways += absorb(doc)
                elif deg / 2 >= MIN_CELL_DEG:
                    h = deg / 2
                    queue.extend([(south, west, h), (south + h, west, h),
                                  (south, west + h, h), (south + h, west + h, h)])
                    log.info("cell %.0f,%.0f (%.1f deg) failed - splitting: %s",
                             south, west, deg, err)
                else:
                    failed += 1
                    log.warning("cell %.1f,%.1f (%.1f deg) gave up: %s",
                                south, west, deg, err)
                if done % 10 == 0:
                    log.info("%d fetched, %d queued, %d nodes, %d ways, %.0fs",
                             fetched, len(queue), len(graph.lat), ways,
                             time.time() - t0)

    log.info("stitching way ends within %.0f m ...", STITCH_M)
    joined = graph.stitch()
    log.info("stitched %d joins; building index", joined)
    graph.build_csr()
    graph.index()
    log.info("national rail graph: %d nodes, %d directed links (%.0fs)",
             len(graph.lat), len(graph.nbr), time.time() - t0)

    snap: dict[str, int] = {}
    for code, st in cat.stations.items():
        if st.has_geo:
            snap[code] = graph.nearest(st.lat, st.lon)
    snapped = sum(1 for v in snap.values() if v >= 0)
    log.info("snapped %d/%d geocoded stations onto the rail graph",
             snapped, len(snap))

    edges = sorted({tuple(sorted((a, b)))
                    for a, nbrs in cat.adjacency.items() for b in nbrs})
    blocks: dict[str, dict] = {}
    routed = straight = 0
    for n, (a, b) in enumerate(edges, 1):
        sa, sb = cat.stations.get(a), cat.stations.get(b)
        if not (sa and sb and sa.has_geo and sb.has_geo):
            continue
        crow = nz.haversine_km(sa.lat, sa.lon, sb.lat, sb.lon) or 1.0
        limit = max(6.0, crow * DETOUR_FACTOR)
        path = graph.route(snap.get(a, -1), snap.get(b, -1), limit)
        rec = None
        if path and len(path) > 1:
            coords = [[round(graph.lat[i], COORD_DP), round(graph.lon[i], COORD_DP)]
                      for i in path]
            run = nz.polyline_km(coords)
            if run <= limit:
                rec = {"s": "osm", "c": simplify(coords), "km": round(run, 3)}
                routed += 1
        if rec is None:
            rec = {"s": "straight",
                   "c": [[round(sa.lat, COORD_DP), round(sa.lon, COORD_DP)],
                         [round(sb.lat, COORD_DP), round(sb.lon, COORD_DP)]],
                   "km": round(crow, 3)}
            straight += 1
        blocks[f"{a}-{b}"] = rec
        if n % 2000 == 0:
            log.info("routed %d/%d blocks (%d osm, %d straight) %.0fs",
                     n, len(edges), routed, straight, time.time() - t0)

    out = Path(args.out)
    kept = 0
    if out.exists() and not args.no_merge:
        try:
            prev = json.loads(out.read_text()).get("blocks") or {}
            for bid, rec in prev.items():
                cur = blocks.get(bid)
                if rec.get("s") == "osm" and (cur is None or cur.get("s") != "osm"):
                    blocks[bid] = rec       # a previous run did better here
                    kept += 1
                    if cur is not None:
                        straight -= 1
                    routed += 1
        except Exception as exc:                          # noqa: BLE001
            log.warning("could not merge the previous build: %s", exc)
    if kept:
        log.info("kept %d block(s) that a previous run routed better", kept)

    doc = {
        "schema_version": 1,
        "description": "Precomputed OSM track geometry, one polyline per "
                       "station-to-station block. Built from a single national "
                       "rail graph so blocks are not cut at fetch boundaries.",
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "stats": {
            "cells_fetched": fetched, "cells_failed": failed,
            "graph_nodes": len(graph.lat), "ways": ways, "stitched": joined,
            "stations_snapped": snapped,
            "blocks": len(blocks), "osm_blocks": routed,
            "straight_blocks": straight, "merged_from_previous": kept,
            "build_seconds": round(time.time() - t0, 1),
        },
        "blocks": blocks,
    }
    out.write_text(json.dumps(doc, separators=(",", ":")))
    log.info("wrote %s (%.1f MB): %s", out, out.stat().st_size / 1e6, doc["stats"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
