"""POIs, walks and map on synthetic data (public repo: no real places)."""

from __future__ import annotations

import json
import math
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
        ("lift-station", "Top"),
        ("lift-station", "near Sun Chair"),  # unnamed station named after its line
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
