"""Shared helpers: canonical hashing, frontmatter, geo distance, field access."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
COUNT_FIELDS = ("beds", "bedrooms", "maxGuests")
EARTH_RADIUS_M = 6_371_008.8


class RecordError(ValueError):
    """A record that does not satisfy the schema."""


def _drop_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _drop_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_drop_none(v) for v in value]
    if isinstance(value, str):
        return value.strip()
    return value


def canonical_json(value: Any) -> str:
    """Stable JSON: None dropped, strings stripped, keys sorted, no whitespace."""
    return json.dumps(_drop_none(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def fields_hash(fields: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(fields).encode()).hexdigest()


def parse_datetime_with_offset(value: Any, key: str) -> datetime:
    if not isinstance(value, str):
        raise RecordError(f"{key} must be an ISO 8601 string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise RecordError(f"{key} is not ISO 8601: {value!r}") from exc
    if parsed.tzinfo is None:
        raise RecordError(f"{key} needs an explicit UTC offset: {value!r}")
    return parsed


def read_frontmatter(path: Path) -> dict[str, Any] | None:
    """YAML frontmatter of a Markdown file, or None if it has none."""
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end == -1:
        return None
    data = yaml.safe_load(text[4:end])
    return data if isinstance(data, dict) else None


def geo_of(record: dict[str, Any]) -> tuple[float, float] | None:
    """lat/lon from `geo: {lat, lon}` or `coordinates: [lat, lon]`."""
    geo = record.get("geo")
    if isinstance(geo, dict) and geo.get("lat") is not None and geo.get("lon") is not None:
        return float(geo["lat"]), float(geo["lon"])
    coords = record.get("coordinates")
    if isinstance(coords, list | tuple) and len(coords) == 2 and None not in coords:
        return float(coords[0]), float(coords[1])
    return None


def name_of(record: dict[str, Any]) -> str | None:
    for key in ("name", "title", "technicalName"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))
