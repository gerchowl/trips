"""Regression tests for the PR #7 review: bad input must be reported, not fatal."""

from __future__ import annotations

import json
import sqlite3

import pytest

from trips import dedup, index, observations
from trips.cli import main
from trips.dedup import Unit, score_pair
from trips.records import RecordError, fields_hash, normalize_parking

SEEN = "2026-12-01T10:00:00+01:00"


def _obs(ref="x", seen=SEEN, **fields):
    return {"sourceRef": ref, "seenAt": seen, "fields": fields}


def _place(root, name, text):
    path = root / "destinations" / "testville" / "places" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


# --- hashing / normalization -------------------------------------------------


def test_hash_equates_nfc_nfd_and_integral_floats():
    assert fields_hash({"t": "Bérard"}) == fields_hash({"t": "Bérard"})
    assert fields_hash({"beds": 6}) == fields_hash({"beds": 6.0})
    assert fields_hash({"x": 6.5}) != fields_hash({"x": 6})


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_rejected(bad):
    with pytest.raises(RecordError):
        observations.validate(_obs(coordinates=[bad, 7.0]), "p")


# --- seenAt ------------------------------------------------------------------


def test_seen_at_normalized_to_utc_z():
    assert observations.validate(_obs(), "p")["seenAt"] == "2026-12-01T09:00:00Z"
    assert observations.validate(_obs(seen="2026-12-01T09:00:00Z"), "p")["seenAt"] == (
        "2026-12-01T09:00:00Z"
    )


@pytest.mark.parametrize(
    "seen",
    [
        "20261201T100000+0100",
        "2026-12-01T10:00:00",
        "2026-12-01",
        1733043600,
        None,
        "2026-13-01T10:00:00Z",  # month 13
        "2026-12-01T10:00:00+24:00",
        "2026-12-01T10:00:00+25:00",
        "\uff12\uff10\uff12\uff16-12-01T10:00:00Z",  # fullwidth digits
    ],
)
def test_seen_at_basic_naive_or_non_string_rejected(seen):
    with pytest.raises(RecordError):
        observations.validate(_obs(seen=seen), "p")


def test_same_instant_different_offset_is_a_duplicate(tmp_path):
    assert observations.add(tmp_path, "p", [_obs(title="A")]) == (1, 0)
    assert observations.add(tmp_path, "p", [_obs(seen="2026-12-01T09:00:00+00:00", title="A")]) == (
        0,
        1,
    )


def test_latest_compares_instants_not_strings(tmp_path):
    log = observations.log_path(tmp_path, "p")
    log.parent.mkdir(parents=True)
    # hand-written log with mixed offsets: 10:00+01:00 (09:00Z) is OLDER than 09:30Z.
    # Lines are v2-shape (schemaVersion: 2) — v1 is a hard error outside migrate.
    log.write_text(
        json.dumps({**_obs(title="OLD"), "source": "p", "hash": "h1", "schemaVersion": 2})
        + "\n"
        + json.dumps(
            {
                **_obs(seen="2026-12-01T09:30:00Z", title="NEW"),
                "source": "p",
                "hash": "h2",
                "schemaVersion": 2,
            }
        )
        + "\n"
    )
    assert observations.latest(tmp_path, "p", "x")["fields"]["title"] == "NEW"
    units = dedup.load_units(index.build(tmp_path).path)
    assert [u.name for u in units] == ["NEW"]


def test_changed_helper(tmp_path):
    first = observations.validate(_obs(title="A"), "p")
    assert observations.changed(tmp_path, first)
    observations.add(tmp_path, "p", [_obs(title="A")])
    same = observations.validate(_obs(seen="2026-12-02T10:00:00+01:00", title="A"), "p")
    assert not observations.changed(tmp_path, same)
    other = observations.validate(_obs(seen="2026-12-02T10:00:00+01:00", title="B"), "p")
    assert observations.changed(tmp_path, other)


# --- other validation --------------------------------------------------------


@pytest.mark.parametrize(
    "extra", [{"availability": 5}, {"availability": "free"}, {"prices": 1800}, {"raw_hash": 1}]
)
def test_wrong_optional_types_rejected(extra):
    with pytest.raises(RecordError):
        observations.validate({**_obs(), **extra}, "p")


def test_parking_boolean_shorthand_and_validation():
    assert normalize_parking(True) == {"spaces": None, "kind": "unknown"}
    assert normalize_parking(False) == {"spaces": 0, "kind": "none"}
    assert normalize_parking({"spaces": 1, "kind": "garage", "location": "on-site"})
    for bad in ({"kind": "helipad"}, {"location": "moon"}, {"spaces": "two"}, {"color": 1}, 3):
        with pytest.raises(RecordError):
            normalize_parking(bad)
    obs = observations.validate(_obs(parking=True), "p")
    assert obs["fields"]["parking"] == {"kind": "unknown"}  # None dropped by normalization


