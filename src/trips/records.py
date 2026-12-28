"""Shared helpers: canonical hashing, timestamps, frontmatter, geo, field access."""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
COUNT_FIELDS = ("beds", "bedrooms", "maxGuests")
EARTH_RADIUS_M = 6_371_008.8

# Extended ISO 8601 only: 2026-12-01T10:00[:00[.ffffff]](Z|±hh:mm)
_ISO_EXTENDED = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})$",
    re.ASCII,
)

PARKING_KINDS = {
    "garage",
    "covered",
    "outdoor",
    "shared-garage",
    "public-lot",
    "street",
    "none",
    "unknown",
}
PARKING_LOCATIONS = {"on-site", "nearby", "off-site"}
PARKING_KEYS = {
    "spaces",
    "kind",
    "location",
    "walkMinutes",
    "cost",
    "included",
    "evCharging",
    "winterAccess",
}


class RecordError(ValueError):
    """A record that does not satisfy the schema."""


def normalize(value: Any) -> Any:
    """Canonical form: NFC-trimmed strings, integral floats as ints, dates as ISO,
    None dropped from mappings. Non-finite numbers are rejected."""
    if isinstance(value, dict):
        return {str(k): normalize(v) for k, v in value.items() if v is not None}
    if isinstance(value, list | tuple):
        return [normalize(v) for v in value]
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value).strip()
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise RecordError(f"non-finite number: {value!r}")
        return int(value) if value.is_integer() else value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, set | frozenset):  # YAML !!set
        items = [normalize(v) for v in value]
        return sorted(items, key=lambda v: json.dumps(v, sort_keys=True, ensure_ascii=False))
    if value is None or isinstance(value, int | str):
        return value
    raise RecordError(f"unsupported value type {type(value).__name__} (e.g. YAML !!binary)")


def canonical_json(value: Any) -> str:
    """Stable JSON of normalize(value): keys sorted, no whitespace."""
    return json.dumps(
        normalize(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def fields_hash(fields: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(fields).encode()).hexdigest()


def content_hash(fields: dict[str, Any], availability: Any = None, prices: Any = None) -> str:
    """Hash of what was observed: normalized fields + availability + prices
    (not seenAt, not the raw payload)."""
    content = {"fields": fields, "availability": availability, "prices": prices}
    return "sha256:" + hashlib.sha256(canonical_json(content).encode()).hexdigest()


def parse_seen_at(value: Any, key: str = "seenAt") -> datetime:
    """Extended ISO 8601 with an explicit offset → aware datetime."""
    hint = f"{key} must be extended ISO 8601 with offset, e.g. 2026-12-01T10:00:00+01:00"
    if not isinstance(value, str) or not _ISO_EXTENDED.match(value):
        raise RecordError(f"{hint}: {value!r}")
    try:
        return datetime.fromisoformat(value)  # rejects month 13, +24:00, ...
    except ValueError as exc:
        raise RecordError(f"{hint}: {value!r} ({exc})") from exc


def to_utc_z(moment: datetime) -> str:
    """Uniform, sortable UTC form: 2026-12-01T09:00:00Z (sub-seconds kept if present)."""
    utc = moment.astimezone(UTC)
    spec = "microseconds" if utc.microsecond else "seconds"
    return utc.replace(tzinfo=None).isoformat(timespec=spec) + "Z"


def normalize_seen_at(value: Any) -> str:
    return to_utc_z(parse_seen_at(value))


def read_frontmatter(path: Path) -> dict[str, Any] | None:
    """YAML frontmatter of a Markdown file; None if it has none.

    Raises RecordError on YAML errors (the caller names the file).
    """
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    try:
        data = yaml.safe_load(text[4:end])
    except yaml.YAMLError as exc:
        raise RecordError(f"invalid YAML frontmatter: {exc}") from exc
    return data if isinstance(data, dict) else None


def _finite_pair(lat: Any, lon: Any) -> tuple[float, float] | None:
    try:
        pair = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    return pair if all(math.isfinite(v) for v in pair) else None


def geo_of(record: dict[str, Any]) -> tuple[float, float] | None:
    """lat/lon from `geo: {lat, lon}` or `coordinates: [lat, lon]`; None if absent/invalid."""
    geo = record.get("geo")
    if isinstance(geo, dict):
        return _finite_pair(geo.get("lat"), geo.get("lon"))
    coords = record.get("coordinates")
    if isinstance(coords, list | tuple) and len(coords) == 2:
        return _finite_pair(*coords)
    return None


def name_of(record: dict[str, Any]) -> str | None:
    for key in ("name", "title", "technicalName"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return unicodedata.normalize("NFC", value).strip()
    return None


def int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def first_present(record: dict[str, Any], *keys: str) -> Any:
    """First key whose value is not None (0 and False count as present)."""
    for key in keys:
        if record.get(key) is not None:
            return record[key]
    return None


def normalize_parking(value: Any) -> dict[str, Any] | None:
    """Structured parking; the boolean shorthand of adapters is accepted.

    true → {spaces: None, kind: unknown}; false → {spaces: 0, kind: none}.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return {"spaces": None, "kind": "unknown"} if value else {"spaces": 0, "kind": "none"}
    if not isinstance(value, dict):
        raise RecordError(f"parking must be a mapping or boolean: {value!r}")
    unknown = set(value) - PARKING_KEYS
    if unknown:
        raise RecordError(f"unknown parking keys: {', '.join(sorted(unknown))}")
    kind = value.get("kind")
    if kind is not None and kind not in PARKING_KINDS:
        raise RecordError(f"parking.kind must be one of {sorted(PARKING_KINDS)}: {kind!r}")
    location = value.get("location")
    if location is not None and location not in PARKING_LOCATIONS:
        raise RecordError(
            f"parking.location must be one of {sorted(PARKING_LOCATIONS)}: {location!r}"
        )
    spaces = value.get("spaces")
    if spaces is not None and (isinstance(spaces, bool) or int_or_none(spaces) is None):
        raise RecordError(f"parking.spaces must be an integer: {spaces!r}")
    return dict(value)


def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))
