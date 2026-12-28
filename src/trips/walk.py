"""Walking routes from each place to the nearest POIs of each kind.

P0 engine `osm-graph`: a footway graph built from one Overpass pull of the destination bbox,
least-cost path (Dijkstra, stdlib; cost = metres, with main roads without a sidewalk
penalised), walking time from the route's elevation profile with Tobler's hiking function.
Elevation provider `swisstopo-profile`: one call to the swisstopo profile service per route
(swissALTI3D), cached. Both are pluggable so a second engine (e.g. BRouter) can be compared
on the same places (trips#8 P1 bake-off).

"Nearest" means fewest walking minutes: the closest candidates by routed distance get an
elevation profile and are ranked by Tobler minutes (incl. the ski-boot factor).

Data © OpenStreetMap contributors (ODbL); heights © swisstopo.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Protocol

import yaml

from . import pois as poi_mod
from .records import RecordError, geo_of, haversine_m, read_frontmatter

PROFILE_URL = "https://api3.geo.admin.ch/rest/services/profile.json"
FOOT_HIGHWAYS = (
    "footway|path|steps|pedestrian|track|service|residential|living_street|unclassified|"
    "tertiary|secondary|primary|road|bridleway|cycleway|corridor"
)
GROOMED_PISTE_TYPES = {"hike", "sled"}
# sac_scale from this level up is not a walk to the lift (exposed, needs alpine gear).
SAC_EXCLUDED = {
    "demanding_mountain_hiking",
    "alpine_hiking",
    "demanding_alpine_hiking",
    "difficult_alpine_hiking",
}
FOOT_ALLOWED = {"yes", "designated", "permissive"}
BUSY_ROADS = {"primary", "secondary", "trunk"}
SIDEWALK_PRESENT = {"both", "left", "right", "yes", "separate"}
BUSY_ROAD_PENALTY = 1.5  # cost multiplier for a main road without sidewalk
DEFAULT_PER_KIND = 2
CANDIDATES_PER_KIND = 6  # straight-line nearest POIs that get a route
PROFILED_PER_KIND = 4  # shortest routes per kind that get an elevation profile
SKI_BOOTS_FACTOR = 1.5  # minutes multiplier when walking in ski boots
MAX_SNAP_M = 300.0
SNAP_WARN_M = 50.0
MIN_COMPONENT_NODES = 20  # smaller fragments (platforms, passages) are never snapped to
AT_BOARDING_POINT_M = 150.0  # a stop this close to a boarding point serves it
BOARDING_POINT = "boarding-point"
# Station kinds a boarding-point name prefers when it also matches a stop.
_STATION_KINDS = ("lift-station", "funicular-station", "beginner-lift", "lift-top")
WALKS_FILE = "walks.yml"


# ---------------------------------------------------------------- coordinates


def wgs84_to_lv95(lat: float, lon: float) -> tuple[float, float]:
    """WGS84 → Swiss LV95 (E, N), swisstopo approximate formula (~1 m)."""
    phi = (lat * 3600 - 169028.66) / 10000
    lam = (lon * 3600 - 26782.5) / 10000
    east = (
        2600072.37 + 211455.93 * lam - 10938.51 * lam * phi - 0.36 * lam * phi**2 - 44.54 * lam**3
    )
    north = (
        1200147.07
        + 308807.95 * phi
        + 3745.25 * lam**2
        + 76.63 * phi**2
        - 194.56 * lam**2 * phi
        + 119.79 * phi**3
    )
    return east, north


def tobler_kmh(slope: float) -> float:
    """Tobler's hiking function: walking speed (km/h) for a slope dh/dx."""
    return 6.0 * math.exp(-3.5 * abs(slope + 0.05))


# ---------------------------------------------------------------- graph


@dataclass(frozen=True)
class Edge:
    to: int
    meters: float
    cost: float
    groomed: bool


