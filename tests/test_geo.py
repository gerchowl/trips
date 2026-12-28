"""POIs, walks and map on synthetic data (public repo: no real places)."""

from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path

import pytest
import yaml

from trips import map as mapview
from trips import pois, walk
from trips.cli import main

# A synthetic village on a 1 km grid around (46.0, 7.0). Not a real place.
LAT0, LON0 = 46.0, 7.0
DLAT = 1 / 111_195  # ~1 m in latitude
DLON = 1 / (111_195 * math.cos(math.radians(LAT0)))


def at(north_m: float, east_m: float) -> tuple[float, float]:
    return LAT0 + north_m * DLAT, LON0 + east_m * DLON


def node(i: int, north: float, east: float, **tags) -> dict:
    lat, lon = at(north, east)
    e = {"type": "node", "id": i, "lat": lat, "lon": lon}
    if tags:
        e["tags"] = tags
    return e


POI_JSON = {
    "elements": [
        node(1, 0, 400, highway="bus_stop", name="Village Square", operator="Valley Bus"),
        node(2, 0, 410, highway="bus_stop", name="Village Square", operator="Valley Bus"),
        node(3, 300, 0, highway="bus_stop", name="Upper Loop", operator="Office du Tourisme X"),
        node(4, 200, 200, highway="bus_stop", name="Chapel", operator="Shuttle Co"),
        node(5, 600, 600, aerialway="station"),
        node(6, 900, 900, aerialway="station", name="Top"),
        node(7, -300, 0, railway="station", name="Lower", operator="FUN"),
        node(8, 100, 300, aerialway="station"),
        {
            "type": "way",
            "id": 50,
            "tags": {"aerialway": "chair_lift", "name": "Sun Chair"},
            "geometry": [
                {"lat": at(600, 600)[0], "lon": at(600, 600)[1]},
                {"lat": at(900, 900)[0], "lon": at(900, 900)[1]},
            ],
        },
        {
            "type": "way",
            "id": 51,
            "tags": {"aerialway": "magic_carpet", "name": "Kids Carpet"},
            "geometry": [
                {"lat": at(100, 300)[0], "lon": at(100, 300)[1]},
                {"lat": at(150, 300)[0], "lon": at(150, 300)[1]},
            ],
        },
    ]
}

DEST_README = """---
slug: testville
bbox: [45.99, 6.99, 46.02, 7.02]
navetteOperators: [Shuttle Co]
funicularOperators: [FUN]
---

# Testville (synthetic)
"""


def place_md(slug: str, north: float, east: float, **extra) -> str:
    lat, lon = at(north, east)
    meta = {"slug": slug, "name": slug.title(), "geo": {"lat": lat, "lon": lon}, **extra}
    return "---\n" + yaml.safe_dump(meta, sort_keys=False) + "---\n"


@pytest.fixture
def dest(tmp_path: Path) -> Path:
    d = tmp_path / "destinations" / "testville"
    (d / "places").mkdir(parents=True)
    (d / "README.md").write_text(DEST_README, encoding="utf-8")
    (d / "places" / "alpha.md").write_text(
        place_md("alpha", 0, 0, beds=6, bedrooms=3, parking={"spaces": 1, "kind": "garage"}),
        encoding="utf-8",
    )
    (d / "places" / "no-geo.md").write_text("---\nslug: no-geo\n---\n", encoding="utf-8")
    (tmp_path / "poi.json").write_text(json.dumps(POI_JSON), encoding="utf-8")
    return d


def footway_grid() -> dict:
    """Footways: a 100 m grid from (-300,0) to (900,900); row 0 is a groomed winter path."""
    elements, ways = [], []
    ids = {}
    nid = 1000
    for n in range(-300, 1000, 100):
        for e in range(0, 1000, 100):
            ids[(n, e)] = nid
            elements.append(node(nid, n, e))
            nid += 1
    wid = 1
    for n in range(-300, 1000, 100):
        row = [ids[(n, e)] for e in range(0, 1000, 100)]
        tags = {"highway": "footway"}
        if n == 0:
            tags["piste:type"] = "hike"
        ways.append({"type": "way", "id": wid, "nodes": row, "tags": tags})
        wid += 1
    for e in range(0, 1000, 100):
        col = [ids[(n, e)] for n in range(-300, 1000, 100)]
        ways.append({"type": "way", "id": wid, "nodes": col, "tags": {"highway": "path"}})
        wid += 1
    return {"elements": elements + ways}