# --- JSONL robustness --------------------------------------------------------


def test_truncated_tail_is_ignored_and_does_not_block_appends(tmp_path, capsys):
    observations.add(tmp_path, "p", [_obs(title="A")])
    log = observations.log_path(tmp_path, "p")
    log.write_text(log.read_text()[:-10])  # crash mid-write
    assert observations.add(tmp_path, "p", [_obs(seen="2026-12-02T10:00:00+01:00")]) == (1, 0)
    assert log.read_text().endswith("\n")
    assert len(observations.read_log(log)) == 1  # truncated line ignored, new one readable
    result = index.build(tmp_path)
    assert index.summary(result.path)["observations"] == 1
    assert any("p.jsonl:1" in p for p in result.problems)  # counts for --strict
    assert "p.jsonl:1" in capsys.readouterr().err
    with pytest.raises(RecordError):
        index.build(tmp_path, strict=True)


def test_index_temp_files_do_not_linger(tmp_path):
    index.build(tmp_path)
    index.build(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == [index.INDEX_NAME]


# --- place files -------------------------------------------------------------


def test_yaml_dates_are_serialized(tmp_path):
    _place(tmp_path, "a.md", "---\nname: A\nlastVisited: 2026-02-14\n---\n")
    result = index.build(tmp_path)
    con = sqlite3.connect(result.path)
    (fm,) = con.execute("SELECT frontmatter FROM places").fetchone()
    assert json.loads(fm)["lastVisited"] == "2026-02-14"


def test_bad_yaml_is_skipped_with_path_and_strict_fails(tmp_path, capsys):
    _place(tmp_path, "good.md", "---\nname: Good\n---\n")
    _place(tmp_path, "bad.md", "---\nname: A\nnotes: [unclosed\n---\n")
    result = index.build(tmp_path)
    assert index.summary(result.path)["places"] == 1
    assert any("bad.md" in p for p in result.problems)
    assert main(["--root", str(tmp_path), "index"]) == 0
    assert main(["--root", str(tmp_path), "--strict", "index"]) == 1
    assert main(["--root", str(tmp_path), "--strict", "dedup"]) == 1
    assert "bad.md" in capsys.readouterr().err


def test_crlf_frontmatter(tmp_path):
    _place(tmp_path, "a.md", "---\r\nname: A\r\n---\r\n")
    assert index.summary(index.build(tmp_path).path)["places"] == 1


def test_zero_bedrooms_does_not_fall_back(tmp_path):
    _place(tmp_path, "studio.md", "---\nname: Studio\nbedrooms: 0\nnumberOfRooms: 1\n---\n")
    con = sqlite3.connect(index.build(tmp_path).path)
    assert con.execute("SELECT bedrooms FROM places").fetchone() == (0,)


def test_invalid_slug_and_parking_skipped(tmp_path):
    _place(tmp_path, "a.md", "---\nslug: Not A Slug\n---\n")
    _place(tmp_path, "b.md", "---\nparking: {kind: helipad}\n---\n")
    _place(tmp_path, "c.md", "---\nparking: true\n---\n")
    result = index.build(tmp_path)
    con = sqlite3.connect(result.path)
    assert con.execute("SELECT slug, parkingKind FROM places").fetchall() == [("c", "unknown")]
    assert len(result.problems) == 2


# --- dedup scoring -----------------------------------------------------------


def _unit(uid, src, name, geo=None, counts=(6, 3, 6)):
    return Unit(
        "listing",
        uid,
        frozenset({src}),
        name,
        geo,
        dict(zip(("beds", "bedrooms", "maxGuests"), counts, strict=True)),
    )


def test_no_geo_near_identical_name_and_counts_passes_default_min_score():
    p = score_pair(_unit("a", "s1", "Chalet Alpha Sonne"), _unit("b", "s2", "Chalet Alpha Sone"))
    assert p is not None and p.score >= dedup.DEFAULT_MIN_SCORE and "no-geo" in p.flags


def test_generic_name_subset_is_not_a_match():
    assert score_pair(_unit("a", "s1", "Chalet"), _unit("b", "s2", "Chalet Edelweiss")) is None


def test_nan_geo_is_treated_as_missing():
    p = score_pair(_unit("a", "s1", "X", (float("nan"), 7.0)), _unit("b", "s2", "X", (46.0, 7.0)))
    assert p is not None and "no-geo" in p.flags and p.distance_m is None


def test_all_counts_mismatching_at_same_spot_rejected():
    a = _unit("a", "s1", "Chalet Alpha", (46.0, 7.0), (2, 1, 2))
    b = _unit("b", "s2", "Chalet Alpha", (46.0, 7.0), (10, 5, 12))
    assert score_pair(a, b) is None


# --- review round 2 ------------------------------------------------------------


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
def test_unicode_line_separators_round_trip_and_dedupe(tmp_path, sep):
    item = _obs(name="Chalet", desc=f"a{sep}b")
    assert observations.add(tmp_path, "p", [item]) == (1, 0)
    log = observations.log_path(tmp_path, "p")
    assert log.read_bytes().count(b"\n") == 1
    (back,) = observations.read_log(log)
    assert back["fields"]["desc"] == f"a{sep}b"
    assert observations.add(tmp_path, "p", [item]) == (0, 1)


def test_invalid_utf8_log_line_named_and_skipped(tmp_path):
    observations.add(tmp_path, "p", [_obs(name="A")])
    log = observations.log_path(tmp_path, "p")
    log.write_bytes(log.read_bytes() + b'{"x": "\xff"}\n')
    result = index.build(tmp_path)
    assert index.summary(result.path)["observations"] == 1
    assert any("p.jsonl:2" in p for p in result.problems)
    assert observations.add(tmp_path, "p", [_obs(seen="2026-12-02T10:00:00Z")]) == (1, 0)


@pytest.mark.parametrize(
    "body, kept",
    [
        ("tags: !!set {a: null, b: null}\n", True),  # set → sorted list
        ("blob: !!binary aGVsbG8=\n", False),  # bytes rejected
        ("price: .nan\n", False),
    ],
)
def test_non_json_yaml_types(tmp_path, body, kept):
    _place(tmp_path, "odd.md", f"---\nname: Odd\n{body}---\n")
    result = index.build(tmp_path)  # never raises
    assert index.summary(result.path)["places"] == (1 if kept else 0)
    if not kept:
        assert any("destinations/testville/places/odd.md" in p for p in result.problems)
    units = dedup.load_units(result)  # dedup survives too
    assert len(units) == (1 if kept else 0)


def test_invalid_utf8_place_file_named(tmp_path):
    _place(tmp_path, "ok.md", "---\nname: Ok\n---\n")
    path = tmp_path / "destinations/testville/places/latin1.md"
    path.write_bytes("---\nname: Ch\xe2let\n---\n".encode("latin-1"))
    result = index.build(tmp_path)
    assert any("latin1.md" in p for p in result.problems)


def test_cli_rejects_invalid_seen_at_without_traceback(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(_obs(seen="2026-13-01T10:00:00Z")))
    assert main(["--root", str(tmp_path), "obs", "add", "p", str(bad)]) == 1
    assert "rejected" in capsys.readouterr().err


# --- views ---------------------------------------------------------------------


def test_view_defaults_to_detail_and_is_validated():
    assert observations.validate(_obs(), "p")["view"] == "detail"
    with pytest.raises(RecordError):
        observations.validate({**_obs(), "view": "peek"}, "p")


def test_search_and_detail_never_compare_as_changed(tmp_path):
    observations.add(tmp_path, "p", [{**_obs(name="Chalet A"), "view": "search"}])
    detail = observations.validate({**_obs(name="Chalet A", beds=6), "view": "detail"}, "p")
    assert observations.changed(tmp_path, detail)  # no detail logged yet: new
    observations.add(tmp_path, "p", [{**_obs(name="Chalet A", beds=6), "view": "detail"}])
    search_again = observations.validate(
        {**_obs(seen="2026-12-02T10:00:00Z", name="Chalet A"), "view": "search"}, "p"
    )
    assert not observations.changed(tmp_path, search_again)  # compared with search only
    assert observations.latest(tmp_path, "p", "x", "search")["fields"] == {"name": "Chalet A"}


def test_price_only_change_on_quote_flips_changed(tmp_path):
    def quote(seen, amount):
        return {
            **_obs(seen=seen),
            "view": "quote",
            "prices": [
                {"period": ["2027-02-13", "2027-02-20"], "amount": amount, "currency": "CHF"}
            ],
        }

    observations.add(tmp_path, "p", [quote(SEEN, 1800)])
    same = observations.validate(quote("2026-12-02T10:00:00Z", 1800), "p")
    higher = observations.validate(quote("2026-12-02T10:00:00Z", 1950), "p")
    assert not observations.changed(tmp_path, same)
    assert observations.changed(tmp_path, higher)


def test_quotes_do_not_supply_identity_to_dedup(tmp_path):
    observations.add(tmp_path, "p", [{**_obs(name="Chalet A"), "view": "detail"}])
    observations.add(
        tmp_path, "p", [{**_obs(seen="2026-12-05T10:00:00Z"), "view": "quote", "prices": []}]
    )
    (unit,) = dedup.load_units(index.build(tmp_path))
    assert unit.name == "Chalet A"