@dataclass
class Graph:
    nodes: dict[int, tuple[float, float]] = field(default_factory=dict)
    adj: dict[int, list[Edge]] = field(default_factory=dict)
    _component: dict[int, int] | None = field(default=None, repr=False)
    _sizes: dict[int, int] | None = field(default=None, repr=False)

    def add_edge(self, a: int, b: int, groomed: bool, penalty: float = 1.0) -> None:
        d = haversine_m(self.nodes[a], self.nodes[b])
        self.adj.setdefault(a, []).append(Edge(b, d, d * penalty, groomed))
        self.adj.setdefault(b, []).append(Edge(a, d, d * penalty, groomed))
        self._component = self._sizes = None

    def components(self) -> tuple[dict[int, int], dict[int, int]]:
        """node → component id, component id → size."""
        if self._component is None or self._sizes is None:
            component: dict[int, int] = {}
            sizes: dict[int, int] = {}
            for start in self.adj:
                if start in component:
                    continue
                cid = len(sizes)
                component[start] = cid
                stack = [start]
                size = 0
                while stack:
                    node = stack.pop()
                    size += 1
                    for edge in self.adj[node]:
                        if edge.to not in component:
                            component[edge.to] = cid
                            stack.append(edge.to)
                sizes[cid] = size
            self._component, self._sizes = component, sizes
        return self._component, self._sizes

    def nearest(
        self, where: tuple[float, float], component: int | None = None
    ) -> tuple[int, float] | None:
        """Closest node in `component`, or in any non-trivial component if None.

        Fragments under MIN_COMPONENT_NODES are skipped unless the graph has nothing else,
        so a start is never stranded on a platform or a building passage; several large
        components (e.g. two villages joined only outside the bbox) stay usable.
        """
        comp_of, sizes = self.components()
        big = {c for c, n in sizes.items() if n >= MIN_COMPONENT_NODES} or set(sizes)
        pool = [
            n
            for n in self.adj
            if (comp_of[n] == component if component is not None else comp_of[n] in big)
        ]
        if not pool:
            return None
        best = min(pool, key=lambda n: haversine_m(where, self.nodes[n]))
        return best, haversine_m(where, self.nodes[best])

    def dijkstra(self, source: int) -> tuple[dict[int, float], dict[int, int]]:
        """Least cost to every reachable node, and the predecessor tree."""
        cost = {source: 0.0}
        prev: dict[int, int] = {}
        heap = [(0.0, source)]
        while heap:
            c, node = heapq.heappop(heap)
            if c > cost.get(node, math.inf):
                continue
            for edge in self.adj.get(node, ()):
                nc = c + edge.cost
                if nc < cost.get(edge.to, math.inf):
                    cost[edge.to] = nc
                    prev[edge.to] = node
                    heapq.heappush(heap, (nc, edge.to))
        return cost, prev

    def edge(self, a: int, b: int) -> Edge | None:
        return min(
            (e for e in self.adj.get(a, ()) if e.to == b), key=lambda e: e.cost, default=None
        )


def footway_query(bbox: tuple[float, float, float, float]) -> str:
    s, w, n, e = bbox
    return (
        f'[out:json][timeout:90];way["highway"~"^({FOOT_HIGHWAYS})$"]({s},{w},{n},{e});'
        "out body;>;out skel qt;"
    )


def walkable(tags: dict[str, Any]) -> tuple[bool, float]:
    """(usable on foot, cost penalty) for a way's tags."""
    foot = tags.get("foot")
    if foot == "no":
        return False, 1.0
    foot_ok = foot in FOOT_ALLOWED
    if tags.get("access") in ("no", "private") and not foot_ok:
        return False, 1.0
    if tags.get("sac_scale") in SAC_EXCLUDED:
        return False, 1.0
    if (
        tags.get("highway") in BUSY_ROADS
        and tags.get("sidewalk") not in SIDEWALK_PRESENT
        and foot != "designated"
    ):
        return True, BUSY_ROAD_PENALTY
    return True, 1.0


