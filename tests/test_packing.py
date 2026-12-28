"""Packing merge: generic -> overlay (~ removes, list items add) -> extras; safe block writes."""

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
    (overlay / "ski.md").write_text("# ski\n+ boot heater\n~   SNOW  chains\n")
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


def ski_items(repo: Path) -> list[str]:
    return [i.text for i in packing.load_list("ski", repo / ".trips" / "packing", repo / "packing")]


def set_trip(repo: Path, body: str, packing_lists: str = "[ski]") -> Path:
    trip = trip_of(repo)
    trip.write_text(f"---\npacking: {packing_lists}\n---\n# Trip\n{body}")
    return trip


# --- merge -----------------------------------------------------------------------------------


def test_merge_order_removal_and_dedupe(repo: Path) -> None:
    assert run(repo) == 0
    assert block(trip_of(repo).read_text()) == [
        "- [ ] ID card",
        "- [ ] sunscreen",  # base wins; ski's duplicate dropped
        "- [ ] helmet",
        "- [ ] thermos",
        "- [ ] boot heater",  # overlay add, after generic items
        "- [ ] cuddly toy",
        "- [ ] birthday present",  # extras last; "Helmet" deduped case-insensitively
    ]
    assert "snow chains" not in trip_of(repo).read_text()  # ~ strike, case/space-insensitive


@pytest.mark.parametrize("bullet", ["+", "-", "*", "- [ ]", "- [x]"])
def test_any_list_item_in_overlay_adds(repo: Path, bullet: str) -> None:
    (repo / "packing" / "ski.md").write_text(f"# ski\n{bullet} spare lens\n")
    items = ski_items(repo)
    assert items[-1] == "spare lens"
    assert "snow chains" in items  # nothing removed without `~`


def test_strike_matching_nothing_warns(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / "packing" / "ski.md").write_text("# ski\n~ jetpack\n")
    packing.load_list("ski", repo / ".trips" / "packing", repo / "packing")
    assert "`~ jetpack` matches no item" in capsys.readouterr().err


def test_removal_beats_own_add(repo: Path) -> None:
    (repo / "packing" / "ski.md").write_text("# ski\n+ boot heater\n~ boot heater\n")
    run(repo)
    assert "boot heater" not in trip_of(repo).read_text()


def test_sections_and_groups_rendered(repo: Path) -> None:
    run(repo)
    text = trip_of(repo).read_text()
    assert "### base" in text and "### ski" in text and "### extras" in text
    assert "#### Evening" in text
    assert packing.NOTICE in text
    assert text.index("## Packing\n") < text.index("## Packing extras")


def test_ticks_preserved_and_idempotent(repo: Path) -> None:
    run(repo)
    trip = trip_of(repo)
    trip.write_text(trip.read_text().replace("- [ ] helmet", "- [x] helmet"))
    run(repo)
    once = trip.read_text()
    assert "- [x] helmet" in once
    run(repo)
    assert trip.read_text() == once


def test_tick_dropped_when_item_removed(repo: Path) -> None:
    run(repo)
    trip = trip_of(repo)
    trip.write_text(trip.read_text().replace("- [ ] cuddly toy", "- [x] cuddly toy"))
    trip.write_text(trip.read_text().replace("packing: [ski, kids]", "packing: [ski]"))
    run(repo)
    assert "cuddly toy" not in trip.read_text()


def test_no_base(repo: Path) -> None:
    trip = trip_of(repo)
    trip.write_text(trip.read_text().replace("[ski, kids]", "[ski]\nnoBase: true"))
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


# --- safe writes -----------------------------------------------------------------------------

S, E = packing.START, packing.END


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(f"## Packing\n{S}\n- [x] ID card\n\n## Notes\nNOTE keep\n", id="missing-end"),
        pytest.param(f"NOTE before\n{E}\n\n## Packing\n{S}\n", id="end-before-start"),
        pytest.param(f"## Packing\n{S}\n{E}\n\n## Again\n{S}\n{E}\nNOTE\n", id="duplicate-blocks"),
    ],
)
def test_broken_markers_refuse_to_write(
    repo: Path, body: str, capsys: pytest.CaptureFixture[str]
) -> None:
    trip = set_trip(repo, body)
    before = trip.read_bytes()
    assert run(repo) == 1
    assert "nothing was written" in capsys.readouterr().err
    assert trip.read_bytes() == before


def test_marker_in_code_fence_is_ignored(repo: Path) -> None:
    trip = set_trip(repo, f"## How\n```\n{S}\n```\nNOTE keep\n\n## Packing\n{S}\n{E}\n")
    run(repo)
    text = trip.read_text()
    assert f"```\n{S}\n```\nNOTE keep" in text  # fenced example untouched
    assert "- [ ] snow chains" not in text  # struck by the overlay
    assert "- [ ] helmet" in text


def test_inline_marker_in_prose_is_ignored(repo: Path) -> None:
    prose = f"NOTE mention {S} in prose"
    trip = set_trip(repo, f"{prose}\n\n## Diary\nNOTE day1\n")
    run(repo)
    once = trip.read_text()
    assert prose in once and "NOTE day1" in once
    assert once.count("## Packing\n") == 1
    run(repo)
    assert trip.read_text() == once


