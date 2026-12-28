"""`trips calendar` (availability matrix). Synthetic data only."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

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
    """The index gains one row per observable night per effective record;
    arrival=1 only when a `starts[]` entry has a non-empty `nights` list
    or (legacy) a non-empty `bookableEnds`."""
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
                    "starts": [
                        {"date": "2027-01-27", "nights": [3]},  # new shape
                        {"date": "2027-01-25", "bookableEnds": ["2027-01-28"]},  # legacy
                        {"date": "2027-01-23"},  # empty → not an arrival
                    ],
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
            "WHERE effective_id=? ORDER BY night",
            ("s:L1",),
        )
    ]
    assert rows == [
        ("s:L1", "2027-01-23", "free", 0),  # start entry with no nights/ends
        ("s:L1", "2027-01-24", "blocked", 0),
        ("s:L1", "2027-01-25", "free", 1),  # legacy bookableEnds
        ("s:L1", "2027-01-26", "blocked", 0),
        ("s:L1", "2027-01-27", "free", 1),  # new nights[...]
    ]


def test_degenerate_availability_lookup_is_skipped(instance: Path) -> None:
    """A later detail lookup with no starts and no blocked nights is
    skipped in favour of an earlier informative one."""
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "L1",
                {
                    "from": "2027-01-23",
                    "to": "2027-01-25",
                    "blocked": ["2027-01-24"],
                    "starts": [],
                },
                seenAt="2026-11-01T10:00:00Z",
            ),
            # Later, uninformative refresh: same window, nothing in it
            _obs(
                "L1",
                {"from": "2027-01-23", "to": "2027-01-25", "blocked": [], "starts": []},
                seenAt="2026-12-01T10:00:00Z",
            ),
        ],
    )
    con = sqlite3.connect(index.build(instance).path)
    con.row_factory = sqlite3.Row
    row = con.execute(
        "SELECT status, seenAt FROM availability WHERE effective_id=? AND night=?",
        ("s:L1", "2027-01-24"),
    ).fetchone()
    # Earlier informative lookup wins, so the blocked night survives.
    assert row["status"] == "blocked"
    assert row["seenAt"] == "2026-11-01T10:00:00Z"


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
    # Newer, different agency, same place, says free (informative: has starts)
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
                        "starts": [{"date": "2027-01-23", "nights": [2, 3]}],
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
                    "starts": [{"date": "2027-01-30", "nights": [1, 2, 3, 4, 5, 6, 7]}],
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
        "140",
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
                    "starts": [{"date": "2027-01-26", "nights": [1, 2]}],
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


def _priced_obs(
    ref: str,
    checkin: str,
    amount: float,
    currency: str = "CHF",
    basis: str = "listed",
    nights: int = 7,
    availability: dict | None = None,
    name: str | None = None,
    seen: str = SEEN,
) -> dict:
    """Shortcut: detail observation carrying one week-style price + availability."""
    av = availability or {"from": "2027-01-23", "to": "2027-02-10", "blocked": []}
    return _obs(
        ref,
        av,
        name=name or f"Flat {ref}",
        seenAt=seen,
        **{
            "_extra_prices": [
                {
                    "kind": "curve-note",
                    "currency": currency,
                    "basis": basis,
                    "weekNights": nights,
                },
                {"kind": "week", "checkin": checkin, "amount": amount},
            ]
        },
    )


def _obs_with_prices(ref: str, availability: dict, prices: list[dict], **extra) -> dict:
    o = _obs(ref, availability, **extra)
    o["prices"] = prices
    return o


# ---------------------------------------------------------------- price column


def test_price_column_requires_free_stay_under_free(instance: Path, capsys) -> None:
    """With --free A..B: price only when a stay covers A..B and every one of
    its nights is free. Otherwise '–'."""
    write_jsonl(
        instance,
        "s",
        [
            _obs_with_prices(
                "COVER",
                {
                    "from": "2027-01-23",
                    "to": "2027-02-10",
                    "blocked": [],  # entirely free
                    "starts": [{"date": "2027-01-23", "nights": [7]}],
                },
                [
                    {
                        "kind": "curve-note",
                        "currency": "CHF",
                        "basis": "listed",
                        "weekNights": 7,
                    },
                    # Week stay fully covers the requested free range
                    {"kind": "week", "checkin": "2027-01-23", "amount": 1100},
                ],
                name="Covers",
            ),
            _obs_with_prices(
                "NOCOVER",
                {
                    "from": "2027-01-23",
                    "to": "2027-02-10",
                    "blocked": ["2027-01-23", "2027-01-24"],  # stay-start nights not free
                    "starts": [{"date": "2027-01-23", "nights": [7]}],
                },
                [
                    {
                        "kind": "curve-note",
                        "currency": "CHF",
                        "basis": "listed",
                        "weekNights": 7,
                    },
                    {"kind": "week", "checkin": "2027-01-23", "amount": 900},
                ],
                name="Blocked",
            ),
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-02-06",
        "--implicit",
        "--free",
        "2027-01-28" + ".." + "2027-01-30",  # 2 nights the week stay covers
        "--no-color",
        "--width",
        "140",
    )
    covers_row = next(line for line in out.splitlines() if "Covers" in line)
    blocked_row = next(line for line in out.splitlines() if "Blocked" in line)
    assert "1'100/7n" in covers_row  # stay covers 01-28..01-30 and all nights free
    # Blocked passes the --free filter (requested nights are free), but no
    # stay covers the range with all its own nights free → "–".
    assert "1'100/7n" not in blocked_row and "–" in blocked_row


def test_price_longer_marks_with_star(instance: Path, capsys) -> None:
    """A stay longer than requested is tagged `*`."""
    write_jsonl(
        instance,
        "s",
        [
            _obs_with_prices(
                "L",
                {
                    "from": "2027-01-23",
                    "to": "2027-02-10",
                    "blocked": [],
                    "starts": [{"date": "2027-01-23", "nights": [14]}],
                },
                [
                    {
                        "kind": "curve-note",
                        "currency": "CHF",
                        "basis": "listed",
                        "weekNights": 14,
                    },
                    {
                        "kind": "week",
                        "checkin": "2027-01-23",
                        "amount": 2200,
                    },
                ],
                name="Long",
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
        "--implicit",
        "--free",
        "2027-01-28" + ".." + "2027-01-30",
        "--no-color",
        "--width",
        "140",
    )
    row = next(line for line in out.splitlines() if "Long" in line)
    assert "2'200/14n*" in row
    assert "* stay longer than requested" in out


def test_price_without_free_needs_checkin_free(instance: Path, capsys) -> None:
    """Without --free: price only if the 7 nights from --price-checkin are free."""
    write_jsonl(
        instance,
        "s",
        [
            _obs_with_prices(
                "OK",
                {
                    "from": "2027-01-23",
                    "to": "2027-02-10",
                    "blocked": [],
                    "starts": [{"date": "2027-01-23", "nights": [7]}],
                },
                [
                    {
                        "kind": "curve-note",
                        "currency": "CHF",
                        "basis": "listed",
                        "weekNights": 7,
                    },
                    {"kind": "week", "checkin": "2027-01-23", "amount": 1000},
                ],
                name="OK",
            ),
            _obs_with_prices(
                "BOOKED",
                {
                    "from": "2027-01-23",
                    "to": "2027-02-10",
                    "blocked": ["2027-01-25"],  # night inside stay is blocked
                    "starts": [{"date": "2027-01-23", "nights": [7]}],
                },
                [
                    {
                        "kind": "curve-note",
                        "currency": "CHF",
                        "basis": "listed",
                        "weekNights": 7,
                    },
                    {"kind": "week", "checkin": "2027-01-23", "amount": 900},
                ],
                name="Booked",
            ),
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-30",
        "--implicit",
        "--price-checkin",
        "2027-01-23",
        "--no-color",
        "--width",
        "140",
    )
    ok_row = next(
        line for line in out.splitlines() if " OK " in line or line.strip().startswith("Te OK")
    )
    booked_row = next(line for line in out.splitlines() if "Booked" in line)
    assert "1'000/7n" in ok_row
    assert "1'000/7n" not in booked_row
    assert "–" in booked_row  # en dash


def test_mixed_currency_basis_puts_suffix_on_rows(instance: Path, capsys) -> None:
    """When shown rows mix currency/basis, the header stays neutral and each
    row's price cell carries the currency+basis suffix."""
    write_jsonl(
        instance,
        "s",
        [
            _obs_with_prices(
                "CHF1",
                {
                    "from": "2027-01-23",
                    "to": "2027-02-10",
                    "blocked": [],
                    "starts": [{"date": "2027-01-23", "nights": [7]}],
                },
                [
                    {
                        "kind": "curve-note",
                        "currency": "CHF",
                        "basis": "listed",
                        "weekNights": 7,
                    },
                    {"kind": "week", "checkin": "2027-01-23", "amount": 1100},
                ],
                name="Swiss",
            ),
            _obs_with_prices(
                "CHF2",
                {
                    "from": "2027-01-23",
                    "to": "2027-02-10",
                    "blocked": [],
                    "starts": [{"date": "2027-01-23", "nights": [7]}],
                },
                [
                    {
                        "kind": "curve-note",
                        "currency": "CHF",
                        "basis": "bare-rent",  # different basis within CHF
                        "weekNights": 7,
                    },
                    {"kind": "week", "checkin": "2027-01-23", "amount": 800},
                ],
                name="Bare",
            ),
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-30",
        "--implicit",
        "--price-checkin",
        "2027-01-23",
        "--no-color",
        "--width",
        "180",
    )
    swiss = next(line for line in out.splitlines() if "Swiss" in line)
    bare = next(line for line in out.splitlines() if "Bare" in line)
    assert "CHF,listed" in swiss
    assert "CHF,bare-rent" in bare
    # Header line (containing the weekday row) should NOT carry one label
    header = next(line for line in out.splitlines() if "Sa Su" in line)
    assert "listed" not in header and "bare-rent" not in header


# ---------------------------------------------------------------- misc blockers


def test_free_range_can_extend_past_to(instance: Path, capsys) -> None:
    """`--free A..B` doesn't error when B > --to; we pull availability for
    the union of the display and free ranges."""
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "A",
                {
                    "from": "2027-01-23",
                    "to": "2027-03-01",
                    "blocked": [],
                    "starts": [{"date": "2027-01-23", "nights": [7]}],
                },
                name="Spanning",
            )
        ],
    )
    out = _run(
        instance,
        capsys,
        "--from",
        "2027-01-23",
        "--to",
        "2027-01-30",
        "--implicit",
        "--free",
        "2027-02-10" + ".." + "2027-02-15",  # entirely past --to
        "--no-color",
        "--width",
        "180",
    )
    assert "Spanning" in out


