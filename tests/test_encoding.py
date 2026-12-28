"""Storage format v2 (#21): compact encode/decode of availability & prices, and
`same_as` stubs. Synthetic data only — the public repo has no real listings."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from trips import observations
from trips.encoding import (
    SCHEMA_VERSION,
    decode_availability,
    decode_obs,
    decode_prices,
    encode_availability,
    encode_obs,
    encode_prices,
    is_compact_availability,
    is_compact_prices,
    is_stub,
)
from trips.observations import (
    _canon,
    iter_log,
    log_path,
    migrate_bytes,
    migrate_file,
    verify_round_trip,
)
from trips.records import RecordError, canonical_json, content_hash

# ------------------------------------------------- availability starter shapes


def _av_modern() -> dict:
    """{date, dayOffset, nights:[…]} — the common current shape."""
    return {
        "from": "2027-01-02",
        "to": "2027-04-01",
        "granularity": "night",
        "blocked": ["2027-02-13", "2027-02-14", "2027-03-02"],
        "starts": [
            {"date": "2027-01-02", "dayOffset": 0, "nights": [5, 7, 10]},
            {"date": "2027-01-09", "dayOffset": 7, "nights": [7, 14]},
        ],
    }


def _av_empty_nights_flag() -> dict:
    """{… nights:[]} — legacy flag that a start is listed but no stays."""
    return {
        "from": "2027-01-02",
        "to": "2027-02-01",
        "granularity": "night",
        "blocked": [],
        "starts": [
            {"date": "2027-01-02", "dayOffset": 0, "nights": []},
            {"date": "2027-01-09", "dayOffset": 7, "nights": [7]},
        ],
    }


def _av_bookable_ends() -> dict:
    """{bookableEnds, minNights, …} — the oldest form on one listing."""
    return {
        "from": "2027-01-02",
        "to": "2027-02-01",
        "blocked": ["2027-01-06"],
        "starts": [
            {
                "date": "2027-01-02",
                "dayOffset": 0,
                "minNights": 5,
                "bookableEnds": ["2027-01-07", "2027-01-09"],
                "nights": [],
            },
        ],
    }


@pytest.mark.parametrize(
    "av",
    [_av_modern(), _av_empty_nights_flag(), _av_bookable_ends()],
    ids=["modern", "empty", "legacy"],
)
def test_availability_round_trip(av):
    enc = encode_availability(av, av["from"])
    assert is_compact_availability(enc)
    dec = decode_availability(enc)
    # Modulo list-order inside nights/blocked, which the encoding canonicalises.
    assert _canon({"availability": dec}) == _canon({"availability": av})


def test_availability_blocked_run_length():
    av = {
        "from": "2027-01-02",
        "to": "2027-03-01",
        "blocked": [
            "2027-02-01",
            "2027-02-02",
            "2027-02-03",
            "2027-02-10",
        ],
        "starts": [],
    }
    enc = encode_availability(av, av["from"])
    # Three consecutive + one isolated -> two runs.
    assert enc["blocked"] == [["2027-02-01", 3], ["2027-02-10", 1]]
    assert decode_availability(enc)["blocked"] == av["blocked"]


# ------------------------------------------------------------------ prices


def _prices_sample() -> list[dict]:
    return [
        {
            "kind": "curve-note",
            "currency": "CHF",
            "basis": "total",
            "weekNights": 7,
            "includes": ["rent"],
        },
        {"kind": "lowest", "amount": 1393, "currency": "CHF"},
        {"kind": "week", "checkin": "2027-01-02", "amount": 1814},
        {"kind": "cheapest", "checkin": "2027-01-02", "amount": 1234, "nights": 6},
        {"kind": "week", "checkin": "2027-01-09", "amount": 1300},
        {"kind": "cheapest", "checkin": "2027-01-09", "amount": 980, "nights": 5},
    ]


def test_prices_round_trip():
    prices = _prices_sample()
    enc = encode_prices(prices, "2027-01-02")
    assert is_compact_prices(enc)
    dec = decode_prices(enc)
    assert _canon({"prices": dec}) == _canon({"prices": prices})


def test_prices_period_quote_preserved():
    prices = [
        {
            "period": ["2027-02-13", "2027-02-20"],
            "amount": 1800,
            "currency": "CHF",
            "basis": "total",
            "includes": ["rent"],
        }
    ]
    enc = encode_prices(prices, "2027-01-02")
    assert enc["quotes"] == prices
    assert decode_prices(enc) == prices


# ---------------------------------------------------- observation shim


def _obs_detail(sref: str = "L1", seen: str = "2027-01-02T10:00:00+01:00") -> dict:
    return {
        "source": "s",
        "sourceRef": sref,
        "view": "detail",
        "seenAt": seen,
        "fields": {"title": "X", "beds": 6},
        "availability": _av_modern(),
        "prices": _prices_sample(),
    }


def test_encode_obs_round_trip_preserves_content_hash():
    obs = _obs_detail()
    h1 = content_hash(obs["fields"], obs["availability"], obs["prices"])
    enc = encode_obs(obs)
    assert enc["schemaVersion"] == SCHEMA_VERSION
    assert is_compact_availability(enc["availability"])
    dec = decode_obs(enc)
    # Hash computed on the DECODED content equals the hash of the original —
    # per #21, hashes are over the decoded (not compact) shape.
    h2 = content_hash(dec["fields"], dec["availability"], dec["prices"])
    assert h1 == h2


def test_encode_obs_is_idempotent():
    obs = _obs_detail()
    once = encode_obs(obs)
    twice = encode_obs(once)
    assert once == twice


def test_decode_obs_is_identity_on_v1():
    obs = _obs_detail()
    # v1 has no schemaVersion and prices is a list. decode_obs leaves it alone.
    dec = decode_obs(obs)
    assert dec == obs


# ------------------------------------------------------- integration: add+read


def test_add_writes_v2_and_iter_log_decodes(tmp_path: Path):
    obs = _obs_detail("L1", "2027-01-02T10:00:00+01:00")
    observations.add(tmp_path, "s", [obs])
    raw = log_path(tmp_path, "s").read_text(encoding="utf-8").splitlines()
    assert len(raw) == 1
    stored = json.loads(raw[0])
    assert stored.get("schemaVersion") == SCHEMA_VERSION
    assert is_compact_availability(stored["availability"])
    assert is_compact_prices(stored["prices"])
    # Reader hands back the v1 shape.
    [(_, roundtripped)] = list(iter_log(log_path(tmp_path, "s")))
    assert (
        isinstance(roundtripped["availability"], dict) and "starts" in roundtripped["availability"]
    )
    assert "base" not in roundtripped["availability"]
    assert isinstance(roundtripped["prices"], list)


def test_second_identical_lookup_becomes_a_stub(tmp_path: Path):
    first = _obs_detail("L1", "2027-01-02T10:00:00+01:00")
    observations.add(tmp_path, "s", [first])
    second = _obs_detail("L1", "2027-01-09T10:00:00+01:00")  # same content, later seenAt
    observations.add(tmp_path, "s", [second])
    raw = log_path(tmp_path, "s").read_text(encoding="utf-8").splitlines()
    assert len(raw) == 2
    stub = json.loads(raw[1])
    assert is_stub(stub)
    assert stub["same_as"].startswith("sha256:")
    # ~130 bytes budget per the issue measurements.
    assert len(raw[1].encode()) <= 200
    # Stub resolves on read: content comes back as if we had logged in full.
    read = list(iter_log(log_path(tmp_path, "s")))
    assert len(read) == 2
    _, resolved = read[1]
    assert resolved["seenAt"] == "2027-01-09T09:00:00Z"
    assert "fields" in resolved and resolved["fields"] == read[0][1]["fields"]
    assert resolved["hash"] == read[0][1]["hash"]


def test_stub_chain_two_stubs_point_at_the_same_full(tmp_path: Path):
    for seen in (
        "2027-01-02T10:00:00+01:00",
        "2027-01-09T10:00:00+01:00",
        "2027-01-16T10:00:00+01:00",
    ):
        observations.add(tmp_path, "s", [_obs_detail("L1", seen)])
    raw = log_path(tmp_path, "s").read_text(encoding="utf-8").splitlines()
    assert len(raw) == 3
    # First full, then two stubs — both carrying the same `same_as`.
    assert is_stub(json.loads(raw[1]))
    assert is_stub(json.loads(raw[2]))
    assert json.loads(raw[1])["same_as"] == json.loads(raw[2])["same_as"]
    # All three resolve to the same content hash.
    out = [o for _, o in iter_log(log_path(tmp_path, "s"))]
    assert {o["hash"] for o in out} == {out[0]["hash"]}


def test_different_content_writes_full_not_stub(tmp_path: Path):
    first = _obs_detail("L1", "2027-01-02T10:00:00+01:00")
    observations.add(tmp_path, "s", [first])
    second = _obs_detail("L1", "2027-01-09T10:00:00+01:00")
    second["availability"]["blocked"].append("2027-02-15")  # content changed
    observations.add(tmp_path, "s", [second])
    raw = log_path(tmp_path, "s").read_text(encoding="utf-8").splitlines()
    assert len(raw) == 2
    assert not is_stub(json.loads(raw[1]))


def test_out_of_order_appends_still_compare_content(tmp_path: Path):
    """An append with an earlier seenAt still gets a stub when content matches
    the latest same-key entry — stub-ing is a content check, not a time check."""
    late = _obs_detail("L1", "2027-02-01T10:00:00+01:00")
    observations.add(tmp_path, "s", [late])
    early = _obs_detail("L1", "2027-01-02T10:00:00+01:00")
    observations.add(tmp_path, "s", [early])
    raw = log_path(tmp_path, "s").read_text(encoding="utf-8").splitlines()
    assert is_stub(json.loads(raw[1]))
    # `latest()` picks the newest by seenAt, which is still the first line.
    got = observations.latest(tmp_path, "s", "L1", "detail")
    assert got["seenAt"] == "2027-02-01T09:00:00Z"


def test_stub_duplicate_skipped(tmp_path: Path):
    """Same stub content + same seenAt + same hash = duplicate, already covered."""
    first = _obs_detail("L1", "2027-01-02T10:00:00+01:00")
    observations.add(tmp_path, "s", [first])
    second = _obs_detail("L1", "2027-01-09T10:00:00+01:00")
    written, skipped = observations.add(tmp_path, "s", [second])
    assert (written, skipped) == (1, 0)
    # Re-add the same second: dedup kicks in (same sourceRef, view, seenAt, hash).
    written, skipped = observations.add(tmp_path, "s", [second])
    assert (written, skipped) == (0, 1)


def test_dangling_stub_is_reported(tmp_path: Path):
    """A hand-edited log whose full-content line is gone leaves a dangling stub."""
    first = _obs_detail("L1", "2027-01-02T10:00:00+01:00")
    second = _obs_detail("L1", "2027-01-09T10:00:00+01:00")
    observations.add(tmp_path, "s", [first])
    observations.add(tmp_path, "s", [second])
    # Drop the first line to orphan the stub.
    path = log_path(tmp_path, "s")
    lines = path.read_text(encoding="utf-8").splitlines(True)
    path.write_text(lines[1], encoding="utf-8")
    problems: list[str] = []
    out = list(iter_log(path, problems=problems))
    assert out == []
    assert any("dangling" in p for p in problems)
    # strict=True raises instead.
    with pytest.raises(RecordError):
        list(iter_log(path, strict=True))


def test_stub_in_different_view_does_not_cross_resolve(tmp_path: Path):
    detail = _obs_detail("L1", "2027-01-02T10:00:00+01:00")
    search = {
        "source": "s",
        "sourceRef": "L1",
        "view": "search",
        "seenAt": "2027-01-02T10:00:00+01:00",
        "fields": {"title": "X", "beds": 6},  # different content, different hash
    }
    observations.add(tmp_path, "s", [detail, search])
    # A later identical search becomes a stub against the search line, never
    # the detail (different view → different key space).
    observations.add(
        tmp_path,
        "s",
        [
            {
                "source": "s",
                "sourceRef": "L1",
                "view": "search",
                "seenAt": "2027-01-09T10:00:00+01:00",
                "fields": {"title": "X", "beds": 6},
            }
        ],
    )
    out = [o for _, o in iter_log(log_path(tmp_path, "s"))]
    assert len(out) == 3
    assert out[2]["view"] == "search"
    assert out[2]["hash"] == out[1]["hash"]


# ---------------------------------------------------------------- migration


def _write_v1_log(path: Path, observations_: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [canonical_json(o) + "\n" for o in observations_]
    path.write_bytes("".join(lines).encode("utf-8"))


def _normalised_v1(obs: dict) -> dict:
    """What `validate` would write in v1 (hash computed, seenAt UTC)."""
    out = observations.validate(obs, "s")
    return json.loads(canonical_json(out))


def test_migrate_bytes_is_lossless_for_all_three_shapes(tmp_path: Path):
    v1 = [
        _normalised_v1({**_obs_detail("L1"), "availability": _av_modern()}),
        _normalised_v1(
            {
                **_obs_detail("L2", "2027-01-02T11:00:00+01:00"),
                "availability": _av_empty_nights_flag(),
            }
        ),
        _normalised_v1(
            {**_obs_detail("L3", "2027-01-02T12:00:00+01:00"), "availability": _av_bookable_ends()}
        ),
    ]
    data = "\n".join(canonical_json(o) for o in v1).encode("utf-8") + b"\n"
    assert verify_round_trip(data) == []
    out, problems = migrate_bytes(data, "s")
    assert problems == []
    # Every stored hash is preserved.
    v2 = [json.loads(line) for line in out.decode("utf-8").splitlines() if line.strip()]
    assert [o["hash"] for o in v2] == [o["hash"] for o in v1]
    assert all(o.get("schemaVersion") == SCHEMA_VERSION for o in v2)


def test_migrate_bytes_is_idempotent(tmp_path: Path):
    v1 = [
        _normalised_v1(_obs_detail(f"L{i}", f"2027-01-0{i + 1}T10:00:00+01:00"))
        for i in range(1, 4)
    ]
    data = "\n".join(canonical_json(o) for o in v1).encode("utf-8") + b"\n"
    out1, _ = migrate_bytes(data, "s")
    out2, _ = migrate_bytes(out1, "s")
    assert out1 == out2


def test_migrate_file_atomic_and_keeps_backup_outside_repo(tmp_path: Path):
    log = tmp_path / "observations" / "s.jsonl"
    v1 = [_normalised_v1(_obs_detail("L1"))]
    _write_v1_log(log, v1)
    before = log.read_bytes()
    backup = tmp_path / "scratch"
    result = migrate_file(log, check=False, backup_dir=backup)
    assert result["migrated"] is True
    assert (backup / "s.jsonl.v1.bak").read_bytes() == before
    # No stray .tmp left behind.
    assert not list(log.parent.glob("*.tmp"))
    # File is now v2.
    v2 = json.loads(log.read_text(encoding="utf-8"))
    assert v2.get("schemaVersion") == SCHEMA_VERSION


def test_migrate_check_writes_nothing(tmp_path: Path):
    log = tmp_path / "observations" / "s.jsonl"
    v1 = [_normalised_v1(_obs_detail("L1"))]
    _write_v1_log(log, v1)
    before = log.read_bytes()
    result = migrate_file(log, check=True)
    assert result["checked"] and not result["migrated"] and result["ok"]
    assert log.read_bytes() == before


def test_migrated_file_reads_back_as_the_v1_content(tmp_path: Path):
    log = tmp_path / "observations" / "s.jsonl"
    v1 = [_normalised_v1(_obs_detail(f"L{i}", f"2027-01-0{i}T10:00:00+01:00")) for i in range(1, 4)]
    _write_v1_log(log, v1)
    migrate_file(log, check=False, backup_dir=tmp_path / "scratch")
    after = list(iter_log(log))
    assert len(after) == 3
    for orig, (_, b) in zip(v1, after, strict=True):
        assert _canon(orig) == _canon(b)
        assert orig["hash"] == b["hash"]


def test_v1_line_is_refused_by_iter_log_and_points_at_migrate(tmp_path: Path):
    """Non-migrate readers refuse v1 with a migration hint (scope change)."""
    log = tmp_path / "observations" / "s.jsonl"
    v1 = [_normalised_v1(_obs_detail("L1"))]
    _write_v1_log(log, v1)
    problems: list[str] = []
    assert list(iter_log(log, problems=problems)) == []
    assert any("schemaVersion 1" in p and "trips obs migrate" in p for p in problems)


def test_obs_add_refuses_pre_migration_log(tmp_path: Path):
    log = tmp_path / "observations" / "s.jsonl"
    v1 = [_normalised_v1(_obs_detail("L1"))]
    _write_v1_log(log, v1)
    with pytest.raises(RecordError, match="schemaVersion 1"):
        observations.add(tmp_path, "s", [_obs_detail("L2", "2027-01-09T10:00:00+01:00")])


# -------------------------------------------------------------- strict index


def test_strict_index_fails_on_dangling_stub(tmp_path: Path):
    # Shape a minimal instance repo with a dangling stub.
    place_dir = tmp_path / "destinations" / "t" / "places"
    place_dir.mkdir(parents=True)
    (place_dir / "p.md").write_text(
        "---\nslug: p\nname: P\ngeo: {lat: 1, lon: 2}\n---\n", encoding="utf-8"
    )
    observations.add(tmp_path, "s", [_obs_detail("L1", "2027-01-02T10:00:00+01:00")])
    observations.add(tmp_path, "s", [_obs_detail("L1", "2027-01-09T10:00:00+01:00")])
    path = log_path(tmp_path, "s")
    lines = path.read_text(encoding="utf-8").splitlines(True)
    path.write_text(lines[1], encoding="utf-8")  # keep only the stub
    from trips import index

    with pytest.raises(RecordError):
        index.build(tmp_path, strict=True)