def test_text_outside_block_untouched(repo: Path) -> None:
    trip = set_trip(repo, f"## Packing\n\n{S}\n- [ ] old\n{E}\n\n## Notes\nNOTE a\nNOTE b\n")
    run(repo)
    text = trip.read_text()
    assert text.startswith("---\npacking: [ski]\n---\n# Trip\n## Packing\n\n" + S)
    assert text.endswith(f"{E}\n\n## Notes\nNOTE a\nNOTE b\n")


def test_dropped_lines_inside_block_warned(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    trip = set_trip(repo, f"## Packing\n{S}\n- [ ] hand-added thing\nsome prose\n{E}\n")
    run(repo)
    err = capsys.readouterr().err
    assert "hand-added thing" in err and "some prose" in err
    assert "hand-added thing" not in trip.read_text()


def test_existing_empty_packing_heading_reused(repo: Path) -> None:
    trip = set_trip(repo, "## Packing\n\n## Notes\nNOTE\n")
    run(repo)
    text = trip.read_text()
    assert text.count("## Packing\n") == 1
    assert text.index(S) < text.index("## Notes")


def test_existing_packing_heading_with_content_errors(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    trip = set_trip(repo, "## Packing\nmy own list\n")
    before = trip.read_text()
    assert run(repo) == 1
    assert "has content but no" in capsys.readouterr().err
    assert trip.read_text() == before


def test_crlf_preserved_and_idempotent(repo: Path) -> None:
    trip = trip_of(repo)
    trip.write_bytes(TRIP.replace("\n", "\r\n").encode())
    run(repo)
    once = trip.read_bytes()
    assert b"\r\n" in once and b"\n" not in once.replace(b"\r\n", b"")
    run(repo)
    assert trip.read_bytes() == once


# --- review ----------------------------------------------------------------------------------

REVIEW = """
## Packing review
missed: headlamp
- missed: [ ] thermos flask @hike
missed: sunscreen
unused:
  - boot heater
  - birthday present
  - [ ] helmet
unused: yacht anchor
"""


def test_review_proposals(repo: Path) -> None:
    (repo / ".trips" / "packing" / "hike.md").write_text("# hike\n- [ ] boots\n")
    trip = trip_of(repo)
    trip.write_text(trip.read_text() + REVIEW)
    proposals, notes = packing.review(trip, repo / ".trips" / "packing", repo / "packing")
    assert [(p.overlay, p.action, p.line, p.section) for p in proposals] == [
        ("ski", "add", "+ headlamp", None),  # default: first non-base list
        ("hike", "add", "+ thermos flask", None),  # explicit @list; [ ] stripped
        ("ski", "delete", "+ boot heater", None),  # own addition -> delete the line
        ("ski", "add", "~ helmet", None),  # generic item -> strike it
    ]
    assert any("sunscreen" in n and "already" in n for n in notes)
    assert any("birthday present" in n and "one-off" in n for n in notes)
    assert any("yacht anchor" in n for n in notes)


def test_review_unknown_target_list_errors(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    trip = trip_of(repo)
    trip.write_text(trip.read_text() + "\n## Packing review\nmissed: kayak @boat\n")
    assert run(repo, "--review", "--apply") == 1
    assert "unknown packing list 'boat'" in capsys.readouterr().err
    assert not (repo / "packing" / "boat.md").exists()


def test_review_missed_struck_item_deletes_strike(repo: Path) -> None:
    trip = trip_of(repo)
    trip.write_text(trip.read_text() + "\n## Packing review\nmissed: snow chains\n")
    proposals, _ = packing.review(trip, repo / ".trips" / "packing", repo / "packing")
    assert [(p.action, p.line) for p in proposals] == [("delete", "~   SNOW  chains")]
    assert run(repo, "--review", "--apply") == 0
    assert "snow chains" in ski_items(repo)  # really back
    assert packing.review(trip, repo / ".trips" / "packing", repo / "packing")[0] == []


def test_review_apply_goes_to_the_right_section(repo: Path) -> None:
    (repo / "packing" / "ski.md").write_text("# ski\n+ boot heater\n\n## Evening\n+ card games\n")
    trip = trip_of(repo)
    trip.write_text(trip.read_text() + "\n## Packing review\nmissed: headlamp\nunused: thermos\n")
    assert run(repo, "--review", "--apply") == 0
    assert (repo / "packing" / "ski.md").read_text() == (
        "# ski\n+ boot heater\n+ headlamp\n\n## Evening\n+ card games\n~ thermos\n"
    )
    before = (repo / "packing" / "ski.md").read_text()
    run(repo, "--review", "--apply")
    assert (repo / "packing" / "ski.md").read_text() == before  # nothing left to do


def test_review_apply_creates_missing_section(repo: Path) -> None:
    trip = trip_of(repo)
    trip.write_text(trip.read_text() + "\n## Packing review\nunused: thermos\n")
    assert run(repo, "--review", "--apply") == 0
    assert (repo / "packing" / "ski.md").read_text().endswith("\n## Evening\n~ thermos\n")


def test_review_section_not_packed(repo: Path) -> None:
    trip = trip_of(repo)
    trip.write_text(trip.read_text() + REVIEW)
    run(repo)
    assert "headlamp" not in "\n".join(block(trip.read_text()))
