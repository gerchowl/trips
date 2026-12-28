"""Listing / effective views, prices and `trips show|list` (issue #17). Synthetic data only."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest
import yaml

from trips import cli, index, seasons, views

from .conftest import write_jsonl

SEEN_1 = "2026-11-01T10:00:00Z"
SEEN_2 = "2026-12-01T10:00:00Z"


def detail(ref: str, seen: str, prices=None, **fields) -> dict:
    base = {
        "name": f"Unit {ref}",
        "geo": {"lat": 46.2101, "lon": 7.5302},
        "locality": "Testville",
        "bedrooms": 3,
        "maxGuests": 6,
        "pets": "forbidden",
        "parking": {"spaces": 1, "kind": "outdoor"},
    }
    base.update(fields)
    obs = {"source": "agency-x", "sourceRef": ref, "view": "detail", "seenAt": seen, "fields": base}
    if prices is not None:
        obs["prices"] = prices
    return obs


def search(ref: str, seen: str, **fields) -> dict:
    base = {"name": f"Unit {ref}", "bedrooms": 3, "locality": "Testville"}
    base.update(fields)
    return {
        "source": "agency-x",
        "sourceRef": ref,
        "view": "search",
        "seenAt": seen,
        "fields": base,
    }


def curve(*weeks: tuple[str, int], seen_note: bool = True) -> list[dict]:
    out = (
        [
            {
                "kind": "curve-note",
                "currency": "CHF",
                "basis": "listed",
                "weekNights": 7,
                "includes": ["rent"],
            }
        ]
        if seen_note
        else []
    )
    out.append({"kind": "lowest", "amount": 900, "currency": "CHF", "basis": "listed-from"})
    out += [{"kind": "week", "checkin": c, "amount": a} for c, a in weeks]
    return out


def db(root: Path) -> sqlite3.Connection:
    con = sqlite3.connect(index.build(root).path)
    con.row_factory = sqlite3.Row
    return con


def eff(con, eid: str) -> dict:
    return dict(con.execute("SELECT * FROM effective WHERE id=?", (eid,)).fetchone())


def field(con, eid: str, name: str) -> dict:
    row = con.execute(
        "SELECT * FROM effective_fields WHERE id=? AND field=?", (eid, name)
    ).fetchone()
    return {**dict(row), "value": json.loads(row["value"])}


# ---------------------------------------------------------------- precedence


def test_detail_beats_search_and_newer_search_fills_gaps(instance: Path) -> None:
    write_jsonl(
        instance,
        "agency-x",
        [
            search("L1", SEEN_2, bedrooms=2, maxGuests=4, wifi=True),
            detail("L1", SEEN_1),
        ],
    )
    con = db(instance)
    assert field(con, "agency-x:L1", "bedrooms")["value"] == 3  # older detail beats newer search
    assert field(con, "agency-x:L1", "bedrooms")["fromView"] == "detail"
    assert field(con, "agency-x:L1", "wifi")["fromView"] == "search"  # only search knows it
    assert eff(con, "agency-x:L1")["implicit"] == 1


def test_place_frontmatter_wins_over_every_listing(instance: Path) -> None:
    # chalet-alpha (conftest) says bedrooms 3 and aliases agency-x AX-1.
    write_jsonl(instance, "agency-x", [detail("AX-1", SEEN_2, bedrooms=4, wifi=True)])
    con = db(instance)
    rec = eff(con, "chalet-alpha")
    assert rec["implicit"] == 0 and rec["bedrooms"] == 3
    assert field(con, "chalet-alpha", "bedrooms")["origin"] == "place"
    assert field(con, "chalet-alpha", "wifi")["fromRef"] == "AX-1"  # machine fills the rest
    # the aliased listing does not also appear as an implicit record
    assert con.execute("SELECT count(*) FROM effective WHERE id='agency-x:AX-1'").fetchone()[0] == 0
    bedroom_conflicts = con.execute(
        "SELECT origin, chosen, value FROM conflicts WHERE id='chalet-alpha' AND field='bedrooms'"
        " ORDER BY chosen DESC"
    ).fetchall()
    assert [tuple(r) for r in bedroom_conflicts] == [("place", 1, "3"), ("listing", 0, "4")]


def test_conflict_between_aliased_listings_is_recorded(instance: Path) -> None:
    place = instance / "destinations/testville/places/chalet-alpha.md"
    text = (
        place.read_text()
        .replace(
            '  - {source: agency-x, ref: "AX-1", url: https://example.org/ax-1}',
            '  - {source: agency-x, ref: "AX-1", url: https://example.org/ax-1}\n'
            '  - {source: agency-y, ref: "Y-9", url: https://example.org/y-9}',
        )
        .replace("maxGuests: 6\n", "")
    )
    place.write_text(text)
    write_jsonl(instance, "agency-x", [detail("AX-1", SEEN_1, maxGuests=6)])
    write_jsonl(
        instance, "agency-y", [{**detail("Y-9", SEEN_2, maxGuests=8), "source": "agency-y"}]
    )
    con = db(instance)
    assert field(con, "chalet-alpha", "maxGuests")["value"] == 8  # newest detail
    rows = con.execute(
        "SELECT fromSource, chosen FROM conflicts WHERE id='chalet-alpha' AND field='maxGuests'"
        " ORDER BY chosen DESC"
    ).fetchall()
    assert [tuple(r) for r in rows] == [("agency-y", 1), ("agency-x", 0)]


def test_agreeing_values_and_nearby_geo_are_no_conflict(instance: Path) -> None:
    write_jsonl(
        instance,
        "agency-x",
        [
            search("L2", SEEN_1, geo={"lat": 46.21011, "lon": 7.53021}),
            detail("L2", SEEN_2),
        ],
    )
    con = db(instance)
    assert con.execute("SELECT count(*) FROM conflicts WHERE id='agency-x:L2'").fetchone()[0] == 0


def test_implicit_ids_stable_across_rebuilds(instance: Path) -> None:
    write_jsonl(instance, "agency-x", [detail("L3", SEEN_1), search("L4", SEEN_1)])
    first = [tuple(r) for r in db(instance).execute("SELECT * FROM effective ORDER BY id")]
    second = [tuple(r) for r in db(instance).execute("SELECT * FROM effective ORDER BY id")]
    assert first == second
    assert {r[0] for r in first} == {"chalet-alpha", "agency-x:L3", "agency-x:L4"}


def test_implicit_listing_gets_destination_from_bbox(instance: Path) -> None:
    readme = instance / "destinations/testville/README.md"
    readme.write_text("---\nbbox: [46.20, 7.52, 46.22, 7.54]\n---\n")
    write_jsonl(
        instance,
        "agency-x",
        [detail("L5", SEEN_1), detail("L6", SEEN_1, geo={"lat": 47.0, "lon": 8.0})],
    )
    con = db(instance)
    assert eff(con, "agency-x:L5")["destination"] == "testville"
    assert eff(con, "agency-x:L6")["destination"] is None


# ---------------------------------------------------------------- prices and seasons


def test_price_normalization_forms() -> None:
    rows = views.normalize_prices(
        [
            {"kind": "curve-note", "currency": "CHF", "basis": "listed", "weekNights": 7},
            {"kind": "week", "checkin": "2027-02-13", "amount": 1500},
            {"kind": "cheapest", "checkin": "2027-02-14", "nights": 3, "amount": 700},
            {
                "period": ["2027-03-01", "2027-03-05"],
                "amount": 800.0,
                "currency": "EUR",
                "basis": "bare-rent",
            },
            {"kind": "lowest", "amount": 900},
            {"kind": "week", "checkin": "not-a-date", "amount": 1},
            {"kind": "week", "checkin": "2027-02-20"},  # no amount
        ]
    )
    got = [(r["kind"], r["checkin"], r["nights"], r["amount"], r["currency"]) for r in rows]
    assert got == [
        ("week", date(2027, 2, 13), 7, 1500, "CHF"),
        ("cheapest", date(2027, 2, 14), 3, 700, "CHF"),
        ("quote", date(2027, 3, 1), 4, 800, "EUR"),
        ("lowest", None, None, 900, "CHF"),
    ]


@pytest.mark.parametrize(
    ("day", "week", "tag"),
    [
        (date(2026, 12, 26), "2026-W52", "christmas-newyear"),
        (date(2027, 1, 6), "2027-W01", "christmas-newyear"),
        (date(2027, 2, 13), "2027-W06", "february-sports"),
        (date(2027, 3, 28), "2027-W12", "easter"),  # Easter Sunday 2027
        (date(2027, 3, 31), "2027-W13", "easter"),  # the week after
        (date(2027, 4, 7), "2027-W14", "winter-offpeak"),
        (date(2027, 7, 24), "2027-W29", "summer-peak"),
        (date(2027, 6, 5), "2027-W22", "summer-offpeak"),
        (date(2027, 10, 9), "2027-W40", "autumn"),
        (date(2020, 12, 30), "2020-W53", "christmas-newyear"),
    ],
)
def test_season_tags(day: date, week: str, tag: str) -> None:
    assert seasons.iso_week(day) == week
    assert seasons.tag_for(day) == tag


def test_easter_dates() -> None:
    assert seasons.easter(2027) == date(2027, 3, 28)
    assert seasons.easter(2028) == date(2028, 4, 16)


def test_builtin_seasons_match_repo_file() -> None:
    path = Path(__file__).parent.parent / "seasons.yml"
    if not path.exists():
        pytest.skip("seasons.yml not in this source tree")
    doc = yaml.safe_load(path.read_text())
    file_tags = {
        k: {kk: vv for kk, vv in (v or {}).items() if kk in ("weeks", "leadWeeks")}
        for k, v in doc["tags"].items()
    }
    assert file_tags == seasons.DEFAULT_TAGS


def test_price_rows_tagged_and_curve_change(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "agency-x",
        [
            detail(
                "P1",
                SEEN_1,
                prices=curve(("2027-02-13", 1500), ("2027-03-27", 1700), ("2027-04-10", 1100)),
            ),
            detail("P1", SEEN_2, prices=curve(("2027-02-13", 1600), ("2027-03-27", 1700))),
        ],
    )
    con = db(instance)
    rows = con.execute(
        "SELECT checkin, isoWeek, seasonTag FROM prices WHERE effective_id='agency-x:P1'"
        " AND seenAt=? AND checkin IS NOT NULL ORDER BY checkin",
        (SEEN_2,),
    ).fetchall()
    assert [tuple(r) for r in rows] == [
        ("2027-02-13", "2027-W06", "february-sports"),
        ("2027-03-27", "2027-W12", "easter"),
    ]
    from trips.cli_views import current_prices

    current = {p["checkin"]: p for p in current_prices(con, "agency-x:P1")}
    assert set(current) == {"2027-02-13", "2027-03-27"}  # 04-10 dropped from newest lookup
    assert current["2027-02-13"]["change"] == 100
    assert current["2027-03-27"]["change"] == 0

    assert cli.main(["--root", str(instance), "show", "agency-x:P1"]) == 0
    out = capsys.readouterr().out
    assert "2027-W06  february-sports" in out and "+100" in out
    assert cli.main(["--root", str(instance), "show", "agency-x:P1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["effective"]["id"] == "agency-x:P1"
    assert data["listings"][0]["views"] == ["detail"]


def test_show_unknown_id_fails(instance: Path, capsys) -> None:
    assert cli.main(["--root", str(instance), "show", "nope:1"]) == 1
    assert "no effective record" in capsys.readouterr().err


# ---------------------------------------------------------------- list


@pytest.fixture
def listed(instance: Path) -> Path:
    write_jsonl(
        instance,
        "agency-x",
        [
            detail(
                "A",
                SEEN_1,
                bedrooms=2,
                pets="allowed",
                prices=curve(("2027-02-13", 1200), ("2027-02-20", 1300)),
            ),
            detail(
                "B",
                SEEN_1,
                bedrooms=4,
                maxGuests=8,
                locality="Otherville",
                prices=curve(("2027-02-13", 2000)),
            ),
            detail(
                "C",
                SEEN_1,
                bedrooms=3,
                parking={"spaces": 0, "kind": "none"},
                prices=curve(("2027-02-20", 900)),
            ),
        ],
    )
    return instance


def ids(root: Path, *args: str, capsys) -> list[str]:
    assert cli.main(["--root", str(root), "list", "--json", *args]) == 0
    captured = capsys.readouterr()
    return [r["id"] for r in json.loads(captured.out)]


def test_list_filters(listed: Path, capsys) -> None:
    # chalet-alpha states no locality and has no listing data: it is not in Testville
    assert ids(listed, "--locality", "testville", capsys=capsys) == ["agency-x:A", "agency-x:C"]
    assert ids(listed, "--min-bedrooms", "3", "--implicit", capsys=capsys) == [
        "agency-x:B",
        "agency-x:C",
    ]
    assert ids(listed, "--min-guests", "7", capsys=capsys) == ["agency-x:B"]
    assert ids(listed, "--pets", "allowed", capsys=capsys) == ["agency-x:A"]
    assert ids(listed, "--parking", capsys=capsys) == ["agency-x:A", "agency-x:B"]
    assert ids(listed, "--places", capsys=capsys) == ["chalet-alpha"]


def test_list_week_and_price(listed: Path, capsys) -> None:
    assert ids(listed, "--week", "2027-W06", "--sort", "price", capsys=capsys) == [
        "agency-x:A",
        "agency-x:B",
    ]
    assert ids(listed, "--week", "2027-W07", "--max-price", "1000", capsys=capsys) == ["agency-x:C"]
    with pytest.raises(SystemExit):
        cli.main(["--root", str(listed), "list", "--week", "2027-W99x"])


def test_list_max_to_lift_without_walks_is_skipped(listed: Path, capsys) -> None:
    got = ids(listed, "--max-to-lift", "5", capsys=capsys)
    assert len(got) == 4  # filter skipped


def test_list_max_to_lift_with_walks(listed: Path, capsys) -> None:
    pois = listed / "destinations/testville/pois"
    pois.mkdir(parents=True)
    (pois / "walks.yml").write_text(
        yaml.safe_dump(
            {
                "walks": [],
                "places": [
                    {"place": "chalet-alpha", "toLift": {"minutes": 4, "via": "walk", "to": "X"}}
                ],
            }
        )
    )
    readme = listed / "destinations/testville/README.md"
    readme.write_text("---\nbbox: [46.20, 7.52, 46.22, 7.54]\n---\n")
    assert ids(listed, "--max-to-lift", "5", capsys=capsys) == ["chalet-alpha"]


def test_load_places_from_index_includes_implicit_listings(instance: Path) -> None:
    from trips import walk

    readme = instance / "destinations/testville/README.md"
    readme.write_text("---\nbbox: [46.20, 7.52, 46.22, 7.54]\n---\n")
    write_jsonl(instance, "agency-x", [detail("W1", SEEN_1)])
    dest = instance / "destinations/testville"
    assert [p["_slug"] for p in walk.load_places(dest)] == ["chalet-alpha"]
    got = {p["_slug"]: p for p in walk.load_places(dest, from_index=True)}
    assert set(got) == {"agency-x:W1", "chalet-alpha"}
    assert got["agency-x:W1"]["_geo"] == (46.2101, 7.5302)
    assert got["agency-x:W1"]["parking"] == {"spaces": 1, "kind": "outdoor"}
