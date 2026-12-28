"""Append-only observation log: observations/<source>.jsonl in the instance repo."""

from __future__ import annotations

import fcntl
import json
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .records import (
    SLUG_RE,
    RecordError,
    canonical_json,
    content_hash,
    normalize,
    normalize_parking,
    normalize_seen_at,
    parse_seen_at,
)

REQUIRED = ("source", "sourceRef", "seenAt", "fields")
OPTIONAL = ("view", "availability", "prices", "raw_hash", "hash")
# What kind of lookup produced the observation. Observations of different views
# of one listing are never compared with each other.
VIEWS = ("search", "detail", "quote")
DEFAULT_VIEW = "detail"


def view_of(obs: dict[str, Any]) -> str:
    return obs.get("view") or DEFAULT_VIEW


def _warn(msg: str) -> None:
    print(f"trips: {msg}", file=sys.stderr)


def validate(obs: Any, source: str) -> dict[str, Any]:
    """Return a normalized observation (UTC `seenAt`, computed `hash`) or raise RecordError."""
    if not isinstance(obs, dict):
        raise RecordError("observation must be a JSON object")
    if not SLUG_RE.match(source):
        raise RecordError(f"source must be a slug: {source!r}")
    obs = dict(obs)
    obs.setdefault("source", source)
    if obs["source"] != source:
        raise RecordError(f"observation source {obs['source']!r} != {source!r}")
    missing = [k for k in REQUIRED if k not in obs]
    if missing:
        raise RecordError(f"missing keys: {', '.join(missing)}")
    unknown = sorted(set(obs) - set(REQUIRED) - set(OPTIONAL))
    if unknown:
        raise RecordError(f"unknown keys: {', '.join(unknown)}")
    if not isinstance(obs["sourceRef"], str) or not obs["sourceRef"].strip():
        raise RecordError("sourceRef must be a non-empty string")
    if not isinstance(obs["fields"], dict):
        raise RecordError("fields must be an object")
    if "availability" in obs and not isinstance(obs["availability"], dict | list):
        raise RecordError("availability must be an object or list")
    if "prices" in obs and not isinstance(obs["prices"], list | dict):
        raise RecordError("prices must be a list or object")
    if "raw_hash" in obs and not isinstance(obs["raw_hash"], str):
        raise RecordError("raw_hash must be a string")
    obs["view"] = obs.get("view") or DEFAULT_VIEW
    if obs["view"] not in VIEWS:
        raise RecordError(f"view must be one of {', '.join(VIEWS)}: {obs['view']!r}")
    fields = dict(obs["fields"])
    if "parking" in fields:
        fields["parking"] = normalize_parking(fields["parking"])
    obs["fields"] = fields
    obs["seenAt"] = normalize_seen_at(obs["seenAt"])
    obs.pop("hash", None)
    obs = normalize(obs)  # NFC, integral floats, rejects NaN/inf
    obs["hash"] = content_hash(obs["fields"], obs.get("availability"), obs.get("prices"))
    return obs


def parse_input(text: str) -> list[Any]:
    """A JSON object, a JSON array, or JSON Lines."""
    stripped = text.strip()
    if not stripped:
        return []
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return [json.loads(line) for line in stripped.splitlines() if line.strip()]
    return data if isinstance(data, list) else [data]


def log_path(root: Path, source: str) -> Path:
    return root / "observations" / f"{source}.jsonl"


def iter_log(
    path: Path, data: bytes | None = None, problems: list[str] | None = None
) -> Iterator[tuple[int, dict[str, Any]]]:
    """(line number, observation) for every readable line. Bad lines (truncated after a
    crash, invalid UTF-8, not an object) are reported as path:line and skipped."""
    if data is None:
        if not path.exists():
            return
        data = path.read_bytes()
    # Split on b"\n" only: str.splitlines() would also break on U+2028/U+2029/U+0085,
    # which canonical JSON writes raw inside strings.
    for line_no, raw in enumerate(data.split(b"\n"), start=1):
        if not raw.strip():
            continue
        try:
            obs = json.loads(raw.decode("utf-8"))
            if not isinstance(obs, dict):
                raise ValueError("not an object")
        except ValueError as exc:  # includes UnicodeDecodeError, JSONDecodeError
            msg = f"{path}:{line_no}: unreadable line ignored ({exc})"
            if problems is None:
                _warn(msg)
            else:
                problems.append(msg)
            continue
        yield line_no, obs


def read_log(path: Path) -> list[dict[str, Any]]:
    return [obs for _, obs in iter_log(path)]


def _key(obs: dict[str, Any]) -> tuple[str, str, str, str] | None:
    try:
        return obs["sourceRef"], view_of(obs), normalize_seen_at(obs["seenAt"]), obs["hash"]
    except (KeyError, RecordError):
        return None


def add(root: Path, source: str, items: list[Any]) -> tuple[int, int]:
    """Validate all items first, then append under an exclusive lock.

    Returns (written, skipped_duplicates). A record equal in
    (sourceRef, view, seenAt as UTC instant, hash) to a logged one is skipped.
    """
    validated = [validate(item, source) for item in items]
    path = log_path(root, source)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            fh.seek(0)
            existing = fh.read()
            seen = {k for _, o in iter_log(path, existing) if (k := _key(o))}
            lines, skipped = [], 0
            for obs in validated:
                key = _key(obs)
                if key in seen:
                    skipped += 1
                    continue
                seen.add(key)
                lines.append(canonical_json(obs) + "\n")
            if lines:
                if existing and not existing.endswith(b"\n"):
                    fh.write(b"\n")  # isolate a truncated last line
                fh.write("".join(lines).encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return len(lines), skipped


def latest(
    root: Path, source: str, source_ref: str, view: str = DEFAULT_VIEW
) -> dict[str, Any] | None:
    """Most recent logged observation of one listing in one view (compared as instants)."""
    best = None
    best_at = None
    for _, obs in iter_log(log_path(root, source)):
        if obs.get("sourceRef") != source_ref or view_of(obs) != view:
            continue
        try:
            at = parse_seen_at(obs.get("seenAt"))
        except RecordError:
            continue
        if best_at is None or at > best_at:
            best, best_at = obs, at
    return best


def changed(root: Path, obs: dict[str, Any]) -> bool:
    """True if obs (validated) differs in content from the latest logged observation
    of the same listing and view, or there is none."""
    previous = latest(root, obs["source"], obs["sourceRef"], view_of(obs))
    return previous is None or previous.get("hash") != obs["hash"]
