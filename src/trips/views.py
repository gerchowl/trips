"""Derived views over observations and place files.

Four layers (issue #17):

- observations (JSONL)  history, per (source, sourceRef, view, seenAt)
- **listing**           current state of one listing on one channel, per (source, sourceRef)
- place (Markdown)      human-confirmed facts, overrides, aliases
- **effective**         what is displayed, per place slug or implicit `source:sourceRef`

Listing fold: within a view the newest observation wins field by field; across
views detail > search > quote. Effective fold: the place file (human) wins;
among machine values the best view, then the newest, wins. Disagreements are
kept in `conflicts`, never resolved silently.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from . import seasons
from .records import (
    RecordError,
    canonical_json,
    geo_of,
    haversine_m,
    int_or_none,
    name_of,
    normalize,
    normalize_parking,
)

VIEW_RANK = {"detail": 3, "search": 2, "quote": 1, "place": 9}
# Place frontmatter keys that are bookkeeping, not facts about the unit.
PLACE_META = {"slug", "aliases", "@type", "status", "lastScore", "owner"}
# Fields that legitimately differ per channel; never reported as conflicts.
CONFLICT_IGNORE = {"url", "name", "title", "technicalName", "address", "coordinates"}
GEO_CONFLICT_M = 50.0
DATED_KINDS = {"week", "cheapest", "quote", "period", "search-suggestion"}

SCHEMA = """
CREATE TABLE listing_fields (
  source TEXT NOT NULL,
  sourceRef TEXT NOT NULL,
  field TEXT NOT NULL,
  value TEXT NOT NULL,            -- canonical JSON
  view TEXT NOT NULL,
  seenAt TEXT NOT NULL,
  PRIMARY KEY (source, sourceRef, field)
);
CREATE TABLE listings (
  source TEXT NOT NULL,
  sourceRef TEXT NOT NULL,
  effective_id TEXT NOT NULL,
  lastSeen TEXT NOT NULL,
  views TEXT NOT NULL,            -- JSON list of views seen
  availability TEXT,              -- latest detail availability, JSON
  availabilitySeenAt TEXT,
  PRIMARY KEY (source, sourceRef)
);
CREATE TABLE effective (
  id TEXT PRIMARY KEY,            -- place slug, or source:sourceRef when implicit
  implicit INTEGER NOT NULL,
  place TEXT,
  destination TEXT,
  name TEXT,
  locality TEXT,
  lat REAL,
  lon REAL,
  beds INTEGER,
  bedrooms INTEGER,
  maxGuests INTEGER,
  numberOfRooms REAL,
  pets TEXT,
  hasParking INTEGER,
  status TEXT,
  score REAL,
  lastSeen TEXT
);
CREATE TABLE effective_fields (
  id TEXT NOT NULL,
  field TEXT NOT NULL,
  value TEXT NOT NULL,            -- canonical JSON
  origin TEXT NOT NULL,           -- place | listing
  fromSource TEXT,
  fromRef TEXT,
  fromView TEXT,
  seenAt TEXT,
  PRIMARY KEY (id, field)
);
CREATE TABLE conflicts (
  id TEXT NOT NULL,
  field TEXT NOT NULL,
  kind TEXT NOT NULL,             -- override (place file vs listing) | conflict (listings disagree)
  value TEXT NOT NULL,
  origin TEXT NOT NULL,
  fromSource TEXT,
  fromRef TEXT,
  fromView TEXT,
  seenAt TEXT,
  chosen INTEGER NOT NULL         -- override: place value; conflict: preferred listing value
);
CREATE TABLE prices (
  effective_id TEXT NOT NULL,
  source TEXT NOT NULL,
  sourceRef TEXT NOT NULL,
  kind TEXT NOT NULL,             -- week | cheapest | quote | period | lowest | ...
  checkin TEXT,                   -- NULL for undated "from" prices
  nights INTEGER,
  amount REAL NOT NULL,
  currency TEXT,
  basis TEXT,
  includes TEXT,
  seenAt TEXT NOT NULL,
  isoWeek TEXT,                   -- ISO week of checkin
  seasonTag TEXT,                 -- season tag of the checkin week
  seasonTags TEXT,                -- JSON list: every tag the stay's nights touch
  windowFrom TEXT,                -- availability window of the same lookup, if any
  windowTo TEXT
);
CREATE INDEX prices_curve ON prices (effective_id, checkin);
CREATE INDEX conflicts_id ON conflicts (id, field);
CREATE TABLE availability (
  effective_id TEXT NOT NULL,
  night TEXT NOT NULL,            -- ISO date, 1 row per observable night
  status TEXT NOT NULL,           -- blocked | free
  arrival INTEGER NOT NULL,       -- 1 if the availability lookup lists `night` as a start date
  seenAt TEXT NOT NULL,           -- the lookup this row came from
  source TEXT NOT NULL,
  sourceRef TEXT NOT NULL,
  windowFrom TEXT NOT NULL,
  windowTo TEXT NOT NULL,
  PRIMARY KEY (effective_id, night)
);
CREATE INDEX availability_night ON availability (night);
"""


@dataclass(frozen=True)
class Cell:
    value: Any  # normalized
    view: str
    seen_at: str
    source: str | None = None
    ref: str | None = None

    @property
    def rank(self) -> tuple[int, str]:
        return VIEW_RANK.get(self.view, 0), self.seen_at


@dataclass
class Listing:
    source: str
    ref: str
    by_view: dict[str, dict[str, Cell]] = field(default_factory=dict)
    # Latest detail availability (what the listings table shows); None until a
    # detail observation with an `availability` block is seen.
    availability: Cell | None = None
    # Every detail availability Cell we have observed for this listing, in
    # seenAt order. availability_rows picks the newest *informative* one
    # (see `_availability_degenerate`): without this, a later empty refresh
    # would silently shadow an earlier informative one.
    availability_history: list[Cell] = field(default_factory=list)
    last_seen: str = ""

    def merged(self) -> dict[str, Cell]:
        out: dict[str, Cell] = {}
        for cells in self.by_view.values():
            for name, cell in cells.items():
                if name not in out or cell.rank > out[name].rank:
                    out[name] = cell
        return out

    def candidates(self) -> list[tuple[str, Cell]]:
        """Every view's latest value per field (for conflict detection)."""
        return [(n, c) for cells in self.by_view.values() for n, c in cells.items()]