# ---------------------------------------------------------------- pois


def test_classify_and_merge(dest: Path, tmp_path: Path) -> None:
    config = pois.load_destination(dest)
    got = pois.normalize(POI_JSON, config)
    kinds = sorted((p["kind"], p.get("name")) for p in got)
    assert kinds == [
        ("beginner-lift", "near Kids Carpet"),  # served only by a magic carpet
        ("bus-stop", "Village Square"),  # nodes 1 and 2 merged (10 m apart)
        ("funicular-station", "Lower"),  # operator listed in funicularOperators
        ("lift-station", "near Sun Chair"),  # first node of the chair lift = bottom
        ("lift-top", "Top"),  # last node of the chair lift
        ("navette-stop", "Chapel"),  # operator listed in navetteOperators
        ("navette-stop", "Upper Loop"),  # tourist-office operator
    ]
    merged = next(p for p in got if p.get("name") == "Village Square")
    assert merged["alsoOsmIds"] == ["node/2"]
    top = next(p for p in got if p.get("name") == "Top")
    assert top["lines"] == ["Sun Chair"]


def test_fetch_from_file_preserves_manual_entries(dest: Path, tmp_path: Path) -> None:
    pois.write_pois(
        dest,
        [
            {
                "kind": "bus-stop",
                "name": "Hand-placed",
                "geo": {"lat": 46.0, "lon": 7.0},
                "osmId": "manual/1",
                "manual": True,
            },
            {
                "kind": "bus-stop",
                "name": "Renamed by hand",
                "geo": {"lat": 46.0, "lon": 7.005},
                "osmId": "node/1",
                "manual": True,
            },
            {
                "kind": "bus-stop",
                "name": "Stale generated",
                "geo": {"lat": 46.0, "lon": 7.0},
                "osmId": "node/999",
            },
        ],
        "test",
    )
    path, generated, manual = pois.fetch(dest, tmp_path / "poi.json")
    items = pois.load_pois(dest)
    names = {p["name"] for p in items}
    assert manual == 2
    assert {"Hand-placed", "Renamed by hand"} <= names
    assert "Stale generated" not in names
    assert sum(1 for p in items if p["osmId"] == "node/1") == 1  # manual override wins
    assert "OpenStreetMap" in path.read_text(encoding="utf-8")


def test_fetch_live_needs_bbox(dest: Path) -> None:
    (dest / "README.md").write_text("---\nslug: testville\n---\n", encoding="utf-8")
    with pytest.raises(ValueError, match="bbox"):
        pois.fetch(dest, None, fetcher=lambda q: POI_JSON)


def test_fetch_live_uses_bbox_and_caches(dest: Path) -> None:
    seen = []
    pois.fetch(dest, None, fetcher=lambda q: seen.append(q) or POI_JSON)
    assert "(45.99,6.99,46.02,7.02)" in seen[0]
    assert list((dest / "pois").glob("overpass-pois-*.json"))


# ---------------------------------------------------------------- walk


def test_lv95_reference_point() -> None:
    # swisstopo reference: Bern old observatory ≈ E 2600000, N 1200000.
    e, n = walk.wgs84_to_lv95(46.9510811, 7.4386372)
    assert abs(e - 2_600_000) < 2 and abs(n - 1_200_000) < 2


def test_tobler_flat_and_slope() -> None:
    assert walk.tobler_kmh(0.0) == pytest.approx(5.04, abs=0.01)
    assert walk.tobler_kmh(0.2) < walk.tobler_kmh(0.0)


def test_nearest_by_walking_not_straight_line(dest: Path, tmp_path: Path) -> None:
    pois.fetch(dest, tmp_path / "poi.json")
    graph = walk.build_graph(footway_grid())
    walks = walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation(), per_kind=1)
    by_kind = {w["poiKind"]: w for w in walks}
    assert {w["place"] for w in walks} == {"alpha"}  # place without geo skipped
    assert by_kind["bus-stop"]["poi"] == "Village Square"
    assert by_kind["bus-stop"]["meters"] == pytest.approx(400, abs=15)
    assert by_kind["bus-stop"]["winter"] == "groomed"  # all on the groomed row
    # Chapel is nearer as the crow flies (283 m) but 400 m on foot; Upper Loop is 300 m on foot.
    assert by_kind["navette-stop"]["poi"] == "Upper Loop"
    assert by_kind["navette-stop"]["meters"] == pytest.approx(300, abs=15)
    assert by_kind["lift-station"]["poi"] == "near Sun Chair"
    assert by_kind["lift-station"]["winter"] == "unverified"
    flat_minutes = by_kind["bus-stop"]["meters"] / 1000 / walk.tobler_kmh(0) * 60
    assert by_kind["bus-stop"]["minutes"] == pytest.approx(flat_minutes, abs=0.2)


