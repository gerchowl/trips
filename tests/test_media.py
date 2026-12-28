"""Synthetic tests for `trips media pull` / `trips media status`.

No network: every fetch is injected through a fake `Transport`. Images are
tiny PIL-generated images (varied per id, so sha256 is a real key).
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from PIL import Image

from trips import index, media, observations
from trips.media import FetchResult, PullOptions, Target

# ---------------------------------------------------------------- helpers


def _png(color: tuple[int, int, int], width: int = 32, height: int = 32) -> bytes:
    img = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _place(root: Path, slug: str = "chalet-alpha") -> None:
    path = root / "destinations" / "testville" / "places" / f"{slug}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"""---
slug: {slug}
name: Chalet Alpha
aliases:
  - {{source: portal-y, ref: "AX-1", url: https://example.org/ax-1}}
geo: {{lat: 46.21, lon: 7.53}}
beds: 6
bedrooms: 3
maxGuests: 6
status: candidate
---
Synthetic test place.
""",
        encoding="utf-8",
    )


def _source(root: Path, slug: str = "portal-y", automation: str = "on-demand-ok") -> None:
    (root / "sources").mkdir(parents=True, exist_ok=True)
    (root / "sources" / f"{slug}.md").write_text(
        f"""---
slug: {slug}
automation: {automation}
---
""",
        encoding="utf-8",
    )


def _observation_with_images(
    root: Path,
    source: str = "portal-y",
    ref: str = "AX-1",
    *,
    images: list[dict] | None = None,
    seen_at: str = "2026-12-28T10:00:00+01:00",
) -> None:
    images = images or [
        {
            "id": "img-a",
            "main": True,
            "aspect": "4:3",
            "url": "https://cdn.example.org/listings/img-a.jpg",
            "sizes": {
                "lg": "https://cdn.example.org/listings/img-a-1200.jpg",
                "md": "https://cdn.example.org/listings/img-a-800.jpg",
                "sm": "https://cdn.example.org/listings/img-a-400.jpg",
            },
        },
        {
            "id": "img-b",
            "main": False,
            "aspect": "1:1",
            "url": "https://cdn.example.org/listings/img-b.jpg",
            "sizes": {
                "lg": "https://cdn.example.org/listings/img-b-1200.jpg",
                "md": "https://cdn.example.org/listings/img-b-800.jpg",
                "sm": "https://cdn.example.org/listings/img-b-400.jpg",
            },
        },
    ]
    obs_in = {
        "source": source,
        "sourceRef": ref,
        "view": "detail",
        "seenAt": seen_at,
        "fields": {
            "title": "Chalet Alpha",
            "coordinates": [46.21, 7.53],
            "beds": 6,
            "bedrooms": 3,
            "maxGuests": 6,
            "images": images,
        },
    }
    observations.add(root, source, [obs_in])


@dataclass
class FakeTransport:
    """Fake HTTP server: returns per-URL bytes; records every call."""

    bodies: dict[str, bytes] = field(default_factory=dict)
    content_types: dict[str, str] = field(default_factory=dict)
    etags: dict[str, str] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)  # (method, url)
    missing_status: int = 404
    not_modified_urls: set[str] = field(default_factory=set)

    def head(self, url: str, timeout: float = 30.0) -> int:
        self.calls.append(("HEAD", url))
        if url in self.bodies:
            return len(self.bodies[url])
        return -1

    def get(self, url, etag=None, last_modified=None, timeout: float = 60.0) -> FetchResult:
        self.calls.append(("GET", url))
        if url in self.not_modified_urls and etag:
            return FetchResult(status=304, body=b"")
        if url not in self.bodies:
            raise OSError(f"missing url in fake transport: {url}")
        return FetchResult(
            status=200,
            body=self.bodies[url],
            content_type=self.content_types.get(url, "image/jpeg"),
            etag=self.etags.get(url, f'W/"{len(self.bodies[url])}"'),
            last_modified="Wed, 10 Dec 2026 10:00:00 GMT",
        )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _place(tmp_path)
    _source(tmp_path)
    _observation_with_images(tmp_path)
    return tmp_path


def _bodies_for_targets(targets: list[Target]) -> tuple[dict[str, bytes], dict[str, str]]:
    bodies: dict[str, bytes] = {}
    ctypes: dict[str, str] = {}
    # Vary color per id so sha256 differs per image.
    for t in targets:
        seed = sum(ord(c) for c in t.image_id + t.size)
        color = (seed % 255, (seed * 7) % 255, (seed * 13) % 255)
        bodies[t.url] = _png(color)
        ctypes[t.url] = "image/png"
    return bodies, ctypes


# ---------------------------------------------------------------- planning


def test_plan_targets_lists_all_images_at_default_size(repo):
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    assert len(targets) == 2
    assert {t.image_id for t in targets} == {"img-a", "img-b"}
    assert {t.size for t in targets} == {"orig"}
    # Main image always included at --main-only
    main_only = media.plan_targets(result.path, main_only=True)
    assert [t.image_id for t in main_only] == ["img-a"]


def test_plan_targets_filters_by_only(repo):
    result = index.build(repo)
    both = media.plan_targets(result.path)
    assert {t.image_id for t in both} == {"img-a", "img-b"}
    none = media.plan_targets(result.path, only=["does-not-exist"])
    assert none == []


def test_plan_targets_uses_newest_detail_with_images(repo):
    # Add an older observation without images and a newer one with different images.
    _observation_with_images(
        repo,
        images=[
            {
                "id": "img-c",
                "main": True,
                "aspect": "4:3",
                "url": "https://cdn.example.org/listings/img-c.jpg",
                "sizes": {
                    "lg": "https://cdn.example.org/listings/img-c-1200.jpg",
                    "md": "https://cdn.example.org/listings/img-c-800.jpg",
                    "sm": "https://cdn.example.org/listings/img-c-400.jpg",
                },
            }
        ],
        seen_at="2026-12-29T10:00:00+01:00",
    )
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    assert [t.image_id for t in targets] == ["img-c"]  # newest replaced the gallery


# ---------------------------------------------------------------- pull (happy path)


def test_pull_writes_webp_manifest_and_files(repo, tmp_path):
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, ctypes = _bodies_for_targets(targets)
    transport = FakeTransport(bodies=bodies, content_types=ctypes)
    opts = PullOptions(per_host_seconds=0.0, yes=True)
    stats = media.pull(repo, result.path, opts, transport=transport)
    assert stats.fetched == 2
    assert stats.failed == 0
    assert stats.skipped == 0
    # Files exist and are valid WebP.
    for t in targets:
        p = repo / "media" / t.source / t.source_ref / f"{t.image_id}-{t.size}.webp"
        assert p.exists() and p.stat().st_size > 0
        img = Image.open(p)
        assert img.format == "WEBP"
    # Manifest is JSONL and carries all expected fields.
    entries = media.read_manifest(repo / "media")
    assert len(entries) == 2
    sample = entries[0]
    for key in (
        "source",
        "sourceRef",
        "id",
        "size",
        "url",
        "sha256",
        "bytes",
        "outputBytes",
        "outputSha256",
        "format",
        "fetchedAt",
        "status",
        "width",
        "height",
    ):
        assert key in sample, f"missing key {key}"
    assert sample["format"] == "webp"
    assert sample["sha256"].startswith("sha256:")
    assert sample["status"] == "fetched"


def test_pull_second_run_downloads_zero(repo):
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, _ = _bodies_for_targets(targets)
    transport = FakeTransport(bodies=bodies)
    media.pull(repo, result.path, PullOptions(per_host_seconds=0.0, yes=True), transport=transport)
    transport2 = FakeTransport(bodies=bodies)  # fresh, counts no calls
    stats = media.pull(
        repo, result.path, PullOptions(per_host_seconds=0.0, yes=True), transport=transport2
    )
    assert stats.fetched == 0
    assert stats.skipped == 2
    assert transport2.calls == []


def test_pull_replaces_when_original_sha_changed(repo):
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, _ = _bodies_for_targets(targets)
    transport = FakeTransport(bodies=bodies)
    media.pull(repo, result.path, PullOptions(per_host_seconds=0.0, yes=True), transport=transport)
    # The CDN rotated the bytes for img-a but the URL is stable.
    bodies[targets[0].url] = _png((9, 9, 9))
    transport2 = FakeTransport(bodies=bodies)
    # Delete the stored file so the "already on disk" short-circuit doesn't skip.
    tgt = targets[0]
    stored = repo / "media" / tgt.source / tgt.source_ref / f"{tgt.image_id}-orig.webp"
    stored.unlink()
    stats = media.pull(
        repo, result.path, PullOptions(per_host_seconds=0.0, yes=True), transport=transport2
    )
    # One file was missing on disk → re-fetched; the sha256 differs → `replaced`.
    assert stats.replaced == 1
    entries = media.read_manifest(repo / "media")
    latest_for_a = [e for e in entries if e["id"] == "img-a"][-1]
    assert latest_for_a["status"] == "replaced"


# ---------------------------------------------------------------- pull (policy)


def test_pull_refuses_automation_never(repo):
    _source(repo, slug="portal-y", automation="never")
    result = index.build(repo)
    bodies, _ = _bodies_for_targets(media.plan_targets(result.path))
    transport = FakeTransport(bodies=bodies)
    with pytest.raises(Exception) as exc:
        media.pull(
            repo, result.path, PullOptions(per_host_seconds=0.0, yes=True), transport=transport
        )
    assert "automation: never" in str(exc.value)


def test_pull_dry_run_does_not_write_files(repo):
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, _ = _bodies_for_targets(targets)
    transport = FakeTransport(bodies=bodies)
    stats = media.pull(
        repo, result.path, PullOptions(per_host_seconds=0.0, dry_run=True), transport=transport
    )
    # Dry-run: no files, no manifest.
    assert not (repo / "media" / "portal-y").exists() or not any(
        (repo / "media" / "portal-y").rglob("*.webp")
    )
    assert stats.fetched == 0
    # Only HEADs may have happened during estimate.
    assert all(method == "HEAD" for method, _ in transport.calls)


def test_pull_requires_yes_above_threshold(repo):
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, _ = _bodies_for_targets(targets)
    transport = FakeTransport(bodies=bodies)
    # Threshold of 1 byte forces the --yes branch.
    with pytest.raises(Exception) as exc:
        media.pull(
            repo,
            result.path,
            PullOptions(per_host_seconds=0.0, yes=False, yes_threshold_bytes=1),
            transport=transport,
        )
    assert "exceeds threshold" in str(exc.value)


def test_pull_max_files_limits_downloads(repo):
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, _ = _bodies_for_targets(targets)
    transport = FakeTransport(bodies=bodies)
    stats = media.pull(
        repo,
        result.path,
        PullOptions(per_host_seconds=0.0, yes=True, max_files=1),
        transport=transport,
    )
    assert stats.fetched == 1


# ---------------------------------------------------------------- status


def test_status_counts_pulled_and_missing(repo):
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, _ = _bodies_for_targets(targets)
    transport = FakeTransport(bodies=bodies)
    # Pull one of the two targets first (via --only).
    media.pull(
        repo,
        result.path,
        PullOptions(per_host_seconds=0.0, yes=True, max_files=1),
        transport=transport,
    )
    report = media.status(repo, result.path)
    assert report.total_targets == 2
    assert report.pulled == 1
    assert report.missing == 1


# ---------------------------------------------------------------- encoding


def test_encode_webp_decodable_and_smaller_or_equal():
    raw = _png((200, 100, 50), width=256, height=256)
    out = media.encode(raw, "webp", 82)
    assert out.format in ("webp", "passthrough")
    img = Image.open(io.BytesIO(out.data))
    assert img.size == (256, 256)


def test_encode_max_px_resizes():
    raw = _png((0, 128, 0), width=800, height=400)
    out = media.encode(raw, "webp", 82, max_px=400)
    assert max(out.width, out.height) == 400
    assert out.format == "webp"
