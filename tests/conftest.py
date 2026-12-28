"""Synthetic instance-repo fixtures. Public repo: no real places, people or prices."""

from __future__ import annotations

from pathlib import Path

import pytest

from trips import observations

PLACE = """---
slug: chalet-alpha
name: Chalet Alpha
aliases:
  - {source: agency-x, ref: "AX-1", url: https://example.org/ax-1}
geo: {lat: 46.2101, lon: 7.5302}
beds: 6
bedrooms: 3
maxGuests: 6
status: candidate
---

Synthetic test place.
"""


def obs(source: str, ref: str, name: str, lat: float, lon: float, **extra) -> dict:
    fields = {"title": name, "coordinates": [lat, lon], "beds": 6, "bedrooms": 3, "maxGuests": 6}
    fields.update(extra)
    return {
        "source": source,
        "sourceRef": ref,
        "seenAt": "2026-12-01T10:00:00+01:00",
        "fields": fields,
    }


@pytest.fixture
def instance(tmp_path: Path) -> Path:
    places = tmp_path / "destinations" / "testville" / "places"
    places.mkdir(parents=True)
    (places / "chalet-alpha.md").write_text(PLACE, encoding="utf-8")
    return tmp_path


def write_jsonl(root: Path, source: str, items: list[dict]) -> None:
    """Log observations the way `trips obs add` does."""
    observations.add(root, source, items)
