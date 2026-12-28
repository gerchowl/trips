"""Packing merge: generic -> overlay (+/-) -> extras, ticks kept, review proposals."""

from __future__ import annotations

from pathlib import Path

import pytest

from trips import packing
from trips.cli import main

TRIP = """---
slug: 2027-W07-ski
packing: [ski, kids]
---

## Candidates

none yet

## Packing extras
- birthday present
- Helmet
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    generic = tmp_path / ".trips" / "packing"
    generic.mkdir(parents=True)
    (generic / "base.md").write_text("# base\n- [ ] ID card\n- [ ] sunscreen\n")
    (generic / "ski.md").write_text(
        "# ski\n- [ ] helmet\n- [ ] snow chains\n- [ ] sunscreen\n## Evening\n- [ ] thermos\n"
    )
    (generic / "kids.md").write_text("# kids\n- [ ] cuddly toy\n")
    overlay = tmp_path / "packing"
    overlay.mkdir()
    (overlay / "ski.md").write_text("# ski\n+ boot heater\n-   SNOW  chains\n")
    trips = tmp_path / "destinations" / "testville" / "trips"
    trips.mkdir(parents=True)
    (trips / "2027-W07-ski.md").write_text(TRIP)
    return tmp_path


def trip_of(repo: Path) -> Path:
    return repo / "destinations" / "testville" / "trips" / "2027-W07-ski.md"


def run(repo: Path, *args: str) -> int:
    return main(["--root", str(repo), "pack", str(trip_of(repo)), *args])


def block(text: str) -> list[str]:
    start, end = text.index(packing.START), text.index(packing.END)
    return [line for line in text[start:end].splitlines() if line.startswith("- [")]


def test_merge_order_removal_and_dedupe(repo: Path) -> None:
    assert run(repo) == 0
    items = block(trip_of(repo).read_text())
    assert items == [
        "- [ ] ID card",
        "- [ ] sunscreen",  # base wins; ski's duplicate dropped
        "- [ ] helmet",
        "- [ ] thermos",
        "- [ ] boot heater",  # overlay add, after generic items
        "- [ ] cuddly toy",
        "- [ ] birthday present",  # extras last; "Helmet" deduped case-insensitively
    ]
    assert not any("snow chains" in i for i in items)  # removed, case/space-insensitive


def test_sections_and_groups_rendered(repo: Path) -> None:
    run(repo)
    text = trip_of(repo).read_text()
    assert "### base" in text and "### ski" in text and "### extras" in text
    assert "#### Evening" in text
    # inserted before the extras section, after the rest of the trip
    assert text.index("## Packing\n") < text.index("## Packing extras")


def test_ticks_preserved_and_idempotent(repo: Path) -> None:
    run(repo)
    trip = trip_of(repo)
    trip.write_text(trip.read_text().replace("- [ ] helmet", "- [x] helmet"))
    run(repo)
    once = trip.read_text()
    assert "- [x] helmet" in once
    run(repo)
    assert trip.read_text() == once  # second run: no diff


def test_tick_dropped_when_item_removed(repo: Path) -> None:
    run(repo)
    trip = trip_of(repo)
    trip.write_text(trip.read_text().replace("- [ ] cuddly toy", "- [x] cuddly toy"))
    trip.write_text(trip.read_text().replace("packing: [ski, kids]", "packing: [ski]"))
    run(repo)
    assert "cuddly toy" not in trip.read_text()


def test_no_base(repo: Path) -> None:
    trip = trip_of(repo)
    trip.write_text(
        trip.read_text().replace("packing: [ski, kids]", "packing: [ski]\nnoBase: true")
    )
    run(repo)
    assert "ID card" not in trip.read_text()


def test_unknown_list_lists_available(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    trip = trip_of(repo)
    trip.write_text(trip.read_text().replace("[ski, kids]", "[ski, yacht]"))
    before = trip.read_text()
    assert run(repo) == 1
    err = capsys.readouterr().err
    assert "unknown packing list 'yacht'" in err and "base, kids, ski" in err
    assert trip.read_text() == before


def test_dry_run_writes_nothing(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    before = trip_of(repo).read_text()
    assert run(repo, "--dry-run") == 0
    assert "- [ ] boot heater" in capsys.readouterr().out
    assert trip_of(repo).read_text() == before


def test_overlay_only_list(repo: Path) -> None:
    (repo / "packing" / "photo.md").write_text("# photo\n+ spare battery\n")
    trip = trip_of(repo)
    trip.write_text(trip.read_text().replace("[ski, kids]", "[photo]"))
    run(repo)
    assert "- [ ] spare battery" in trip.read_text()


REVIEW = """
## Packing review
missed: headlamp
- missed: thermos flask @hike
missed: sunscreen
unused:
  - boot heater
  - birthday present
unused: yacht anchor
"""


def test_review_proposals(repo: Path) -> None:
    trip = trip_of(repo)
    trip.write_text(trip.read_text() + REVIEW)
    proposals, notes = packing.review(trip, repo / ".trips" / "packing", repo / "packing")
    assert [(p.overlay, p.line) for p in proposals] == [
        ("ski", "+ headlamp"),  # default: first non-base list
        ("hike", "+ thermos flask"),  # explicit @list
        ("ski", "- boot heater"),  # unused -> the list it came from
    ]
    assert any("sunscreen" in n and "already" in n for n in notes)
    assert any("birthday present" in n and "one-off" in n for n in notes)
    assert any("yacht anchor" in n for n in notes)


def test_review_apply_appends_once(repo: Path) -> None:
    trip = trip_of(repo)
    trip.write_text(trip.read_text() + REVIEW)
    assert run(repo, "--review") == 0
    assert "headlamp" not in (repo / "packing" / "ski.md").read_text()  # proposals only
    assert run(repo, "--review", "--apply") == 0
    ski = (repo / "packing" / "ski.md").read_text()
    assert "+ headlamp" in ski and "- boot heater" in ski
    assert (repo / "packing" / "hike.md").read_text() == "# hike\n+ thermos flask\n"
    run(repo, "--review", "--apply")
    assert (repo / "packing" / "ski.md").read_text() == ski  # no duplicate lines


def test_review_section_not_packed(repo: Path) -> None:
    trip = trip_of(repo)
    trip.write_text(trip.read_text() + REVIEW)
    run(repo)
    assert "headlamp" not in "\n".join(block(trip.read_text()))


def test_removal_beats_own_add(repo: Path) -> None:
    (repo / "packing" / "ski.md").write_text("# ski\n+ boot heater\n- boot heater\n")
    run(repo)
    assert "boot heater" not in trip_of(repo).read_text()
