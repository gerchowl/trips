"""Synthetic tests for `trips diff --since <date|last>`.

The diff folds observations through `views.build` twice (before / after),
so every scenario here is an observation-log change — no mocking.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from trips import diff, observations

IMAGES_A = [
    {
        "id": "img-a",
        "main": True,
        "aspect": "4:3",
        "url": "https://cdn.example.org/a.jpg",
        "sizes": {
            "lg": "https://cdn.example.org/a-1200.jpg",
            "md": "https://cdn.example.org/a-800.jpg",
            "sm": "https://cdn.example.org/a-400.jpg",
        },
    }
]
IMAGES_AB = IMAGES_A + [
    {
        "id": "img-b",
        "main": False,
        "aspect": "1:1",
        "url": "https://cdn.example.org/b.jpg",
        "sizes": {
            "lg": "https://cdn.example.org/b-1200.jpg",
            "md": "https://cdn.example.org/b-800.jpg",
            "sm": "https://cdn.example.org/b-400.jpg",
        },
    }
]


def _place(root: Path, slug: str) -> None:
    path = root / "destinations" / "testville" / "places" / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""---
slug: {slug}
name: {slug.title()}
aliases:
  - {{source: portal-y, ref: "{slug}-1"}}
geo: {{lat: 46.21, lon: 7.53}}
beds: 6
bedrooms: 3
maxGuests: 6
---
Synthetic test place.
""",
        encoding="utf-8",
    )


def _obs(
    source: str,
    ref: str,
    *,
    seen_at: str,
    view: str = "detail",
    fields: dict | None = None,
    availability: dict | None = None,
    prices: list | None = None,
) -> dict:
    fields = fields or {
        "title": "Chalet",
        "coordinates": [46.21, 7.53],
        "beds": 6,
        "bedrooms": 3,
        "maxGuests": 6,
    }
    obs = {
        "source": source,
        "sourceRef": ref,
        "view": view,
        "seenAt": seen_at,
        "fields": fields,
    }
    if availability is not None:
        obs["availability"] = availability
    if prices is not None:
        obs["prices"] = prices
    return obs


@pytest.fixture
def instance(tmp_path: Path) -> Path:
    _place(tmp_path, "chalet-alpha")
    return tmp_path


def test_listing_added_vs_removed(instance):
    # Before-cutoff: only one listing exists for chalet-alpha. After: a brand
    # new implicit listing shows up on another portal.
    observations.add(
        instance,
        "portal-y",
        [_obs("portal-y", "chalet-alpha-1", seen_at="2026-12-20T10:00:00+01:00")],
    )
    observations.add(
        instance,
        "portal-y",
        [_obs("portal-y", "new-listing-xyz", seen_at="2026-12-28T10:00:00+01:00")],
    )
    all_obs = diff._read_observations(instance)
    before = diff._state_from_observations(
        instance, [o for o in all_obs if o["seenAt"] < "2026-12-25T00:00:00Z"]
    )
    after = diff._state_from_observations(instance, all_obs)
    changes = diff.compute_changes(before, after)
    kinds = {c.kind: c for c in changes}
    assert "listing-added" in kinds
    assert kinds["listing-added"].id == "portal-y:new-listing-xyz"


def test_field_changed_and_images_changed(instance):
    # Day 1: wifi absent, one image. `wifi` is a top-level flag not pinned
    # in the place file, so a listing change flows through to effective.
    observations.add(
        instance,
        "portal-y",
        [
            _obs(
                "portal-y",
                "chalet-alpha-1",
                seen_at="2026-12-20T10:00:00+01:00",
                fields={
                    "title": "Chalet",
                    "coordinates": [46.21, 7.53],
                    "beds": 6,
                    "bedrooms": 3,
                    "maxGuests": 6,
                    "images": IMAGES_A,
                },
            )
        ],
    )
    # Day 2: a second image shows up and wifi gets confirmed.
    observations.add(
        instance,
        "portal-y",
        [
            _obs(
                "portal-y",
                "chalet-alpha-1",
                seen_at="2026-12-28T10:00:00+01:00",
                fields={
                    "title": "Chalet",
                    "coordinates": [46.21, 7.53],
                    "beds": 6,
                    "bedrooms": 3,
                    "maxGuests": 6,
                    "wifi": True,
                    "images": IMAGES_AB,
                },
            )
        ],
    )
    all_obs = diff._read_observations(instance)
    before = diff._state_from_observations(
        instance, [o for o in all_obs if o["seenAt"] < "2026-12-25T00:00:00Z"]
    )
    after = diff._state_from_observations(instance, all_obs)
    changes = diff.compute_changes(before, after)
    kinds = {c.kind for c in changes}
    assert "field-changed" in kinds  # wifi appeared
    assert "images-changed" in kinds
    wifi_change = next(
        c for c in changes if c.kind == "field-changed" and c.detail["field"] == "wifi"
    )
    assert wifi_change.detail["before"] is None
    assert wifi_change.detail["after"] is True
    images_change = next(c for c in changes if c.kind == "images-changed")
    assert images_change.detail["added"] == ["img-b"]
    assert images_change.detail["removed"] == []


