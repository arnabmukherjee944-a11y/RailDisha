"""Dynamic section construction.

Given any two station codes the controller picks, build the corridor between
them and collect every train that runs over any part of it. Nothing here is
specific to a named section - the same code path serves every A -> B.
"""
from __future__ import annotations

import heapq
import logging
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Optional

from ..config import (DEFAULT_HEADWAY_MIN, DEFAULT_SECTIONAL_SPEED_KMPH,
                      TRACKS_PER_BLOCK)
from ..data import normalize as nz
from ..data.loader import Catalog
from ..data.network_index import NetworkIndex
from ..domain.models import Block, Section, SectionTrain, Stop

log = logging.getLogger(__name__)


class CorridorError(ValueError):
    pass


class CorridorBuilder:
    MAX_FALLBACK_STATIONS = 80

    def __init__(self, catalog: Catalog, index: "NetworkIndex | None" = None):
        self.cat = catalog
        self.index = index
        self._path_cache: dict[tuple[str, str], tuple[list[str], str]] = {}
        self._suggest_cache: dict[int, list[dict[str, Any]]] = {}

    # ------------------------------------------------------------------ #
    # 1. the path
    # ------------------------------------------------------------------ #
    def _timetable_paths(self, a: str, b: str) -> list[tuple[tuple[str, ...], int]]:
        """Sub-paths between a and b as actually operated, ranked by train count."""
        serving = (self.cat.station_trains.get(a, set())
                   & self.cat.station_trains.get(b, set()))
        counts: Counter[tuple[str, ...]] = Counter()
        for num in serving:
            train = self.cat.trains.get(num)
            if not train:
                continue
            codes = train.station_codes
            try:
                ia, ib = codes.index(a), codes.index(b)
            except ValueError:
                continue
            seg = codes[ia:ib + 1] if ia < ib else list(reversed(codes[ib:ia + 1]))
            if len(seg) < 2 or len(set(seg)) != len(seg):
                continue
            counts[tuple(seg)] += 1
        return counts.most_common()

    def _shortest_path(self, a: str, b: str) -> list[str]:
        """Dijkstra fallback, biased towards well-trafficked track."""
        if a not in self.cat.adjacency or b not in self.cat.adjacency:
            raise CorridorError(f"no known track at {a if a not in self.cat.adjacency else b}")
        dist = {a: 0.0}
        prev: dict[str, str] = {}
        pq = [(0.0, a)]
        seen: set[str] = set()
        while pq:
            d, u = heapq.heappop(pq)
            if u in seen:
                continue
            seen.add(u)
            if u == b:
                break
            for v, e in self.cat.adjacency[u].items():
                # traffic-weighted: a busy hop is "cheaper" than a quiet detour
                w = (e.length_km or 1.0) / (1.0 + 0.35 * len(e.trains) ** 0.5)
                nd = d + w
                if nd < dist.get(v, float("inf")):
                    dist[v] = nd
                    prev[v] = u
                    heapq.heappush(pq, (nd, v))
        if b not in dist:
            raise CorridorError(f"no connected route found between {a} and {b}")
        path = [b]
        while path[-1] != a:
            path.append(prev[path[-1]])
        return list(reversed(path))

    def resolve_path(self, a: str, b: str, via: list[str] | None = None
                     ) -> tuple[list[str], str]:
        via = [v for v in (via or []) if v]
        if via:
            legs = [a, *via, b]
            path: list[str] = []
            for i in range(len(legs) - 1):
                seg, _ = self.resolve_path(legs[i], legs[i + 1])
                path.extend(seg if not path else seg[1:])
            return path, "via-waypoints"

        key = (a, b)
        cached = self._path_cache.get(key)
        if cached is not None:
            return list(cached[0]), cached[1]

        # Fast path: the precomputed route-template index answers in under a
        # millisecond. Only fall through to scanning the catalog if it has
        # nothing for this pair (or is not present at all).
        indexed = self.index.paths_between(a, b) if self.index else []
        indexed = [(seg, n) for seg, n in indexed if self._on_known_track(seg)]
        if indexed:
            best, n = indexed[0]
            out = (list(best),
                   f"route-template index ({n} trains run this exact path)")
            self._path_cache[(a, b)] = (list(out[0]), out[1])
            self._path_cache[(b, a)] = (list(reversed(out[0])), out[1])
            return list(out[0]), out[1]

        ranked = self._timetable_paths(a, b)
        if ranked:
            best, n = ranked[0]
            out = (list(best), f"timetable ({n} trains run this exact path)")
        else:
            out = (self._validated_fallback(a, b),
                   "shortest-path (traffic weighted) - no single train runs "
                   "this pair end to end")
        self._path_cache[key] = (list(out[0]), out[1])
        self._path_cache[(b, a)] = (list(reversed(out[0])), out[1])
        return list(out[0]), out[1]

    def _on_known_track(self, seg: list[str]) -> bool:
        """The index is built from the same timetable, but the catalog is what
        every later stage reads. Only accept a sequence the catalog also knows
        as contiguous track, so blocks and geometry can be built from it."""
        return all(c in self.cat.stations for c in seg) and all(
            self.cat.edge(x, y) is not None for x, y in zip(seg, seg[1:]))

    def _validated_fallback(self, a: str, b: str) -> list[str]:
        """A corridor only exists if trains actually connect these two places.

        The graph is built purely from timetables, so any path it yields is
        track that is worked - but a path can still wander half the country.
        Reject anything that is not a plausible controllable section.
        """
        path = self._shortest_path(a, b)
        sa, sb = self.cat.stations.get(a), self.cat.stations.get(b)
        run = sum(self.cat.edge(x, y).length_km or 0.0
                  for x, y in zip(path, path[1:]) if self.cat.edge(x, y))
        crow = (nz.haversine_km(sa.lat, sa.lon, sb.lat, sb.lon)
                if sa and sa.has_geo and sb and sb.has_geo else 0.0)
        if crow and run > max(60.0, crow * 3.0):
            raise CorridorError(
                f"no through route between {a} and {b}: the only rail "
                f"connection runs {run:.0f} km for a {crow:.0f} km gap. "
                f"Pick two stations on the same corridor.")
        if len(path) > self.MAX_FALLBACK_STATIONS:
            raise CorridorError(
                f"no direct route between {a} and {b}: the only rail "
                f"connection passes {len(path)} stations. Pick a shorter "
                f"corridor, or add a via station.")
        return path

    # ------------------------------------------------------------------ #
    # 2. the blocks
    # ------------------------------------------------------------------ #
    def _blocks(self, path: list[str]) -> list[Block]:
        blocks: list[Block] = []
        for i in range(len(path) - 1):
            a, b = path[i], path[i + 1]
            sa, sb = self.cat.stations.get(a), self.cat.stations.get(b)
            edge = self.cat.edge(a, b)
            geocoded = bool(sa and sa.has_geo and sb and sb.has_geo)
            length = (edge.length_km if edge else 0.0) or (
                nz.haversine_km(sa.lat, sa.lon, sb.lat, sb.lon) if geocoded else 0.0)
            nominal = edge.median_run_min if edge else None
            geom = [[sa.lat, sa.lon], [sb.lat, sb.lon]] if geocoded else []
            blocks.append(Block(
                id=f"{a}-{b}", index=i, from_station=a, to_station=b,
                length_km=max(length, 0.05), tracks=TRACKS_PER_BLOCK,
                geometry=geom, geometry_source="straight" if geom else "none",
                headway_min=DEFAULT_HEADWAY_MIN,
                max_speed_kmph=DEFAULT_SECTIONAL_SPEED_KMPH,
                length_reliable=geocoded and length > 0.2,
                nominal_run_min=nominal,
            ))
        return blocks

    # ------------------------------------------------------------------ #
    # 3. the trains on it
    # ------------------------------------------------------------------ #
    def _section_trains(self, path: list[str]) -> list[SectionTrain]:
        pos = {c: i for i, c in enumerate(path)}
        on_corridor: set[str] = set()
        for c in path:
            on_corridor |= self.cat.station_trains.get(c, set())

        runs: list[SectionTrain] = []
        for num in on_corridor:
            train = self.cat.trains.get(num)
            if not train or len(train.stops) < 2:
                continue
            run = self._longest_run(train.stops, pos)
            if run is None:
                continue
            stops, direction = run
            entry, exit_ = stops[0], stops[-1]
            sched_entry = entry.departure_min if entry.departure_min is not None else entry.arrival_min
            sched_exit = exit_.arrival_min if exit_.arrival_min is not None else exit_.departure_min
            if sched_entry is None or sched_exit is None:
                continue
            runs.append(SectionTrain(
                train_number=train.number, name=train.name,
                train_class=train.train_class, priority=train.priority,
                direction=direction,
                entry_station=entry.station, exit_station=exit_.station,
                entry_index=pos[entry.station], exit_index=pos[exit_.station],
                stops=stops,
                halts={s.station for s in stops if s.halt},
                scheduled_entry_min=sched_entry, scheduled_exit_min=sched_exit,
            ))
        runs.sort(key=lambda r: (r.scheduled_entry_min, r.train_number))
        return runs

    @staticmethod
    def _longest_run(stops: list[Stop], pos: dict[str, int]
                     ) -> Optional[tuple[list[Stop], str]]:
        """Longest stretch of a train's schedule that follows the corridor
        station-by-station (indices moving by exactly one, same direction)."""
        best: list[Stop] = []
        cur: list[Stop] = []
        cur_dir = 0
        for s in stops:
            i = pos.get(s.station)
            if i is None:
                if len(cur) > len(best):
                    best = cur
                cur, cur_dir = [], 0
                continue
            if not cur:
                cur, cur_dir = [s], 0
                continue
            step = i - pos[cur[-1].station]
            if step in (1, -1) and (cur_dir == 0 or step == cur_dir):
                cur.append(s)
                cur_dir = step
            else:
                if len(cur) > len(best):
                    best = cur
                cur, cur_dir = [s], 0
        if len(cur) > len(best):
            best = cur
        if len(best) < 2:
            return None
        d = pos[best[-1].station] - pos[best[0].station]
        return best, ("UP" if d > 0 else "DN")

    # ------------------------------------------------------------------ #
    def suggest(self, limit: int = 8, min_stations: int = 8,
                max_stations: int = 60) -> list[dict[str, Any]]:
        """Candidate control sections derived from the data, not from a list.

        Takes the busiest stations in the nationwide timetable and returns the
        pairs joined by the most heavily used contiguous corridor of a workable
        length. Nothing about any particular section is privileged.
        """
        if limit in self._suggest_cache:
            return self._suggest_cache[limit]
        ranked_codes = (self.index.busiest_stations(40) if self.index
                        and self.index.loaded else
                        [c for c, _ in sorted(self.cat.station_trains.items(),
                                              key=lambda kv: -len(kv[1]))[:40]])
        codes = [c for c in ranked_codes
                 if c in self.cat.stations and self.cat.stations[c].has_geo]
        seen: set[frozenset[str]] = set()
        out: list[dict[str, Any]] = []
        for i, a in enumerate(codes):
            for b in codes[i + 1:]:
                key = frozenset((a, b))
                if key in seen:
                    continue
                seen.add(key)
                ranked = self._timetable_paths(a, b)
                if not ranked:
                    continue
                path, n = ranked[0]
                if not (min_stations <= len(path) <= max_stations):
                    continue
                km = sum(self.cat.edge(x, y).length_km or 0
                         for x, y in zip(path, path[1:])
                         if self.cat.edge(x, y))
                out.append({
                    "from": a, "to": b,
                    "from_name": self.cat.stations[a].name,
                    "to_name": self.cat.stations[b].name,
                    "stations": len(path), "trains": n, "length_km": round(km, 1),
                    "score": round(n * min(1.0, 40.0 / max(1, len(path))), 2),
                })
        out.sort(key=lambda d: -d["score"])
        self._suggest_cache[limit] = out[:limit]
        return self._suggest_cache[limit]

    def build(self, a: str, b: str, via: list[str] | None = None,
              max_stations: int = 400) -> Section:
        t0 = time.time()
        a = (a or "").strip().upper()
        b = (b or "").strip().upper()
        if not a or not b:
            raise CorridorError("both from and to station codes are required")
        if a == b:
            raise CorridorError("from and to must be different stations")
        for c in (a, b):
            if c not in self.cat.stations:
                raise CorridorError(f"unknown station code '{c}'")

        path, how = self.resolve_path(a, b, via)
        notes = [f"path: {how}"]
        if len(path) > max_stations:
            raise CorridorError(
                f"corridor has {len(path)} stations, above the {max_stations} limit")

        blocks = self._blocks(path)
        trains = self._section_trains(path)
        meta = {c: self.cat.stations[c] for c in path if c in self.cat.stations}
        missing_geo = [c for c in path if c in meta and not meta[c].has_geo]
        if missing_geo:
            notes.append(f"{len(missing_geo)} station(s) have no coordinates in DataMeet")
        notes.append(f"{len(trains)} timetabled runs touch this corridor")

        sec = Section(
            id=f"{a}-{b}" + (f"-via-{'-'.join(via)}" if via else ""),
            from_station=a, to_station=b, stations=path, blocks=blocks,
            trains=trains, station_meta=meta,
            built_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            notes=notes,
        )
        log.info("built section %s: %d stations, %d blocks, %d trains in %.2fs",
                 sec.id, len(path), len(blocks), len(trains), time.time() - t0)
        return sec