def build_graph(overpass_json: dict[str, Any]) -> Graph:
    """Footway graph from `out body; >; out skel` Overpass output."""
    graph = Graph()
    elements = overpass_json.get("elements") or []
    for e in elements:
        if e.get("type") == "node":
            graph.nodes[int(e["id"])] = (float(e["lat"]), float(e["lon"]))
    for e in elements:
        if e.get("type") != "way":
            continue
        tags = e.get("tags") or {}
        ok, penalty = walkable(tags)
        if not ok:
            continue
        groomed = tags.get("piste:type") in GROOMED_PISTE_TYPES or tags.get("winter_service") in (
            "yes",
            "groomed",
        )
        refs = [int(r) for r in e.get("nodes", []) if int(r) in graph.nodes]
        for a, b in zip(refs, refs[1:], strict=False):
            if a != b:
                graph.add_edge(a, b, groomed, penalty)
    if not graph.adj:
        raise RecordError("footway data has no usable ways")
    return graph


# ---------------------------------------------------------------- elevation


class ElevationProvider(Protocol):
    name: str

    def profile(self, line: list[tuple[float, float]]) -> list[tuple[float, float]] | None:
        """[(distance_m, altitude_m), ...] along the line, or None if unavailable."""


class NoElevation:
    name = "none"

    def profile(self, line: list[tuple[float, float]]) -> list[tuple[float, float]] | None:
        return None


class SwisstopoProfile:
    """swisstopo profile service (swissALTI3D), one POST per route, cached on disk."""

    name = "swisstopo-profile"

    def __init__(self, cache_file: Path, delay_s: float = 0.5, opener=None) -> None:
        self.cache_file = cache_file
        self.delay_s = delay_s
        self.opener = opener or urllib.request.urlopen
        self.calls = 0
        self.cache: dict[str, list[list[float]]] = {}
        if cache_file.exists():
            self.cache = json.loads(cache_file.read_text(encoding="utf-8"))

    def _key(self, coords: list[list[float]]) -> str:
        return hashlib.sha256(json.dumps(coords).encode()).hexdigest()[:24]

    def profile(self, line: list[tuple[float, float]]) -> list[tuple[float, float]] | None:
        if len(line) < 2:
            return None
        coords = [[round(c, 1) for c in wgs84_to_lv95(lat, lon)] for lat, lon in line]
        key = self._key(coords)
        if key not in self.cache:
            length = sum(haversine_m(a, b) for a, b in zip(line, line[1:], strict=False))
            nb_points = int(min(200, max(10, length / 10)))
            body = urllib.parse.urlencode(
                {
                    "geom": json.dumps({"type": "LineString", "coordinates": coords}),
                    "sr": "2056",
                    "nb_points": str(nb_points),
                }
            ).encode()
            if self.calls:
                time.sleep(self.delay_s)
            req = urllib.request.Request(
                PROFILE_URL, data=body, headers={"User-Agent": poi_mod.USER_AGENT}
            )
            with self.opener(req, timeout=30) as resp:
                raw = resp.read()
            self.calls += 1
            self.cache[key] = self._parse(raw)
            self.save()
        return [(d, h) for d, h in self.cache[key]]

    @staticmethod
    def _parse(raw: bytes) -> list[list[float]]:
        """[[dist, height], ...] from a profile response; RecordError on anything else."""
        snippet = raw[:200].decode("utf-8", "replace")
        try:
            data = json.loads(raw)
            points = [[float(p["dist"]), float(p["alts"]["COMB"])] for p in data]
        except (ValueError, TypeError, KeyError) as exc:
            raise RecordError(
                f"swisstopo profile: malformed response ({exc}): {snippet!r}"
            ) from exc
        if len(points) < 2 or not all(math.isfinite(v) for pt in points for v in pt):
            raise RecordError(f"swisstopo profile: unusable response: {snippet!r}")
        return points

    def save(self) -> None:
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        self.cache_file.write_text(json.dumps(self.cache, sort_keys=True), encoding="utf-8")


# ---------------------------------------------------------------- engine


@dataclass
class Route:
    line: list[tuple[float, float]]
    meters: float
    groomed: bool
    snap_meters: float = 0.0  # start + end legs off the footway network
    start_snap_meters: float = 0.0  # the place's own distance to the network


class WalkEngine(Protocol):
    name: str

    def routes_from(
        self, origin: tuple[float, float], targets: list[tuple[float, float]]
    ) -> list[Route | None]:
        """One route per target (None if unreachable); one search per origin."""