def test_ski_boots_factor_and_unreachable(dest: Path, tmp_path: Path) -> None:
    pois.fetch(dest, tmp_path / "poi.json")
    graph = walk.build_graph(footway_grid())
    base = walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation(), per_kind=1)
    boots = walk.compute(
        dest, walk.OsmGraphEngine(graph), walk.NoElevation(), per_kind=1, factor=1.5
    )
    assert boots[0]["minutes"] == pytest.approx(base[0]["minutes"] * 1.5, abs=0.1)
    # A place 5 km from any footway gets no walks.
    (dest / "places" / "far.md").write_text(place_md("far", 5000, 5000), encoding="utf-8")
    walks = walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation())
    assert "far" not in {w["place"] for w in walks}


def test_elevation_profile_drives_minutes_and_climb() -> None:
    route = walk.Route(line=[at(0, 0), at(0, 1000)], meters=1000.0, groomed=False)
    profile = [(0.0, 1500.0), (500.0, 1600.0), (1000.0, 1550.0)]
    minutes, ascent, descent = walk.minutes_and_climb(route, profile, 1.0)
    assert ascent == pytest.approx(100) and descent == pytest.approx(50)
    flat, _, _ = walk.minutes_and_climb(route, None, 1.0)
    assert minutes > flat


def test_swisstopo_profile_is_cached(tmp_path: Path) -> None:
    calls = []

    class Resp:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.body

    def opener(req, timeout):
        calls.append(req)
        return Resp(
            json.dumps(
                [{"dist": 0, "alts": {"COMB": 1500}}, {"dist": 100, "alts": {"COMB": 1510}}]
            ).encode()
        )

    provider = walk.SwisstopoProfile(tmp_path / "cache.json", delay_s=0, opener=opener)
    line = [at(0, 0), at(0, 100)]
    assert provider.profile(line) == [(0.0, 1500.0), (100.0, 1510.0)]
    again = walk.SwisstopoProfile(tmp_path / "cache.json", delay_s=0, opener=opener)
    assert again.profile(line) == [(0.0, 1500.0), (100.0, 1510.0)]
    assert len(calls) == 1


# ---------------------------------------------------------------- map + cli


def test_map_html_has_attributions_and_data(dest: Path, tmp_path: Path) -> None:
    pois.fetch(dest, tmp_path / "poi.json")
    graph = walk.build_graph(footway_grid())
    walk.write_walks(dest, walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation()), "t")
    page = mapview.render(dest)
    assert '© <a href="https://www.swisstopo.admin.ch/">swisstopo</a>' in page.replace("\\", "")
    assert "OpenStreetMap contributors" in page
    assert "wmts.geo.admin.ch" in page and "opensnowmap" not in page.lower()
    assert 'integrity="sha256-' in page
    data = json.loads(page.split('type="application/json">')[1].split("</script>")[0])
    alpha = data["places"][0]
    assert alpha["parking"] == "1 garage" and alpha["beds"] == 6
    assert set(alpha["walks"]) >= {"bus-stop", "lift-station", "navette-stop"}


def test_map_escapes_script_breakout(dest: Path) -> None:
    (dest / "places" / "evil.md").write_text(
        place_md("evil", 10, 10, name="</script><script>alert(1)</script>"), encoding="utf-8"
    )
    page = mapview.render(dest)
    assert "</script><script>alert(1)" not in page


