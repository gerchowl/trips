"""Append-only observation log: observations/<source>.jsonl in the instance repo."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .records import SLUG_RE, RecordError, canonical_json, fields_hash, parse_datetime_with_offset

REQUIRED = ("source", "sourceRef", "seenAt", "fields")
OPTIONAL = ("availability", "prices", "raw_hash", "hash")


def validate(obs: Any, source: str) -> dict[str, Any]:
    """Return a normalized observation with `hash` computed, or raise RecordError."""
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
    parse_datetime_with_offset(obs["seenAt"], "seenAt")
    if not isinstance(obs["fields"], dict):
        raise RecordError("fields must be an object")
    if "prices" in obs and not isinstance(obs["prices"], list | dict):
        raise RecordError("prices must be a list or object")
    obs["sourceRef"] = obs["sourceRef"].strip()
    obs["hash"] = fields_hash(obs["fields"])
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


def read_log(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def add(root: Path, source: str, items: list[Any]) -> tuple[int, int]:
    """Validate all items first, then append. Returns (written, skipped_duplicates).

    An observation identical in (sourceRef, seenAt, hash) to one already logged
    is skipped, so re-running an import is harmless.
    """
    validated = [validate(item, source) for item in items]
    path = log_path(root, source)
    seen = {(o["sourceRef"], o["seenAt"], o["hash"]) for o in read_log(path)}
    written = skipped = 0
    lines = []
    for obs in validated:
        key = (obs["sourceRef"], obs["seenAt"], obs["hash"])
        if key in seen:
            skipped += 1
            continue
        seen.add(key)
        lines.append(canonical_json(obs) + "\n")
        written += 1
    if lines:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.writelines(lines)
    return written, skipped
