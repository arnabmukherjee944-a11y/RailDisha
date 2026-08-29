"""External data sources.

Two sources, both external and both the source of truth for what they own:

  * DataMeetSource - nationwide stations / trains / schedules (CC0).
  * OverpassSource - OpenStreetMap railway track geometry.

Nothing in this module knows about sections, corridors or simulation. Adding a
future live feed means adding a sibling class here and registering it in the
loader; no other layer changes.
"""
from __future__ import annotations

import json
import hashlib
import logging
import ssl
import time
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

from ..config import (
    RAW_DIR, OSM_CACHE_DIR, DATAMEET_BASE, DATAMEET_FILES,
    OVERPASS_ENDPOINTS, OVERPASS_TIMEOUT_S,
)

log = logging.getLogger(__name__)


def _ssl_context() -> ssl.SSLContext:
    """Some Python installs (notably python.org macOS builds) ship without a
    usable trust store; fall back to certifi when the system store is empty."""
    ctx = ssl.create_default_context()
    if not ctx.get_ca_certs():
        try:
            import certifi
            ctx.load_verify_locations(certifi.where())
        except Exception:  # noqa: BLE001
            log.warning("no CA trust store available for HTTPS")
    return ctx


_SSL = _ssl_context()


def _get(url: str, timeout: int, data: bytes | None = None) -> bytes:
    req = urllib.request.Request(
        url, data=data,
        headers={"User-Agent": "rail-dss/1.0 (section controller decision support)"},
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as resp:
        return resp.read()


class DataMeetSource:
    """Fetches and caches the DataMeet Indian Railways dataset on disk."""

    def __init__(self, raw_dir: Path = RAW_DIR):
        self.raw_dir = raw_dir
        self.raw_dir.mkdir(parents=True, exist_ok=True)

    def path(self, key: str) -> Path:
        return self.raw_dir / DATAMEET_FILES[key]

    def available(self) -> dict[str, bool]:
        return {k: self.path(k).exists() for k in DATAMEET_FILES}

    def ensure(self, key: str, force: bool = False) -> Path:
        p = self.path(key)
        if p.exists() and not force:
            return p
        url = f"{DATAMEET_BASE}/{DATAMEET_FILES[key]}"
        log.info("downloading %s -> %s", url, p)
        tmp = p.with_suffix(".part")
        tmp.write_bytes(_get(url, timeout=900))
        tmp.replace(p)
        return p

    def ensure_all(self, force: bool = False) -> dict[str, Path]:
        return {k: self.ensure(k, force) for k in DATAMEET_FILES}

    def load(self, key: str) -> Any:
        with self.ensure(key).open() as fh:
            return json.load(fh)

    def provenance(self) -> dict[str, Any]:
        out = {}
        for k in DATAMEET_FILES:
            p = self.path(k)
            out[k] = {
                "file": p.name,
                "present": p.exists(),
                "bytes": p.stat().st_size if p.exists() else 0,
                "url": f"{DATAMEET_BASE}/{DATAMEET_FILES[k]}",
            }
        return out


class OverpassSource:
    """OSM railway geometry via Overpass, cached per query on disk."""

    def __init__(self, cache_dir: Path = OSM_CACHE_DIR):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.last_error: str | None = None

    @staticmethod
    def bbox_query(south: float, west: float, north: float, east: float) -> str:
        return f"""
[out:json][timeout:{OVERPASS_TIMEOUT_S}];
(
  way["railway"~"^(rail|light_rail)$"]
     ["service"!~"^(yard|siding|spur|crossover)$"]
     ({south:.5f},{west:.5f},{north:.5f},{east:.5f});
);
(._;>;);
out body;
""".strip()

    def _key(self, query: str) -> Path:
        h = hashlib.sha1(query.encode()).hexdigest()[:20]
        return self.cache_dir / f"overpass_{h}.json"

    def fetch(self, query: str, use_cache: bool = True, attempts: int = 3
              ) -> dict | None:
        """Cached Overpass call. Rotates endpoints and backs off on 429/5xx."""
        cache = self._key(query)
        if use_cache and cache.exists():
            try:
                return json.loads(cache.read_text())
            except json.JSONDecodeError:
                cache.unlink(missing_ok=True)
        payload = urllib.parse.urlencode({"data": query}).encode()
        for attempt in range(attempts):
            for ep in OVERPASS_ENDPOINTS:
                try:
                    raw = _get(ep, timeout=OVERPASS_TIMEOUT_S + 30, data=payload)
                    doc = json.loads(raw)
                    cache.write_text(json.dumps(doc))
                    self.last_error = None
                    return doc
                except Exception as exc:  # noqa: BLE001 - try the next mirror
                    self.last_error = f"{ep}: {exc}"
                    log.warning("overpass attempt %d failed: %s", attempt + 1,
                                self.last_error)
            if attempt < attempts - 1:
                time.sleep(min(45.0, 4.0 * (attempt + 1) ** 2))
        return None