def test_cli_end_to_end_offline(dest: Path, tmp_path: Path, capsys) -> None:
    (dest / "pois").mkdir(exist_ok=True)
    footfile = tmp_path / "foot.json"
    footfile.write_text(json.dumps(footway_grid()), encoding="utf-8")
    assert main(["pois", "fetch", str(dest), "--from-file", str(tmp_path / "poi.json")]) == 0
    assert main(["walk", str(dest), "--no-elevation", "--footways-file", str(footfile)]) == 0
    assert main(["map", str(dest)]) == 0
    out = capsys.readouterr().out
    assert "map.html" in out and (dest / "pois" / "walks.yml").exists()


def test_snaps_to_main_network_not_isolated_fragment(dest: Path, tmp_path: Path) -> None:
    grid = footway_grid()
    # An isolated 2-node footway right next to the funicular station (-300, 0).
    grid["elements"] += [
        node(9001, -300, 5),
        node(9002, -290, 5),
        {"type": "way", "id": 9000, "nodes": [9001, 9002], "tags": {"highway": "footway"}},
    ]
    pois.fetch(dest, tmp_path / "poi.json")
    graph = walk.build_graph(grid)
    walks = walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation(), per_kind=1)
    funicular = next(w for w in walks if w["poiKind"] == "funicular-station")
    assert funicular["meters"] == pytest.approx(300, abs=15)


# ---------------------------------------------------------------- review fixes (#12)


def line_way(wid: int, a: tuple[float, float], b: tuple[float, float], **tags) -> dict:
    """A lift line drawn from a to b (north_m, east_m)."""
    pa, pb = at(*a), at(*b)
    return {
        "type": "way",
        "id": wid,
        "tags": tags,
        "geometry": [{"lat": pa[0], "lon": pa[1]}, {"lat": pb[0], "lon": pb[1]}],
    }


def kinds_of(elements: list[dict], readme: str = DEST_README, tmp: Path | None = None) -> dict:
    d = tmp or Path("/nonexistent")
    config = pois.DestinationConfig(
        path=d, bbox=None, navette_operators=["Shuttle Co"], funicular_operators=["FUN"]
    )
    return {p.get("name") or p["osmId"]: p for p in pois.normalize({"elements": elements}, config)}


def test_station_role_explicit_tag_wins() -> None:
    got = kinds_of(
        [
            node(1, 0, 0, aerialway="station", name="A", **{"aerialway:station": "top"}),
            node(2, 500, 0, aerialway="station", name="B", **{"aerialway:station": "bottom"}),
            node(3, 900, 0, aerialway="station", name="M", **{"aerialway:station": "middle"}),
            line_way(10, (0, 0), (500, 0), aerialway="gondola", name="G"),
        ]
    )
    assert got["A"]["kind"] == "lift-top"  # first node, but tagged top
    assert got["B"]["kind"] == "lift-station"  # last node, but tagged bottom
    assert got["M"]["kind"] == "lift-top"  # middle stations are not boarding points


def test_station_role_prefers_lower_end_when_ele_disagrees() -> None:
    # Line drawn downhill by mistake: first node is the higher station.
    got = kinds_of(
        [
            node(1, 0, 0, aerialway="station", name="Upper", ele="2200"),
            node(2, 500, 0, aerialway="station", name="Lower", ele="1600"),
            line_way(10, (0, 0), (500, 0), aerialway="chair_lift", name="C"),
        ]
    )
    assert got["Lower"]["kind"] == "lift-station"
    assert got["Upper"]["kind"] == "lift-top"


def test_station_without_line_geometry_flags_role_unknown_and_funicular_fallback() -> None:
    got = kinds_of(
        [
            node(1, 0, 0, aerialway="station", name="Lonely"),
            node(2, 0, 100, railway="station", name="Valley", operator="FUN", ele="1650"),
            node(3, 900, 900, railway="station", name="Summit", operator="FUN", ele="2180"),
        ]
    )
    assert got["Lonely"]["roleUnknown"] is True
    assert got["Valley"]["kind"] == "funicular-station"
    assert got["Summit"]["kind"] == "lift-top"


def test_zip_line_ignored_and_unnamed_magic_carpet_is_beginner() -> None:
    got = kinds_of(
        [
            node(1, 0, 0, aerialway="station"),
            line_way(10, (0, 0), (40, 0), aerialway="magic_carpet"),  # unnamed
            node(2, 300, 300, aerialway="station", name="Zip start"),
            line_way(11, (300, 300), (600, 600), aerialway="zip_line", name="Zip"),
        ]
    )
    assert got["node/1"]["kind"] == "beginner-lift"
    assert got["Zip start"].get("roleUnknown") is True  # zip line does not make it a lift