def test_availability_flip(instance):
    before_ok = _obs(
        "portal-y",
        "chalet-alpha-1",
        seen_at="2026-12-20T10:00:00+01:00",
        availability={"from": "2026-12-20", "to": "2026-12-25", "blocked": ["2026-12-23"]},
    )
    after_update = _obs(
        "portal-y",
        "chalet-alpha-1",
        seen_at="2026-12-28T10:00:00+01:00",
        availability={
            "from": "2026-12-20",
            "to": "2026-12-25",
            "blocked": ["2026-12-21", "2026-12-23"],
        },
    )
    observations.add(instance, "portal-y", [before_ok, after_update])
    all_obs = diff._read_observations(instance)
    before = diff._state_from_observations(
        instance, [o for o in all_obs if o["seenAt"] < "2026-12-25T00:00:00Z"]
    )
    after = diff._state_from_observations(instance, all_obs)
    changes = diff.compute_changes(before, after)
    nights = [c for c in changes if c.kind == "nights-blocked"]
    assert nights, f"expected a nights-blocked change, got {[c.kind for c in changes]}"
    assert "2026-12-21" in nights[0].detail["nights"]


def test_price_changed_per_week(instance):
    before_week = _obs(
        "portal-y",
        "chalet-alpha-1",
        seen_at="2026-12-20T10:00:00+01:00",
        prices=[
            {
                "period": ["2027-02-13", "2027-02-20"],
                "amount": 1800,
                "currency": "CHF",
                "basis": "bare-rent",
                "includes": ["rent"],
            },
        ],
    )
    after_week = _obs(
        "portal-y",
        "chalet-alpha-1",
        seen_at="2026-12-28T10:00:00+01:00",
        prices=[
            {
                "period": ["2027-02-13", "2027-02-20"],
                "amount": 2000,
                "currency": "CHF",
                "basis": "bare-rent",
                "includes": ["rent"],
            },
        ],
    )
    observations.add(instance, "portal-y", [before_week, after_week])
    all_obs = diff._read_observations(instance)
    before = diff._state_from_observations(
        instance, [o for o in all_obs if o["seenAt"] < "2026-12-25T00:00:00Z"]
    )
    after = diff._state_from_observations(instance, all_obs)
    changes = diff.compute_changes(before, after)
    price_changed = [c for c in changes if c.kind == "price-changed"]
    assert price_changed, f"expected price-changed, got {[c.kind for c in changes]}"
    detail = price_changed[0].detail
    assert detail["before"] == 1800
    assert detail["after"] == 2000
    assert detail["delta"] == 200


def test_json_output_round_trips(instance):
    observations.add(
        instance,
        "portal-y",
        [
            _obs("portal-y", "chalet-alpha-1", seen_at="2026-12-20T10:00:00+01:00"),
            _obs("portal-y", "new-listing-xyz", seen_at="2026-12-28T10:00:00+01:00"),
        ],
    )
    all_obs = diff._read_observations(instance)
    before = diff._state_from_observations(
        instance, [o for o in all_obs if o["seenAt"] < "2026-12-25T00:00:00Z"]
    )
    after = diff._state_from_observations(instance, all_obs)
    changes = diff.compute_changes(before, after)
    payload = json.dumps([c.as_dict() for c in changes])
    back = json.loads(payload)
    assert any(c["kind"] == "listing-added" for c in back)


def test_since_last_without_marker_fails(instance):
    with pytest.raises(Exception) as exc:
        diff._parse_since("last", instance)
    assert "no previous run" in str(exc.value)


def test_since_date_parses(instance):
    moment = diff._parse_since("2026-12-25", instance)
    assert moment.isoformat().startswith("2026-12-25T00:00:00")
