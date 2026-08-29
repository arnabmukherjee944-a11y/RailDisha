"""Central configuration. No railway data lives here - only paths and tunables."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("RAIL_DATA_DIR", ROOT / "data"))
RAW_DIR = DATA_DIR / "raw" / "datameet"
CACHE_DIR = DATA_DIR / "cache"
OSM_CACHE_DIR = CACHE_DIR / "osm"
DB_PATH = Path(os.environ.get("RAIL_DB", DATA_DIR / "app.db"))

# ---- external sources -------------------------------------------------------
DATAMEET_BASE = os.environ.get(
    "DATAMEET_BASE", "https://raw.githubusercontent.com/datameet/railways/master"
)
DATAMEET_FILES = {
    "stations": "stations.json",
    "trains": "trains.json",
    "schedules": "schedules.json",
}
OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.osm.jp/api/interpreter",
]
OVERPASS_TIMEOUT_S = int(os.environ.get("OVERPASS_TIMEOUT", "180"))

# ---- operational defaults (generic, not section specific) -------------------
DEFAULT_HEADWAY_MIN = 5          # min separation between same-direction trains
DEFAULT_DWELL_MIN = 1            # minimum halt at a scheduled stop
TRACKS_PER_BLOCK = 2             # UP + DN, per problem statement
DEFAULT_PLATFORMS = 2            # when the source has no platform count
SIM_TICK_S = 1.0                 # simulation tick
SIM_DEFAULT_SPEEDUP = 1.0       # real second = 1 simulated minute

# Priority weights: higher = more important to keep on time.
# Keyed by normalised train class, resolved from DataMeet's free-text "type".
PRIORITY_WEIGHTS = {
    "RAJDHANI": 100, "SHATABDI": 100, "VANDE_BHARAT": 100, "DURONTO": 95,
    "GARIB_RATH": 80, "SUPERFAST": 70, "MAIL_EXPRESS": 60, "EXPRESS": 60,
    "PASSENGER": 35, "MEMU": 30, "DEMU": 30, "SUBURBAN": 30,
    "SPECIAL": 40, "FREIGHT": 15, "MAINTENANCE": 5, "OTHER": 40,
}
# Maximum permitted speed in km/h per class. This is a hard physical ceiling:
# no train is ever simulated or planned faster than this, whatever the
# timetable says. DataMeet records passing times to the whole minute, so a
# short block can appear to be run at 300+ km/h; that is rounding, not speed.
CLASS_SPEED_KMPH = {
    "RAJDHANI": 140, "SHATABDI": 150, "VANDE_BHARAT": 160, "DURONTO": 140,
    "GARIB_RATH": 130, "SUPERFAST": 130, "MAIL_EXPRESS": 110, "EXPRESS": 110,
    "PASSENGER": 100, "MEMU": 100, "DEMU": 100, "SUBURBAN": 100,
    "SPECIAL": 110, "FREIGHT": 75, "MAINTENANCE": 50, "OTHER": 110,
}
# Generic sectional speed limit for a block, in the absence of per-block data.
DEFAULT_SECTIONAL_SPEED_KMPH = 130

OPT_TIME_LIMIT_S = float(os.environ.get("OPT_TIME_LIMIT", "12"))
OPT_HORIZON_MIN = int(os.environ.get("OPT_HORIZON_MIN", "300"))
