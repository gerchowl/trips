from __future__ import annotations

import json
import sqlite3

from trips import dedup, index
from trips.cli import main

from .conftest import obs, write_jsonl


def test_index_is_deterministic(instance):
    write_jsonl(instance, "portal-y", [obs("portal-y", "uuid-1", "Alpha", 46.2101, 7.5302)])
    first = index.dump(index.build(instance).path)
    second = index.dump(index.build(instance).path)
    assert first == second
    con = sqlite3.connect(instance / index.INDEX_NAME)
    assert con.execute("SELECT source, ref, place FROM aliases").fetchall() == [
        ("agency-x", "AX-1", "chalet-alpha")
    ]


def test_dedup_proposes_same_unit_across_sources_and_rejects_far_lookalike(instance):
    write_jsonl(
        instance,
        "portal-y",
        [
            # same unit, ~10 m away, slightly different listing title
            obs("portal-y", "uuid-1", "Chalet Alpha (6 pers.)", 46.21018, 7.53025),
            # same name and counts but ~1.1 km away: a different chalet
            obs("portal-y", "uuid-2", "Chalet Alpha", 46.2200, 7.5302),
        ],
    )
    write_jsonl(instance, "owner-z", [obs("owner-z", "alpha", "Alpha", 46.21012, 7.53021)])
    units = dedup.load_units(index.build(instance).path)
    pairs = {(p.a, p.b) for p in dedup.propose(units)}
    assert ("chalet-alpha", "portal-y:uuid-1") in pairs
    assert ("chalet-alpha", "owner-z:alpha") in pairs
    assert not any("portal-y:uuid-2" in pair for pair in pairs)


def test_aliased_listing_is_not_proposed_again(instance):
    write_jsonl(instance, "agency-x", [obs("agency-x", "AX-1", "Chalet Alpha", 46.2101, 7.5302)])
    units = dedup.load_units(index.build(instance).path)
    assert all(u.id != "agency-x:AX-1" for u in units)


def test_cli_dedup_json_and_never_merges(instance, capsys):
    write_jsonl(instance, "portal-y", [obs("portal-y", "uuid-1", "Chalet Alpha", 46.2101, 7.5302)])
    before = (instance / "destinations/testville/places/chalet-alpha.md").read_text()
    assert main(["--root", str(instance), "dedup", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out and out[0]["a"] == "chalet-alpha"
    assert (instance / "destinations/testville/places/chalet-alpha.md").read_text() == before


def test_cli_index_on_empty_repo(tmp_path, capsys):
    assert main(["--root", str(tmp_path), "index"]) == 0
    assert "0 places" in capsys.readouterr().out
