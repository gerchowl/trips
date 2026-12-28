"""Rebuild the SQLite index from place Markdown and observation logs.

The index is derived data: gitignored, rebuilt from scratch every time, in a
fixed order, so the same repo content always yields the same rows. A broken
file is reported and skipped, never fatal (unless strict).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import seasons, views
from .observations import iter_log, view_of
from .records import (
    SLUG_RE,
    RecordError,
    canonical_json,
    content_hash,
    first_present,
    geo_of,
    int_or_none,
    name_of,
    normalize_parking,
    normalize_seen_at,
    read_frontmatter,
)

INDEX_NAME = ".trips-index.sqlite"

SCHEMA = (
    """
CREATE TABLE places (
  slug TEXT PRIMARY KEY,
  destination TEXT NOT NULL,
  name TEXT,
  locality TEXT,
  lat REAL,
  lon REAL,
  beds INTEGER,
  bedrooms INTEGER,
  maxGuests INTEGER,
  parkingSpaces INTEGER,
  parkingKind TEXT,
  status TEXT,
  path TEXT NOT NULL,
  frontmatter TEXT NOT NULL
);
CREATE TABLE aliases (
  source TEXT NOT NULL,
  ref TEXT NOT NULL,
  place TEXT NOT NULL REFERENCES places(slug),
  url TEXT,
  PRIMARY KEY (source, ref)
);
CREATE TABLE observations (
  source TEXT NOT NULL,
  sourceRef TEXT NOT NULL,
  view TEXT NOT NULL,             -- search | detail | quote
  seenAt TEXT NOT NULL,           -- UTC, ...Z, sortable
  hash TEXT NOT NULL,
  name TEXT,
  lat REAL,
  lon REAL,
  beds INTEGER,
  bedrooms INTEGER,
  maxGuests INTEGER,
  fields TEXT NOT NULL,
  availability TEXT,
  prices TEXT,
  file TEXT NOT NULL,
  line INTEGER NOT NULL,
  PRIMARY KEY (file, line)
);
CREATE INDEX observations_ref ON observations (source, sourceRef, view, seenAt);
"""
    + views.SCHEMA
)


@dataclass
class BuildResult:
    path: Path
    problems: list[str] = field(default_factory=list)


def _place_row(root: Path, path: Path) -> tuple[tuple, list[dict[str, Any]]]:
    fm = read_frontmatter(path)
    if fm is None:
        raise RecordError("no frontmatter")
    slug = str(fm.get("slug") or path.stem)
    if not SLUG_RE.match(slug):
        raise RecordError(f"slug is not a slug: {slug!r}")
    parking = normalize_parking(fm.get("parking"))
    geo = geo_of(fm)
    address = fm.get("address") if isinstance(fm.get("address"), dict) else {}
    row = (
        slug,
        path.parent.parent.name,
        name_of(fm),
        first_present(fm, "locality") or address.get("locality"),
        geo[0] if geo else None,
        geo[1] if geo else None,
        int_or_none(fm.get("beds")),
        int_or_none(first_present(fm, "bedrooms", "numberOfRooms")),
        int_or_none(fm.get("maxGuests")),
        int_or_none(parking.get("spaces")) if parking else None,
        parking.get("kind") if parking else None,
        fm.get("status"),
        path.relative_to(root).as_posix(),
        canonical_json(fm),  # dates → ISO strings; NaN rejected
    )
    aliases = fm.get("aliases") or []
    if not isinstance(aliases, list):
        raise RecordError("aliases must be a list")
    return row, aliases


def _place_rows(root: Path, problems: list[str]) -> tuple[list[tuple], list[tuple]]:
    places: dict[str, tuple] = {}
    aliases: dict[tuple[str, str], tuple] = {}
    for path in sorted(root.glob("destinations/*/places/*.md")):
        rel = path.relative_to(root).as_posix()
        try:
            row, raw_aliases = _place_row(root, path)
        except (RecordError, UnicodeDecodeError, ValueError, TypeError) as exc:
            problems.append(f"skipped {rel}: {exc}")
            continue
        slug = row[0]
        if slug in places:
            problems.append(f"skipped {row[12]}: duplicate slug {slug} (first: {places[slug][12]})")
            continue
        places[slug] = row
        for alias in raw_aliases:
            if not isinstance(alias, dict) or not alias.get("source") or not alias.get("ref"):
                problems.append(f"{row[12]}: malformed alias ignored: {alias!r}")
                continue
            key = (str(alias["source"]), str(alias["ref"]))
            if key in aliases and aliases[key][2] != slug:
                problems.append(f"alias {key} claimed by {aliases[key][2]} and {slug}; kept first")
                continue
            aliases[key] = (*key, slug, alias.get("url"))
    return [places[k] for k in sorted(places)], [aliases[k] for k in sorted(aliases)]


def _json_or_none(value: Any) -> str | None:
    return None if value is None else canonical_json(value)


def iter_observations(
    root: Path, problems: list[str] | None = None, *, strict: bool = False
) -> Iterator[tuple[str, int, dict[str, Any]]]:
    """Yield `(relpath, line_no, obs_dict)` for every observation under `root`.

    The single source of truth for "read all observations": shared by the
    index build and by `trips diff`. A broken line is appended to `problems`
    (when the caller passes one) and skipped; with no `problems` list, bad
    lines are silently dropped (callers that want errors pass the list).
    Every yielded dict carries normalized `seenAt` (UTC Z), computed `hash`
    (when absent), and `view`.

    With `strict=True`, `iter_log`'s own problems (v1 lines, dangling stubs)
    raise RecordError straight through — per issue #21.
    """
    if problems is None:
        problems = []
    for path in sorted(root.glob("observations/*.jsonl")):
        rel = path.relative_to(root).as_posix()
        # iter_log decodes v2 back to today's shape and resolves `same_as`
        # stubs against earlier entries in the same file; a dangling stub is
        # a problem (fatal with --strict, per issue #21).
        for line_no, obs in iter_log(path, problems=problems, strict=strict):
            try:
                fields = obs["fields"]
                if not isinstance(fields, dict):
                    raise RecordError("fields is not an object")
                normalized = {
                    "source": str(obs["source"]),
                    "sourceRef": str(obs["sourceRef"]),
                    "view": view_of(obs),
                    "seenAt": normalize_seen_at(obs["seenAt"]),
                    "hash": obs.get("hash")
                    or content_hash(fields, obs.get("availability"), obs.get("prices")),
                    "fields": fields,
                    "availability": obs.get("availability"),
                    "prices": obs.get("prices"),
                }
                yield rel, line_no, normalized
            except (KeyError, RecordError, ValueError, TypeError) as exc:
                problems.append(f"{rel}:{line_no}: skipped ({exc})")


def _observation_rows(
    root: Path, problems: list[str], *, strict: bool = False
) -> list[tuple]:
    rows = []
    for rel, line_no, obs in iter_observations(root, problems, strict=strict):
        try:
            fields = obs["fields"]
            geo = geo_of(fields)
            rows.append(
                (
                    obs["source"],
                    obs["sourceRef"],
                    obs["view"],
                    obs["seenAt"],
                    obs["hash"],
                    name_of(fields),
                    geo[0] if geo else None,
                    geo[1] if geo else None,
                    int_or_none(fields.get("beds")),
                    int_or_none(fields.get("bedrooms")),
                    int_or_none(fields.get("maxGuests")),
                    canonical_json(fields),
                    _json_or_none(obs.get("availability")),
                    _json_or_none(obs.get("prices")),
                    rel,
                    line_no,
                )
            )
        except (KeyError, RecordError, ValueError, TypeError) as exc:
            problems.append(f"{rel}:{line_no}: skipped ({exc})")
    return rows


def _destination_boxes(root: Path, problems: list[str]) -> dict[str, tuple]:
    boxes = {}
    for readme in sorted(root.glob("destinations/*/README.md")):
        rel = readme.relative_to(root).as_posix()
        try:
            meta = read_frontmatter(readme) or {}
        except (RecordError, UnicodeDecodeError, ValueError, TypeError) as exc:
            problems.append(f"skipped {rel}: {exc}")
            continue
        bbox = meta.get("bbox")
        if bbox is None:
            continue
        try:
            s, w, n, e = (float(v) for v in bbox)
            if not (s < n and w < e):
                raise ValueError("south<north and west<east required")
        except (TypeError, ValueError) as exc:
            problems.append(f"{rel}: bbox ignored ({exc})")
            continue
        boxes[readme.parent.name] = (s, w, n, e)
    return boxes


def _view_rows(
    root: Path,
    places: list[tuple],
    aliases: list[tuple],
    observations: list[tuple],
    problems: list[str],
) -> dict[str, list[tuple]]:
    try:
        tags = seasons.load(root)
    except (RecordError, OSError, ValueError) as exc:
        problems.append(f"seasons.yml ignored, using defaults ({exc})")
        tags = seasons.load(None)
    place_dicts = [
        {"slug": row[0], "destination": row[1], "frontmatter": json.loads(row[13])}
        for row in places
    ]
    alias_map = {(a[0], a[1]): a[2] for a in aliases}
    obs_dicts = [
        {
            "source": r[0],
            "sourceRef": r[1],
            "view": r[2],
            "seenAt": r[3],
            "fields": json.loads(r[11]),
            "availability": json.loads(r[12]) if r[12] is not None else None,
            "prices": json.loads(r[13]) if r[13] is not None else None,
        }
        for r in observations
    ]
    return views.build(place_dicts, alias_map, obs_dicts, _destination_boxes(root, problems), tags)


def build(root: Path, strict: bool = False) -> BuildResult:
    """Rebuild root/.trips-index.sqlite atomically.

    Problems (unreadable files, bad lines) are collected and the offending
    record skipped; with strict=True they raise RecordError instead.
    """
    problems: list[str] = []
    places, aliases = _place_rows(root, problems)
    observations = _observation_rows(root, problems, strict=strict)
    derived = _view_rows(root, places, aliases, observations, problems)
    if strict and problems:
        raise RecordError("; ".join(problems))
    target = root / INDEX_NAME
    fd, tmp_name = tempfile.mkstemp(dir=root, prefix=".trips-index.", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        con = sqlite3.connect(tmp)
        try:
            con.executescript(SCHEMA)
            con.executemany(f"INSERT INTO places VALUES ({','.join('?' * 14)})", places)
            con.executemany("INSERT INTO aliases VALUES (?,?,?,?)", aliases)
            con.executemany(f"INSERT INTO observations VALUES ({','.join('?' * 16)})", observations)
            for table, rows in derived.items():
                if rows:
                    marks = ",".join("?" * len(rows[0]))
                    con.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)  # noqa: S608
            con.commit()
        finally:
            con.close()
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    for problem in problems:
        print(f"trips index: {problem}", file=sys.stderr)
    return BuildResult(target, problems)


def dump(path: Path) -> str:
    """SQL dump, for comparing two builds."""
    con = sqlite3.connect(path)
    try:
        return "\n".join(con.iterdump())
    finally:
        con.close()


def summary(path: Path) -> dict[str, int]:
    con = sqlite3.connect(path)
    try:
        return {
            t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]  # noqa: S608
            for t in (
                "places",
                "aliases",
                "observations",
                "listings",
                "effective",
                "conflicts",
                "prices",
                "availability",
            )
        }
    finally:
        con.close()