def flatten(fields: dict[str, Any]) -> dict[str, Any]:
    """Top-level fields; `extra` is flattened one level as `extra.<key>`."""
    out: dict[str, Any] = {}
    for key, value in fields.items():
        if key == "extra" and isinstance(value, dict):
            for sub, sub_value in value.items():
                out[f"extra.{sub}"] = sub_value
        elif key == "coordinates" and "geo" not in fields:
            geo = geo_of(fields)
            if geo is not None:
                out["geo"] = {"lat": geo[0], "lon": geo[1]}
        else:
            out[key] = value
    return out


def fold_listings(observations: list[dict[str, Any]]) -> dict[tuple[str, str], Listing]:
    """observations: dicts with source, sourceRef, view, seenAt (UTC Z), fields,
    availability — in log order. Sorted by seenAt here (stable for ties)."""
    listings: dict[tuple[str, str], Listing] = {}
    for obs in sorted(observations, key=lambda o: o["seenAt"]):
        key = (obs["source"], obs["sourceRef"])
        listing = listings.setdefault(key, Listing(*key))
        view, seen = obs["view"], obs["seenAt"]
        cells = listing.by_view.setdefault(view, {})
        for name, value in flatten(obs.get("fields") or {}).items():
            if value is None:
                continue
            cells[name] = Cell(normalize(value), view, seen, *key)
        if view == "detail" and obs.get("availability") is not None:
            cell = Cell(normalize(obs["availability"]), view, seen, *key)
            listing.availability = cell
            listing.availability_history.append(cell)
        listing.last_seen = max(listing.last_seen, seen)
    return listings


