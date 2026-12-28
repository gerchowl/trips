"""Points of interest per destination: lift stations, funicular stations, navette and bus stops.

Source: one OpenStreetMap Overpass query over the destination's `bbox`, cached as raw JSON
next to the normalized `pois.yml`. Entries marked `manual: true` in `pois.yml` are kept as
they are on every rebuild.

Data © OpenStreetMap contributors, ODbL.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from .records import RecordError, haversine_m, read_frontmatter

OVERPASS_URL = "https://overpass-api.de/api/interpreter"
USER_AGENT = "trips (personal, on-demand; https://github.com/gerchowl/trips)"
KINDS = (
    "lift-station",
    "beginner-lift",
    "funicular-station",
    "navette-stop",
    "bus-stop",
    "rail-station",
)
# Stations served only by these count as beginner lifts, not as the way onto the mountain.
BEGINNER_LIFT_TYPES = {"magic_carpet", "rope_tow", "zip_line"}
# A bus stop run by a tourist office is a local shuttle ("navette"), not a regional line.
_TOURIST_OFFICE = re.compile(r"touris|verkehrsverein|office du tourisme", re.IGNORECASE)
MERGE_RADIUS_M = 25.0
NAME_FROM_LINE_RADIUS_M = 500.0
POIS_FILE = "pois.yml"
POIS_DIR = "pois"


@dataclass
class DestinationConfig:
    """What `pois` reads from the destination README frontmatter."""

    path: Path
    bbox: tuple[float, float, float, float] | None  # south, west, north, east
    navette_operators: list[str] = field(default_factory=list)
    funicular_operators: list[str] = field(default_factory=list)


def load_destination(dest: Path) -> DestinationConfig:
    readme = dest / "README.md"
    meta = read_frontmatter(readme) if readme.exists() else None
    meta = meta or {}
    bbox = meta.get("bbox")
    parsed: tuple[float, float, float, float] | None = None
    if bbox is not None:
        if not (isinstance(bbox, list) and len(bbox) == 4):
            raise RecordError(f"{readme}: bbox must be [south, west, north, east]: {bbox!r}")
        s, w, n, e = (float(v) for v in bbox)
        if not (s < n and w < e):
            raise RecordError(f"{readme}: bbox must be [south, west, north, east]: {bbox!r}")
        parsed = (s, w, n, e)
    return DestinationConfig(
        path=dest,
        bbox=parsed,
        navette_operators=[str(v) for v in meta.get("navetteOperators") or []],
        funicular_operators=[str(v) for v in meta.get("funicularOperators") or []],
    )


def overpass_query(bbox: tuple[float, float, float, float]) -> str:
    s, w, n, e = bbox
    b = f"({s},{w},{n},{e})"
    return f"""[out:json][timeout:60];
