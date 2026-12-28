"""Propose same-unit candidates. Never merges: a human confirms, then adds an alias."""

from __future__ import annotations

import math
import sqlite3
from dataclasses import asdict, dataclass, field
from itertools import combinations

from rapidfuzz import fuzz, utils

from .records import COUNT_FIELDS, haversine_m

DEFAULT_MAX_DISTANCE_M = 30.0
DEFAULT_MIN_SCORE = 0.6
NAME_ONLY_MIN = 0.85  # without geo, a proposal needs a near-identical name


@dataclass(frozen=True)
class Unit:
    """A place, or the latest observation of a channel listing not aliased to a place."""

    kind: str  # "place" | "listing"
    id: str  # place slug | "source:sourceRef"
    sources: frozenset[str]
    name: str | None
    geo: tuple[float, float] | None
    counts: dict[str, int | None] = field(hash=False)


@dataclass
class Proposal:
    a: str
    b: str
    score: float
    distance_m: float | None
    name_similarity: float | None
    flags: list[str]

    def as_dict(self) -> dict:
        return asdict(self)


def _geo(lat, lon):
    return (lat, lon) if lat is not None and lon is not None else None


def load_units(index_path) -> list[Unit]:
    """Units from an index (a Path, or the BuildResult of index.build)."""
    con = sqlite3.connect(getattr(index_path, "path", index_path))
    try:
        alias_sources: dict[str, set[str]] = {}
        aliased: set[tuple[str, str]] = set()
        for source, ref, place in con.execute("SELECT source, ref, place FROM aliases"):
            alias_sources.setdefault(place, set()).add(source)
            aliased.add((source, ref))
        units = [
            Unit(
                "place",
                slug,
                frozenset(alias_sources.get(slug, ())),
                name,
                _geo(lat, lon),
                {"beds": beds, "bedrooms": bedrooms, "maxGuests": guests},
            )
            for slug, name, lat, lon, beds, bedrooms, guests in con.execute(
                "SELECT slug, name, lat, lon, beds, bedrooms, maxGuests FROM places ORDER BY slug"
            )
        ]
        # Identity facts come from detail or search views (quotes carry prices,
        # not names/coordinates): per listing, prefer detail, then the latest.
        rows = con.execute(
            """
            SELECT source, sourceRef, view, seenAt, name, lat, lon, beds, bedrooms, maxGuests
            FROM observations WHERE view != 'quote'
            ORDER BY source, sourceRef, view = 'detail', seenAt
            """
        ).fetchall()
        best: dict[tuple[str, str], tuple] = {}
        for row in rows:
            best[(row[0], row[1])] = row  # ascending order: the last one wins
        for (source, ref), row in sorted(best.items()):
            if (source, ref) in aliased:
                continue
            _, _, _, _, name, lat, lon, beds, bedrooms, guests = row
            units.append(
                Unit(
                    "listing",
                    f"{source}:{ref}",
                    frozenset({source}),
                    name,
                    _geo(lat, lon),
                    {"beds": beds, "bedrooms": bedrooms, "maxGuests": guests},
                )
            )
        return units
    finally:
        con.close()


def name_similarity(a: str, b: str) -> float:
    """Token-order-insensitive ratio; a bare subset ("Chalet" vs "Chalet Edelweiss")
    scores low because the length difference counts."""
    return fuzz.token_sort_ratio(a, b, processor=utils.default_process) / 100.0


def _finite_geo(geo: tuple[float, float] | None) -> tuple[float, float] | None:
    if geo is None or not all(math.isfinite(v) for v in geo):
        return None
    return geo


def score_pair(a: Unit, b: Unit, max_distance_m: float = DEFAULT_MAX_DISTANCE_M) -> Proposal | None:
    """Score two units in [0, 1]; None when they are clearly not the same unit.

    With coordinates on both sides: 0.4 proximity + 0.3 name + 0.3 counts, and
    anything farther than max_distance_m is rejected. Without: 0.5 name +
    0.5 counts, and the names must be near-identical (>= NAME_ONLY_MIN).
    Counts that all disagree (>= 2 compared) reject the pair: two flats in
    one building share coordinates and often names.
    """
    if a.kind == b.kind == "listing" and a.sources == b.sources:
        return None  # one channel rarely lists the same unit twice
    flags: list[str] = []

    compared = matched = 0
    for key in COUNT_FIELDS:
        x, y = a.counts.get(key), b.counts.get(key)
        if x is None or y is None:
            continue
        compared += 1
        matched += x == y
    if compared >= 2 and matched == 0:
        return None
    if compared and matched < compared:
        flags.append("count-mismatch")
    count_score = matched / compared if compared else 0.5  # unknown counts: neutral

    name_sim = name_similarity(a.name, b.name) if a.name and b.name else None

    ga, gb = _finite_geo(a.geo), _finite_geo(b.geo)
    distance = None
    if ga and gb:
        distance = haversine_m(ga, gb)
        if distance > max_distance_m:
            return None
        flags.append(f"within-{max_distance_m:g}m")
        score = (
            0.4 * (1.0 - distance / max_distance_m) + 0.3 * (name_sim or 0.0) + 0.3 * count_score
        )
    else:
        if (name_sim or 0.0) < NAME_ONLY_MIN:
            return None
        flags.append("no-geo")
        score = 0.5 * name_sim + 0.5 * count_score

    return Proposal(
        a.id,
        b.id,
        round(score, 3),
        None if distance is None else round(distance, 1),
        None if name_sim is None else round(name_sim, 3),
        flags,
    )


def propose(
    units: list[Unit],
    max_distance_m: float = DEFAULT_MAX_DISTANCE_M,
    min_score: float = DEFAULT_MIN_SCORE,
) -> list[Proposal]:
    proposals = []
    for a, b in combinations(units, 2):
        p = score_pair(a, b, max_distance_m)
        if p is not None and p.score >= min_score:
            proposals.append(p)
    proposals.sort(key=lambda p: (-p.score, p.a, p.b))
    return proposals
