"""Rebuild the SQLite index from place Markdown and observation logs.

The index is derived data: gitignored, rebuilt from scratch every time, in a
fixed order, so the same repo content always yields the same rows.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from .observations import read_log
from .records import canonical_json, fields_hash, geo_of, int_or_none, name_of, read_frontmatter

INDEX_NAME = ".trips-index.sqlite"

SCHEMA = """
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
  seenAt TEXT NOT NULL,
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
CREATE INDEX observations_ref ON observations (source, sourceRef, seenAt);
"""


def _warn(msg: str) -> None:
    print(f"trips index: {msg}", file=sys.stderr)


def _place_rows(root: Path) -> tuple[list[tuple], list[tuple]]:
    places: list[tuple] = []
    aliases: dict[tuple[str, str], tuple] = {}
    for path in sorted(root.glob("destinations/*/places/*.md")):
        fm = read_frontmatter(path)
        if fm is None:
            _warn(f"no frontmatter, skipped: {path.relative_to(root)}")
            continue
        slug = str(fm.get("slug") or path.stem)
        geo = geo_of(fm)
        address = fm.get("address") if isinstance(fm.get("address"), dict) else {}
        places.append(
            (
                slug,
                path.parent.parent.name,
                name_of(fm),
                fm.get("locality") or address.get("locality"),
                geo[0] if geo else None,
                geo[1] if geo else None,
                int_or_none(fm.get("beds")),
                int_or_none(fm.get("bedrooms") or fm.get("numberOfRooms")),
                int_or_none(fm.get("maxGuests")),
                fm.get("status"),
                path.relative_to(root).as_posix(),
                canonical_json(fm),
            )
        )
        for alias in fm.get("aliases") or []:
            if not isinstance(alias, dict) or not alias.get("source") or not alias.get("ref"):
                _warn(f"malformed alias in {slug}: {alias!r}")
                continue
            key = (str(alias["source"]), str(alias["ref"]))
            if key in aliases and aliases[key][2] != slug:
                _warn(f"alias {key} claimed by {aliases[key][2]} and {slug}; keeping first")
                continue
            aliases[key] = (*key, slug, alias.get("url"))
    seen: set[str] = set()
    for row in places:
        if row[0] in seen:
            raise ValueError(f"duplicate place slug: {row[0]}")
        seen.add(row[0])
    return places, [aliases[k] for k in sorted(aliases)]


def _json_or_none(value: Any) -> str | None:
    return None if value is None else canonical_json(value)


def _observation_rows(root: Path) -> list[tuple]:
    rows = []
    for path in sorted(root.glob("observations/*.jsonl")):
        rel = path.relative_to(root).as_posix()
        for line_no, obs in enumerate(read_log(path), start=1):
            fields = obs.get("fields") or {}
            geo = geo_of(fields)
            rows.append(
                (
                    obs["source"],
                    obs["sourceRef"],
                    obs["seenAt"],
                    obs.get("hash") or fields_hash(fields),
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
    return rows


def build(root: Path) -> Path:
    """Rebuild root/.trips-index.sqlite atomically; return its path."""
    places, aliases = _place_rows(root)
    observations = _observation_rows(root)
    target = root / INDEX_NAME
    tmp = target.with_suffix(".sqlite.tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    try:
        con.executescript(SCHEMA)
        con.executemany(f"INSERT INTO places VALUES ({','.join('?' * 12)})", places)
        con.executemany("INSERT INTO aliases VALUES (?,?,?,?)", aliases)
        con.executemany(f"INSERT INTO observations VALUES ({','.join('?' * 15)})", observations)
        con.commit()
    finally:
        con.close()
    os.replace(tmp, target)
    return target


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
            for t in ("places", "aliases", "observations")
        }
    finally:
        con.close()


__all__ = ["INDEX_NAME", "build", "dump", "summary"]
