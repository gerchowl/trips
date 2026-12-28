"""Synthetic tests for `trips export --out DIR`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from trips import export, observations


def _place(root: Path, slug: str = "chalet-alpha") -> None:
    path = root / "destinations" / "testville" / "places" / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""---
slug: {slug}
name: Chalet Alpha
aliases:
  - {{source: portal-y, ref: "AX-1"}}
geo: {{lat: 46.21, lon: 7.53}}
beds: 6
bedrooms: 3
maxGuests: 6
---
Synthetic test place.
""",
        encoding="utf-8",
    )


def _obs(seen_at: str, images: list | None = None) -> dict:
    fields: dict = {
        "title": "Chalet",
        "coordinates": [46.21, 7.53],
        "beds": 6,
        "bedrooms": 3,
        "maxGuests": 6,
    }
    if images:
        fields["images"] = images
    return {
        "source": "portal-y",
        "sourceRef": "AX-1",
        "view": "detail",
        "seenAt": seen_at,
        "fields": fields,
        "availability": {"from": "2027-02-01", "to": "2027-02-14", "blocked": ["2027-02-13"]},
        "prices": [
            {
                "period": ["2027-02-13", "2027-02-20"],
                "amount": 1800,
                "currency": "CHF",
                "basis": "bare-rent",
                "includes": ["rent"],
            }
        ],
    }


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _place(tmp_path)
    observations.add(tmp_path, "portal-y", [_obs("2026-12-20T10:00:00+01:00")])
    return tmp_path


def test_export_writes_versioned_json(repo, tmp_path):
    out = tmp_path / "out"
    path, size, sha = export.write_export(repo, out, stamp="2027-01-01T00:00:00Z")
    assert path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["contract"]["name"] == "trips/export"
    assert data["contract"]["version"] == export.CONTRACT_VERSION
    assert data["contract"]["generatedAt"] == "2027-01-01T00:00:00Z"
    assert data["counts"]["records"] == 1
    record = data["records"][0]
    assert record["id"] == "chalet-alpha"
    assert record["bedrooms"] == 3
    assert record["availability"][0]["night"] == "2027-02-01"
    assert record["prices"][0]["amount"] == 1800


def test_export_deterministic_same_input_same_bytes(repo, tmp_path):
    out1 = tmp_path / "a"
    out2 = tmp_path / "b"
    _, _, sha1 = export.write_export(repo, out1, stamp="2027-01-01T00:00:00Z")
    _, _, sha2 = export.write_export(repo, out2, stamp="2027-01-01T00:00:00Z")
    assert sha1 == sha2
    # Byte-for-byte on disk, too.
    b1 = (out1 / export.EXPORT_FILE).read_bytes()
    b2 = (out2 / export.EXPORT_FILE).read_bytes()
    assert b1 == b2


def test_export_images_hotlink_only_when_not_pulled(repo, tmp_path):
    # Update the fixture to include images.
    observations.add(
        repo,
        "portal-y",
        [
            _obs(
                "2026-12-28T10:00:00+01:00",
                images=[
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
                ],
            )
        ],
    )
    out = tmp_path / "out"
    path, _, _ = export.write_export(repo, out, stamp="2027-01-01T00:00:00Z")
    data = json.loads(path.read_text(encoding="utf-8"))
    record = data["records"][0]
    assert len(record["images"]) == 1
    sizes = record["images"][0]["sizes"]
    # Nothing pulled yet → remote URLs only, no local.
    for entry in sizes.values():
        assert "url" in entry
        assert "local" not in entry


def test_export_includes_local_path_once_pulled(repo, tmp_path):
    # Simulate a `trips media pull` having run: fabricate a webp file + manifest row.
    observations.add(
        repo,
        "portal-y",
        [
            _obs(
                "2026-12-28T10:00:00+01:00",
                images=[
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
                ],
            )
        ],
    )
    # Fabricate the media layout manually (no network).
    media_root = repo / "media"
    img_dir = media_root / "portal-y" / "AX-1"
    img_dir.mkdir(parents=True, exist_ok=True)
    stored = img_dir / "img-a-orig.webp"
    stored.write_bytes(b"fake-webp-bytes")  # bytes don't matter for the test
    manifest = media_root / "manifest.jsonl"
    manifest.write_text(
        json.dumps(
            {
                "source": "portal-y",
                "sourceRef": "AX-1",
                "id": "img-a",
                "size": "orig",
                "url": "https://cdn.example.org/a.jpg",
                "sha256": "sha256:aaaa",
                "bytes": 15,
                "contentType": "image/jpeg",
                "etag": 'W/"15"',
                "lastModified": None,
                "fetchedAt": "2027-01-01T00:00:00Z",
                "format": "webp",
                "outputBytes": 15,
                "outputSha256": "sha256:bbbb",
                "width": 100,
                "height": 60,
                "status": "fetched",
            },
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    path, _, _ = export.write_export(repo, out, stamp="2027-01-01T00:00:00Z")
    data = json.loads(path.read_text(encoding="utf-8"))
    record = data["records"][0]
    img = record["images"][0]
    assert "local" in img["sizes"]["orig"]
    # Other sizes have no local (never pulled).
    assert "local" not in img["sizes"]["lg"]