def _numeric(value: Any) -> Any:
    """'4' → 4, '5.5' → 5.5; anything else unchanged (recursively)."""
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return value
        if math.isfinite(number):
            return int(number) if number.is_integer() else number
        return value
    if isinstance(value, dict):
        return {k: _numeric(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_numeric(v) for v in value]
    return value


def _same(name: str, a: Any, b: Any) -> bool:
    if name == "geo" and isinstance(a, dict) and isinstance(b, dict):
        ga, gb = geo_of({"geo": a}), geo_of({"geo": b})
        if ga and gb:
            return haversine_m(ga, gb) <= GEO_CONFLICT_M
    return canonical_json(_numeric(a)) == canonical_json(_numeric(b))


def _ignored(name: str) -> bool:
    return name in CONFLICT_IGNORE or name.startswith("extra.")


@dataclass
class Effective:
    id: str
    implicit: bool
    place: str | None
    destination: str | None
    fields: dict[str, Cell]
    conflicts: list[tuple[str, str, Cell, bool]]  # (field, kind, cell, chosen)
    listings: list[Listing]
    status: str | None = None
    score: float | None = None

    @property
    def last_seen(self) -> str | None:
        seen = [li.last_seen for li in self.listings if li.last_seen]
        return max(seen) if seen else None

    def value(self, name: str) -> Any:
        cell = self.fields.get(name)
        return None if cell is None else cell.value


def fold_effective(
    eid: str,
    listings: list[Listing],
    human: dict[str, Any] | None = None,
    *,
    place: str | None = None,
    destination: str | None = None,
) -> Effective:
    """Fold aliased listings (and the place's human facts) into one record."""
    machine: dict[str, list[Cell]] = {}
    for listing in listings:
        for name, cell in listing.candidates():
            machine.setdefault(name, []).append(cell)
    human_cells = {
        name: Cell(normalize(value), "place", "")
        for name, value in flatten(human or {}).items()
        if name not in PLACE_META and value is not None
    }
    fields: dict[str, Cell] = {}
    conflicts: list[tuple[str, str, Cell, bool]] = []
    for name in sorted(set(machine) | set(human_cells)):
        cells = sorted(machine.get(name, []), key=lambda c: c.rank, reverse=True)
        best = cells[0] if cells else None
        chosen = human_cells.get(name) or best
        fields[name] = chosen
        if _ignored(name):
            continue
        # override: the place file says Y, a listing (its best view) says X
        if name in human_cells:
            mine = human_cells[name]
            portal: list[Cell] = []
            for listing in listings:
                cell = listing.merged().get(name)
                if cell is not None and not _same(name, cell.value, mine.value):
                    if not any(_same(name, cell.value, p.value) for p in portal):
                        portal.append(cell)
            if portal:
                conflicts.append((name, "override", mine, True))
                conflicts += [(name, "override", c, False) for c in portal]
        # conflict: listings disagree within one view (detail vs detail, search vs search);
        # search vs detail of one listing is expected and never a conflict
        for view in sorted({c.view for c in cells}):
            in_view = [c for c in cells if c.view == view]
            distinct: list[Cell] = []
            for cell in in_view:
                if not any(_same(name, cell.value, d.value) for d in distinct):
                    distinct.append(cell)
            if len(distinct) > 1:
                conflicts += [(name, "conflict", c, c is distinct[0]) for c in distinct]
    human = human or {}
    return Effective(
        id=eid,
        implicit=place is None,
        place=place,
        destination=destination,
        fields=fields,
        conflicts=conflicts,
        listings=listings,
        status=human.get("status") or ("implicit" if place is None else "candidate"),
        score=human.get("lastScore") if isinstance(human.get("lastScore"), int | float) else None,
    )


def _has_parking(value: Any) -> int | None:
    try:
        parking = normalize_parking(value)
    except RecordError:
        return None
    if parking is None:
        return None
    if parking.get("kind") == "none" or parking.get("spaces") == 0:
        return 0
    return 1


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def effective_row(e: Effective) -> tuple:
    flat = {name: cell.value for name, cell in e.fields.items()}
    geo = geo_of(flat)
    address = flat.get("address") if isinstance(flat.get("address"), dict) else {}
    locality = flat.get("locality") or address.get("locality")
    return (
        e.id,
        int(e.implicit),
        e.place,
        e.destination,
        name_of(flat),
        locality if isinstance(locality, str) else None,
        geo[0] if geo else None,
        geo[1] if geo else None,
        int_or_none(flat.get("beds")),
        int_or_none(flat.get("bedrooms")),
        int_or_none(flat.get("maxGuests")),
        _float_or_none(flat.get("numberOfRooms")),
        flat.get("pets") if isinstance(flat.get("pets"), str) else None,
        _has_parking(flat.get("parking")),
        e.status,
        e.score,
        e.last_seen,
    )


# ---------------------------------------------------------------- prices


def _as_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


def normalize_prices(prices: Any) -> list[dict[str, Any]]:
    """Price entries of one observation → flat rows.

    Accepted entry forms (documented in schemas/observation.md):
    - `{period: [checkin, checkout], amount, currency, basis, includes}` (quotes)
    - `{kind: week|cheapest, checkin, nights?, amount}` (season curve); currency,
      basis, includes and weekNights come from a `{kind: curve-note}` entry
    - undated `{kind: lowest, amount, ...}` ("from" prices) → checkin None
    Entries without a numeric amount are skipped.
    """
    if prices is None:
        return []
    entries = prices if isinstance(prices, list) else [prices]
    note = next((e for e in entries if isinstance(e, dict) and e.get("kind") == "curve-note"), {})
    out = []
    for e in entries:
        if not isinstance(e, dict) or e.get("kind") == "curve-note":
            continue
        amount = _float_or_none(e.get("amount"))
        if amount is None:
            continue
        kind = str(e.get("kind") or ("quote" if e.get("period") else "price"))
        checkin = nights = None
        period = e.get("period")
        if isinstance(period, list | tuple) and len(period) == 2:
            start, end = _as_date(period[0]), _as_date(period[1])
            if start and end and end > start:
                checkin, nights = start, (end - start).days
        elif e.get("checkin") is not None:
            checkin = _as_date(e.get("checkin"))
            nights = int_or_none(e.get("nights"))
            if nights is None and kind == "week":
                nights = int_or_none(note.get("weekNights")) or 7
            if checkin is None:
                continue
        includes = e.get("includes", note.get("includes"))
        out.append(
            {
                "kind": kind,
                "checkin": checkin,
                "nights": nights,
                "amount": amount,
                "currency": e.get("currency") or note.get("currency"),
                "basis": e.get("basis") or note.get("basis"),
                "includes": canonical_json(includes) if includes is not None else None,
            }
        )
    return out


def price_rows(eid: str, obs: dict[str, Any], tags: dict[str, dict[str, Any]]) -> list[tuple]:
    rows = []
    window = availability_window(obs.get("availability"))
    for p in normalize_prices(obs.get("prices")):
        checkin: date | None = p["checkin"]
        rows.append(
            (
                eid,
                obs["source"],
                obs["sourceRef"],
                p["kind"],
                checkin.isoformat() if checkin else None,
                p["nights"],
                p["amount"],
                p["currency"],
                p["basis"],
                p["includes"],
                obs["seenAt"],
                seasons.iso_week(checkin) if checkin else None,
                seasons.tag_for(checkin, tags) if checkin else None,
                json.dumps(stay_tags(checkin, p["nights"], tags)) if checkin else None,
                window[0],
                window[1],
            )
        )
    return rows


def stay_tags(checkin: date, nights: int | None, tags: dict[str, dict[str, Any]]) -> list[str]:
    """Season tags of every night of the stay, in order of first appearance."""
    out: list[str] = []
    for i in range(max(nights or 1, 1)):
        tag = seasons.tag_for(checkin + timedelta(days=i), tags)
        if tag not in out:
            out.append(tag)
    return out


def availability_window(availability: Any) -> tuple[str | None, str | None]:
    if isinstance(availability, dict):
        start, end = _as_date(availability.get("from")), _as_date(availability.get("to"))
        if start and end and end >= start:
            return start.isoformat(), end.isoformat()
    return None, None


def _availability_degenerate(av: Any) -> bool:
    """A detail lookup is uninformative when it declares a window but lists
    no blocked nights and no start dates: we skip it when picking the newest,
    so an earlier informative lookup is not shadowed by an empty refresh."""
    if not isinstance(av, dict):
        return True
    blocked = av.get("blocked")
    starts = av.get("starts")
    has_blocked = isinstance(blocked, list) and any(isinstance(b, str) for b in blocked)
    has_starts = isinstance(starts, list) and bool(starts)
    return not (has_blocked or has_starts)


def _is_arrival(entry: Any) -> bool:
    """True iff the start entry offers at least one bookable stay from that date.

    New shape: `{date, nights: [...]}` — arrival when `nights` is a non-empty
    list. Legacy shape (as produced by some adapters): `{date, bookableEnds:
    [...]}` — arrival when `bookableEnds` is a non-empty list. A bare string
    (just a date) is NOT an arrival by itself; it has to carry duration or
    end info."""
    if not isinstance(entry, dict):
        return False
    nights_ = entry.get("nights")
    if isinstance(nights_, list) and nights_:
        return True
    ends = entry.get("bookableEnds")
    return isinstance(ends, list) and bool(ends)


def availability_rows(eid: str, listings: list[Listing]) -> list[tuple]:
    """Night-by-night availability rows from the freshest `detail` observation.

    Rule for multi-listing effective records: the single newest `detail`
    lookup that carries an availability block wins; the other listings'
    availabilities are ignored for the matrix (documented in
    schemas/observation.md). A "degenerate" lookup (a window with no
    blocked nights and no start dates) is skipped in favour of an earlier
    informative one; if every candidate is degenerate, the newest still
    wins. Nights outside the window get no row (the reader shows them as
    unknown).
    """
    # Flatten every detail availability Cell across listings; pick the newest
    # informative one. If every candidate is degenerate, the newest wins.
    candidates: list[tuple[Listing, Cell]] = []
    for li in listings:
        for cell in li.availability_history or ([li.availability] if li.availability else []):
            candidates.append((li, cell))
    if not candidates:
        return []
    informative = [(li, c) for li, c in candidates if not _availability_degenerate(c.value)]
    pool = informative or candidates
    chosen_li, cell = max(pool, key=lambda t: (t[1].seen_at, t[0].source, t[0].ref))
    av = cell.value if isinstance(cell.value, dict) else {}
    start = _as_date(av.get("from"))
    end = _as_date(av.get("to"))
    if start is None or end is None or end < start:
        return []
    blocked: set[str] = set()
    for raw in av.get("blocked") or []:
        if isinstance(raw, str):
            blocked.add(raw)
    arrivals: set[str] = set()
    starts = av.get("starts")
    if isinstance(starts, list):
        for entry in starts:
            if not _is_arrival(entry):
                continue
            day = entry.get("date") if isinstance(entry, dict) else entry
            if isinstance(day, str):
                arrivals.add(day)
    seen = cell.seen_at
    rows = []
    from_iso, to_iso = start.isoformat(), end.isoformat()
    cursor = start
    while cursor <= end:
        iso = cursor.isoformat()
        rows.append(
            (
                eid,
                iso,
                "blocked" if iso in blocked else "free",
                1 if iso in arrivals else 0,
                seen,
                chosen_li.source,
                chosen_li.ref,
                from_iso,
                to_iso,
            )
        )
        cursor += timedelta(days=1)
    return rows


# ---------------------------------------------------------------- build


def destination_for(geo: tuple[float, float] | None, boxes: dict[str, tuple]) -> str | None:
    if geo is None:
        return None
    for name in sorted(boxes):
        s, w, n, e = boxes[name]
        if s <= geo[0] <= n and w <= geo[1] <= e:
            return name
    return None


def build(
    places: list[dict[str, Any]],
    aliases: dict[tuple[str, str], str],
    observations: list[dict[str, Any]],
    boxes: dict[str, tuple[float, float, float, float]],
    tags: dict[str, dict[str, Any]],
) -> dict[str, list[tuple]]:
    """places: [{slug, destination, frontmatter}]; aliases: (source, ref) → slug.
    Returns rows per table of SCHEMA, deterministically ordered."""
    listings = fold_listings(observations)
    by_place: dict[str, list[Listing]] = {p["slug"]: [] for p in places}
    implicit: list[Listing] = []
    for key in sorted(listings):
        slug = aliases.get(key)
        if slug in by_place:
            by_place[slug].append(listings[key])
        else:
            implicit.append(listings[key])

    effective: list[Effective] = []
    for p in sorted(places, key=lambda p: p["slug"]):
        effective.append(
            fold_effective(
                p["slug"],
                by_place[p["slug"]],
                p["frontmatter"],
                place=p["slug"],
                destination=p["destination"],
            )
        )
    for li in implicit:
        e = fold_effective(f"{li.source}:{li.ref}", [li])
        flat = {n: c.value for n, c in e.fields.items()}
        e.destination = destination_for(geo_of(flat), boxes)
        effective.append(e)

    eid_of = {(li.source, li.ref): e.id for e in effective for li in e.listings}
    rows: dict[str, list[tuple]] = {
        "listing_fields": [],
        "listings": [],
        "effective": [],
        "effective_fields": [],
        "conflicts": [],
        "prices": [],
        "availability": [],
    }
    for key in sorted(listings):
        li = listings[key]
        for name, cell in sorted(li.merged().items()):
            rows["listing_fields"].append(
                (li.source, li.ref, name, canonical_json(cell.value), cell.view, cell.seen_at)
            )
        avail = li.availability
        rows["listings"].append(
            (
                li.source,
                li.ref,
                eid_of[key],
                li.last_seen,
                json.dumps(sorted(li.by_view)),
                canonical_json(avail.value) if avail else None,
                avail.seen_at if avail else None,
            )
        )
    for e in sorted(effective, key=lambda e: e.id):
        rows["effective"].append(effective_row(e))
        for name, cell in sorted(e.fields.items()):
            origin = "place" if cell.view == "place" else "listing"
            rows["effective_fields"].append(
                (
                    e.id,
                    name,
                    canonical_json(cell.value),
                    origin,
                    cell.source,
                    cell.ref,
                    None if origin == "place" else cell.view,
                    cell.seen_at or None,
                )
            )
        for name, kind, cell, chosen in e.conflicts:
            origin = "place" if cell.view == "place" else "listing"
            rows["conflicts"].append(
                (
                    e.id,
                    name,
                    kind,
                    canonical_json(cell.value),
                    origin,
                    cell.source,
                    cell.ref,
                    None if origin == "place" else cell.view,
                    cell.seen_at or None,
                    int(chosen),
                )
            )
    for obs in sorted(observations, key=lambda o: (o["source"], o["sourceRef"], o["seenAt"])):
        eid = eid_of.get((obs["source"], obs["sourceRef"]))
        if eid is not None:
            rows["prices"] += price_rows(eid, obs, tags)
    rows["prices"].sort(key=lambda r: tuple("" if v is None else str(v) for v in r))
    for e in sorted(effective, key=lambda e: e.id):
        rows["availability"] += availability_rows(e.id, e.listings)
    rows["availability"].sort(key=lambda r: (r[0], r[1]))
    return rows


def week_bounds(iso: str) -> tuple[date, date]:
    """`2027-W07` → (Monday, Sunday)."""
    try:
        year, week = iso.split("-W")
        monday = date.fromisocalendar(int(year), int(week), 1)
    except ValueError as exc:
        raise RecordError(f"week must look like 2027-W07: {iso!r}") from exc
    return monday, monday + timedelta(days=6)