def test_width_zero_means_unlimited(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "W",
                {"from": "2027-01-23", "to": "2027-02-10", "blocked": []},
                name="A Really Quite Long Place Name That Would Not Fit At Narrow Width",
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
        "--implicit",
        "--no-color",
        "--width",
        "0",
    )
    # Long names are not truncated when width is unlimited.
    assert "A Really Quite Long" in out


def test_legend_only_shows_used_glyphs(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "A",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": []},
                name="Plain",
            )
        ],
    )
    # No --free, no --arrivals: legend omits ▼ and ◆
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
        "180",
    )
    legend = next(line for line in out.splitlines() if line.startswith("legend:"))
    assert "▼" not in legend  # ▼ not shown
    assert "◆" not in legend  # ◆ not shown
    assert "■" in legend and "·" in legend  # ■ · always shown


def test_seen_range_shows_oldest_to_newest(instance: Path, capsys) -> None:
    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "A",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": ["2027-01-24"]},
                name="Older",
                seenAt="2026-11-01T10:00:00Z",
            ),
            _obs(
                "B",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": ["2027-01-25"]},
                name="Newer",
                seenAt="2026-12-15T10:00:00Z",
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
        "--no-color",
        "--width",
        "180",
    )
    head = out.splitlines()[0]
    assert "2026-11-01" in head and "oldest" in head
    assert "2026-12-15" in head and "newest" in head