def test_duplicates_merge_by_uic_ref_and_shared_line() -> None:
    got = kinds_of(
        [
            # Same uic_ref 70 m apart: one station, both names kept.
            node(1, 0, 0, aerialway="station", name="Village", uic_ref="85001"),
            node(2, 0, 70, aerialway="station", name="Lift Name", uic_ref="85001"),
            line_way(10, (0, 0), (800, 0), aerialway="chair_lift", name="Chair"),
            # Both ends of a magic carpet 60 m apart serve the same line but are different
            # roles; two stations at the *same* end 50 m apart merge.
            node(3, 400, 400, aerialway="station"),
            node(4, 400, 450, aerialway="station"),
            line_way(11, (400, 420), (460, 420), aerialway="magic_carpet", name="Carpet"),
            # Stations 150 m apart on different lines stay separate.
            node(5, -500, 0, aerialway="station", name="East"),
            node(6, -500, 150, aerialway="station", name="West"),
            line_way(12, (-500, 0), (-900, 0), aerialway="t-bar", name="T1"),
            line_way(13, (-500, 150), (-900, 150), aerialway="t-bar", name="T2"),
        ]
    )
    village = got["Village"]
    assert village["aliases"] == ["Lift Name"] and village["alsoOsmIds"] == ["node/2"]
    carpets = [p for p in got.values() if p["kind"] == "beginner-lift"]
    assert len(carpets) == 1 and carpets[0]["alsoOsmIds"] == ["node/4"]
    assert "East" in got and "West" in got


def test_navette_from_route_relation_and_stop_name() -> None:
    got = kinds_of(
        [
            node(1, 0, 0, highway="bus_stop", name="Plain stop"),
            node(2, 100, 0, highway="bus_stop", name="Navette Ecole"),
            {
                "type": "relation",
                "id": 99,
                "tags": {"route": "bus", "operator": "Office du Tourisme Y"},
                "members": [{"type": "node", "ref": 1, "role": "platform"}],
            },
        ]
    )
    assert got["Plain stop"]["kind"] == "navette-stop"  # via the relation's operator
    assert got["Navette Ecole"]["kind"] == "navette-stop"  # via its name


def test_lift_top_never_chosen_by_walk(dest: Path, tmp_path: Path) -> None:
    pois.fetch(dest, tmp_path / "poi.json")
    graph = walk.build_graph(footway_grid())
    walks = walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation(), per_kind=6)
    assert "Top" not in {w["poi"] for w in walks}
    assert "lift-top" not in {w["poiKind"] for w in walks}


class ByTarget:
    """Fake elevation: a climb of `rise` m for routes ending at given targets."""

    name = "fake"

    def __init__(self, rises: dict[tuple[float, float], float]) -> None:
        self.rises = rises

    def profile(self, line):
        end = line[-1]
        rise = next((r for t, r in self.rises.items() if haversine(end, t) < 5), 0.0)
        length = sum(haversine(a, b) for a, b in zip(line, line[1:], strict=False))
        return [(0.0, 1000.0), (length, 1000.0 + rise)]


def haversine(a, b):
    from trips.records import haversine_m

    return haversine_m(a, b)


def test_rank_by_minutes_not_meters(dest: Path, tmp_path: Path) -> None:
    # Two bus stops: 300 m north (steep, +120 m) and 400 m east (flat).
    elements = [
        node(1, 300, 0, highway="bus_stop", name="Steep"),
        node(2, 0, 400, highway="bus_stop", name="Flat"),
    ]
    (tmp_path / "two.json").write_text(json.dumps({"elements": elements}), encoding="utf-8")
    pois.fetch(dest, tmp_path / "two.json")
    graph = walk.build_graph(footway_grid())
    fake = ByTarget({at(300, 0): 120.0})
    walks = walk.compute(dest, walk.OsmGraphEngine(graph), fake, per_kind=1)
    bus = next(w for w in walks if w["poiKind"] == "bus-stop")
    assert bus["poi"] == "Flat"  # longer but faster
    assert bus["ascentM"] == 0
    boots = walk.compute(dest, walk.OsmGraphEngine(graph), fake, per_kind=1, factor=1.5)
    assert next(w for w in boots if w["poiKind"] == "bus-stop")["minutes"] == pytest.approx(
        bus["minutes"] * 1.5, abs=0.1
    )


