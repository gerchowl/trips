"""Propose same-unit candidates. Never merges: a human confirms, then adds an alias."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass, field
from itertools import combinations
from pathlib import Path

from rapidfuzz import fuzz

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


def load_units(index_path: Path) -> list[Unit]:
    con = sqlite3.connect(index_path)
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
        latest = con.execute(
            """
            SELECT source, sourceRef, name, lat, lon, beds, bedrooms, maxGuests
            FROM observations o
            WHERE seenAt = (SELECT max(seenAt) FROM observations
                            WHERE source = o.source AND sourceRef = o.sourceRef)
            GROUP BY source, sourceRef
            ORDER BY source, sourceRef
            """
        )
        for source, ref, name, lat, lon, beds, bedrooms, guests in latest:
            if (source, ref) in aliased:
                continue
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


def score_pair(a: Unit, b: Unit, max_distance_m: float = DEFAULT_MAX_DISTANCE_M) -> Proposal | None:
    """Score two units; None when they are clearly not the same unit."""
    if a.kind == b.kind == "listing" and a.sources == b.sources:
        return None  # one channel rarely lists the same unit twice
    flags: list[str] = []

    distance = None
    geo_score = 0.0
    if a.geo and b.geo:
        distance = haversine_m(a.geo, b.geo)
        if distance > max_distance_m:
            return None
        geo_score = 1.0 - distance / max_distance_m
        flags.append(f"within-{max_distance_m:g}m")
    else:
        flags.append("no-geo")

    name_sim = None
    if a.name and b.name:
        name_sim = fuzz.token_set_ratio(a.name.lower(), b.name.lower()) / 100.0

    compared = matched = 0
    for key in COUNT_FIELDS:
        x, y = a.counts.get(key), b.counts.get(key)
        if x is None or y is None:
            continue
        compared += 1
        matched += x == y
    if compared and matched < compared:
        flags.append("count-mismatch")
    count_score = matched / compared if compared else 0.5  # unknown counts: neutral

    if distance is None and (name_sim or 0.0) < NAME_ONLY_MIN:
        return None

    score = 0.4 * geo_score + 0.3 * (name_sim or 0.0) + 0.3 * count_score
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
