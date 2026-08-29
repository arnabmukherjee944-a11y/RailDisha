"""Normalised domain models.

These are the ONLY shapes the services, the API and the optimizer see. Raw
DataMeet / OSM structures never escape the data layer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

# --------------------------------------------------------------------------- #
# Static railway (derived from DataMeet + OSM, never mutated at runtime)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Station:
    code: str
    name: str
    lat: Optional[float] = None
    lon: Optional[float] = None
    state: Optional[str] = None
    zone: Optional[str] = None
    address: Optional[str] = None
    platforms: int = 0          # inferred, see catalog.infer_platforms

    @property
    def has_geo(self) -> bool:
        return self.lat is not None and self.lon is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code, "name": self.name, "lat": self.lat, "lon": self.lon,
            "state": self.state, "zone": self.zone, "address": self.address,
            "platforms": self.platforms,
        }


@dataclass
class Stop:
    """One scheduled call of a train at a station."""
    station: str
    arrival_min: Optional[int]     # minutes from 00:00 of day 1 (None = origin)
    departure_min: Optional[int]   # None = terminus
    day: int = 1
    seq: int = 0
    halt: bool = False        # True = commercial stop, False = runs through
    interpolated: bool = False  # time reconstructed from neighbours, not sourced

    @property
    def dwell_min(self) -> int:
        if self.arrival_min is None or self.departure_min is None:
            return 0
        return max(0, self.departure_min - self.arrival_min)

    def to_dict(self) -> dict[str, Any]:
        return {
            "station": self.station, "seq": self.seq, "day": self.day,
            "arrival_min": self.arrival_min, "departure_min": self.departure_min,
            "halt": self.halt, "dwell_min": self.dwell_min,
            "interpolated": self.interpolated,
        }


@dataclass
class Train:
    number: str
    name: str
    raw_type: str
    train_class: str               # normalised class -> PRIORITY_WEIGHTS key
    priority: int
    stops: list[Stop] = field(default_factory=list)
    from_station: str = ""
    to_station: str = ""
    distance_km: Optional[float] = None
    zone: Optional[str] = None
    synthetic: bool = False        # True for what-if / controller-inserted trains

    @property
    def station_codes(self) -> list[str]:
        return [s.station for s in self.stops]

    def summary(self) -> dict[str, Any]:
        return {
            "number": self.number, "name": self.name, "type": self.raw_type,
            "class": self.train_class, "priority": self.priority,
            "from": self.from_station, "to": self.to_station,
            "distance_km": self.distance_km, "zone": self.zone,
            "stops": len(self.stops), "synthetic": self.synthetic,
        }

    def to_dict(self) -> dict[str, Any]:
        d = self.summary()
        d["schedule"] = [s.to_dict() for s in self.stops]
        return d


# --------------------------------------------------------------------------- #
# Section (built on demand for any A -> B the controller picks)
# --------------------------------------------------------------------------- #


@dataclass
class Block:
    """A station-to-station block. Two running lines: UP and DN."""
    id: str
    index: int                  # position along the corridor, 0-based
    from_station: str
    to_station: str
    length_km: float
    tracks: int = 2
    geometry: list[list[float]] = field(default_factory=list)  # [[lat,lon], ...]
    geometry_source: str = "none"   # "osm" | "straight" | "none"
    headway_min: int = 5
    max_speed_kmph: int = 110
    closed: bool = False            # set by a block-closure disruption
    speed_limit_kmph: Optional[int] = None   # set by a TSR
    length_reliable: bool = True    # False when a station lacks coordinates
    nominal_run_min: Optional[int] = None    # median observed run, from the timetable

    def run_min_at(self, kmph: int, floor: int = 1) -> int:
        """Technical run time at a given speed.

        When the block has no trustworthy length - one of its stations is not
        geocoded in DataMeet - distance-based maths would make a 30 km/h speed
        restriction cost almost nothing, so scale the timetable's own median
        run time by the slow-down ratio instead.
        """
        import math as _m
        if self.length_reliable and self.length_km > 0.2:
            return max(floor, _m.ceil(60.0 * self.length_km / max(5, kmph)))
        base = self.nominal_run_min or floor
        return max(floor, _m.ceil(base * self.max_speed_kmph / max(5, kmph)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "index": self.index,
            "from": self.from_station, "to": self.to_station,
            "length_km": round(self.length_km, 3), "tracks": self.tracks,
            "headway_min": self.headway_min, "max_speed_kmph": self.max_speed_kmph,
            "closed": self.closed, "speed_limit_kmph": self.speed_limit_kmph,
            "length_reliable": self.length_reliable,
            "nominal_run_min": self.nominal_run_min,
            "geometry_source": self.geometry_source,
            "geometry_points": len(self.geometry),
        }


@dataclass
class SectionTrain:
    """A train's run over the selected corridor (its slice of the timetable)."""
    train_number: str
    name: str
    train_class: str
    priority: int
    direction: str                 # "UP" (index increasing) | "DN"
    entry_station: str
    exit_station: str
    entry_index: int               # corridor index of first corridor stop
    exit_index: int
    stops: list[Stop]              # corridor-restricted, in travel order
    halts: set[str] = field(default_factory=set)
    scheduled_entry_min: int = 0
    scheduled_exit_min: int = 0
    synthetic: bool = False

    @property
    def block_indices(self) -> list[int]:
        """Corridor block indices traversed, in travel order."""
        lo, hi = min(self.entry_index, self.exit_index), max(self.entry_index, self.exit_index)
        idx = list(range(lo, hi))
        return idx if self.direction == "UP" else list(reversed(idx))

    def to_dict(self) -> dict[str, Any]:
        return {
            "train_number": self.train_number, "name": self.name,
            "class": self.train_class, "priority": self.priority,
            "direction": self.direction,
            "entry_station": self.entry_station, "exit_station": self.exit_station,
            "scheduled_entry_min": self.scheduled_entry_min,
            "scheduled_exit_min": self.scheduled_exit_min,
            "halts": sorted(self.halts), "synthetic": self.synthetic,
            "stops": [s.to_dict() for s in self.stops],
        }


@dataclass
class Section:
    id: str
    from_station: str
    to_station: str
    stations: list[str]                       # ordered corridor
    blocks: list[Block]
    trains: list[SectionTrain] = field(default_factory=list)
    station_meta: dict[str, Station] = field(default_factory=dict)
    built_at: str = ""
    notes: list[str] = field(default_factory=list)

    def index_of(self, code: str) -> int:
        return self.stations.index(code)

    @property
    def length_km(self) -> float:
        return sum(b.length_km for b in self.blocks)

    def to_dict(self, include_geometry: bool = False) -> dict[str, Any]:
        d = {
            "id": self.id, "from": self.from_station, "to": self.to_station,
            "stations": [self.station_meta[c].to_dict() for c in self.stations
                         if c in self.station_meta],
            "station_codes": self.stations,
            "blocks": [b.to_dict() for b in self.blocks],
            "length_km": round(self.length_km, 2),
            "train_count": len(self.trains),
            "built_at": self.built_at, "notes": self.notes,
        }
        if include_geometry:
            d["geometry"] = [
                {"block": b.id, "source": b.geometry_source, "coords": b.geometry}
                for b in self.blocks
            ]
        return d
