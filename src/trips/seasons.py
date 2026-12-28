"""Season tags by ISO week, from `seasons.yml`.

Lookup order: `<root>/seasons.yml` (instance override), `<root>/.trips/seasons.yml`
(the generic layer linked by the flake), `$TRIPS_HOME/seasons.yml`, then the
built-in defaults below (kept equal to this repo's seasons.yml by a test).
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import yaml

from .records import RecordError

DEFAULT_TAGS: dict[str, dict[str, Any]] = {
    "christmas-newyear": {"weeks": [52, 1], "leadWeeks": 30},
    "february-sports": {"weeks": [6, 7, 8, 9], "leadWeeks": 20},
    "easter": {"weeks": "movable", "leadWeeks": 12},
    "winter-offpeak": {"leadWeeks": 6},
    "summer-peak": {"weeks": [29, 30, 31, 32], "leadWeeks": 16},
    "summer-offpeak": {"leadWeeks": 6},
    "autumn": {"leadWeeks": 4},
}

# Untagged weeks fall back by month.
_FALLBACK = (
    ({12, 1, 2, 3, 4}, "winter-offpeak"),
    ({5, 6, 7, 8, 9}, "summer-offpeak"),
    ({10, 11}, "autumn"),
)


def _candidates(root: Path | None) -> list[Path]:
    paths = []
    if root is not None:
        paths += [root / "seasons.yml", root / ".trips" / "seasons.yml"]
    home = os.environ.get("TRIPS_HOME")
    if home:
        paths.append(Path(home) / "seasons.yml")
    return paths


def load(root: Path | None = None) -> dict[str, dict[str, Any]]:
    for path in _candidates(root):
        if path.is_file():
            doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            tags = doc.get("tags")
            if not isinstance(tags, dict):
                raise RecordError(f"{path}: `tags:` must be a mapping")
            return {str(k): dict(v or {}) for k, v in tags.items()}
    return {k: dict(v) for k, v in DEFAULT_TAGS.items()}


def easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous Gregorian algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def iso_week(day: date) -> str:
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def tag_for(day: date, tags: dict[str, dict[str, Any]] | None = None) -> str:
    """Season tag of the ISO week containing `day`."""
    tags = DEFAULT_TAGS if tags is None else tags
    iso = day.isocalendar()
    for name, spec in tags.items():
        weeks = spec.get("weeks")
        if isinstance(weeks, list):
            listed = {int(w) for w in weeks}
            if iso.week in listed or (iso.week == 53 and 52 in listed):
                return name
    for name, spec in tags.items():
        if spec.get("weeks") == "movable":
            # Easter Sunday's ISO week and the next one (Easter Monday onwards).
            sunday = easter(day.year)
            if (iso.year, iso.week) in {
                tuple(sunday.isocalendar())[:2],
                tuple((sunday + timedelta(days=1)).isocalendar())[:2],
            }:
                return name
    for months, name in _FALLBACK:
        if day.month in months and name in tags:
            return name
    return "offpeak"
