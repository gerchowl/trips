"""Append-only observation log: observations/<source>.jsonl in the instance repo.

Storage format v2 (issue #21).

- Every stored line carries `"schemaVersion": 2`. `availability` and `prices`
  are stored in the compact base-anchored form; an unchanged weekly re-lookup
  collapses into a tiny `same_as` stub.
- Every reader in this codebase except `trips obs migrate` is v2-only: a v1
  line in `observations/*.jsonl` is a hard error with the message to run
  `trips obs migrate <source>`.
- The adapter-facing **input** of `trips obs add` is still the expanded JSON
  shape (today's `fields` / `availability{starts:[…]}` / `prices:[…]`) — the
  encoder lives in `observations.add`. See `schemas/observation.md`.
- Both `obs add` and `migrate` verify encode→decode→compare line by line
  before writing and abort (nothing written) on any mismatch, naming the line.

`iter_log` decodes stored observations back to the adapter-facing shape so
downstream consumers (index, views, calendar) keep seeing one familiar shape.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .encoding import (
    SCHEMA_VERSION,
    decode_obs,
    encode_obs,
    is_compact_availability,
    is_compact_prices,
    is_stub,
    resolve_stub,
)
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

# Input shape (adapter-facing).
REQUIRED = ("source", "sourceRef", "seenAt", "fields")
OPTIONAL = ("view", "availability", "prices", "raw_hash", "hash", "schemaVersion")
# Stored stub shape.
STUB_REQUIRED = ("source", "sourceRef", "seenAt", "same_as")
STUB_OPTIONAL = ("view", "schemaVersion", "hash", "raw_hash")

VIEWS = ("search", "detail", "quote")
DEFAULT_VIEW = "detail"


def view_of(obs: dict[str, Any]) -> str:
    return obs.get("view") or DEFAULT_VIEW


def _warn(msg: str) -> None:
    print(f"trips: {msg}", file=sys.stderr)


def migrate_hint(path: Path) -> str:
    """The v1-refusal message named with the source slug (never a literal)."""
    return f"{path} is schemaVersion 1 — run `trips obs migrate {path.stem}`"


def _is_v1_line(obs: dict[str, Any]) -> bool:
    """Spot a v1 non-stub line: no `schemaVersion: 2` and no compact body."""
    if is_stub(obs):
        return False
    if obs.get("schemaVersion") == SCHEMA_VERSION:
        return False
    av = obs.get("availability")
    pr = obs.get("prices")
    if isinstance(av, dict) and is_compact_availability(av):
        return False
    if isinstance(pr, dict) and is_compact_prices(pr):
        return False
    return True


def _validate_stub(obs: dict[str, Any], source: str) -> dict[str, Any]:
    missing = [k for k in STUB_REQUIRED if k not in obs]
    if missing:
        raise RecordError(f"stub missing keys: {', '.join(missing)}")
    unknown = sorted(set(obs) - set(STUB_REQUIRED) - set(STUB_OPTIONAL))
    if unknown:
        raise RecordError(f"stub: unknown keys: {', '.join(unknown)}")
    if not isinstance(obs["sourceRef"], str) or not obs["sourceRef"].strip():
        raise RecordError("sourceRef must be a non-empty string")
    if obs["source"] != source:
        raise RecordError(f"observation source {obs['source']!r} != {source!r}")
    if not isinstance(obs["same_as"], str) or not obs["same_as"].startswith("sha256:"):
        raise RecordError("same_as must be a sha256:… string")
    out = dict(obs)
    out["view"] = out.get("view") or DEFAULT_VIEW
    if out["view"] not in VIEWS:
        raise RecordError(f"view must be one of {', '.join(VIEWS)}: {out['view']!r}")
    out["seenAt"] = normalize_seen_at(out["seenAt"])
    out["schemaVersion"] = SCHEMA_VERSION
    return out


def validate(obs: Any, source: str) -> dict[str, Any]:
    """Return a normalized observation in the adapter-facing (expanded) shape,
    or raise RecordError. The input may already be compact or a stub; hashes
    are always computed on the expanded shape so `content_hash` stays stable
    across the compact / expanded boundary."""
    if not isinstance(obs, dict):
        raise RecordError("observation must be a JSON object")
    if not SLUG_RE.match(source):
        raise RecordError(f"source must be a slug: {source!r}")
    obs = dict(obs)
    obs.setdefault("source", source)
    if is_stub(obs):
        return _validate_stub(obs, source)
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
    av = obs.get("availability")
    if av is not None and not isinstance(av, dict | list):
        raise RecordError("availability must be an object or list")
    pr = obs.get("prices")
    if pr is not None and not isinstance(pr, list | dict):
        raise RecordError("prices must be a list or object")
    if "raw_hash" in obs and not isinstance(obs["raw_hash"], str):
        raise RecordError("raw_hash must be a string")
    sv = obs.get("schemaVersion")
    if sv is not None and sv != SCHEMA_VERSION:
        raise RecordError(f"schemaVersion must be {SCHEMA_VERSION} on input, got {sv!r}")
    obs["view"] = obs.get("view") or DEFAULT_VIEW
    if obs["view"] not in VIEWS:
        raise RecordError(f"view must be one of {', '.join(VIEWS)}: {obs['view']!r}")
    fields = dict(obs["fields"])
    if "parking" in fields:
        fields["parking"] = normalize_parking(fields["parking"])
    obs["fields"] = fields
    obs["seenAt"] = normalize_seen_at(obs["seenAt"])
    obs.pop("hash", None)
    obs.pop("schemaVersion", None)
    if is_compact_availability(obs.get("availability")) or is_compact_prices(obs.get("prices")):
        obs = decode_obs(obs)
    obs = normalize(obs)
    obs["hash"] = content_hash(obs["fields"], obs.get("availability"), obs.get("prices"))
    return obs


def parse_input(text: str) -> list[Any]:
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


def lock_path(path: Path) -> Path:
    """Sidecar lock file for `obs add` and `migrate`. A sidecar avoids locking
    the data file itself — migrate replaces it via rename, which is incompatible
    with an fd-held exclusive lock on the data file."""
    return path.with_suffix(path.suffix + ".lock")


class _Locked:
    """Context manager over an exclusive flock on a sidecar file."""

    def __init__(self, path: Path):
        self._path = path
        self._fh = None

    def __enter__(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self._path.open("a+")
        fcntl.flock(self._fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            if self._fh is not None:
                fcntl.flock(self._fh, fcntl.LOCK_UN)
                self._fh.close()
        finally:
            self._fh = None


def _decoded_from_raw(raw_obs: dict[str, Any]) -> dict[str, Any]:
    """Decode a raw (on-disk) obs to the adapter-facing shape. Stubs come back
    with `hash` set to `same_as` so `changed()` and `latest()` work unchanged;
    `fields`/`availability`/`prices` of a stub stay absent until resolved."""
    out = decode_obs(raw_obs)
    if is_stub(out):
        out["hash"] = out["same_as"]
    return out


def iter_log(
    path: Path,
    data: bytes | None = None,
    problems: list[str] | None = None,
    *,
    resolve_stubs: bool = True,
    strict: bool = False,
) -> Iterator[tuple[int, dict[str, Any]]]:
    """(line number, decoded observation) for every readable line.

    v2 availability/prices are decoded back to the adapter-facing shape. If
    `resolve_stubs` is true (default), every `same_as` stub is resolved against
    the full observation with the matching hash earlier in the file for the
    same (source, sourceRef, view).

    A v1 line (no `schemaVersion: 2` on a non-stub) is **refused** with a
    migration hint — v1 lives only in `trips obs migrate`. Bad lines
    (truncated writes, invalid UTF-8, not an object) and dangling stubs are
    reported as path:line and skipped. With `strict=True`, any problem raises.
    """
    if data is None:
        if not path.exists():
            return
        data = path.read_bytes()
    content: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _problem(msg: str) -> None:
        if strict:
            raise RecordError(msg)
        if problems is None:
            _warn(msg)
        else:
            problems.append(msg)

    v1_warned = False
    for line_no, raw in enumerate(data.split(b"\n"), start=1):
        if not raw.strip():
            continue
        try:
            obs = json.loads(raw.decode("utf-8"))
            if not isinstance(obs, dict):
                raise ValueError("not an object")
        except ValueError as exc:
            _problem(f"{path}:{line_no}: unreadable line ignored ({exc})")
            continue
        if _is_v1_line(obs):
            if not v1_warned:
                _problem(migrate_hint(path))
                v1_warned = True
            if not strict:
                continue
        decoded = _decoded_from_raw(obs)
        if is_stub(decoded) and resolve_stubs:
            key = (
                str(decoded.get("sourceRef", "")),
                view_of(decoded),
                decoded["same_as"],
            )
            source_obs = content.get(key)
            if source_obs is None:
                _problem(f"{path}:{line_no}: dangling same_as {decoded['same_as']}")
                continue
            decoded = resolve_stub(decoded, source_obs)
        elif not is_stub(decoded):
            h = decoded.get("hash")
            if h:
                content[(str(decoded.get("sourceRef", "")), view_of(decoded), h)] = decoded
        yield line_no, decoded


def read_log(path: Path) -> list[dict[str, Any]]:
    return [obs for _, obs in iter_log(path)]


def _key(obs: dict[str, Any]) -> tuple[str, str, str, str] | None:
    try:
        return obs["sourceRef"], view_of(obs), normalize_seen_at(obs["seenAt"]), obs["hash"]
    except (KeyError, RecordError):
        return None


def _latest_entry_hash_from_resolved(
    resolved: list[dict[str, Any]], source_ref: str, view: str
) -> str | None:
    last: str | None = None
    for obs in resolved:
        if obs.get("sourceRef") != source_ref or view_of(obs) != view:
            continue
        h = obs.get("hash")
        if h:
            last = h
    return last


def _stub_from(obs: dict[str, Any]) -> dict[str, Any]:
    stub = {
        "same_as": obs["hash"],
        "schemaVersion": SCHEMA_VERSION,
        "seenAt": obs["seenAt"],
        "source": obs["source"],
        "sourceRef": obs["sourceRef"],
        "view": view_of(obs),
    }
    if "raw_hash" in obs:
        stub["raw_hash"] = obs["raw_hash"]
    return stub


def _verify_roundtrip_line(expanded: dict[str, Any], stored: dict[str, Any]) -> str | None:
    """Return None if `decode(stored) == expanded` as canonical JSON (keys
    sorted, list order preserved); otherwise a short reason string."""
    if is_stub(stored):
        return None  # stubs are not round-tripped as content; semantics checked elsewhere
    decoded = decode_obs(stored)
    decoded.pop("schemaVersion", None)
    want = dict(expanded)
    want.pop("schemaVersion", None)
    # Compare as canonical JSON — keys sorted, list ORDER preserved.
    if canonical_json(decoded) == canonical_json(want):
        return None
    return "encode/decode mismatch"


def add(root: Path, source: str, items: list[Any]) -> tuple[int, int]:
    """Validate all items, encode to v2, verify per-line round-trip, then
    append under an exclusive sidecar lock. Nothing is written if any line
    fails round-trip — the offending line is named in the raised RecordError.

    Returns (written, skipped_duplicates). A v1 log is a hard error pointing
    at `trips obs migrate <source>`."""
    validated = [validate(item, source) for item in items]
    path = log_path(root, source)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _Locked(lock_path(path)):
        existing = path.read_bytes() if path.exists() else b""
        # Refuse a pre-migration log; strict=True surfaces v1 as RecordError.
        read_problems: list[str] = []
        resolved_existing = [o for _, o in iter_log(path, existing, problems=read_problems)]
        v1_problems = [p for p in read_problems if "schemaVersion 1" in p]
        if v1_problems:
            raise RecordError("; ".join(v1_problems))
        for p in read_problems:
            _warn(p)
        seen = {k for o in resolved_existing if (k := _key(o))}
        resolved_tail = list(resolved_existing)
        prepared: list[tuple[str, dict[str, Any], dict[str, Any] | None]] = []
        # (canonical_json_line, original_expanded, stored_obj_or_None_for_stub)
        skipped = 0
        for obs in validated:
            key = _key(obs)
            if key in seen:
                skipped += 1
                continue
            seen.add(key)
            if not is_stub(obs):
                last_hash = _latest_entry_hash_from_resolved(
                    resolved_tail, obs["sourceRef"], view_of(obs)
                )
                if last_hash is not None and last_hash == obs["hash"]:
                    to_write = _stub_from(obs)
                else:
                    to_write = encode_obs(obs)
                    reason = _verify_roundtrip_line(obs, to_write)
                    if reason is not None:
                        raise RecordError(
                            f"obs add: round-trip check failed on item for "
                            f"{obs['sourceRef']!r}/{view_of(obs)!r} ({reason}); "
                            f"nothing written"
                        )
            else:
                to_write = obs
            line = canonical_json(to_write) + "\n"
            prepared.append((line, obs, to_write))
            resolved_tail.append({**obs, "hash": obs["hash"]})
        if prepared:
            with path.open("ab") as fh:
                fh.seek(0, 2)
                if existing and not existing.endswith(b"\n"):
                    fh.write(b"\n")
                fh.write("".join(line for line, _, _ in prepared).encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
    return len(prepared), skipped


def latest(
    root: Path, source: str, source_ref: str, view: str = DEFAULT_VIEW
) -> dict[str, Any] | None:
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
    previous = latest(root, obs["source"], obs["sourceRef"], view_of(obs))
    return previous is None or previous.get("hash") != obs["hash"]


# ---------------------------------------------------------------------- migrate


class MigrateMismatch(RecordError):
    """Raised by migrate_bytes when any line fails a round-trip check."""


class TruncatedTail(RecordError):
    """Raised by migrate_bytes when the final line is unreadable (truncated
    write); the caller can offer `--drop-truncated-tail` to drop it."""


def _canon(obs: dict[str, Any]) -> str:
    """Canonical JSON for comparison — keys sorted, **list order preserved**."""
    return canonical_json(obs)


def migrate_bytes(
    data: bytes, source: str, *, drop_truncated_tail: bool = False
) -> tuple[bytes, list[str], bool]:
    """Return (v2 bytes, problems, any_v1_migrated). Raises MigrateMismatch on
    any round-trip failure, naming the line. Raises TruncatedTail when the
    final line is unreadable (unless `drop_truncated_tail` is set, in which
    case a notice goes into `problems` and the tail is dropped).

    `any_v1_migrated` is True iff at least one line was actually converted
    from v1 to v2 — used to decide whether to write a backup.
    """
    problems: list[str] = []
    out_lines: list[bytes] = []
    any_v1_migrated = False
    # Split: identify the final non-blank line's index.
    chunks = data.split(b"\n")
    last_non_blank_i = -1
    for i, raw in enumerate(chunks):
        if raw.strip():
            last_non_blank_i = i
    for i, raw in enumerate(chunks):
        if not raw.strip():
            continue
        try:
            orig = json.loads(raw.decode("utf-8"))
            if not isinstance(orig, dict):
                raise ValueError("not an object")
        except ValueError as exc:
            # Truncated / unreadable. If it's the final non-blank line, the
            # caller may drop it with --drop-truncated-tail; otherwise refuse.
            line_no = i + 1
            if i == last_non_blank_i and drop_truncated_tail:
                problems.append(f"line {line_no}: truncated tail dropped ({exc})")
                continue
            if i == last_non_blank_i:
                raise TruncatedTail(
                    f"line {line_no}: truncated tail — rerun with "
                    f"--drop-truncated-tail to drop the final line ({exc})"
                ) from exc
            raise MigrateMismatch(f"line {line_no}: unreadable, aborting ({exc})") from exc
        if orig.get("schemaVersion") == SCHEMA_VERSION or is_stub(orig):
            out_lines.append(canonical_json(orig).encode("utf-8"))
            continue
        # v1 → v2: encode, verify round-trip, preserve the stored hash.
        existing_hash = orig.get("hash")
        encoded = encode_obs(orig)
        decoded = decode_obs(encoded)
        decoded.pop("schemaVersion", None)
        want = dict(orig)
        want.pop("schemaVersion", None)
        if _canon(decoded) != _canon(want):
            raise MigrateMismatch(f"line {i + 1}: round-trip mismatch; nothing written")
        if existing_hash is not None:
            encoded["hash"] = existing_hash
        out_lines.append(canonical_json(encoded).encode("utf-8"))
        any_v1_migrated = True
    _ = source  # reserved for future shape-specific migrations
    return (
        b"\n".join(out_lines) + (b"\n" if out_lines else b""),
        problems,
        any_v1_migrated,
    )


def verify_round_trip(data: bytes) -> list[str]:
    """Return a list of problems: lines whose decoded v2 does NOT match the
    original v1 line. Empty = all good."""
    problems: list[str] = []
    for line_no, raw in enumerate(data.split(b"\n"), start=1):
        if not raw.strip():
            continue
        try:
            orig = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            problems.append(f"line {line_no}: unreadable ({exc})")
            continue
        if not isinstance(orig, dict) or is_stub(orig):
            continue
        if orig.get("schemaVersion") == SCHEMA_VERSION:
            continue
        encoded = encode_obs(orig)
        decoded = decode_obs(encoded)
        decoded.pop("schemaVersion", None)
        want = dict(orig)
        want.pop("schemaVersion", None)
        if _canon(decoded) != _canon(want):
            problems.append(f"line {line_no}: round-trip mismatch")
    return problems


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def migrate_file(
    path: Path,
    *,
    check: bool,
    backup_dir: Path | None = None,
    drop_truncated_tail: bool = False,
) -> dict[str, Any]:
    """Migrate `path` in place (v1 → v2) under an exclusive sidecar lock.

    - Atomic: writes `.tmp` then renames; `.tmp` is removed on any failure.
    - Reads-then-renames inside one lock, so a concurrent `obs add` on the
      same file waits for the migrate to finish.
    - A pre-migration backup is written to
      `backup_dir / <name>.<UTC>.v1.bak` — timestamped, never overwritten.
      Omitted when migrate is a no-op on an all-v2 file.

    With `check=True`, nothing is written; return
    `{migrated:False, ok:True|False, problems:[...]}`. A round-trip mismatch
    raises MigrateMismatch regardless of `check`.
    """
    with _Locked(lock_path(path)):
        data = path.read_bytes()
        out, problems, any_v1 = migrate_bytes(
            data, source=path.stem, drop_truncated_tail=drop_truncated_tail
        )
        before = len(data)
        after = len(out)
        if check:
            return {
                "migrated": False,
                "checked": True,
                "ok": True,
                "problems": problems,
                "before_bytes": before,
                "after_bytes": after,
                "backup_path": None,
            }
        # No-op if the file was already all-v2.
        backup_path: Path | None = None
        if any_v1 and backup_dir is not None:
            backup_dir.mkdir(parents=True, exist_ok=True)
            # Timestamped, never overwritten — keep every v1 snapshot.
            backup_path = backup_dir / f"{path.name}.{_utc_stamp()}.v1.bak"
            backup_path.write_bytes(data)
        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            tmp.write_bytes(out)
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    return {
        "migrated": any_v1,
        "checked": False,
        "ok": True,
        "problems": problems,
        "before_bytes": before,
        "after_bytes": after,
        "backup_path": str(backup_path) if backup_path else None,
    }