@pytest.mark.parametrize(
    ("tags", "ok"),
    [
        ({"highway": "footway"}, True),
        ({"highway": "path", "foot": "no"}, False),
        ({"highway": "track", "access": "no"}, False),
        ({"highway": "track", "access": "no", "foot": "yes"}, True),
        ({"highway": "service", "access": "private"}, False),
        ({"highway": "service", "access": "private", "foot": "permissive"}, True),
        ({"highway": "path", "sac_scale": "mountain_hiking"}, True),
        ({"highway": "path", "sac_scale": "demanding_mountain_hiking"}, False),
        ({"highway": "path", "sac_scale": "alpine_hiking"}, False),
    ],
)
def test_walkable_access_rules(tags: dict, ok: bool) -> None:
    assert walk.walkable(tags)[0] is ok


def test_busy_road_without_sidewalk_is_penalized() -> None:
    assert walk.walkable({"highway": "secondary"})[1] > 1
    assert walk.walkable({"highway": "secondary", "sidewalk": "both"})[1] == 1
    assert walk.walkable({"highway": "residential"})[1] == 1


def test_snap_meters_reported_and_warned(dest: Path, tmp_path: Path) -> None:
    pois.fetch(dest, tmp_path / "poi.json")
    (dest / "places" / "alpha.md").write_text(place_md("alpha", 0, -120), encoding="utf-8")
    graph = walk.build_graph(footway_grid())
    warnings: list[str] = []
    walks = walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation(), warn=warnings.append)
    assert all(w["snapMeters"] >= 115 for w in walks)
    assert len(warnings) == 1 and "from the nearest footway" in warnings[0]


def test_rejects_nonpositive_ski_boots(dest: Path, tmp_path: Path) -> None:
    pois.fetch(dest, tmp_path / "poi.json")
    graph = walk.build_graph(footway_grid())
    with pytest.raises(ValueError, match="ski-boots"):
        walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation(), factor=0)
    with pytest.raises(SystemExit):
        main(["walk", str(dest), "--ski-boots", "-1"])


@pytest.mark.parametrize(
    "body",
    [b"<html>502 Bad Gateway</html>", b"[]", b'[{"dist": 0}]', b'{"error": "x"}'],
)
def test_swisstopo_malformed_response_is_a_clear_error(tmp_path: Path, body: bytes) -> None:
    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return body

    provider = walk.SwisstopoProfile(
        tmp_path / "c.json", delay_s=0, opener=lambda req, timeout: Resp()
    )
    with pytest.raises(ValueError, match="swisstopo profile"):
        provider.profile([at(0, 0), at(0, 100)])
    assert not (tmp_path / "c.json").exists()  # nothing bad cached


def test_footway_cache_keyed_by_bbox(dest: Path) -> None:
    calls: list[str] = []
    grid = footway_grid()
    walk.footways(dest, None, fetcher=lambda q: calls.append(q) or grid)
    walk.footways(dest, None, fetcher=lambda q: calls.append(q) or grid)
    assert len(calls) == 1  # cached
    (dest / "README.md").write_text(
        DEST_README.replace("bbox: [45.99, 6.99, 46.02, 7.02]", "bbox: [45.98, 6.98, 46.03, 7.03]"),
        encoding="utf-8",
    )
    walk.footways(dest, None, fetcher=lambda q: calls.append(q) or grid)
    assert len(calls) == 2 and "45.98" in calls[1]


def test_map_unknown_kind_and_full_escaping(dest: Path) -> None:
    pois.write_pois(
        dest,
        [{"kind": "bus-stop", "name": "a<b", "geo": {"lat": 46.0, "lon": 7.0}, "osmId": "x/1"}],
        "t",
    )
    data = mapview.build_data(dest)
    data["pois"][0]["kind"] = "made-up-kind"
    assert "_default" in data["kinds"]
    page = mapview.render(dest)
    payload = page.split('type="application/json">')[1].split("</script>")[0]
    assert "<" not in payload and "\\u003c" in payload
    assert "kindStyle" in page and "D.kinds._default" in page


# ---------------------------------------------------------------- boarding points + toLift


