"""Walking routes from each place to the nearest POIs of each kind.

P0 engine `osm-graph`: a footway graph built from one Overpass pull of the destination bbox,
shortest path by distance (Dijkstra, stdlib), walking time from the route's elevation profile
with Tobler's hiking function. Elevation provider `swisstopo-profile`: one call to the
swisstopo profile service per route (swissALTI3D), cached. Both are pluggable so a second
engine (e.g. BRouter) can be compared on the same places (trips#8 P1 bake-off).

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
DEFAULT_PER_KIND = 2
CANDIDATES_PER_KIND = 6  # straight-line nearest POIs that get a real route
SKI_BOOTS_FACTOR = 1.5  # minutes multiplier when walking in ski boots
MAX_SNAP_M = 300.0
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


@dataclass
class Graph:
    nodes: dict[int, tuple[float, float]] = field(default_factory=dict)
    adj: dict[int, list[tuple[int, float, bool]]] = field(default_factory=dict)
    _main: set[int] | None = field(default=None, repr=False)

    def add_edge(self, a: int, b: int, groomed: bool) -> None:
        d = haversine_m(self.nodes[a], self.nodes[b])
        self.adj.setdefault(a, []).append((b, d, groomed))
        self.adj.setdefault(b, []).append((a, d, groomed))
        self._main = None

    def main_component(self) -> set[int]:
        """Nodes of the largest connected footway network.

        Snapping to it avoids stranding a start or target on an isolated fragment
        (a platform, a building passage) that has no link to the village paths.
        """
        if self._main is None:
            seen: set[int] = set()
            best: set[int] = set()
            for start in self.adj:
                if start in seen:
                    continue
                comp = {start}
                stack = [start]
                while stack:
                    for nxt, _, _ in self.adj[stack.pop()]:
                        if nxt not in comp:
                            comp.add(nxt)
                            stack.append(nxt)
                seen |= comp
                if len(comp) > len(best):
                    best = comp
            self._main = best
        return self._main

    def nearest(self, where: tuple[float, float]) -> tuple[int, float]:
        """Closest node of the main network (brute force: destination graphs are small)."""
        best = min(self.main_component(), key=lambda n: haversine_m(where, self.nodes[n]))
        return best, haversine_m(where, self.nodes[best])

    def dijkstra(self, source: int) -> tuple[dict[int, float], dict[int, int]]:
        dist = {source: 0.0}
        prev: dict[int, int] = {}
        heap = [(0.0, source)]
        while heap:
            d, node = heapq.heappop(heap)
            if d > dist.get(node, math.inf):
                continue
            for nxt, w, _ in self.adj.get(node, ()):
                nd = d + w
                if nd < dist.get(nxt, math.inf):
                    dist[nxt] = nd
                    prev[nxt] = node
                    heapq.heappush(heap, (nd, nxt))
        return dist, prev

    def groomed(self, a: int, b: int) -> bool:
        return any(g for n, _, g in self.adj.get(a, ()) if n == b)


def footway_query(bbox: tuple[float, float, float, float]) -> str:
    s, w, n, e = bbox
    return (
        f'[out:json][timeout:90];way["highway"~"^({FOOT_HIGHWAYS})$"]({s},{w},{n},{e});'
        "out body;>;out skel qt;"
    )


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
        if tags.get("foot") == "no" or tags.get("access") == "no":
            continue
        groomed = tags.get("piste:type") in GROOMED_PISTE_TYPES or tags.get("winter_service") in (
            "yes",
            "groomed",
        )
        refs = [int(r) for r in e.get("nodes", []) if int(r) in graph.nodes]
        for a, b in zip(refs, refs[1:], strict=False):
            if a != b:
                graph.add_edge(a, b, groomed)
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
                data = json.load(resp)
            self.calls += 1
            if not isinstance(data, list) or not data:
                raise RecordError("unexpected swisstopo profile response")
            self.cache[key] = [[float(p["dist"]), float(p["alts"]["COMB"])] for p in data]
            self.save()
        return [(d, h) for d, h in self.cache[key]]

    def save(self) -> None:
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        self.cache_file.write_text(json.dumps(self.cache, sort_keys=True), encoding="utf-8")


# ---------------------------------------------------------------- engine


@dataclass
class Route:
    line: list[tuple[float, float]]
    meters: float
    groomed: bool


class WalkEngine(Protocol):
    name: str

    def routes_from(
        self, origin: tuple[float, float], targets: list[tuple[float, float]]
    ) -> list[Route | None]:
        """One route per target (None if unreachable)."""


class OsmGraphEngine:
    name = "osm-graph"

    def __init__(self, graph: Graph) -> None:
        self.graph = graph

    def routes_from(
        self, origin: tuple[float, float], targets: list[tuple[float, float]]
    ) -> list[Route | None]:
        start, start_snap = self.graph.nearest(origin)
        if start_snap > MAX_SNAP_M:
            return [None] * len(targets)
        dist, prev = self.graph.dijkstra(start)
        routes: list[Route | None] = []
        for target in targets:
            end, end_snap = self.graph.nearest(target)
            if end_snap > MAX_SNAP_M or end not in dist:
                routes.append(None)
                continue
            path = [end]
            while path[-1] != start:
                path.append(prev[path[-1]])
            path.reverse()
            line = [origin] + [self.graph.nodes[n] for n in path] + [target]
            groomed = len(path) > 1 and all(
                self.graph.groomed(a, b) for a, b in zip(path, path[1:], strict=False)
            )
            routes.append(Route(line, dist[end] + start_snap + end_snap, groomed))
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


def load_places(dest: Path) -> list[dict[str, Any]]:
    """Places with geo from `<dest>/places/*.md`; files without geo are skipped."""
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


def compute(
    dest: Path,
    engine: WalkEngine,
    elevation: ElevationProvider,
    *,
    per_kind: int = DEFAULT_PER_KIND,
    factor: float = 1.0,
) -> list[dict[str, Any]]:
    pois = poi_mod.load_pois(dest)
    if not pois:
        raise RecordError(f"{poi_mod.pois_path(dest)}: no POIs; run `trips pois fetch` first")
    walks: list[dict[str, Any]] = []
    for place in load_places(dest):
        origin = place["_geo"]
        for kind in poi_mod.KINDS:
            of_kind = [p for p in pois if p["kind"] == kind]
            if not of_kind:
                continue
            of_kind.sort(key=lambda p: haversine_m(origin, (p["geo"]["lat"], p["geo"]["lon"])))
            candidates = of_kind[:CANDIDATES_PER_KIND]
            targets = [(p["geo"]["lat"], p["geo"]["lon"]) for p in candidates]
            routed = [
                (poi, route)
                for poi, route in zip(candidates, engine.routes_from(origin, targets), strict=True)
                if route is not None
            ]
            routed.sort(key=lambda pr: pr[1].meters)
            for poi, route in routed[:per_kind]:
                minutes, ascent, descent = minutes_and_climb(
                    route, elevation.profile(route.line), factor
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
                        "winter": "groomed" if route.groomed else "unverified",
                        "engine": f"{engine.name}+{elevation.name}",
                        "skiBootsFactor": factor if factor != 1.0 else None,
                        "line": [[round(lat, 6), round(lon, 6)] for lat, lon in route.line],
                    }
                )
    return walks


def write_walks(dest: Path, walks: list[dict[str, Any]], source: str) -> Path:
    path = dest / poi_mod.POIS_DIR / WALKS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# Generated by `trips walk`. winter: unverified = no data on winter clearing.\n"
        f"# Footways: {source}. © OpenStreetMap contributors (ODbL); heights © swisstopo.\n"
    )
    clean = [{k: v for k, v in w.items() if v is not None} for w in walks]
    body = yaml.safe_dump({"walks": clean}, sort_keys=False, allow_unicode=True, width=200)
    path.write_text(header + body, encoding="utf-8")
    return path


def load_walks(dest: Path) -> list[dict[str, Any]]:
    path = dest / poi_mod.POIS_DIR / WALKS_FILE
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data.get("walks") or []


def footways(
    dest: Path, from_file: Path | None, *, today: date | None = None, fetcher=None
) -> tuple[dict[str, Any], str]:
    """Footway Overpass data: given file, newest cached pull, or one live query."""
    if from_file is not None:
        return json.loads(from_file.read_text(encoding="utf-8")), from_file.name
    cached = sorted((dest / poi_mod.POIS_DIR).glob("overpass-footways-*.json"))
    if cached:
        return json.loads(cached[-1].read_text(encoding="utf-8")), cached[-1].name
    config = poi_mod.load_destination(dest)
    if config.bbox is None:
        raise RecordError(f"{dest / 'README.md'}: add `bbox: [south, west, north, east]`")
    data = (fetcher or poi_mod.overpass)(footway_query(config.bbox))
    stamp = (today or date.today()).isoformat()
    cache = dest / poi_mod.POIS_DIR / f"overpass-footways-{stamp}.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    return data, cache.name