(
  node["highway"="bus_stop"]{b};
  node["public_transport"="platform"]["bus"="yes"]{b};
  node["aerialway"="station"]{b};
  way["aerialway"="station"]{b};
  node["railway"~"^(station|halt)$"]{b};
  way["aerialway"]{b};
  way["railway"="funicular"]{b};
);
out geom;"""


def overpass(query: str, url: str = OVERPASS_URL, timeout: float = 90) -> dict[str, Any]:
    """POST one Overpass query. On demand only; callers cache the result."""
    body = urllib.parse.urlencode({"data": query}).encode()
    req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https URL
        data = json.load(resp)
    if not isinstance(data, dict) or "elements" not in data:
        raise RecordError("unexpected Overpass response (no 'elements')")
    return data


def _is_line(tags: dict[str, Any]) -> bool:
    """A lift or funicular line (not a station building)."""
    return tags.get("aerialway") not in (None, "station") or tags.get("railway") == "funicular"


def _center(element: dict[str, Any]) -> tuple[float, float] | None:
    if "lat" in element and "lon" in element:
        return float(element["lat"]), float(element["lon"])
    center = element.get("center")
    if isinstance(center, dict):
        return float(center["lat"]), float(center["lon"])
    geometry = element.get("geometry")
    if isinstance(geometry, list) and geometry:
        lats = [float(p["lat"]) for p in geometry]
        lons = [float(p["lon"]) for p in geometry]
        return sum(lats) / len(lats), sum(lons) / len(lons)
    return None


def _endpoints(element: dict[str, Any]) -> list[tuple[float, float]]:
    geometry = element.get("geometry")
    if isinstance(geometry, list) and len(geometry) >= 2:
        first, last = geometry[0], geometry[-1]
        return [
            (float(first["lat"]), float(first["lon"])),
            (float(last["lat"]), float(last["lon"])),
        ]
    return []


def _matches(operator: str | None, names: list[str]) -> bool:
    return bool(operator) and any(operator.casefold() == n.casefold() for n in names)


def classify(element: dict[str, Any], config: DestinationConfig) -> str | None:
    """Kind of a point element, or None if it is not a POI we keep."""
    tags = element.get("tags") or {}
    operator = tags.get("operator")
    if tags.get("aerialway") == "station":
        return "lift-station"
    if tags.get("railway") in ("station", "halt"):
        if tags.get("station") == "funicular" or _matches(operator, config.funicular_operators):
            return "funicular-station"
        return "rail-station"
    is_bus = tags.get("highway") == "bus_stop" or (
        tags.get("public_transport") == "platform" and tags.get("bus") == "yes"
    )
    if is_bus:
        if _matches(operator, config.navette_operators) or (
            operator and _TOURIST_OFFICE.search(operator)
        ):
            return "navette-stop"
        return "bus-stop"
    return None


def normalize(overpass_json: dict[str, Any], config: DestinationConfig) -> list[dict[str, Any]]:
    """Overpass elements → POI records, deterministic order, near-duplicates merged."""
    elements = overpass_json.get("elements") or []
    lines = [e for e in elements if e.get("type") == "way" and _is_line(e.get("tags") or {})]
    pois: list[dict[str, Any]] = []
    for element in sorted(elements, key=lambda e: (e.get("type", ""), e.get("id", 0))):
        kind = classify(element, config)
        if kind is None:
            continue
        where = _center(element)
        if where is None:
            continue
        tags = element.get("tags") or {}
        poi: dict[str, Any] = {
            "kind": kind,
            "name": tags.get("name") or tags.get("uic_name"),
            "operator": tags.get("operator"),
            "geo": {"lat": round(where[0], 7), "lon": round(where[1], 7)},
            "osmId": f"{element.get('type', 'node')}/{element.get('id')}",
        }
        if tags.get("ele"):
            try:
                poi["ele"] = float(tags["ele"])
            except ValueError:
                pass
        if kind in ("lift-station", "funicular-station"):
            served = _lines_at(where, lines)
            poi["lines"] = sorted({name for name, _ in served})
            types = {kind_ for _, kind_ in served}
            if kind == "lift-station" and types and types <= BEGINNER_LIFT_TYPES:
                poi["kind"] = "beginner-lift"
            if not poi["name"]:
                poi["name"] = _name_from_lines(where, lines)
        pois.append({k: v for k, v in poi.items() if v not in (None, [])})
    return _merge_close(pois)


def _lines_at(where: tuple[float, float], lines: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """(name, type) of lift/funicular lines that start or end within 60 m of a station.

    Needs line geometry (live `out geom`); a cached pull with centers only yields none.
    """
    served = []
    for line in lines:
        tags = line.get("tags") or {}
        name = tags.get("name") or tags.get("ref")
        if name and any(haversine_m(where, p) <= 60.0 for p in _endpoints(line)):
            served.append((name, tags.get("aerialway") or tags.get("railway") or "unknown"))
    return sorted(set(served))


def _name_from_lines(where: tuple[float, float], lines: list[dict[str, Any]]) -> str | None:
    best: tuple[float, str] | None = None
    for line in lines:
        name = (line.get("tags") or {}).get("name")
        points = _endpoints(line) or ([c] if (c := _center(line)) else [])
        for p in points:
            d = haversine_m(where, p)
            if name and d <= NAME_FROM_LINE_RADIUS_M and (best is None or d < best[0]):
                best = (d, name)
    return f"near {best[1]}" if best else None


def _merge_close(pois: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Same kind within MERGE_RADIUS_M → one POI (keeps the named one, unions lines)."""
    kept: list[dict[str, Any]] = []
    for poi in pois:
        here = (poi["geo"]["lat"], poi["geo"]["lon"])
        twin = next(
            (
                k
                for k in kept
                if k["kind"] == poi["kind"]
                and haversine_m(here, (k["geo"]["lat"], k["geo"]["lon"])) <= MERGE_RADIUS_M
            ),
            None,
        )
        if twin is None:
            kept.append(poi)
            continue
        if not twin.get("name") and poi.get("name"):
            twin["name"] = poi["name"]
        if poi.get("lines"):
            twin["lines"] = sorted(set(twin.get("lines", [])) | set(poi["lines"]))
        twin.setdefault("alsoOsmIds", []).append(poi["osmId"])
    return kept


