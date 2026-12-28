"""`trips media pull` / `trips media status`: local image cache per listing.

Issue #23.

Downloads the gallery images referenced by effective records' `images` field
(adapter-side, see schemas/observation.md) into a gitignored tree:

    media/<source>/<sourceRef>/<id>-<size>.<ext>

Each download is logged to `media/manifest.jsonl` (also gitignored,
rebuildable from the files on disk). The manifest line schema:

    {source, sourceRef, id, size, url, sha256, bytes, contentType,
     etag, lastModified, fetchedAt,
     format, outputBytes, outputSha256, width, height, status}

- `sha256` is the digest of the **original bytes** as downloaded (change
  detection key). `outputSha256` is the digest of the stored file; it
  differs from `sha256` when the file was re-encoded (webp/avif/jpeg).
- `status` is `fetched` (new id-size pair) or `replaced` (same id-size but
  the original `sha256` changed since the previous entry).

Incremental: the second run downloads nothing. A file whose `(source,
sourceRef, id, size, format)` already has a manifest entry (and the file is
still on disk) is skipped unless `--revalidate` asks the server (via
`If-None-Match` / `If-Modified-Since`).

Polite: per-host minimum spacing (default 1.5 s), concurrency ≤ 4 (one
request at a time per host, independent hosts can run in parallel), optional
`--max-files` cap. A source whose frontmatter has `automation: never` is
refused.

Encoding: the original is decoded with Pillow and re-encoded to the chosen
format (default `webp` q82, full resolution, ICC kept, EXIF stripped). JPEG
goes through mozjpeg's `cjpeg` binary; WebP and AVIF go through Pillow.
Encoder/encoder-version is pinned in flake.nix.

Everything that does disk or network I/O is isolated behind a small
`Transport` protocol (see `UrllibTransport`) so tests can inject synthetic
bytes without touching the network.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from . import index
from .records import RecordError, read_frontmatter

MANIFEST_NAME = "manifest.jsonl"
MEDIA_DIR = "media"
DEFAULT_FORMAT = "webp"
DEFAULT_QUALITIES = {"webp": 82, "avif": 60, "jpeg": 82}
SUPPORTED_FORMATS = ("webp", "avif", "jpeg")
SIZES = ("orig", "lg", "md", "sm")
DEFAULT_SIZE = "orig"
DEFAULT_PER_HOST_SECONDS = 1.5
DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 4
DEFAULT_YES_THRESHOLD_BYTES = 500 * 1024 * 1024  # 500 MB
DEFAULT_USER_AGENT = "trips/0.3 (+https://github.com/gerchowl/trips)"
HEAD_SAMPLE_SIZE = 5  # URLs to HEAD for a size estimate in --dry-run


# ---------------------------------------------------------------- transport


@dataclass(frozen=True)
class FetchResult:
    """What a transport returned for one GET."""

    status: int  # 200 fetched, 304 not modified, 403/404/… error
    body: bytes
    content_type: str | None = None
    etag: str | None = None
    last_modified: str | None = None


class Transport(Protocol):
    def head(self, url: str, timeout: float = ...) -> int: ...
    def get(
        self,
        url: str,
        etag: str | None = ...,
        last_modified: str | None = ...,
        timeout: float = ...,
    ) -> FetchResult: ...


class UrllibTransport:
    """Stdlib HTTP, nothing fancy. No cookies, no auth, polite UA."""

    def __init__(self, user_agent: str = DEFAULT_USER_AGENT) -> None:
        self.user_agent = user_agent

    def _request(self, url: str, method: str, headers: dict[str, str]) -> urllib.request.Request:
        return urllib.request.Request(url, method=method, headers=headers)

    def head(self, url: str, timeout: float = 30.0) -> int:
        req = self._request(url, "HEAD", {"User-Agent": self.user_agent})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                length = resp.headers.get("Content-Length")
                return int(length) if length and length.isdigit() else 0
        except urllib.error.HTTPError as exc:
            # HEAD not supported by the CDN; caller can fall back to a GET sample.
            if exc.code in (403, 405, 501):
                return -1
            raise

    def get(
        self,
        url: str,
        etag: str | None = None,
        last_modified: str | None = None,
        timeout: float = 60.0,
    ) -> FetchResult:
        headers = {"User-Agent": self.user_agent}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        req = self._request(url, "GET", headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                body = resp.read()
                return FetchResult(
                    status=resp.status,
                    body=body,
                    content_type=resp.headers.get("Content-Type"),
                    etag=resp.headers.get("ETag"),
                    last_modified=resp.headers.get("Last-Modified"),
                )
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return FetchResult(status=304, body=b"")
            raise


# ---------------------------------------------------------------- spacing


class HostSpacer:
    """Keeps ≥ `seconds` between successive requests to the same host.

    Thread-safe: one lock per host plus a map lock. A caller holding a host
    lock sleeps if its last request was too recent, then updates the stamp.
    """

    def __init__(self, seconds: float = DEFAULT_PER_HOST_SECONDS) -> None:
        self.seconds = seconds
        self._last: dict[str, float] = {}
        self._locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
        self._map_lock = threading.Lock()
        # Clock is injectable for deterministic tests.
        self.clock: Callable[[], float] = time.monotonic
        self.sleep: Callable[[float], None] = time.sleep

    def _host_lock(self, host: str) -> threading.Lock:
        with self._map_lock:
            return self._locks[host]

    def wait(self, url: str) -> None:
        host = urllib.parse.urlparse(url).netloc
        if not host:
            return
        lock = self._host_lock(host)
        with lock:
            now = self.clock()
            last = self._last.get(host, 0.0)
            wait = self.seconds - (now - last)
            if wait > 0:
                self.sleep(wait)
                now = self.clock()
            self._last[host] = now


# ---------------------------------------------------------------- image work

# Lazy Pillow / mozjpeg: the imports are deferred so `import trips.media` still
# works (for status, dry-run, manifest reads) when Pillow is not installed.


def _encoder_env() -> dict[str, str]:
    """Pinned-enough identifier: Python + Pillow version. Reproducibility note,
    not a correctness key (change detection compares original `sha256`)."""
    info: dict[str, str] = {"python": sys.version.split()[0]}
    try:
        import PIL  # noqa: PLC0415

        info["pillow"] = PIL.__version__
    except ImportError:
        pass
    cjpeg = shutil.which("cjpeg")
    if cjpeg:
        info["mozjpeg"] = "available"
    return info


@dataclass(frozen=True)
class EncodedImage:
    data: bytes
    width: int
    height: int
    format: str  # webp | avif | jpeg | passthrough


def _pil_image(raw: bytes):
    from PIL import Image  # noqa: PLC0415

    return Image.open(io.BytesIO(raw))


def _apply_resize(img, max_px: int | None):
    if max_px is None or max_px <= 0:
        return img
    w, h = img.size
    long_side = max(w, h)
    if long_side <= max_px:
        return img
    scale = max_px / long_side
    from PIL import Image  # noqa: PLC0415

    return img.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.LANCZOS)


def _save_pillow(img, format: str, quality: int, keep_icc: bool = True) -> bytes:
    """Encode `img` to WebP or AVIF with the given quality. Strips EXIF."""

    buf = io.BytesIO()
    save_kwargs: dict[str, Any] = {"quality": quality}
    if keep_icc and img.info.get("icc_profile"):
        save_kwargs["icc_profile"] = img.info["icc_profile"]
    # P / palette images can't save to webp directly in some Pillow builds; convert.
    if img.mode not in ("RGB", "RGBA", "L"):
        img = img.convert("RGBA" if "A" in img.mode else "RGB")
    pil_format = {"webp": "WebP", "avif": "AVIF"}[format]
    img.save(buf, format=pil_format, **save_kwargs)
    return buf.getvalue()


def _save_mozjpeg(img, quality: int, keep_icc: bool = True) -> bytes:
    """Pipe pixels into `cjpeg` as PPM. Raises FileNotFoundError if absent."""
    if img.mode != "RGB":
        img = img.convert("RGB")
    ppm = io.BytesIO()
    img.save(ppm, format="PPM")
    cmd = ["cjpeg", "-quality", str(quality)]
    proc = subprocess.run(  # noqa: S603
        cmd,
        input=ppm.getvalue(),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RecordError(
            f"cjpeg failed (exit {proc.returncode}): {proc.stderr.decode(errors='replace')}"
        )
    data = proc.stdout
    if keep_icc and img.info.get("icc_profile"):
        # mozjpeg does not take ICC on stdin; embed via a small APP2 marker rewrite.
        # Pillow can do this if we round-trip through it; for the WebP-first world
        # we live in, keep JPEG simple and don't re-embed ICC. Document this.
        pass
    return data


def encode(
    raw: bytes,
    format: str,
    quality: int,
    max_px: int | None = None,
    passthrough_formats: Iterable[str] = ("webp",),
) -> EncodedImage:
    """Decode `raw` with Pillow, re-encode to `format` at `quality`.

    - If the source already matches a `passthrough_formats` entry, store as-is
      (lossless: avoid re-encoding WebP → WebP).
    - `max_px` clamps the longest side (full resolution when None).
    """
    img = _pil_image(raw)
    source_format = (img.format or "").lower()
    if source_format == format and source_format in passthrough_formats and max_px is None:
        return EncodedImage(raw, img.width, img.height, "passthrough")
    img = _apply_resize(img, max_px)
    if format in ("webp", "avif"):
        data = _save_pillow(img, format, quality)
    elif format == "jpeg":
        data = _save_mozjpeg(img, quality)
    else:
        raise RecordError(f"unsupported --format: {format!r}")
    out = _pil_image(data)
    return EncodedImage(data, out.width, out.height, format)


# ---------------------------------------------------------------- planning


@dataclass(frozen=True)
class Target:
    """One image to consider fetching."""

    source: str
    source_ref: str
    image_id: str
    size: str  # orig | lg | md | sm
    url: str
    main: bool

    @property
    def host(self) -> str:
        return urllib.parse.urlparse(self.url).netloc


def _image_url(image: dict[str, Any], size: str) -> str | None:
    """Pick the URL for the requested size; `orig` → top-level `url`."""
    if size == "orig":
        url = image.get("url")
    else:
        url = (image.get("sizes") or {}).get(size)
    if isinstance(url, str) and url.startswith(("http://", "https://")):
        return url
    return None


def plan_targets(
    index_path: Path,
    size: str = DEFAULT_SIZE,
    only: Iterable[str] | None = None,
    main_only: bool = False,
) -> list[Target]:
    """Walk the effective records in the index for images to pull.

    `only` filters by effective id (place slug or `source:sourceRef`). The
    newest observation that carried images wins for each listing, which is
    naturally what the effective fold stores in `effective_fields.value`.
    """
    only_set = set(only) if only else None
    out: list[Target] = []
    con = sqlite3.connect(index_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT id FROM effective ORDER BY id",
        ).fetchall()
        for row in rows:
            eid = row["id"]
            if only_set is not None and eid not in only_set:
                continue
            images_row = con.execute(
                "SELECT value, fromSource, fromRef FROM effective_fields "
                "WHERE id=? AND field='images'",
                (eid,),
            ).fetchone()
            if not images_row:
                continue
            try:
                images = json.loads(images_row["value"])
            except json.JSONDecodeError:
                continue
            if not isinstance(images, list):
                continue
            # Which listing is this image set from? Use the one named on the field.
            # (Falls back to looking up the newest listing when absent.)
            src = images_row["fromSource"]
            ref = images_row["fromRef"]
            if not src or not ref:
                lrow = con.execute(
                    "SELECT source, sourceRef FROM listings WHERE effective_id=? "
                    "ORDER BY lastSeen DESC LIMIT 1",
                    (eid,),
                ).fetchone()
                if lrow is None:
                    continue
                src, ref = lrow["source"], lrow["sourceRef"]
            for image in images:
                if not isinstance(image, dict):
                    continue
                image_id = image.get("id")
                if not isinstance(image_id, str) or not image_id:
                    continue
                if main_only and not image.get("main"):
                    continue
                url = _image_url(image, size)
                if url is None:
                    continue
                out.append(
                    Target(
                        source=src,
                        source_ref=ref,
                        image_id=image_id,
                        size=size,
                        url=url,
                        main=bool(image.get("main")),
                    )
                )
    finally:
        con.close()
    out.sort(key=lambda t: (t.source, t.source_ref, t.image_id, t.size))
    return out


# ---------------------------------------------------------------- manifest


@dataclass
class ManifestEntry:
    source: str
    sourceRef: str  # noqa: N815 (camelCase to match the rest of the schema)
    id: str
    size: str
    url: str
    sha256: str
    bytes: int
    contentType: str | None  # noqa: N815
    etag: str | None
    lastModified: str | None  # noqa: N815
    fetchedAt: str  # noqa: N815
    format: str
    outputBytes: int  # noqa: N815
    outputSha256: str  # noqa: N815
    width: int | None
    height: int | None
    status: str  # fetched | replaced | not-modified

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d

    def filename(self) -> str:
        ext = {"webp": "webp", "avif": "avif", "jpeg": "jpg"}.get(self.format, self.format)
        if self.format == "passthrough":
            # Keep the original extension from the URL.
            path = urllib.parse.urlparse(self.url).path
            ext = (path.rsplit(".", 1)[-1] or "bin").lower()
        return f"{self.id}-{self.size}.{ext}"


def manifest_path(media_root: Path) -> Path:
    return media_root / MANIFEST_NAME


def read_manifest(media_root: Path) -> list[dict[str, Any]]:
    path = manifest_path(media_root)
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                # Skip a broken line; the manifest is rebuildable.
                continue
    return entries


def _latest_by_key(entries: list[dict[str, Any]]) -> dict[tuple, dict[str, Any]]:
    """Latest manifest entry per (source, sourceRef, id, size, format)."""
    latest: dict[tuple, dict[str, Any]] = {}
    for e in entries:
        key = (
            e.get("source"),
            e.get("sourceRef"),
            e.get("id"),
            e.get("size"),
            e.get("format"),
        )
        latest[key] = e
    return latest


def append_manifest(media_root: Path, entry: ManifestEntry) -> None:
    path = manifest_path(media_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry.as_dict(), ensure_ascii=False, sort_keys=True))
        fh.write("\n")


# ---------------------------------------------------------------- sources


def _slug_re(slug: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug))


def source_automation(root: Path, slug: str) -> str | None:
    """Read `automation:` from the instance's or the public layer's source file.

    Returns `None` when no source file is found (nothing to enforce; caller
    may choose to warn).
    """
    for base in (root, root / ".trips"):
        candidate = base / "sources" / f"{slug}.md"
        if candidate.exists():
            try:
                fm = read_frontmatter(candidate) or {}
            except RecordError:
                return None
            value = fm.get("automation")
            return str(value) if value else None
    return None


# ---------------------------------------------------------------- pull


@dataclass
class PullStats:
    fetched: int = 0
    replaced: int = 0
    not_modified: int = 0
    skipped: int = 0
    failed: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    failures: list[tuple[Target, str]] = field(default_factory=list)


@dataclass
class PullOptions:
    size: str = DEFAULT_SIZE
    format: str = DEFAULT_FORMAT
    quality: int | None = None
    max_px: int | None = None
    keep_original: bool = False
    revalidate: bool = False
    max_files: int | None = None
    concurrency: int = DEFAULT_CONCURRENCY
    per_host_seconds: float = DEFAULT_PER_HOST_SECONDS
    main_only: bool = False
    only: tuple[str, ...] = ()
    dry_run: bool = False
    yes: bool = False
    yes_threshold_bytes: int = DEFAULT_YES_THRESHOLD_BYTES
    user_agent: str = DEFAULT_USER_AGENT

    def resolved_quality(self) -> int:
        if self.quality is not None:
            return self.quality
        return DEFAULT_QUALITIES[self.format]


def _utcnow_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _storage_path(media_root: Path, entry: ManifestEntry) -> Path:
    return media_root / entry.source / entry.sourceRef / entry.filename()


def _format_for_target(target: Target, opts: PullOptions) -> str:
    """Passthrough when the source is already in the chosen format and we don't
    need to resize (checked at encode time); detected from the URL path."""
    ext = urllib.parse.urlparse(target.url).path.lower().rsplit(".", 1)[-1]
    if ext == opts.format and opts.max_px is None:
        return "passthrough"
    if ext == "webp" and opts.format == "webp" and opts.max_px is None:
        return "passthrough"
    if ext == "avif" and opts.format == "avif" and opts.max_px is None:
        return "passthrough"
    return opts.format


def _sha256_hex(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _should_skip(
    target: Target,
    opts: PullOptions,
    latest: dict[tuple, dict[str, Any]],
    media_root: Path,
) -> bool:
    """Incremental: skip when a manifest entry for the same tuple exists and the
    stored file is still on disk."""
    fmt = opts.format if _format_for_target(target, opts) != "passthrough" else "passthrough"
    base = (target.source, target.source_ref, target.image_id, target.size)
    entry = latest.get((*base, fmt))
    if entry is None:
        # Also accept an earlier entry under the opts.format label (passthrough
        # vs re-encoded only matters for recording).
        entry = latest.get((*base, opts.format))
    if entry is None:
        return False
    # File must still exist.
    filename = f"{entry['id']}-{entry['size']}.{_ext_from(entry)}"
    rel = Path(entry["source"]) / entry["sourceRef"] / filename
    return (media_root / rel).exists()


def _ext_from(entry: dict[str, Any]) -> str:
    fmt = entry.get("format")
    if fmt == "passthrough":
        path = urllib.parse.urlparse(entry.get("url") or "").path
        return (path.rsplit(".", 1)[-1] or "bin").lower()
    return {"webp": "webp", "avif": "avif", "jpeg": "jpg"}.get(fmt or "", fmt or "bin")


def estimate_bytes(
    targets: list[Target],
    transport: Transport,
    spacer: HostSpacer,
    sample_size: int = HEAD_SAMPLE_SIZE,
) -> tuple[int, int, int]:
    """HEAD a few targets and extrapolate.

    Returns `(total_estimated_bytes, sampled, average_sample_bytes)`.
    """
    if not targets:
        return (0, 0, 0)
    step = max(1, len(targets) // max(1, sample_size))
    sampled_bytes: list[int] = []
    for i in range(0, len(targets), step):
        if len(sampled_bytes) >= sample_size:
            break
        spacer.wait(targets[i].url)
        try:
            length = transport.head(targets[i].url)
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
        if length > 0:
            sampled_bytes.append(length)
    if not sampled_bytes:
        return (0, 0, 0)
    avg = sum(sampled_bytes) // len(sampled_bytes)
    return (avg * len(targets), len(sampled_bytes), avg)


def pull(
    root: Path,
    index_path: Path,
    opts: PullOptions,
    transport: Transport | None = None,
    log: Callable[[str], None] = lambda msg: print(msg, file=sys.stderr),
    media_root: Path | None = None,
) -> PullStats:
    """Download and encode every image a user asked for, at most once each.

    Fails loudly before any network I/O if a source is `automation: never`.
    """
    media_root = media_root or (root / MEDIA_DIR)
    transport = transport or UrllibTransport(opts.user_agent)
    spacer = HostSpacer(opts.per_host_seconds)
    stats = PullStats()

    if opts.format not in SUPPORTED_FORMATS:
        raise RecordError(f"unsupported --format: {opts.format!r}")
    if opts.size not in SIZES:
        raise RecordError(f"unsupported --size: {opts.size!r}")
    concurrency = max(1, min(opts.concurrency, MAX_CONCURRENCY))

    targets = plan_targets(index_path, opts.size, opts.only or None, opts.main_only)

    # Refuse sources whose automation policy forbids automated access.
    banned: set[str] = set()
    for src in sorted({t.source for t in targets}):
        policy = source_automation(root, src)
        if policy == "never":
            banned.add(src)
    if banned:
        raise RecordError(
            f"refusing: source(s) with `automation: never` — {', '.join(sorted(banned))}"
        )

    latest = _latest_by_key(read_manifest(media_root))
    pending: list[Target] = []
    for t in targets:
        if _should_skip(t, opts, latest, media_root):
            stats.skipped += 1
            continue
        pending.append(t)

    if opts.max_files is not None and len(pending) > opts.max_files:
        pending = pending[: opts.max_files]

    if opts.dry_run:
        total, sampled, avg = estimate_bytes(pending, transport, spacer)
        log(
            f"dry-run: {len(targets)} target(s), {len(pending)} to fetch after skipping "
            f"{stats.skipped}; sampled {sampled} HEAD, avg {avg:,} B → est. "
            f"~{total:,} B ({_human_bytes(total)}) before re-encoding"
        )
        return stats

    if not opts.yes and pending:
        total, _, _ = estimate_bytes(pending, transport, spacer)
        if total > opts.yes_threshold_bytes:
            raise RecordError(
                f"estimated {_human_bytes(total)} to fetch exceeds threshold "
                f"{_human_bytes(opts.yes_threshold_bytes)}; re-run with --yes "
                f"to confirm (or --max-files N / --only ID to narrow)"
            )

    # One queue per host so we never exceed the per-host spacer; different
    # hosts can run in parallel up to `concurrency`. Nothing to do? return.
    by_host: dict[str, list[Target]] = defaultdict(list)
    for t in pending:
        by_host[t.host].append(t)
    if not by_host:
        return stats

    def _run_host(host: str, items: list[Target]) -> list[ManifestEntry | tuple[Target, str]]:
        out: list[ManifestEntry | tuple[Target, str]] = []
        for t in items:
            spacer.wait(t.url)
            try:
                entry = _download_one(t, opts, transport, media_root, latest)
                out.append(entry)
            except (urllib.error.URLError, TimeoutError, OSError, RecordError) as exc:
                out.append((t, str(exc)))
        return out

    with ThreadPoolExecutor(max_workers=min(concurrency, len(by_host))) as pool:
        futures = [pool.submit(_run_host, h, items) for h, items in by_host.items()]
        for fut in as_completed(futures):
            for result in fut.result():
                if isinstance(result, ManifestEntry):
                    append_manifest(media_root, result)
                    if result.status == "fetched":
                        stats.fetched += 1
                    elif result.status == "replaced":
                        stats.replaced += 1
                    elif result.status == "not-modified":
                        stats.not_modified += 1
                    stats.bytes_in += result.bytes
                    stats.bytes_out += result.outputBytes
                else:
                    target, err = result
                    stats.failed += 1
                    stats.failures.append((target, err))
                    where = f"{target.source}:{target.source_ref}/{target.image_id}-{target.size}"
                    log(f"trips media pull: {where}: {err}")
    return stats


def _download_one(
    target: Target,
    opts: PullOptions,
    transport: Transport,
    media_root: Path,
    latest: dict[tuple, dict[str, Any]],
) -> ManifestEntry:
    """Fetch one URL, re-encode, store, and build a manifest entry."""
    prior = latest.get(
        (target.source, target.source_ref, target.image_id, target.size, opts.format)
    ) or latest.get((target.source, target.source_ref, target.image_id, target.size, "passthrough"))
    etag = prior.get("etag") if (prior and opts.revalidate) else None
    last_mod = prior.get("lastModified") if (prior and opts.revalidate) else None

    result = transport.get(target.url, etag=etag, last_modified=last_mod)
    if result.status == 304 and prior:
        # Nothing to write; record a not-modified entry so the manifest stays truthful.
        return ManifestEntry(
            source=target.source,
            sourceRef=target.source_ref,
            id=target.image_id,
            size=target.size,
            url=target.url,
            sha256=prior.get("sha256") or "",
            bytes=int(prior.get("bytes") or 0),
            contentType=prior.get("contentType"),
            etag=prior.get("etag"),
            lastModified=prior.get("lastModified"),
            fetchedAt=_utcnow_iso(),
            format=prior.get("format") or opts.format,
            outputBytes=int(prior.get("outputBytes") or 0),
            outputSha256=prior.get("outputSha256") or "",
            width=prior.get("width"),
            height=prior.get("height"),
            status="not-modified",
        )
    if result.status != 200:
        raise RecordError(f"HTTP {result.status}")

    raw = result.body
    sha = _sha256_hex(raw)
    fmt_label = _format_for_target(target, opts)
    if fmt_label == "passthrough":
        enc = EncodedImage(raw, *_dims(raw), "passthrough")
    else:
        enc = encode(raw, opts.format, opts.resolved_quality(), max_px=opts.max_px)

    # Decide status against the prior entry for the same (id, size, format).
    status = "fetched"
    if prior and prior.get("sha256") and prior["sha256"] != sha:
        status = "replaced"

    entry = ManifestEntry(
        source=target.source,
        sourceRef=target.source_ref,
        id=target.image_id,
        size=target.size,
        url=target.url,
        sha256=sha,
        bytes=len(raw),
        contentType=result.content_type,
        etag=result.etag,
        lastModified=result.last_modified,
        fetchedAt=_utcnow_iso(),
        format=enc.format,
        outputBytes=len(enc.data),
        outputSha256=_sha256_hex(enc.data),
        width=enc.width,
        height=enc.height,
        status=status,
    )
    path = _storage_path(media_root, entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write.
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(enc.data)
    os.replace(tmp, path)

    if opts.keep_original and enc.format != "passthrough":
        orig_path = path.with_name(f"{target.image_id}-{target.size}.orig.bin")
        if not orig_path.exists():
            orig_path.write_bytes(raw)

    return entry


def _dims(raw: bytes) -> tuple[int, int]:
    """Decode just enough to read width/height; falls back to (0, 0)."""
    try:
        img = _pil_image(raw)
        return (img.width, img.height)
    except Exception:  # noqa: BLE001
        return (0, 0)


def _human_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024  # type: ignore[assignment]
    return f"{n:.1f} PB"


# ---------------------------------------------------------------- status


@dataclass
class StatusReport:
    total_targets: int
    pulled: int
    missing: int
    replaced: int
    bytes_on_disk: int
    failing_files: list[tuple[str, str]]  # (relative path, reason)

    def as_dict(self) -> dict[str, Any]:
        return {
            "totalTargets": self.total_targets,
            "pulled": self.pulled,
            "missing": self.missing,
            "replaced": self.replaced,
            "bytesOnDisk": self.bytes_on_disk,
            "failingFiles": [{"path": p, "reason": r} for p, r in self.failing_files],
        }


def status(
    root: Path,
    index_path: Path,
    size: str = DEFAULT_SIZE,
    main_only: bool = False,
    media_root: Path | None = None,
) -> StatusReport:
    media_root = media_root or (root / MEDIA_DIR)
    targets = plan_targets(index_path, size=size, main_only=main_only)
    latest = _latest_by_key(read_manifest(media_root))

    pulled = 0
    replaced = 0
    missing = 0
    bytes_on_disk = 0
    failing: list[tuple[str, str]] = []

    for t in targets:
        # Latest entry for this (source, sourceRef, id, size), any format.
        base = (t.source, t.source_ref, t.image_id, t.size)
        candidates = [v for k, v in latest.items() if k[:4] == base]
        if not candidates:
            missing += 1
            continue
        entry = candidates[-1]
        filename = f"{entry['id']}-{entry['size']}.{_ext_from(entry)}"
        rel = Path(entry["source"]) / entry["sourceRef"] / filename
        abs_path = media_root / rel
        if not abs_path.exists():
            missing += 1
            continue
        pulled += 1
        try:
            bytes_on_disk += abs_path.stat().st_size
        except OSError as exc:
            failing.append((str(rel), str(exc)))
        if entry.get("status") == "replaced":
            replaced += 1
    return StatusReport(
        total_targets=len(targets),
        pulled=pulled,
        missing=missing,
        replaced=replaced,
        bytes_on_disk=bytes_on_disk,
        failing_files=failing,
    )


# ---------------------------------------------------------------- CLI


def _cmd_media_pull(args) -> int:
    root: Path = args.root
    idx = index.build(root, strict=args.strict)
    if args.strict and idx.problems:
        print(f"trips media pull: --strict: {idx.problems[0]}", file=sys.stderr)
        return 1
    opts = PullOptions(
        size=args.size,
        format=args.format,
        quality=args.quality,
        max_px=args.max_px,
        keep_original=args.keep_original,
        revalidate=args.revalidate,
        max_files=args.max_files,
        concurrency=min(args.concurrency, MAX_CONCURRENCY),
        per_host_seconds=args.per_host_seconds,
        main_only=args.main_only,
        only=tuple(args.only or ()),
        dry_run=args.dry_run,
        yes=args.yes,
        yes_threshold_bytes=args.yes_threshold * 1024 * 1024,
        user_agent=args.user_agent,
    )
    try:
        stats = pull(root, idx.path, opts)
    except RecordError as exc:
        print(f"trips media pull: {exc}", file=sys.stderr)
        return 1
    print(
        f"fetched {stats.fetched}, replaced {stats.replaced}, "
        f"not-modified {stats.not_modified}, skipped {stats.skipped}, failed {stats.failed}; "
        f"wrote {_human_bytes(stats.bytes_out)} (downloaded {_human_bytes(stats.bytes_in)})"
    )
    return 0 if stats.failed == 0 else 1


def _cmd_media_status(args) -> int:
    root: Path = args.root
    idx = index.build(root, strict=False)
    report = status(root, idx.path, size=args.size, main_only=args.main_only)
    if args.json:
        json.dump(report.as_dict(), sys.stdout, indent=2)
        print()
    else:
        print(
            f"{report.pulled} pulled, {report.missing} missing, {report.replaced} replaced, "
            f"{report.total_targets} targets at size {args.size}; "
            f"{_human_bytes(report.bytes_on_disk)} on disk"
        )
        if report.failing_files:
            for rel, reason in report.failing_files[:10]:
                print(f"  ! {rel}: {reason}", file=sys.stderr)
    return 0


def register(sub) -> None:
    parent = sub.add_parser("media", help="local image cache: pull, status")
    children = parent.add_subparsers(dest="media", required=True)

    pull_p = children.add_parser("pull", help="download images of effective records")
    pull_p.add_argument(
        "--size",
        choices=SIZES,
        default=DEFAULT_SIZE,
        help="image size to fetch from the source (default: orig)",
    )
    pull_p.add_argument(
        "--format",
        choices=SUPPORTED_FORMATS,
        default=DEFAULT_FORMAT,
        help="output format (default: webp)",
    )
    pull_p.add_argument(
        "--quality",
        type=int,
        default=None,
        help="encoder quality (defaults: webp 82, avif 60, jpeg 82)",
    )
    pull_p.add_argument(
        "--max-px",
        type=int,
        default=None,
        help="clamp the longest side (default: keep full resolution)",
    )
    pull_p.add_argument(
        "--keep-original",
        action="store_true",
        help="also keep the raw downloaded bytes next to the re-encoded file",
    )
    pull_p.add_argument(
        "--only",
        action="append",
        metavar="ID",
        help="only fetch for these effective ids; may be repeated",
    )
    pull_p.add_argument(
        "--main-only",
        action="store_true",
        help="only the gallery's main image per listing",
    )
    pull_p.add_argument(
        "--revalidate",
        action="store_true",
        help="send If-None-Match / If-Modified-Since for existing files",
    )
    pull_p.add_argument(
        "--max-files",
        type=int,
        default=None,
        help="stop after this many downloads this run",
    )
    pull_p.add_argument(
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        help=f"parallel hosts (max {MAX_CONCURRENCY})",
    )
    pull_p.add_argument(
        "--per-host-seconds",
        type=float,
        default=DEFAULT_PER_HOST_SECONDS,
        help="minimum spacing between requests to one host",
    )
    pull_p.add_argument("--dry-run", action="store_true", help="plan + HEAD estimate, no fetches")
    _mb = DEFAULT_YES_THRESHOLD_BYTES // (1024 * 1024)
    pull_p.add_argument(
        "--yes",
        action="store_true",
        help=f"confirm fetching above the {_mb} MB threshold",
    )
    pull_p.add_argument(
        "--yes-threshold",
        type=int,
        default=DEFAULT_YES_THRESHOLD_BYTES // (1024 * 1024),
        metavar="MB",
        help="above this estimated size, require --yes (default: 500 MB)",
    )
    pull_p.add_argument("--user-agent", default=DEFAULT_USER_AGENT)
    pull_p.set_defaults(func=_cmd_media_pull)

    st = children.add_parser("status", help="counts, bytes, missing, replaced")
    st.add_argument("--size", choices=SIZES, default=DEFAULT_SIZE)
    st.add_argument("--main-only", action="store_true")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=_cmd_media_status)
