"""Precomputed route-template index (network.json).

A compact index over the same nationwide timetable: for every station, the
route templates that pass through it. Resolving A -> B becomes a set
intersection plus a slice, instead of walking every train that calls at both.

Optional. If the file is absent the corridor builder falls back to scanning the
catalog, so nothing depends on it being there.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from ..config import ROOT

log = logging.getLogger(__name__)

DEFAULT_PATH = Path(ROOT) / "network.json"


class NetworkIndex:
    def __init__(self, path: Path = DEFAULT_PATH):
        self.path = Path(path)
        self.loaded = False
        self.stations: set[str] = set()
        self.station_index: dict[str, list[str]] = {}
        self.templates: dict[str, dict[str, Any]] = {}
        self.block_graph: dict[str, list[dict[str, str]]] = {}
        self.stats: dict[str, Any] = {"present": self.path.exists(),
                                      "path": str(self.path)}

    def load(self) -> "NetworkIndex":
        if not self.path.exists():
            log.info("no route-template index at %s; using the catalog scan", self.path)
            return self
        t0 = time.time()
        try:
            doc = json.loads(self.path.read_text())
        except Exception as exc:                       # noqa: BLE001
            log.warning("route-template index unreadable (%s); ignoring", exc)
            self.stats["error"] = str(exc)
            return self
        self.stations = set(doc.get("stations") or ())
        self.station_index = doc.get("station_index") or {}
        self.templates = {t["id"]: t for t in (doc.get("route_templates") or [])}
        self.block_graph = doc.get("block_graph") or {}
        self.loaded = bool(self.templates and self.station_index)
        self.stats.update({
            "loaded": self.loaded,
            "stations": len(self.stations),
            "route_templates": len(self.templates),
            "load_seconds": round(time.time() - t0, 2),
        })
        log.info("route-template index: %s", self.stats)
        return self

    # ------------------------------------------------------------------ #
    def paths_between(self, a: str, b: str, limit: int = 4
                      ) -> list[tuple[list[str], int]]:
        """Contiguous station sequences from a to b, busiest first."""
        if not self.loaded:
            return []
        ta = self.station_index.get(a)
        tb = self.station_index.get(b)
        if not ta or not tb:
            return []
        best: dict[tuple[str, ...], int] = {}
        for tid in set(ta) & set(tb):
            tpl = self.templates.get(tid)
            if not tpl:
                continue
            codes = tpl.get("stations") or []
            try:
                ia, ib = codes.index(a), codes.index(b)
            except ValueError:
                continue
            seg = codes[ia:ib + 1] if ia < ib else list(reversed(codes[ib:ia + 1]))
            if len(seg) < 2 or len(set(seg)) != len(seg):
                continue
            key = tuple(seg)
            best[key] = best.get(key, 0) + int(tpl.get("frequency") or 1)
        return [(list(k), v) for k, v in
                sorted(best.items(), key=lambda kv: -kv[1])[:limit]]

    def neighbours(self, code: str) -> list[str]:
        return [n["station"] for n in self.block_graph.get(code, ())]

    def busiest_stations(self, n: int = 40) -> list[str]:
        if not self.loaded:
            return []
        scored = []
        for code, tids in self.station_index.items():
            freq = sum(int(self.templates[t].get("frequency") or 1)
                       for t in tids if t in self.templates)
            scored.append((freq, code))
        scored.sort(reverse=True)
        return [c for _, c in scored[:n]]