BOARDING_README = DEST_README.replace(
    "funicularOperators: [FUN]\n",
    "funicularOperators: [FUN]\n"
    "boardingPoints:\n"
    "  - Lower\n"  # by name (funicular station)
    "  - {name: Hand Lift, geo: {lat: 46.0, lon: 7.0078}}\n"  # manual coords, ~600 m east
    "navette: {headwayMinutes: 20, rideMinutes: 6}\n",
)


def test_boarding_points_override_replaces_station_detection(dest: Path, tmp_path: Path) -> None:
    (dest / "README.md").write_text(BOARDING_README, encoding="utf-8")
    pois.fetch(dest, tmp_path / "poi.json")
    graph = walk.build_graph(footway_grid())
    walks = walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation(), per_kind=2)
    kinds = {w["poiKind"] for w in walks}
    assert kinds == {"boarding-point", "navette-stop", "bus-stop"}
    boarding = sorted(w["poi"] for w in walks if w["poiKind"] == "boarding-point")
    assert boarding == ["Hand Lift", "Lower"]  # auto-detected "near Sun Chair" ignored


def test_boarding_points_unknown_name_is_an_error(dest: Path, tmp_path: Path) -> None:
    (dest / "README.md").write_text(
        DEST_README.replace("---\n\n#", "boardingPoints: [Nowhere]\n---\n\n#"), encoding="utf-8"
    )
    pois.fetch(dest, tmp_path / "poi.json")
    graph = walk.build_graph(footway_grid())
    with pytest.raises(ValueError, match="Nowhere"):
        walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation())


def test_stop_at_boarding_point_is_flagged(dest: Path, tmp_path: Path) -> None:
    elements = POI_JSON["elements"] + [
        node(40, -290, 10, highway="bus_stop", name="Funicular Stop", operator="Shuttle Co")
    ]
    (tmp_path / "more.json").write_text(json.dumps({"elements": elements}), encoding="utf-8")
    (dest / "README.md").write_text(BOARDING_README, encoding="utf-8")
    pois.fetch(dest, tmp_path / "more.json")
    graph = walk.build_graph(footway_grid())
    walks = walk.compute(dest, walk.OsmGraphEngine(graph), walk.NoElevation(), per_kind=3)
    stop = next(w for w in walks if w["poi"] == "Funicular Stop")
    assert stop["atBoardingPoint"] is True and stop["boardingPoint"] == "Lower"
    other = next(w for w in walks if w["poi"] == "Chapel")
    assert other["atBoardingPoint"] is None


def _w(place: str, kind: str, poi: str, minutes: float, at: bool = False) -> dict:
    return {
        "place": place,
        "poiKind": kind,
        "poi": poi,
        "minutes": minutes,
        "atBoardingPoint": True if at else None,
    }


def test_to_lift_direct_walk_wins_when_faster() -> None:
    config = pois.DestinationConfig(path=Path("."), bbox=None)  # default 15 / 5 minutes
    walks = [_w("a", "boarding-point", "Lift", 8.0), _w("a", "navette-stop", "Square", 2.0)]
    (summary,) = walk.to_lift(walks, config)
    assert summary["toLift"] == {"minutes": 8.0, "via": "walk", "to": "Lift", "walkMinutes": 8.0}


def test_to_lift_navette_wins_when_faster() -> None:
    config = pois.DestinationConfig(
        path=Path("."), bbox=None, navette_headway_min=10, navette_ride_min=4
    )
    walks = [
        _w("a", "boarding-point", "Lift", 25.0),
        _w("a", "navette-stop", "At Lift", 24.0, at=True),  # at the lift: no ride option
        _w("a", "navette-stop", "Square", 2.0),
    ]
    (summary,) = walk.to_lift(walks, config)
    assert summary["toLift"] == {
        "minutes": 11.0,  # 2 walk + 5 wait (headway/2) + 4 ride
        "via": "navette",
        "to": "Square",
        "walkMinutes": 2.0,
        "waitMinutes": 5.0,
        "rideMinutes": 4.0,
        "source": "estimate",
    }


def test_navette_timing_from_readme_and_validation(dest: Path) -> None:
    (dest / "README.md").write_text(BOARDING_README, encoding="utf-8")
    config = pois.load_destination(dest)
    assert (config.navette_headway_min, config.navette_ride_min) == (20.0, 6.0)
    (dest / "README.md").write_text(
        BOARDING_README.replace("headwayMinutes: 20", "headwayMinutes: -3"), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="headwayMinutes"):
        pois.load_destination(dest)


