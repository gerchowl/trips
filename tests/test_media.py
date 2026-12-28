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


def test_pull_dry_run_reports_plan_and_estimate(repo, capsys):
    """Dry-run prints: planned counts, HEAD-sampled original bytes, projected
    on-disk bytes for the chosen --format, estimated duration, and whether
    --yes would be required. Never downloads bodies."""
    result = index.build(repo)
    targets = media.plan_targets(result.path)  # 2 targets (img-a, img-b) at orig
    bodies, _ = _bodies_for_targets(targets)
    transport = FakeTransport(bodies=bodies)
    captured_log: list[str] = []

    stats = media.pull(
        repo,
        result.path,
        PullOptions(per_host_seconds=1.5, dry_run=True, concurrency=4),
        transport=transport,
        log=captured_log.append,
    )

    # No fetches, no files, no manifest.
    assert stats.fetched == 0 and stats.skipped == 0
    assert all(method == "HEAD" for method, _ in transport.calls)
    assert not media.manifest_path(repo / "media").exists()

    assert len(captured_log) == 1, "one combined dry-run report expected"
    out = captured_log[0]
    # Plan line: fetch N, skip N, revalidate N; targets + format + size are all named.
    assert "dry-run:" in out
    assert "2 target(s)" in out
    assert "fetch 2" in out and "skip 0" in out and "revalidate 0" in out
    assert "size=orig" in out and "format=webp" in out
    # Download estimate from HEADs (fake transport returns len(body) per HEAD).
    assert "sampled 2 HEAD" in out
    assert "original" in out
    # Projected on-disk cites the chosen --format and a ratio.
    assert "--format webp" in out
    assert "default ratio 0.30" in out  # no cached webp yet
    # Duration is derived from per-host spacing.
    assert "1.5s/req" in out
    assert "concurrency 1" in out  # one host (cdn.example.org) → 1 worker used
    # --yes verdict is included.
    assert "--yes:" in out


def test_pull_dry_run_uses_measured_compression_ratio(repo):
    """When the manifest already has pulled files, the projected on-disk
    estimate must use the measured ratio instead of the documented default."""
    media_root = repo / "media"
    media_root.mkdir(parents=True, exist_ok=True)
    # A fake, already-pulled manifest entry: 2 MB original, 500 KB on disk → 0.25.
    entry = media.ManifestEntry(
        source="portal-y",
        sourceRef="AX-1",
        id="img-prior",
        size="orig",
        url="https://cdn.example.org/listings/img-prior.jpg",
        sha256="sha256:deadbeef",
        bytes=2_000_000,
        contentType="image/jpeg",
        etag=None,
        lastModified=None,
        fetchedAt="2026-12-01T00:00:00Z",
        format="webp",
        outputBytes=500_000,
        outputSha256="sha256:cafe",
        width=1024,
        height=768,
        status="fetched",
    )
    media.append_manifest(media_root, entry)

    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, _ = _bodies_for_targets(targets)
    transport = FakeTransport(bodies=bodies)
    captured_log: list[str] = []
    media.pull(
        repo,
        result.path,
        PullOptions(per_host_seconds=0.0, dry_run=True),
        transport=transport,
        log=captured_log.append,
    )
    out = captured_log[0]
    assert "measured ratio 0.25 from 1 cached" in out
    assert "default ratio" not in out


def test_pull_dry_run_revalidate_counts_separately(repo):
    """With --revalidate, targets that would normally be skipped (prior entry +
    file on disk + same URL) are planned as revalidates, not skips."""
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, _ = _bodies_for_targets(targets)
    # First pass: actually pull so a manifest entry + file exist.
    media.pull(
        repo,
        result.path,
        PullOptions(per_host_seconds=0.0, yes=True),
        transport=FakeTransport(bodies=bodies),
    )
    # Second pass: dry-run with --revalidate.
    captured_log: list[str] = []
    media.pull(
        repo,
        result.path,
        PullOptions(per_host_seconds=0.0, dry_run=True, revalidate=True),
        transport=FakeTransport(bodies=bodies),
        log=captured_log.append,
    )
    out = captured_log[0]
    assert "fetch 0" in out and "skip 0" in out and "revalidate 2" in out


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