class OsmGraphEngine:
    name = "osm-graph"

    def __init__(self, graph: Graph) -> None:
        self.graph = graph

    def routes_from(
        self, origin: tuple[float, float], targets: list[tuple[float, float]]
    ) -> list[Route | None]:
        snapped = self.graph.nearest(origin)
        if snapped is None or snapped[1] > MAX_SNAP_M:
            return [None] * len(targets)
        start, start_snap = snapped
        comp_of, _ = self.graph.components()
        component = comp_of[start]
        cost, prev = self.graph.dijkstra(start)  # once per place, for all kinds
        routes: list[Route | None] = []
        for target in targets:
            hit = self.graph.nearest(target, component)
            if hit is None or hit[1] > MAX_SNAP_M or hit[0] not in cost:
                routes.append(None)
                continue
            end, end_snap = hit
            path = [end]
            while path[-1] != start:
                path.append(prev[path[-1]])
            path.reverse()
            edges = [self.graph.edge(a, b) for a, b in zip(path, path[1:], strict=False)]
            meters = sum(e.meters for e in edges if e is not None)
            groomed = bool(edges) and all(e is not None and e.groomed for e in edges)
            line = [origin] + [self.graph.nodes[n] for n in path] + [target]
            routes.append(
                Route(
                    line, meters + start_snap + end_snap, groomed, start_snap + end_snap, start_snap
                )
            )
        return routes


def minutes_and_climb(
    route: Route, profile: list[tuple[float, float]] | None, factor: float
) -> tuple[float, float | None, float | None]:
    """Walking minutes (Tobler per profile segment) and ascent/descent in metres."""
    if not profile or len(profile) < 2:
        return route.meters / 1000 / tobler_kmh(0.0) * 60 * factor, None, None
    # Profile distances are along the route polyline; rescale to the routed length.
    scale = route.meters / profile[-1][0] if profile[-1][0] > 0 else 1.0
    hours = ascent = descent = 0.0
    for (d0, h0), (d1, h1) in zip(profile, profile[1:], strict=False):
        run = (d1 - d0) * scale
        if run <= 0:
            continue
        rise = h1 - h0
        hours += run / 1000 / tobler_kmh(rise / run)
        ascent += max(rise, 0.0)
        descent += max(-rise, 0.0)
    return hours * 60 * factor, ascent, descent


# ---------------------------------------------------------------- places and walks


def load_places(dest: Path, from_index: bool = False) -> list[dict[str, Any]]:
    """Places with geo from `<dest>/places/*.md`; files without geo are skipped.

    from_index: the effective records of this destination instead (place files and
    listings without one, keyed by their effective id), from a fresh index.
    """
    if from_index:
        return _effective_places(dest)
    places = []
    for path in sorted((dest / "places").glob("*.md")):
        meta = read_frontmatter(path)
        if not meta:
            continue
        where = geo_of(meta)
        if where is None:
            continue
        places.append({**meta, "_geo": where, "_slug": meta.get("slug") or path.stem})
    return places


def _effective_places(dest: Path) -> list[dict[str, Any]]:
    import sqlite3

    from . import index as index_mod  # late: index imports views, views nothing from here

    root = dest.parent.parent
    path = index_mod.build(root).path
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT * FROM effective WHERE destination = ? AND lat IS NOT NULL ORDER BY id",
            (dest.name,),
        ).fetchall()
        parking = {
            r["id"]: json.loads(r["value"])
            for r in con.execute("SELECT id, value FROM effective_fields WHERE field = 'parking'")
        }
    finally:
        con.close()
    return [
        {
            "name": r["name"],
            "beds": r["beds"],
            "bedrooms": r["bedrooms"],
            "parking": parking.get(r["id"]),
            "status": r["status"],
            "lastScore": r["score"],
            "_geo": (r["lat"], r["lon"]),
            "_slug": r["id"],
        }
        for r in rows
    ]