def test_reindex_mtime_check(instance: Path, capsys) -> None:
    """A second `trips calendar` call should reuse the index when the
    observations haven't been touched."""
    from trips import index as index_mod

    write_jsonl(
        instance,
        "s",
        [
            _obs(
                "A",
                {"from": "2027-01-23", "to": "2027-01-29", "blocked": []},
                name="Mtime",
            )
        ],
    )
    # Prime the index
    assert cli.main(["--root", str(instance), "calendar", "--from", "2027-01-23"]) == 0
    capsys.readouterr()
    idx = instance / index_mod.INDEX_NAME
    first_mtime = idx.stat().st_mtime
    # Make the index timestamp older than nothing (second call)
    # Call again without touching observations: index should not be rebuilt
    import time

    time.sleep(0.05)
    assert cli.main(["--root", str(instance), "calendar", "--from", "2027-01-23"]) == 0
    capsys.readouterr()
    assert idx.stat().st_mtime == first_mtime, "index was unnecessarily rebuilt"
    # --reindex forces
    time.sleep(0.05)
    assert cli.main(["--root", str(instance), "calendar", "--from", "2027-01-23", "--reindex"]) == 0
    capsys.readouterr()
    assert idx.stat().st_mtime > first_mtime


def test_no_free_min_option_exists(instance: Path, capsys) -> None:
    """`--free-min` was dropped; passing it must fail argparse validation."""
    with pytest.raises(SystemExit):
        cli.main(
            [
                "--root",
                str(instance),
                "calendar",
                "--from",
                "2027-01-23",
                "--free-min",
                "2027-01-28" + ".." + "2027-02-01",
            ]
        )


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