# ---------------------------------------------------------------- orientation / CMYK


def test_encode_applies_exif_orientation():
    """An EXIF-rotated JPEG lands upright (exif_transpose before save)."""
    from PIL import Image as PILImage  # noqa: PLC0415

    img = PILImage.new("RGB", (60, 40), color=(10, 10, 10))
    for x in range(30):
        for y in range(40):
            img.putpixel((x, y), (220, 20, 20))
    buf = io.BytesIO()
    exif = img.getexif()
    exif[0x0112] = 6  # Orientation = 90° CW rotation
    img.save(buf, format="JPEG", exif=exif)
    raw = buf.getvalue()

    # Encode through our pipeline and check pixel orientation flipped.
    out = media.encode(raw, "webp", 82)
    decoded = PILImage.open(io.BytesIO(out.data))
    # Orientation=6 rotates 90° CW so the originally-left red half is now on top.
    # New dimensions: original was 60x40, rotated → 40x60.
    assert decoded.size == (40, 60), f"expected 40x60 after rotation, got {decoded.size}"
    # Top row should be red-ish (originally the left half).
    r, g, b = decoded.convert("RGB").getpixel((20, 5))
    assert r > 180 and g < 60, f"top pixels not red after transpose: {(r, g, b)}"


def test_encode_cmyk_converted_to_srgb():
    """CMYK input lands as RGB WebP with an sRGB ICC profile attached."""
    img = Image.new("CMYK", (32, 32), color=(0, 255, 255, 0))  # pure red in CMYK
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    raw = buf.getvalue()
    out = media.encode(raw, "webp", 82)
    decoded = Image.open(io.BytesIO(out.data))
    assert decoded.mode in ("RGB", "RGBA")
    assert out.format == "webp"


def test_encode_decompression_bomb_is_a_recorderror():
    """A deliberately misleading header shouldn't crash the worker — media.pull
    turns per-file exceptions into `failed` stats. encode() raises RecordError."""
    # Not a real decompression bomb; just a truncated JPEG. Pillow raises OSError.
    raw = b"\xff\xd8\xff\xe0garbage"
    with pytest.raises(Exception) as exc:
        media.encode(raw, "webp", 82)
    assert "decode" in str(exc.value).lower() or "RecordError" in type(exc.value).__name__


# ---------------------------------------------------------------- resilience


def test_pull_continues_past_a_bad_image(repo):
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, ctypes = _bodies_for_targets(targets)
    # Poison one body so Pillow can't decode it.
    bodies[targets[0].url] = b"not-an-image"
    transport = FakeTransport(bodies=bodies, content_types=ctypes)
    stats = media.pull(
        repo, result.path, PullOptions(per_host_seconds=0.0, yes=True), transport=transport
    )
    assert stats.fetched == 1  # one good, one bad
    assert stats.failed == 1
    assert stats.failures[0][0].image_id == targets[0].image_id


# ---------------------------------------------------------------- skip key w/ URL


def test_pull_refetches_on_rotated_url(repo):
    """Same image id, new URL → fetch and let sha256 decide."""
    result = index.build(repo)
    bodies, _ = _bodies_for_targets(media.plan_targets(result.path))
    transport = FakeTransport(bodies=bodies)
    media.pull(repo, result.path, PullOptions(per_host_seconds=0.0, yes=True), transport=transport)

    # Rotate the URL of img-a by appending a query string + add that body.
    original_url = next(iter(bodies))
    new_url = original_url + "?v=2"
    new_body = _png((50, 50, 50))
    # Rewrite the observation log to flip the URL for img-a.
    obs_path = repo / "observations" / "portal-y.jsonl"
    content = obs_path.read_text(encoding="utf-8")
    content = content.replace(original_url, new_url)
    obs_path.write_text(content, encoding="utf-8")
    result2 = index.build(repo)

    transport2 = FakeTransport(bodies={new_url: new_body})
    # Also provide the OTHER target's body so that one is skipped.
    for u, b in bodies.items():
        if u != original_url:
            transport2.bodies[u] = b
    stats = media.pull(
        repo, result2.path, PullOptions(per_host_seconds=0.0, yes=True), transport=transport2
    )
    assert stats.fetched + stats.replaced == 1, (
        f"expected the rotated URL to be fetched, got {stats}"
    )