def test_cli_writes_to_lift_summary_and_map_shows_it(dest: Path, tmp_path: Path) -> None:
    (dest / "README.md").write_text(BOARDING_README, encoding="utf-8")
    footfile = tmp_path / "foot.json"
    footfile.write_text(json.dumps(footway_grid()), encoding="utf-8")
    assert main(["pois", "fetch", str(dest), "--from-file", str(tmp_path / "poi.json")]) == 0
    assert main(["walk", str(dest), "--no-elevation", "--footways-file", str(footfile)]) == 0
    summary = walk.load_summary(dest)
    assert summary["alpha"]["toLift"]["via"] in ("walk", "navette")
    data = mapview.build_data(dest)
    assert data["places"][0]["toLift"] == summary["alpha"]["toLift"]


TIMETABLE = """
lines:
  - name: Village Loop
    loop: true
    loopMinutes: 12
    stops:
      - {name: Square, offsetMinutes: 0}
      - {name: Chapel, osmName: Chapel, offsetMinutes: 3}
      - {name: Lift Stop, offsetMinutes: 7}
      - {name: Far End, offsetMinutes: 9, inferred: true}
      - {name: No Offset}
    periods:
      - {name: main, headwayMinutes: 20, firstDeparture: "08:30", lastDeparture: "17:30"}
      - {name: holidays, from: 2026-12-20, to: 2027-01-04, headwayMinutes: 10}
"""


def _timetable(tmp_path: Path) -> list[dict]:
    d = tmp_path / "dest"
    (d / "pois").mkdir(parents=True)
    (d / "pois" / "navette.yml").write_text(TIMETABLE, encoding="utf-8")
    return walk.load_timetable(d)


def test_timetable_ride_and_wait(tmp_path: Path) -> None:
    lines = _timetable(tmp_path)
    t = walk.navette_timing(lines, "Square", {"lift stop"})
    assert (t["rideMinutes"], t["waitMinutes"], t["period"]) == (7.0, 10.0, "main")
    holiday = walk.navette_timing(lines, "Square", {"lift stop"}, on=date(2026, 12, 28))
    assert (holiday["waitMinutes"], holiday["period"]) == (5.0, "holidays")


def test_timetable_loop_wraps_and_inferred_passes_through(tmp_path: Path) -> None:
    lines = _timetable(tmp_path)
    t = walk.navette_timing(lines, "Far End", {"lift stop"})
    assert t["rideMinutes"] == 10.0  # 12 - 9 + 7, around the loop
    assert t["inferred"] is True


def test_timetable_missing_offset_falls_back_to_estimate(tmp_path: Path) -> None:
    lines = _timetable(tmp_path)
    assert walk.navette_timing(lines, "No Offset", {"lift stop"}) is None
    config = pois.DestinationConfig(path=Path("."), bbox=None)
    walks = [_w("a", "navette-stop", "No Offset", 1.0), _w("a", "navette-stop", "Square", 2.0)]
    (summary,) = walk.to_lift(walks, config, timetable=lines, at_boarding={"lift stop"})
    # Square via timetable: 2 + 10 + 7 = 19; No Offset via estimate: 1 + 7.5 + 5 = 13.5.
    assert summary["toLift"]["to"] == "No Offset" and summary["toLift"]["source"] == "estimate"
    walks = [_w("a", "navette-stop", "Square", 2.0)]
    (summary,) = walk.to_lift(walks, config, timetable=lines, at_boarding={"lift stop"})
    assert summary["toLift"]["source"] == "timetable" and summary["toLift"]["minutes"] == 19.0
    assert summary["toLift"]["line"] == "Village Loop"


def test_timetable_loader_tolerates_junk(tmp_path: Path) -> None:
    d = tmp_path / "dest"
    (d / "pois").mkdir(parents=True)
    (d / "pois" / "navette.yml").write_text(
        "lines:\n  - not a mapping\n  - {name: X, stops: [{offsetMinutes: 2}, 5], periods: [7]}\n",
        encoding="utf-8",
    )
    (line,) = walk.load_timetable(d)
    assert line["stops"] == [] and line["periods"] == []
    assert walk.load_timetable(tmp_path) == []  # no file
