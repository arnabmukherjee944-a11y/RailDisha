"""Precomputed track geometry (geometry.json).

One polyline per station-to-station block, built offline by
`tools/build_geometry.py` from a single national OSM rail graph. At runtime
attaching geometry to a section is a dictionary lookup per block - no Overpass
call, no routing, no graph in memory.

Optional. If the file is absent the geometry service falls back to querying
Overpass live, exactly as before.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from ..config import ROOT

log = logging.getLogger(__name__)

DEFAULT_PATH = Path(ROOT) / "geometry.json"


class GeometryStore:
    def __init__(self, path: Path = DEFAULT_PATH):
        self.path = Path(path)
        self.loaded = False
        self.blocks: dict[str, dict[str, Any]] = {}
        self.stats: dict[str, Any] = {"present": self.path.exists(),
                                      "path": str(self.path)}

    def load(self) -> "GeometryStore":
        if not self.path.exists():
            log.info("no stored geometry at %s; will query Overpass live",
                     self.path)
            return self
        t0 = time.time()
        try:
            doc = json.loads(self.path.read_text())
        except Exception as exc:                          # noqa: BLE001
            log.warning("stored geometry unreadable (%s); ignoring", exc)
            self.stats["error"] = str(exc)
            return self
        self.blocks = doc.get("blocks") or {}
        self.loaded = bool(self.blocks)
        self.stats.update({"loaded": self.loaded,
                           "built_at": doc.get("built_at"),
                           "load_seconds": round(time.time() - t0, 2),
                           **(doc.get("stats") or {})})
        log.info("stored geometry: %s", self.stats)
        return self

    def get(self, a: str, b: str) -> tuple[list[list[float]], str, float] | None:
        """Polyline running a -> b, its provenance and its length in km."""
        rec = self.blocks.get(f"{a}-{b}")
        if rec is not None:
            return list(rec["c"]), rec["s"], float(rec["km"])
        rec = self.blocks.get(f"{b}-{a}")
        if rec is not None:
            return list(reversed(rec["c"])), rec["s"], float(rec["km"])
        return None

    def coverage(self, block_ids: list[tuple[str, str]]) -> float:
        if not block_ids:
            return 0.0
        have = sum(1 for a, b in block_ids if self.get(a, b))
        return have / len(block_ids)