def pois_path(dest: Path) -> Path:
    return dest / POIS_DIR / POIS_FILE


def load_pois(dest: Path) -> list[dict[str, Any]]:
    path = pois_path(dest)
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    items = data.get("pois") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise RecordError(f"{path}: expected a top-level 'pois:' list")
    for item in items:
        if not isinstance(item, dict) or item.get("kind") not in KINDS:
            raise RecordError(f"{path}: invalid POI {item!r}")
    return items


def merge_manual(generated: list[dict[str, Any]], existing: list[dict[str, Any]]) -> list[dict]:
    """Generated POIs, plus every existing `manual: true` entry unchanged.

    A manual entry with the same osmId replaces the generated one (manual corrections win).
    """
    manual = [p for p in existing if p.get("manual") is True]
    overridden = {p.get("osmId") for p in manual if p.get("osmId")}
    return [p for p in generated if p["osmId"] not in overridden] + manual


def write_pois(dest: Path, pois: list[dict[str, Any]], source: str) -> Path:
    path = pois_path(dest)
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# Generated by `trips pois fetch`; entries with `manual: true` are kept on rebuild.\n"
        f"# Source: {source}. Data © OpenStreetMap contributors, ODbL.\n"
    )
    body = yaml.safe_dump(
        {"pois": pois}, sort_keys=False, allow_unicode=True, default_flow_style=None
    )
    path.write_text(header + body, encoding="utf-8")
    return path


def fetch(
    dest: Path,
    from_file: Path | None = None,
    *,
    today: date | None = None,
    fetcher=overpass,
) -> tuple[Path, int, int]:
    """Build pois.yml from a cached Overpass file or one live query.

    Returns (pois.yml path, generated count, manual count).
    """
    config = load_destination(dest)
    if from_file is not None:
        raw = json.loads(from_file.read_text(encoding="utf-8"))
        source = from_file.name
    else:
        if config.bbox is None:
            raise RecordError(f"{dest / 'README.md'}: add `bbox: [south, west, north, east]`")
        raw = fetcher(overpass_query(config.bbox))
        stamp = (today or date.today()).isoformat()
        cache = dest / POIS_DIR / f"overpass-pois-{stamp}.json"
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(raw, ensure_ascii=False, indent=1), encoding="utf-8")
        source = cache.name
    generated = normalize(raw, config)
    merged = merge_manual(generated, load_pois(dest))
    path = write_pois(dest, merged, source)
    manual = sum(1 for p in merged if p.get("manual") is True)
    return path, len(merged) - manual, manual
