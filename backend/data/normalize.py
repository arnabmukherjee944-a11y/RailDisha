"""Raw-value normalisation: times, train classes, station codes, geometry math."""
from __future__ import annotations

import math
import re
from typing import Optional

from ..config import PRIORITY_WEIGHTS, CLASS_SPEED_KMPH

_NULLS = {"", "none", "null", "na", "n/a", "-", "--"}

# Ordered: first match wins, so more specific patterns come first.
_CLASS_PATTERNS: list[tuple[str, str]] = [
    (r"VANDE|VB\b", "VANDE_BHARAT"),
    (r"RAJ\b|RAJDHANI", "RAJDHANI"),
    (r"SHTB|SHATABDI|JANSHATABDI|JAN SHATABDI", "SHATABDI"),
    (r"DRNT|DURONTO", "DURONTO"),
    (r"GRIB|GARIB", "GARIB_RATH"),
    (r"SF\b|SUF|SUPERFAST|SUPER FAST", "SUPERFAST"),
    (r"MEMU", "MEMU"),
    (r"DEMU", "DEMU"),
    (r"MMTS|SUBURBAN|LOCAL", "SUBURBAN"),
    (r"PASS|PSNGR|PASSENGER", "PASSENGER"),
    (r"FREIGHT|GOODS|CONTAINER|BOXN", "FREIGHT"),
    (r"BLOCK|MAINT|ENGG", "MAINTENANCE"),
    (r"SPL|SPEC", "SPECIAL"),
    (r"MAIL|EXP", "MAIL_EXPRESS"),
]


def is_null(v) -> bool:
    return v is None or (isinstance(v, str) and v.strip().lower() in _NULLS)


def parse_hhmmss(v) -> Optional[int]:
    """'HH:MM:SS' / 'HH:MM' -> minutes past midnight. Junk -> None."""
    if is_null(v):
        return None
    s = str(v).strip()
    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", s)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return None
    return h * 60 + mi


def fmt_min(total: Optional[int]) -> Optional[str]:
    """Absolute minutes -> 'HH:MM' (day wraps handled by caller)."""
    if total is None:
        return None
    total = int(total) % (24 * 60)
    return f"{total // 60:02d}:{total % 60:02d}"


def fmt_min_day(total: Optional[int]) -> Optional[str]:
    if total is None:
        return None
    d, rem = divmod(int(total), 24 * 60)
    return f"D{d + 1} {rem // 60:02d}:{rem % 60:02d}"


def normalise_code(code) -> Optional[str]:
    """DataMeet has placeholder codes like 'XX-BECE' / 'YY-BPLC'; drop them."""
    if is_null(code):
        return None
    c = str(code).strip().upper()
    if not c or c.startswith(("XX-", "YY-", "ZZ-")):
        return None
    if not re.match(r"^[A-Z0-9/\.\- ]{1,12}$", c):
        return None
    return c


def normalise_name(name) -> str:
    if is_null(name):
        return ""
    s = " ".join(str(name).split())
    # Source mixes ALL CAPS and Title Case; present consistently.
    if s.isupper():
        s = s.title()
    return (s.replace(" Jn", " Jn").replace(" Jn.", " Jn"))


def classify_train(raw_type, name: str = "", number: str = "") -> str:
    hay = f"{raw_type or ''} {name or ''}".upper()
    for pattern, cls in _CLASS_PATTERNS:
        if re.search(pattern, hay):
            return cls
    return "OTHER"


def priority_of(train_class: str) -> int:
    return PRIORITY_WEIGHTS.get(train_class, PRIORITY_WEIGHTS["OTHER"])


def speed_of(train_class: str) -> int:
    return CLASS_SPEED_KMPH.get(train_class, CLASS_SPEED_KMPH["OTHER"])


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    if None in (lat1, lon1, lat2, lon2):
        return 0.0
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def polyline_km(coords: list[list[float]]) -> float:
    return sum(
        haversine_km(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
        for i in range(len(coords) - 1)
    )