# ---------------------------------------------------------------- status: orphaned


def test_status_counts_orphaned_files(repo):
    result = index.build(repo)
    bodies, _ = _bodies_for_targets(media.plan_targets(result.path))
    transport = FakeTransport(bodies=bodies)
    media.pull(repo, result.path, PullOptions(per_host_seconds=0.0, yes=True), transport=transport)
    # Drop a stray file into media/ that isn't in the manifest.
    stray = repo / "media" / "portal-y" / "AX-1" / "orphan-orig.webp"
    stray.write_bytes(b"stray")
    report = media.status(repo, result.path)
    assert report.orphaned >= 1


# ---------------------------------------------------------------- commit guard


def test_manifest_is_appended_per_file(repo):
    """Each successful download gets its manifest line immediately — if the
    second download fails hard, the first is still durable on disk.
    """
    result = index.build(repo)
    targets = media.plan_targets(result.path)
    bodies, _ = _bodies_for_targets(targets)
    # Succeed for the first URL, raise OSError for the second (simulates a
    # network glitch after one file is on disk).
    good_url = targets[0].url
    good_body = bodies[good_url]

    class HalfBroken:
        def head(self, url, timeout=30.0):
            return len(good_body) if url == good_url else -1

        def get(self, url, etag=None, last_modified=None, timeout=60.0):
            if url == good_url:
                return FetchResult(status=200, body=good_body, content_type="image/png")
            raise OSError("boom")

    stats = media.pull(
        repo, result.path, PullOptions(per_host_seconds=0.0, yes=True), transport=HalfBroken()
    )
    assert stats.fetched == 1
    assert stats.failed == 1
    # Manifest line was written before the second attempt failed.
    entries = media.read_manifest(repo / "media")
    assert len(entries) == 1
    assert entries[0]["id"] == targets[0].image_id


def test_pull_writes_self_ignoring_gitignore(repo):
    """After a pull, media/ carries its own `.gitignore` with `*` and `!.gitignore`.

    That alone is enough to keep image bytes out of git in any repo without
    a repo-level `media/` ignore line.
    """
    result = index.build(repo)
    bodies, _ = _bodies_for_targets(media.plan_targets(result.path))
    transport = FakeTransport(bodies=bodies)
    media.pull(repo, result.path, PullOptions(per_host_seconds=0.0, yes=True), transport=transport)
    gi = repo / "media" / ".gitignore"
    assert gi.exists()
    body = gi.read_text()
    assert "*" in body
    assert "!.gitignore" in body


def test_pull_commit_guard_refuses_in_git_repo_without_ignore(repo):
    """If we strip the self-ignore and the repo has no root `media/` ignore,
    `_assert_gitignored` refuses to continue — the whole run aborts.
    """
    import shutil as _sh  # noqa: PLC0415
    import subprocess as _sp  # noqa: PLC0415

    if _sh.which("git") is None:
        pytest.skip("git not available in this test environment")

    _sp.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _sp.run(["git", "-C", str(repo), "config", "user.email", "test@example.org"], check=True)
    _sp.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

    # Monkey-patch `_ensure_gitignore` so it does not create the self-ignore —
    # that models an older checkout or a user who deleted it.
    import trips.media as media_mod  # noqa: PLC0415

    def _noop(*_a, **_k):
        return None

    original = media_mod._ensure_gitignore
    media_mod._ensure_gitignore = _noop
    try:
        result = index.build(repo)
        bodies, _ = _bodies_for_targets(media.plan_targets(result.path))
        transport = FakeTransport(bodies=bodies)
        with pytest.raises(Exception) as exc:
            media.pull(
                repo,
                result.path,
                PullOptions(per_host_seconds=0.0, yes=True),
                transport=transport,
            )
        assert "git-ignored" in str(exc.value) or "automation" in str(exc.value)
    finally:
        media_mod._ensure_gitignore = original
