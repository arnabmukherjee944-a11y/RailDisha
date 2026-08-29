"""Read-only queries over the nationwide catalog: search, lookup, stats."""
from __future__ import annotations

from typing import Any

from ..data.loader import Catalog
from ..domain.models import Station, Train


def _score(query: str, code: str, name: str) -> int:
    q = query.upper()
    if code == q:
        return 0
    if code.startswith(q):
        return 1
    nu = name.upper()
    if nu.startswith(q):
        return 2
    if q in code:
        return 3
    if q in nu:
        return 4
    # token prefix, e.g. "cst" -> "Chhatrapati Shivaji Terminus"
    if any(tok.startswith(q) for tok in nu.split()):
        return 5
    return 99


class CatalogService:
    def __init__(self, catalog: Catalog):
        self.cat = catalog

    # -- stations ---------------------------------------------------------- #
    def search_stations(self, q: str, limit: int = 20, geo_only: bool = False
                        ) -> list[dict[str, Any]]:
        q = (q or "").strip()
        if not q:
            return []
        hits: list[tuple[int, int, Station]] = []
        for st in self.cat.stations.values():
            if geo_only and not st.has_geo:
                continue
            s = _score(q, st.code, st.name)
            if s < 99:
                # tie-break by traffic so major stations float to the top
                hits.append((s, -len(self.cat.station_trains.get(st.code, ())), st))
        hits.sort(key=lambda h: (h[0], h[1], h[2].code))
        return [self.station_dict(st) for _, _, st in hits[:limit]]

    def station(self, code: str) -> Station | None:
        return self.cat.stations.get((code or "").strip().upper())

    def station_dict(self, st: Station) -> dict[str, Any]:
        d = st.to_dict()
        d["trains"] = len(self.cat.station_trains.get(st.code, ()))
        d["degree"] = self.cat.degree(st.code)
        d["platforms_source"] = "inferred"
        return d

    def station_detail(self, code: str) -> dict[str, Any] | None:
        st = self.station(code)
        if not st:
            return None
        d = self.station_dict(st)
        nums = sorted(self.cat.station_trains.get(st.code, ()))
        d["neighbours"] = [
            {"code": n, "name": self.cat.stations[n].name if n in self.cat.stations else n,
             "length_km": round(self.cat.adjacency[st.code][n].length_km, 2),
             "trains": len(self.cat.adjacency[st.code][n].trains)}
            for n in self.cat.neighbours(st.code)
        ]
        d["neighbours"].sort(key=lambda n: -n["trains"])
        d["train_numbers"] = nums[:400]
        return d

    # -- trains ------------------------------------------------------------ #
    def search_trains(self, q: str, limit: int = 20) -> list[dict[str, Any]]:
        q = (q or "").strip().upper()
        if not q:
            return []
        hits: list[tuple[int, Train]] = []
        for t in self.cat.trains.values():
            if t.number == q:
                s = 0
            elif t.number.startswith(q):
                s = 1
            elif t.name.upper().startswith(q):
                s = 2
            elif q in t.name.upper():
                s = 3
            else:
                continue
            hits.append((s, t))
        hits.sort(key=lambda h: (h[0], -h[1].priority, h[1].number))
        return [t.summary() for _, t in hits[:limit]]

    def train(self, number: str) -> Train | None:
        return self.cat.trains.get((number or "").strip())

    def train_detail(self, number: str) -> dict[str, Any] | None:
        t = self.train(number)
        if not t:
            return None
        d = t.to_dict()
        for s in d["schedule"]:
            st = self.cat.stations.get(s["station"])
            s["station_name"] = st.name if st else s["station"]
            s["lat"] = st.lat if st else None
            s["lon"] = st.lon if st else None
        return d

    def trains_at(self, code: str) -> list[dict[str, Any]]:
        code = (code or "").strip().upper()
        out = [self.cat.trains[n].summary()
               for n in self.cat.station_trains.get(code, ()) if n in self.cat.trains]
        out.sort(key=lambda t: (-t["priority"], t["number"]))
        return out

    def stats(self) -> dict[str, Any]:
        return self.cat.to_stats()