def resolve_boarding_points(items: list[Any], pois: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`boardingPoints` override → POI records of kind `boarding-point`.

    A string matches a POI's osmId (or merged alsoOsmIds), name or alias, case-insensitive;
    station kinds win over stops of the same name. A mapping with `geo` is used as given.
    """
    resolved: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict) and item.get("geo"):
            geo = item["geo"]
            resolved.append(
                {
                    "kind": BOARDING_POINT,
                    "name": item.get("name") or item.get("osmId"),
                    "geo": {"lat": float(geo["lat"]), "lon": float(geo["lon"])},
                    "osmId": item.get("osmId") or f"manual/{item.get('name')}",
                }
            )
            continue
        key = (item.get("osmId") or item.get("name")) if isinstance(item, dict) else item
        wanted = str(key).casefold().strip()
        matches = [
            p
            for p in pois
            if wanted
            in {
                str(v).casefold()
                for v in [
                    p.get("osmId"),
                    p.get("name"),
                    *p.get("alsoOsmIds", []),
                    *p.get("aliases", []),
                ]
                if v
            }
        ]
        if not matches:
            raise RecordError(f"boardingPoints: no POI named or with id {key!r} in pois.yml")
        matches.sort(key=lambda p: (p["kind"] not in _STATION_KINDS, p["kind"]))
        chosen = dict(matches[0])
        chosen["kind"] = BOARDING_POINT
        chosen["name"] = chosen.get("name") or str(key)
        resolved.append(chosen)
    return resolved


def _near_boarding(poi: dict[str, Any], boarding: list[dict[str, Any]]) -> str | None:
    here = (poi["geo"]["lat"], poi["geo"]["lon"])
    best = min(
        boarding,
        key=lambda b: haversine_m(here, (b["geo"]["lat"], b["geo"]["lon"])),
        default=None,
    )
    if best is None:
        return None
    d = haversine_m(here, (best["geo"]["lat"], best["geo"]["lon"]))
    return best.get("name") or best["osmId"] if d <= AT_BOARDING_POINT_M else None


def compute(
    dest: Path,
    engine: WalkEngine,
    elevation: ElevationProvider,
    *,
    per_kind: int = DEFAULT_PER_KIND,
    factor: float = 1.0,
    warn=None,
    from_index: bool = False,
) -> list[dict[str, Any]]:
    """Nearest `per_kind` POIs of every boarding/stop kind per place, by walking minutes."""
    if not factor > 0:
        raise RecordError(f"ski-boots factor must be > 0: {factor!r}")
    if per_kind < 1:
        raise RecordError(f"per-kind must be >= 1: {per_kind!r}")
    pois = poi_mod.load_pois(dest)
    if not pois:
        raise RecordError(f"{poi_mod.pois_path(dest)}: no POIs; run `trips pois fetch` first")
    config = poi_mod.load_destination(dest)
    if config.boarding_points:
        # Local knowledge beats station detection: exactly these are the ways up.
        boarding = resolve_boarding_points(config.boarding_points, pois)
        stops = [p for p in pois if p["kind"] in ("navette-stop", "bus-stop")]
        pois = boarding + stops
        kinds = [BOARDING_POINT, "navette-stop", "bus-stop"]
    else:
        boarding = [p for p in pois if p["kind"] in poi_mod.BOARDING_KINDS]
        kinds = [k for k in poi_mod.KINDS if k != "lift-top"]  # tops are never boarding
    walks: list[dict[str, Any]] = []
    warned: set[str] = set()
    for place in load_places(dest, from_index):
        origin = place["_geo"]
        candidates: list[tuple[str, dict[str, Any]]] = []
        for kind in kinds:
            of_kind = [p for p in pois if p["kind"] == kind]
            of_kind.sort(key=lambda p: haversine_m(origin, (p["geo"]["lat"], p["geo"]["lon"])))
            candidates += [(kind, p) for p in of_kind[:CANDIDATES_PER_KIND]]
        if not candidates:
            continue
        targets = [(p["geo"]["lat"], p["geo"]["lon"]) for _, p in candidates]
        routes = engine.routes_from(origin, targets)  # one search for all kinds
        for kind in kinds:
            routed = [
                (poi, route)
                for (k, poi), route in zip(candidates, routes, strict=True)
                if k == kind and route is not None
            ]
            routed.sort(key=lambda pr: pr[1].meters)
            timed = []
            for poi, route in routed[:PROFILED_PER_KIND]:
                minutes, ascent, descent = minutes_and_climb(
                    route, elevation.profile(route.line), factor
                )
                timed.append((minutes, poi, route, ascent, descent))
            timed.sort(key=lambda t: (t[0], t[2].meters))
            for minutes, poi, route, ascent, descent in timed[:per_kind]:
                at_boarding = (
                    _near_boarding(poi, boarding) if kind in ("navette-stop", "bus-stop") else None
                )
                if (
                    warn is not None
                    and route.start_snap_meters > SNAP_WARN_M
                    and place["_slug"] not in warned
                ):
                    warned.add(place["_slug"])
                    warn(
                        f"{place['_slug']}: {route.start_snap_meters:.0f} m from the nearest "
                        "footway (check its geo)"
                    )
                walks.append(
                    {
                        "place": place["_slug"],
                        "poi": poi.get("name") or poi["osmId"],
                        "poiKind": kind,
                        "poiOsmId": poi["osmId"],
                        "minutes": round(minutes, 1),
                        "meters": round(route.meters),
                        "ascentM": None if ascent is None else round(ascent),
                        "descentM": None if descent is None else round(descent),
                        "snapMeters": round(route.snap_meters),
                        "atBoardingPoint": True if at_boarding else None,
                        "boardingPoint": at_boarding,
                        "winter": "groomed" if route.groomed else "unverified",
                        "engine": f"{engine.name}+{elevation.name}",
                        "skiBootsFactor": factor if factor != 1.0 else None,
                        "line": [[round(lat, 6), round(lon, 6)] for lat, lon in route.line],
                    }
                )
    return walks


DIRECT_LIFT_KINDS = (BOARDING_POINT, "lift-station", "funicular-station")
NAVETTE_FILE = "navette.yml"


# ---------------------------------------------------------------- navette timetable


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def load_timetable(dest: Path) -> list[dict[str, Any]]:
    """Navette lines from `<dest>/pois/navette.yml`, tolerant of gaps.

    Shape: `lines: [{name, loop, loopMinutes?, stops: [{name, osmName?, offsetMinutes?,
    inferred?}], periods: [{name?, from?, to?, headwayMinutes, firstDeparture?,
    lastDeparture?, default?, inferred?}]}]`. Unknown keys are ignored; stops without an
    offset and periods without a headway are kept but cannot be used for timing.
    """
    path = dest / poi_mod.POIS_DIR / NAVETTE_FILE
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    lines = data.get("lines") if isinstance(data, dict) else None
    if not isinstance(lines, list):
        raise RecordError(f"{path}: expected a top-level 'lines:' list")
    out = []
    for line in lines:
        if not isinstance(line, dict):
            continue
        stops = [
            {
                "names": {
                    str(v).casefold().strip() for v in (st.get("name"), st.get("osmName")) if v
                },
                "label": st.get("osmName") or st.get("name"),
                "offset": _num(st.get("offsetMinutes")),
                "inferred": st.get("inferred") is True,
            }
            for st in line.get("stops") or []
            if isinstance(st, dict) and (st.get("name") or st.get("osmName"))
        ]
        periods = [p for p in line.get("periods") or [] if isinstance(p, dict)]
        out.append(
            {
                "name": line.get("name") or "navette",
                "loop": line.get("loop") is True,
                "loopMinutes": _num(line.get("loopMinutes")),
                "inferred": line.get("inferred") is True,
                "stops": stops,
                "periods": periods,
            }
        )
    return out


def _as_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def active_period(periods: list[dict[str, Any]], on: date | None) -> dict[str, Any] | None:
    """Period whose from..to covers `on`; without a date (or no match), the default one:
    `default: true`, else one named "main", else the first with a headway."""
    usable = [p for p in periods if _num(p.get("headwayMinutes")) is not None]
    if on is not None:
        for p in usable:
            start, end = _as_date(p.get("from")), _as_date(p.get("to"))
            if (start is None or start <= on) and (end is None or on <= end) and (start or end):
                return p
    return (
        next((p for p in usable if p.get("default") is True), None)
        or next((p for p in usable if str(p.get("name", "")).casefold() == "main"), None)
        or (usable[0] if usable else None)
    )


def _ride(line: dict[str, Any], i: int, j: int) -> float | None:
    a, b = line["stops"][i]["offset"], line["stops"][j]["offset"]
    if a is None or b is None:
        return None
    if b >= a:
        return b - a
    if line["loop"]:
        total = line["loopMinutes"]
        return None if total is None else total - a + b
    return a - b  # out-and-back line: the return leg


def navette_timing(
    timetable: list[dict[str, Any]],
    stop_name: str,
    boarding_names: set[str],
    on: date | None = None,
) -> dict[str, Any] | None:
    """Fastest timetabled ride from a stop to any stop at a boarding point, plus the
    average wait (headway / 2) of the active period. None if the timetable cannot say."""
    wanted = stop_name.casefold().strip()
    best: dict[str, Any] | None = None
    for line in timetable:
        period = active_period(line["periods"], on)
        if period is None:
            continue
        starts = [i for i, st in enumerate(line["stops"]) if wanted in st["names"]]
        ends = [i for i, st in enumerate(line["stops"]) if st["names"] & boarding_names]
        for i in starts:
            for j in ends:
                if i == j:
                    continue
                ride = _ride(line, i, j)
                if ride is None:
                    continue
                inferred = (
                    line["inferred"]
                    or line["stops"][i]["inferred"]
                    or line["stops"][j]["inferred"]
                    or period.get("inferred") is True
                )
                option = {
                    "line": line["name"],
                    "waitMinutes": _num(period["headwayMinutes"]) / 2,
                    "rideMinutes": ride,
                    "alight": line["stops"][j]["label"],
                    "period": period.get("name"),
                    "inferred": True if inferred else None,
                }
                if best is None or (
                    option["waitMinutes"] + ride < best["waitMinutes"] + best["rideMinutes"]
                ):
                    best = option
    return best


def boarding_names(dest: Path) -> set[str]:
    """Names (casefolded) of boarding points and of the stops that serve them."""
    pois = poi_mod.load_pois(dest)
    config = poi_mod.load_destination(dest)
    if config.boarding_points:
        boarding = resolve_boarding_points(config.boarding_points, pois)
    else:
        boarding = [p for p in pois if p["kind"] in poi_mod.BOARDING_KINDS]
    names = set()
    for p in boarding:
        names |= {str(v).casefold() for v in [p.get("name"), *p.get("aliases", [])] if v}
    for p in pois:
        if p["kind"] in ("navette-stop", "bus-stop") and _near_boarding(p, boarding):
            names |= {str(v).casefold() for v in [p.get("name"), *p.get("aliases", [])] if v}
    return names


def to_lift(
    walks: list[dict[str, Any]],
    config: poi_mod.DestinationConfig,
    *,
    timetable: list[dict[str, Any]] | None = None,
    at_boarding: set[str] | None = None,
    on: date | None = None,
) -> list[dict]:
    """Per place: fastest way to a lift — walk directly, or walk to a navette stop and ride.

    navette = walk to the stop + wait + ride. With a timetable (`pois/navette.yml`) the ride
    is the offset difference along the line to a stop at a boarding point and the wait is
    half the headway of the period active `on` the date; otherwise the rough README
    `navette: {headwayMinutes, rideMinutes}`. Stops already at a boarding point count as
    the direct walk.
    """
    out = []
    for place in sorted({w["place"] for w in walks}):
        mine = [w for w in walks if w["place"] == place]
        direct = min(
            (w for w in mine if w["poiKind"] in DIRECT_LIFT_KINDS),
            key=lambda w: w["minutes"],
            default=None,
        )
        options = []
        if direct is not None:
            options.append(
                (
                    direct["minutes"],
                    {"via": "walk", "to": direct["poi"], "walkMinutes": direct["minutes"]},
                )
            )
        for stop in mine:
            if stop["poiKind"] != "navette-stop" or stop.get("atBoardingPoint"):
                continue
            timing = (
                navette_timing(timetable, stop["poi"], at_boarding or set(), on)
                if timetable
                else None
            )
            if timing is None:
                timing = {
                    "waitMinutes": config.navette_headway_min / 2,
                    "rideMinutes": config.navette_ride_min,
                    "source": "estimate",
                }
            else:
                timing = {**timing, "source": "timetable"}
            total = stop["minutes"] + timing["waitMinutes"] + timing["rideMinutes"]
            detail = {"via": "navette", "to": stop["poi"], "walkMinutes": stop["minutes"]}
            detail.update({k: v for k, v in timing.items() if v is not None})
            options.append((total, detail))
        if not options:
            continue
        minutes, detail = min(options, key=lambda o: o[0])
        out.append({"place": place, "toLift": {"minutes": round(minutes, 1), **detail}})
    return out


def write_walks(
    dest: Path, walks: list[dict[str, Any]], source: str, summary: list[dict] | None = None
) -> Path:
    path = dest / poi_mod.POIS_DIR / WALKS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# Generated by `trips walk`. winter: unverified = no data on winter clearing.\n"
        "# toLift navette times are rough: wait = headway/2 + ride (destination `navette:`).\n"
        f"# Footways: {source}. © OpenStreetMap contributors (ODbL); heights © swisstopo.\n"
    )
    clean = [{k: v for k, v in w.items() if v is not None} for w in walks]
    doc: dict[str, Any] = {"walks": clean}
    if summary is not None:
        doc = {"places": summary, **doc}
    body = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=200)
    path.write_text(header + body, encoding="utf-8")
    return path


def keep_implicit(
    dest: Path, walks: list[dict[str, Any]], summary: list[dict[str, Any]] | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]] | None, int]:
    """Carry over rows of implicit records (`source:sourceRef`, written by
    `--from-index`) from the existing walks.yml, so a run over place files only
    does not drop them. Returns (walks, summary, number of records kept)."""
    doc = _walks_doc(dest)
    computed = {w["place"] for w in walks} | {p["place"] for p in summary or []}
    kept_walks = [
        w
        for w in doc.get("walks") or []
        if ":" in str(w.get("place")) and w.get("place") not in computed
    ]
    kept_places = [
        p
        for p in doc.get("places") or []
        if ":" in str(p.get("place")) and p.get("place") not in computed
    ]
    kept = {w["place"] for w in kept_walks} | {p["place"] for p in kept_places}
    if summary is not None or kept_places:
        summary = list(summary or []) + kept_places
    return walks + kept_walks, summary, len(kept)


def _walks_doc(dest: Path) -> dict[str, Any]:
    path = dest / poi_mod.POIS_DIR / WALKS_FILE
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_walks(dest: Path) -> list[dict[str, Any]]:
    return _walks_doc(dest).get("walks") or []


def load_summary(dest: Path) -> dict[str, dict[str, Any]]:
    """place slug → {toLift: ...} from walks.yml."""
    return {p["place"]: p for p in _walks_doc(dest).get("places") or []}


def bbox_key(bbox: tuple[float, float, float, float]) -> str:
    return hashlib.sha256(json.dumps([round(v, 5) for v in bbox]).encode()).hexdigest()[:8]


def footways(
    dest: Path, from_file: Path | None, *, today: date | None = None, fetcher=None
) -> tuple[dict[str, Any], str]:
    """Footway Overpass data: given file, newest pull cached for this bbox, or one query.

    The cache file name carries a bbox key, so changing the destination bbox refetches.
    """
    if from_file is not None:
        return json.loads(from_file.read_text(encoding="utf-8")), from_file.name
    config = poi_mod.load_destination(dest)
    if config.bbox is None:
        raise RecordError(f"{dest / 'README.md'}: add `bbox: [south, west, north, east]`")
    key = bbox_key(config.bbox)
    cached = sorted((dest / poi_mod.POIS_DIR).glob(f"overpass-footways-{key}-*.json"))
    if cached:
        return json.loads(cached[-1].read_text(encoding="utf-8")), cached[-1].name
    data = (fetcher or poi_mod.overpass)(footway_query(config.bbox))
    stamp = (today or date.today()).isoformat()
    cache = dest / poi_mod.POIS_DIR / f"overpass-footways-{key}-{stamp}.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    return data, cache.name
