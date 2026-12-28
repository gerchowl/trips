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
    "lift-top",
    "navette-stop",
    "bus-stop",
    "rail-station",
)
# Kinds where you can board from the village; `lift-top` (top and middle stations) is kept
# for the map but never chosen as the nearest lift.
BOARDING_KINDS = {"lift-station", "beginner-lift", "funicular-station"}
# Stations whose boarding lines are only these count as beginner lifts.
BEGINNER_LIFT_TYPES = {"magic_carpet", "rope_tow"}
# Not a way onto the mountain at all.
IGNORED_LINE_TYPES = {"zip_line", "goods"}
# A bus stop run by a tourist office is a local shuttle ("navette"), not a regional line.
_TOURIST_OFFICE = re.compile(r"touris|verkehrsverein|office du tourisme", re.IGNORECASE)
_NAVETTE_NAME = re.compile(r"navette|shuttle|ski.?bus", re.IGNORECASE)
MERGE_RADIUS_M = 25.0  # any two POIs of the same kind this close are one
SHARED_LINE_MERGE_M = 80.0  # stations at the same end of the same line
LINE_END_RADIUS_M = 60.0  # a station "serves" a line whose end is this close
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
    # Override: the only lift/funicular boarding points `walk` uses (names, osm ids, or
    # {name, geo: {lat, lon}} mappings). Empty = automatic station detection.
    boarding_points: list[Any] = field(default_factory=list)
    # Rough navette timing for `toLift`: wait = headway / 2, plus the ride.
    navette_headway_min: float = 15.0
    navette_ride_min: float = 5.0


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
        boarding_points=_boarding_points(meta.get("boardingPoints"), readme),
        **_navette_timing(meta.get("navette"), readme),
    )


def _navette_timing(value: Any, readme: Path) -> dict[str, float]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise RecordError(f"{readme}: navette must be {{headwayMinutes, rideMinutes}}")
    out = {}
    for key, attr in (
        ("headwayMinutes", "navette_headway_min"),
        ("rideMinutes", "navette_ride_min"),
    ):
        if key in value:
            number = _float(value[key])
            if number is None or number < 0:
                raise RecordError(f"{readme}: navette.{key} must be a number >= 0")
            out[attr] = number
    return out


def _boarding_points(value: Any, readme: Path) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise RecordError(f"{readme}: boardingPoints must be a list")
    for item in value:
        if isinstance(item, str) and item.strip():
            continue
        if isinstance(item, dict) and (item.get("name") or item.get("osmId")):
            geo = item.get("geo")
            if geo is not None and not (
                isinstance(geo, dict)
                and _float(geo.get("lat")) is not None
                and _float(geo.get("lon")) is not None
            ):
                raise RecordError(f"{readme}: boardingPoints geo needs lat and lon: {item!r}")
            continue
        raise RecordError(
            f"{readme}: boardingPoints entries are a POI name / osm id or "
            f"{{name, geo: {{lat, lon}}}}: {item!r}"
        )
    return value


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
  relation["route"="bus"]{b};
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


def _line_type(tags: dict[str, Any]) -> str:
    return tags.get("aerialway") or tags.get("railway") or "unknown"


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
    """[first, last] node of a way drawn with geometry (lifts are drawn uphill)."""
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


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _navette_stop_ids(elements: list[dict[str, Any]], config: DestinationConfig) -> set[int]:
    """Stop nodes that belong to a bus route relation run by a navette operator."""
    ids: set[int] = set()
    for rel in elements:
        if rel.get("type") != "relation":
            continue
        tags = rel.get("tags") or {}
        operator = tags.get("operator")
        name = " ".join(str(tags.get(k, "")) for k in ("name", "ref", "network"))
        if not (
            _matches(operator, config.navette_operators)
            or (operator and _TOURIST_OFFICE.search(operator))
            or _NAVETTE_NAME.search(name)
        ):
            continue
        for member in rel.get("members") or []:
            if member.get("type") == "node" and "ref" in member:
                ids.add(int(member["ref"]))
    return ids


def classify(
    element: dict[str, Any], config: DestinationConfig, navette_ids: set[int] | None = None
) -> str | None:
    """Base kind of a point element, or None if it is not a POI we keep.

    Stations come out as `lift-station` / `funicular-station` here; `normalize` then
    decides from their lines whether they are boarding points or tops.
    """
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
        if (
            _matches(operator, config.navette_operators)
            or (operator and _TOURIST_OFFICE.search(operator))
            or _NAVETTE_NAME.search(str(tags.get("name", "")))
            or (element.get("type") == "node" and element.get("id") in (navette_ids or set()))
        ):
            return "navette-stop"
        return "bus-stop"
    return None


