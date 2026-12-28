"""`trips calendar` (availability matrix). Synthetic data only."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from trips import cli, index

from .conftest import write_jsonl

SEEN = "2026-12-01T10:00:00Z"


def _obs(ref: str, availability: dict, **extra) -> dict:
    fields = {
        "title": extra.get("name") or f"Unit {ref}",
        "coordinates": [46.21, 7.53],
        "beds": 4,
        "bedrooms": 2,
        "maxGuests": extra.get("maxGuests", 4),
        "locality": extra.get("locality", "Testville"),
    }
    return {
        "source": "s",
        "sourceRef": ref,
        "view": "detail",
        "seenAt": extra.get("seenAt", SEEN),
        "fields": fields,
        "availability": availability,
    }


def _run(root: Path, capsys, *args: str) -> str:
    rc = cli.main(["--root", str(root), "calendar", *args])
    assert rc == 0
    captured = capsys.readouterr()
    return captured.out


def _rc(root: Path, capsys, *args: str) -> tuple[int, str, str]:
    rc = cli.main(["--root", str(root), "calendar", *args])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def test_availability_rows_in_index(instance: Path) -> None:
    """The index gains one row per observable night per effective record."""
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "L1",
                {
                    "from": "2027-01-23",
                    "to": "2027-01-27",
                    "blocked": ["2027-01-24", "2027-01-26"],
                    "starts": [{"date": "2027-01-27"}],
                },
            )
        ],
    )
    con = sqlite3.connect(index.build(instance).path)
    con.row_factory = sqlite3.Row
    rows = [
        tuple(r)
        for r in con.execute(
            "SELECT effective_id, night, status, arrival FROM availability "
            "WHERE effective_id='s:L1' ORDER BY night"
        )
    ]
    assert rows == [
        ("s:L1", "2027-01-23", "free", 0),
        ("s:L1", "2027-01-24", "blocked", 0),
        ("s:L1", "2027-01-25", "free", 0),
        ("s:L1", "2027-01-26", "blocked", 0),
        ("s:L1", "2027-01-27", "free", 1),
    ]


def test_freshest_detail_wins_across_multiple_listings(instance: Path) -> None:
    """Rule for multi-listing effective records: the newest `detail` lookup wins."""
    place = instance / "destinations/testville/places/chalet-alpha.md"
    text = place.read_text().replace(
        '  - {source: agency-x, ref: "AX-1", url: https://example.org/ax-1}',
        '  - {source: agency-x, ref: "AX-1", url: https://example.org/ax-1}\n'
        '  - {source: s, ref: "L1", url: https://example.org/l1}',
    )
    place.write_text(text)
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "L1",
                {
                    "from": "2027-01-23",
                    "to": "2027-01-24",
                    "blocked": ["2027-01-23"],
                },
                seenAt="2026-10-01T10:00:00Z",
            )
        ],
    )
    # Newer, different agency, same place, says free
    write_jsonl(
        instance,
        "agency-x",
        [
            {
                **_obs(
                    "AX-1",
                    {
                        "from": "2027-01-23",
                        "to": "2027-01-24",
                        "blocked": [],
                    },
                    seenAt="2026-12-02T10:00:00Z",
                ),
                "source": "agency-x",
            }
        ],
    )
    con = sqlite3.connect(index.build(instance).path)
    row = con.execute(
        "SELECT status, source FROM availability WHERE effective_id=? AND night=?",
        ("chalet-alpha", "2027-01-23"),
    ).fetchone()
    # Newest detail (agency-x, 2026-12-02) wins over the older s:L1 lookup.
    assert row == ("free", "agency-x")


def test_plain_render_month_boundary(instance: Path, capsys) -> None:
    """Golden render: a free-filter column, a cross-month range, ASCII flag off."""
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "A",
                {
                    "from": "2027-01-20",
                    "to": "2027-02-10",
                    "blocked": [
                        "2027-01-25",
                        "2027-01-26",
                        "2027-01-27",
                    ],
                    "starts": [{"date": "2027-01-30"}],
                },
                name="Chalet Alpha",
            )
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-02-06",
        "--free",
        "2027-01-28" + ".." + "2027-02-01",
        "--arrivals",
        "--no-color",
        "--width",
        "100",
    )
    lines = out.splitlines()
    # month banner line crossing Jan → Feb
    month_line = next(line for line in lines if "Jan 2027" in line)
    assert "Feb 2027" in month_line
    weekday_line = next(line for line in lines if "Sa Su Mo Tu" in line)
    assert "Sa Su Mo Tu We Th Fr Sa Su Mo Tu We Th Fr" in weekday_line
    day_line = next(line for line in lines if "23 24 25" in line)
    assert "23 24 25 26 27 28 29 30 31  1  2  3  4  5" in day_line
    mark_line = next(line for line in lines if "▼" in line)
    assert mark_line.count("▼") == 4
    row = next(line for line in lines if "Chalet Alpha" in line)
    # Three blocked (■), then free (·), then an arrival (◆) on 2027-01-30
    assert "■  ■  ■" in row
    assert "◆" in row  # arrival glyph present
    # The first observable night (2027-01-23) is inside the window → free dot
    assert row.index("·") < row.index("■")
    assert "legend: ■ blocked" in out


def test_ascii_render(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "A",
                {
                    "from": "2027-01-23",
                    "to": "2027-01-29",
                    "blocked": ["2027-01-25"],
                },
                name="Chalet Alpha",
            )
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-27",
        "--ascii",
        "--width",
        "100",
    )
    row = next(line for line in out.splitlines() if "Chalet Alpha" in line)
    assert " .  .  #  ." in row  # free, free, blocked, free
    assert "legend: # blocked" in out
    assert "(ASCII mode)" in out


def test_free_filter_drops_records_with_blocked_requested_nights(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "FREE",
                {"from": "2027-01-28", "to": "2027-02-01", "blocked": []},
                name="Free Flat",
            ),
            _obs(
                "BOOKED",
                {
                    "from": "2027-01-28",
                    "to": "2027-02-01",
                    "blocked": ["2027-01-30"],
                },
                name="Booked Flat",
            ),
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-28",
        "--to",
        "2027-02-01",
        "--free",
        "2027-01-28" + ".." + "2027-02-01",
        "--no-color",
        "--width",
        "120",
    )
    assert "Free Flat" in out
    assert "Booked Flat" not in out


def test_unknown_nights_outside_window_render_as_no_data(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "W",
                {"from": "2027-01-25", "to": "2027-01-27", "blocked": []},
                name="Window Flat",
            )
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-29",
        "--no-color",
        "--width",
        "100",
    )
    row = next(line for line in out.splitlines() if "Window Flat" in line)
    # Nights 23, 24 and 28 are outside the window → '?'
    # The window covers 25, 26, 27: free dots. 28 is one night past `to`.
    assert row.count("?") >= 3  # 23, 24, 28


def test_grouping_by_guests(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "small",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": []},
                name="Small",
                maxGuests=2,
            ),
            _obs(
                "mid",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": []},
                name="Mid",
                maxGuests=4,
            ),
            _obs(
                "big",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": []},
                name="Big",
                maxGuests=8,
            ),
            _obs(
                "huge",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": []},
                name="Huge",
                maxGuests=12,  # outside buckets → dropped
            ),
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-27",
        "--implicit",
        "--group-by",
        "guests",
        "--guest-buckets",
        "2-4,6-10",
        "--no-color",
        "--width",
        "120",
    )
    assert "# 2–4 guests  (2)" in out  # small + mid
    assert "# 6–10 guests  (1)" in out  # big
    assert "Huge" not in out


def test_width_too_narrow_errors(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "N",
                {"from": "2027-01-23", "to": "2027-02-10", "blocked": []},
                name="A Really Quite Long Place Name",
            )
        ],
    )
    rc, _, err = _rc(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-02-06",
        "--no-color",
        "--width",
        "40",
    )
    assert rc == 1
    assert "terminal too narrow" in err


def test_json_emits_matrix(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "J",
                {
                    "from": "2027-01-23",
                    "to": "2027-01-27",
                    "blocked": ["2027-01-25"],
                    "starts": [{"date": "2027-01-26"}],
                },
                name="JSON Flat",
            )
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-27",
        "--implicit",
        "--json",
    )
    data = json.loads(out)
    assert data["nights"] == ["2027-01-23", "2027-01-24", "2027-01-25", "2027-01-26"]
    records = data["groups"][0]["records"]
    assert len(records) == 1
    nights = records[0]["nights"]
    assert [n["status"] for n in nights] == ["free", "free", "blocked", "free"]
    assert nights[3]["arrival"] is True


def test_min_guests_and_max_guests(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "small",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": []},
                name="Small",
                maxGuests=2,
            ),
            _obs(
                "big",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": []},
                name="Big",
                maxGuests=8,
            ),
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-27",
        "--implicit",
        "--min-guests",
        "4",
        "--no-color",
        "--width",
        "120",
    )
    assert "Big" in out and "Small" not in out
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-27",
        "--implicit",
        "--max-guests",
        "4",
        "--no-color",
        "--width",
        "120",
    )
    assert "Small" in out and "Big" not in out


def test_sort_most_blocked_first(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "free",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": []},
                name="All Free",
            ),
            _obs(
                "most-blocked",
                {
                    "from": "2027-01-23",
                    "to": "2027-01-29",
                    "blocked": ["2027-01-23", "2027-01-24", "2027-01-25"],
                },
                name="Mostly Blocked",
            ),
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-27",
        "--no-color",
        "--width",
        "120",
    )
    i_blocked = out.index("Mostly Blocked")
    i_free = out.index("All Free")
    assert i_blocked < i_free, "most-blocked rows should sort first"


def test_locality_codes_from_readme(instance: Path, capsys) -> None:
    readme = instance / "destinations/testville/README.md"
    # bbox makes implicit listings adopt destination=testville, which keys the lookup.
    readme.write_text(
        "---\nbbox: [46.20, 7.52, 46.22, 7.54]\nlocalityCodes:\n  Testville: TV\n---\n"
    )
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "A",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": []},
                name="Sample",
            )
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-27",
        "--implicit",
        "--no-color",
        "--width",
        "120",
    )
    row = next(line for line in out.splitlines() if "Sample" in line)
    assert row.lstrip().startswith("TV ")
