"""`trips diff --since <ISO date|last>`: what changed since a point in time.

Issue #23. Covers:

- new / removed listings (effective records);
- changed fields on an effective record;
- nights newly blocked or freed;
- week-price changes (per currency/basis);
- new / removed photos.

The "before" state is the effective index built from observations whose
`seenAt < since`; the "after" state is the full index. Both go through the
same fold (`views.build`), so a diff is driven by the same semantics as
`trips show` / `trips calendar`. This keeps the diff honest: anything you
can see in `trips show` is a thing that can diff.

Marker: a successful run of `trips diff` writes the current UTC date (one
ISO day) to `.trips-diff-last`. `--since last` reads that; the first run is
`--since <YYYY-MM-DD>`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import index, seasons, views
from .observations import iter_log, view_of
from .records import (
    RecordError,
    canonical_json,
    content_hash,
    normalize_seen_at,
    read_frontmatter,
)

LAST_MARKER = ".trips-diff-last"
# Fields that always churn / are channel-specific; not reported as changes.
DIFF_FIELD_IGNORE = {"url", "technicalName"}


# ---------------------------------------------------------------- data


@dataclass
class EffectiveState:
    """Effective rows keyed by id; one snapshot in time."""

    effective: dict[str, dict[str, Any]] = field(default_factory=dict)
    fields: dict[tuple[str, str], Any] = field(default_factory=dict)  # (id, field) → value
    field_meta: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    availability: dict[tuple[str, str], str] = field(default_factory=dict)  # (id, night) → status
    prices_week: dict[tuple[str, str, str, str], dict[str, Any]] = field(default_factory=dict)
    # key: (effective_id, isoWeek, currency, basis) → best offered 7-night row
    images: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # id → images list


def _state_from_observations(root: Path, observations: list[dict[str, Any]]) -> EffectiveState:
    """Replay the public fold against a subset of observations, in the same
    order as `trips index` would, but in-memory (no SQLite round-trip)."""
    problems: list[str] = []
    places, aliases = index._place_rows(root, problems)  # noqa: SLF001
    tags = seasons.load(root) if (root / "seasons.yml").exists() else seasons.load(None)
    place_dicts = [
        {"slug": r[0], "destination": r[1], "frontmatter": json.loads(r[13])} for r in places
    ]
    alias_map = {(a[0], a[1]): a[2] for a in aliases}
    boxes: dict[str, tuple[float, float, float, float]] = {}
    for readme in sorted(root.glob("destinations/*/README.md")):
        try:
            fm = read_frontmatter(readme) or {}
        except RecordError:
            continue
        bbox = fm.get("bbox")
        if not bbox:
            continue
        try:
            s, w, n, e = (float(v) for v in bbox)
            if s < n and w < e:
                boxes[readme.parent.name] = (s, w, n, e)
        except (TypeError, ValueError):
            continue
    rows = views.build(place_dicts, alias_map, observations, boxes, tags)
    state = EffectiveState()
    for r in rows["effective"]:
        state.effective[r[0]] = {
            "id": r[0],
            "implicit": r[1],
            "place": r[2],
            "destination": r[3],
            "name": r[4],
            "locality": r[5],
            "lat": r[6],
            "lon": r[7],
            "beds": r[8],
            "bedrooms": r[9],
            "maxGuests": r[10],
            "numberOfRooms": r[11],
            "pets": r[12],
            "hasParking": r[13],
            "status": r[14],
            "score": r[15],
            "lastSeen": r[16],
        }
    for r in rows["effective_fields"]:
        eid, name, value, origin, from_src, from_ref, from_view, seen_at = r
        state.fields[(eid, name)] = json.loads(value)
        state.field_meta[(eid, name)] = {
            "origin": origin,
            "fromSource": from_src,
            "fromRef": from_ref,
            "fromView": from_view,
            "seenAt": seen_at,
        }
    for r in rows["availability"]:
        eid, night, status, _arrival, _seen, _src, _ref, _wf, _wt = r
        state.availability[(eid, night)] = status
    # Build a per-week price snapshot: cheapest 7-night per (eid, week, cur, basis).
    # Two folds: first keep the **newest** amount per
    # (source, sourceRef, kind, checkin, nights) — the current price on that
    # channel for that stay. Then pick the cheapest across channels per
    # (eid, isoWeek, currency, basis). Matches `current_prices` semantics
    # for the diff's "week price" view.
    current_per_channel: dict[tuple, tuple[str, float, str | None, str | None, str, str]] = {}
    for r in rows["prices"]:
        eid, src, ref, kind, checkin, nights, amount, currency, basis = r[0:9]
        _includes, seen_at, iso_week = r[9], r[10], r[11]
        if nights != 7 or iso_week is None or kind == "cheapest":
            continue
        key = (eid, src, ref, kind, checkin, nights)
        prev = current_per_channel.get(key)
        if prev is None or seen_at > prev[0]:
            current_per_channel[key] = (seen_at, amount, currency, basis, iso_week, checkin)
    for pkey, v in current_per_channel.items():
        eid, _src, _ref, kind = pkey[0], pkey[1], pkey[2], pkey[3]
        _seen_at, amount, currency, basis, iso_week, checkin = v
        wkey = (eid, iso_week, currency, basis)
        prev = state.prices_week.get(wkey)
        if prev is None or amount < prev["amount"]:
            state.prices_week[wkey] = {
                "amount": amount,
                "currency": currency,
                "basis": basis,
                "checkin": checkin,
                "kind": kind,
                "isoWeek": iso_week,
            }
    # Extract images from the fields map (post-fold).
    for (eid, name), value in state.fields.items():
        if name == "images" and isinstance(value, list):
            state.images[eid] = value
    return state


# ---------------------------------------------------------------- comparison


@dataclass
class Change:
    kind: str
    id: str
    detail: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "id": self.id, **self.detail}


def _image_id_set(images: list[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for img in images:
        if isinstance(img, dict) and isinstance(img.get("id"), str):
            out.add(img["id"])
    return out


def compute_changes(before: EffectiveState, after: EffectiveState) -> list[Change]:
    before_ids = set(before.effective)
    after_ids = set(after.effective)
    out: list[Change] = []

    for eid in sorted(after_ids - before_ids):
        row = after.effective[eid]
        out.append(
            Change(
                kind="listing-added",
                id=eid,
                detail={"name": row.get("name"), "locality": row.get("locality")},
            )
        )
    for eid in sorted(before_ids - after_ids):
        row = before.effective[eid]
        out.append(
            Change(
                kind="listing-removed",
                id=eid,
                detail={"name": row.get("name"), "locality": row.get("locality")},
            )
        )

    # Field changes on records present in both.
    common = sorted(before_ids & after_ids)
    for eid in common:
        bf = {k[1]: v for k, v in before.fields.items() if k[0] == eid}
        af = {k[1]: v for k, v in after.fields.items() if k[0] == eid}
        names = (set(bf) | set(af)) - DIFF_FIELD_IGNORE
        for name in sorted(names):
            if name == "images":
                before_ids_img = _image_id_set(bf.get("images", []) or [])
                after_ids_img = _image_id_set(af.get("images", []) or [])
                added = sorted(after_ids_img - before_ids_img)
                removed = sorted(before_ids_img - after_ids_img)
                if added or removed:
                    out.append(
                        Change(
                            kind="images-changed",
                            id=eid,
                            detail={"added": added, "removed": removed},
                        )
                    )
                continue
            b_val = bf.get(name)
            a_val = af.get(name)
            if canonical_json(b_val) != canonical_json(a_val):
                meta_after = after.field_meta.get((eid, name), {})
                out.append(
                    Change(
                        kind="field-changed",
                        id=eid,
                        detail={
                            "field": name,
                            "before": b_val,
                            "after": a_val,
                            "origin": meta_after.get("origin"),
                            "fromSource": meta_after.get("fromSource"),
                            "fromRef": meta_after.get("fromRef"),
                            "seenAt": meta_after.get("seenAt"),
                        },
                    )
                )

    # Availability changes: nights that flipped status (free ↔ blocked).
    # Keyed by (id, night); only report nights known in both states.
    nights_by_id: dict[str, list[tuple[str, str, str]]] = {}
    for (eid, night), new_status in after.availability.items():
        old_status = before.availability.get((eid, night))
        if old_status and old_status != new_status:
            nights_by_id.setdefault(eid, []).append((night, old_status, new_status))
    for eid in sorted(nights_by_id):
        entries = sorted(nights_by_id[eid])
        newly_blocked = [n for n, o, nn in entries if nn == "blocked"]
        newly_free = [n for n, o, nn in entries if nn == "free"]
        if newly_blocked:
            out.append(
                Change(
                    kind="nights-blocked",
                    id=eid,
                    detail={"nights": newly_blocked, "count": len(newly_blocked)},
                )
            )
        if newly_free:
            out.append(
                Change(
                    kind="nights-freed",
                    id=eid,
                    detail={"nights": newly_free, "count": len(newly_free)},
                )
            )

    # Week price changes: cheapest 7-night per (currency, basis, week) differs.
    for key in sorted(set(before.prices_week) | set(after.prices_week)):
        eid, iso_week, currency, basis = key
        b = before.prices_week.get(key)
        a = after.prices_week.get(key)
        if b is None and a is not None:
            out.append(
                Change(
                    kind="price-added",
                    id=eid,
                    detail={
                        "isoWeek": iso_week,
                        "currency": currency,
                        "basis": basis,
                        "amount": a["amount"],
                        "checkin": a["checkin"],
                    },
                )
            )
        elif a is None and b is not None:
            out.append(
                Change(
                    kind="price-removed",
                    id=eid,
                    detail={
                        "isoWeek": iso_week,
                        "currency": currency,
                        "basis": basis,
                        "amount": b["amount"],
                    },
                )
            )
        elif a is not None and b is not None and a["amount"] != b["amount"]:
            out.append(
                Change(
                    kind="price-changed",
                    id=eid,
                    detail={
                        "isoWeek": iso_week,
                        "currency": currency,
                        "basis": basis,
                        "before": b["amount"],
                        "after": a["amount"],
                        "delta": a["amount"] - b["amount"],
                    },
                )
            )
    out.sort(key=lambda c: (c.id, c.kind, canonical_json(c.detail)))
    return out


# ---------------------------------------------------------------- entry


def _parse_since(value: str, root: Path) -> datetime:
    """`last` reads the marker file; else parse as YYYY-MM-DD (start of day UTC)."""
    if value == "last":
        marker = root / LAST_MARKER
        if not marker.exists():
            raise RecordError(
                "--since last: no previous run marker (.trips-diff-last) — "
                "pass --since <YYYY-MM-DD> for the first run"
            )
        value = marker.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise RecordError(f"--since: expected YYYY-MM-DD or `last`: {value!r}")
    return datetime.fromisoformat(value + "T00:00:00+00:00")


def _read_observations(root: Path) -> list[dict[str, Any]]:
    """All observations, validated to the same level as `trips index`."""
    out: list[dict[str, Any]] = []
    problems: list[str] = []
    for path in sorted(root.glob("observations/*.jsonl")):
        for _line_no, obs in iter_log(path, problems=problems):
            try:
                fields = obs.get("fields")
                if not isinstance(fields, dict):
                    continue
                out.append(
                    {
                        "source": str(obs["source"]),
                        "sourceRef": str(obs["sourceRef"]),
                        "view": view_of(obs),
                        "seenAt": normalize_seen_at(obs["seenAt"]),
                        "fields": fields,
                        "availability": obs.get("availability"),
                        "prices": obs.get("prices"),
                        "hash": obs.get("hash")
                        or content_hash(fields, obs.get("availability"), obs.get("prices")),
                    }
                )
            except (KeyError, RecordError, ValueError, TypeError):
                continue
    return out


def _write_marker(root: Path) -> None:
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    (root / LAST_MARKER).write_text(today + "\n", encoding="utf-8")


def _format_text(changes: list[Change], since: datetime) -> str:
    lines = [f"since {since.date().isoformat()}  ({len(changes)} change(s))"]
    by_id: dict[str, list[Change]] = {}
    for c in changes:
        by_id.setdefault(c.id, []).append(c)
    for eid in sorted(by_id):
        lines.append("")
        lines.append(f"{eid}")
        for c in by_id[eid]:
            d = c.detail
            if c.kind == "listing-added":
                name = d.get("name") or "-"
                loc = d.get("locality") or "-"
                lines.append(f"  + listing added — {name}, {loc}")
            elif c.kind == "listing-removed":
                name = d.get("name") or "-"
                loc = d.get("locality") or "-"
                lines.append(f"  - listing removed — {name}, {loc}")
            elif c.kind == "field-changed":
                before = _oneline(d.get("before"))
                after = _oneline(d.get("after"))
                lines.append(f"  ~ {d['field']}: {before} → {after}")
            elif c.kind == "nights-blocked":
                lines.append(f"  x {d['count']} night(s) newly blocked (first: {d['nights'][0]})")
            elif c.kind == "nights-freed":
                lines.append(f"  o {d['count']} night(s) newly free (first: {d['nights'][0]})")
            elif c.kind == "price-added":
                lines.append(
                    f"  $ price added {d['isoWeek']} ({d['currency']},{d['basis']}): "
                    f"{d['amount']:.0f}"
                )
            elif c.kind == "price-removed":
                lines.append(
                    f"  $ price removed {d['isoWeek']} ({d['currency']},{d['basis']}): "
                    f"{d['amount']:.0f}"
                )
            elif c.kind == "price-changed":
                sign = "+" if d["delta"] > 0 else ""
                lines.append(
                    f"  $ price {d['isoWeek']} ({d['currency']},{d['basis']}): "
                    f"{d['before']:.0f} → {d['after']:.0f} ({sign}{d['delta']:.0f})"
                )
            elif c.kind == "images-changed":
                added = len(d.get("added") or [])
                removed = len(d.get("removed") or [])
                lines.append(f"  * images: +{added} new, -{removed} removed")
    lines.append("")
    return "\n".join(lines)


def _oneline(value: Any, width: int = 48) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = text.replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def _cmd_diff(args: argparse.Namespace) -> int:
    root: Path = args.root
    try:
        since = _parse_since(args.since, root)
    except RecordError as exc:
        print(f"trips diff: {exc}", file=sys.stderr)
        return 1
    all_obs = _read_observations(root)
    since_iso = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    before_obs = [o for o in all_obs if o["seenAt"] < since_iso]
    before = _state_from_observations(root, before_obs)
    after = _state_from_observations(root, all_obs)
    changes = compute_changes(before, after)
    if args.json:
        json.dump([c.as_dict() for c in changes], sys.stdout, indent=2, ensure_ascii=False)
        print()
    else:
        print(_format_text(changes, since))
    if args.mark:
        _write_marker(root)
    return 0


def register(sub) -> None:
    p = sub.add_parser(
        "diff",
        help="what changed since <date|last>: listings, fields, availability, prices, photos",
    )
    p.add_argument(
        "--since",
        required=True,
        metavar="DATE|last",
        help="YYYY-MM-DD (UTC start of day) or `last` for the previous --mark marker",
    )
    p.add_argument("--json", action="store_true")
    p.add_argument(
        "--mark",
        action="store_true",
        help="after a successful run, write today's date to .trips-diff-last",
    )
    p.set_defaults(func=_cmd_diff)