def normalize(overpass_json: dict[str, Any], config: DestinationConfig) -> list[dict[str, Any]]:
    """Overpass elements → POI records, deterministic order, duplicates merged."""
    elements = overpass_json.get("elements") or []
    navette_ids = _navette_stop_ids(elements, config)
    lines = [
        e
        for e in elements
        if e.get("type") == "way"
        and _is_line(e.get("tags") or {})
        and _line_type(e.get("tags") or {}) not in IGNORED_LINE_TYPES
    ]
    pois: list[dict[str, Any]] = []
    for element in sorted(elements, key=lambda e: (e.get("type", ""), e.get("id", 0))):
        kind = classify(element, config, navette_ids)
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
            "uicRef": tags.get("uic_ref"),
            "ele": _float(tags.get("ele")),
            "_where": where,
            "_role": tags.get("aerialway:station"),  # bottom | middle | top, if mapped
        }
        pois.append(poi)
    stations = [p for p in pois if p["kind"] in ("lift-station", "funicular-station")]
    _assign_station_roles(stations, lines)
    for poi in pois:
        if not poi["name"] and poi["kind"] != "bus-stop":
            poi["name"] = _name_from_lines(poi["_where"], lines)
    cleaned = [
        {k: v for k, v in p.items() if not k.startswith("_") and v not in (None, [])}
        for p in pois
        if p["kind"] is not None
    ]
    return _merge_duplicates(cleaned)


def _stations_at(end: tuple[float, float], stations: list[dict[str, Any]]) -> list[dict]:
    """Stations within LINE_END_RADIUS_M of a line end, closest first."""
    near = [s for s in stations if haversine_m(end, s["_where"]) <= LINE_END_RADIUS_M]
    return sorted(near, key=lambda s: haversine_m(end, s["_where"]))


def _assign_station_roles(stations: list[dict[str, Any]], lines: list[dict[str, Any]]) -> None:
    """Boarding point vs. top for every station, from the lines it serves.

    1. An explicit `aerialway:station=bottom|middle|top` wins (middle counts as a top).
    2. Otherwise a station boards if it is the lower end of at least one line it serves:
       OSM draws lifts uphill, so the first node is the bottom — unless both end stations
       carry `ele` and the first is higher, then the lower one wins.
    3. A station serving no line with geometry keeps its base kind, flagged `roleUnknown`.
    Stations whose boarding lines are all magic carpets / rope tows become `beginner-lift`.
    """
    boards: dict[int, set[str]] = {id(s): set() for s in stations}
    tops: dict[int, set[str]] = {id(s): set() for s in stations}
    names: dict[int, set[str]] = {id(s): set() for s in stations}
    for line in lines:
        ends = _endpoints(line)
        if not ends:
            continue
        tags = line.get("tags") or {}
        kind = _line_type(tags)
        at_first, at_last = (_stations_at(p, stations) for p in ends)
        bottom, top = at_first, at_last
        first = at_first[0] if at_first else None
        last = at_last[0] if at_last else None
        if (
            first is not None
            and last is not None
            and first.get("ele") is not None
            and last.get("ele") is not None
            and first["ele"] > last["ele"]
        ):
            bottom, top = at_last, at_first
        label = tags.get("name") or tags.get("ref")
        for group, role in ((bottom, boards), (top, tops)):
            for station in group:
                role[id(station)].add(kind)
                if label:
                    names[id(station)].add(label)
    for s in stations:
        key = id(s)
        s["lines"] = sorted(names[key])
        explicit = s["_role"]
        if explicit in ("middle", "top"):
            s["kind"] = "lift-top"
            continue
        if explicit == "bottom" or boards[key]:
            if s["kind"] == "lift-station" and boards[key] and boards[key] <= BEGINNER_LIFT_TYPES:
                s["kind"] = "beginner-lift"
            continue
        if tops[key]:
            s["kind"] = "lift-top"
            continue
        s["roleUnknown"] = True
    _funicular_fallback([s for s in stations if s.get("roleUnknown")])


def _funicular_fallback(unknown: list[dict[str, Any]]) -> None:
    """Without line geometry: of the funicular stations of one operator, the lowest boards."""
    by_operator: dict[str, list[dict[str, Any]]] = {}
    for s in unknown:
        if s["kind"] == "funicular-station" and s.get("ele") is not None:
            by_operator.setdefault(str(s.get("operator")), []).append(s)
    for group in by_operator.values():
        if len(group) < 2:
            continue
        lowest = min(group, key=lambda s: s["ele"])
        for s in group:
            s.pop("roleUnknown", None)
            if s is not lowest:
                s["kind"] = "lift-top"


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


def _same_place(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["kind"] != b["kind"]:
        return False
    if a.get("uicRef") and a.get("uicRef") == b.get("uicRef"):
        return True
    d = haversine_m((a["geo"]["lat"], a["geo"]["lon"]), (b["geo"]["lat"], b["geo"]["lon"]))
    if d <= MERGE_RADIUS_M:
        return True
    shared = set(a.get("lines", [])) & set(b.get("lines", []))
    return bool(shared) and d <= SHARED_LINE_MERGE_M


def _merge_duplicates(pois: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One POI per physical stop/station: same kind and (same uic_ref, within 25 m, or at the
    same end of a shared line within 80 m). Other names become `aliases`."""
    kept: list[dict[str, Any]] = []
    for poi in pois:
        twin = next((k for k in kept if _same_place(k, poi)), None)
        if twin is None:
            kept.append(poi)
            continue
        name = poi.get("name")
        if name and not twin.get("name"):
            twin["name"] = name
        elif name and name != twin.get("name"):
            twin["aliases"] = sorted(set(twin.get("aliases", [])) | {name})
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
