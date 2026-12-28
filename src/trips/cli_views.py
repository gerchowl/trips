"""`trips show` and `trips list`: the effective view (issue #17)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import Any

from . import index, views
from . import walk as walk_mod
from .records import RecordError

CURVE_KINDS = ("week", "cheapest")
WEEK_KINDS = ("week", "quote", "period", "search-suggestion")


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


# ---------------------------------------------------------------- prices


def current_prices(con: sqlite3.Connection, eid: str) -> list[dict[str, Any]]:
    """Dated prices of the latest snapshot, with the previous snapshot's amount.

    Season-curve rows (week/cheapest) form one snapshot per listing lookup: only
    the newest lookup counts as current (a week missing from it is no longer
    offered). Quotes and period prices are current per (checkin, nights).
    """
    rows = [
        dict(r)
        for r in con.execute(
            "SELECT * FROM prices WHERE effective_id=? AND checkin IS NOT NULL "
            "ORDER BY source, sourceRef, kind, checkin, nights, seenAt",
            (eid,),
        )
    ]
    snapshots: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        if r["kind"] in CURVE_KINDS:
            seen = snapshots.setdefault((r["source"], r["sourceRef"]), [])
            if r["seenAt"] not in seen:
                seen.append(r["seenAt"])
    for seen in snapshots.values():
        seen.sort(reverse=True)
    by_key: dict[tuple, list[dict[str, Any]]] = {}
    for r in rows:
        key = (r["source"], r["sourceRef"], r["kind"], r["checkin"], r["nights"])
        by_key.setdefault(key, []).append(r)
    out = []
    for history in by_key.values():
        history.sort(key=lambda r: r["seenAt"], reverse=True)
        latest = history[0]
        if latest["kind"] in CURVE_KINDS:
            snaps = snapshots[(latest["source"], latest["sourceRef"])]
            if latest["seenAt"] != snaps[0]:
                continue  # not in the newest lookup any more
            before = snaps[1] if len(snaps) > 1 else None
            previous = next((h for h in history[1:] if h["seenAt"] == before), None)
        else:
            previous = history[1] if len(history) > 1 else None
        out.append(
            {
                **{k: latest[k] for k in latest if k not in ("effective_id",)},
                "previousAmount": previous["amount"] if previous else None,
                "previousSeenAt": previous["seenAt"] if previous else None,
                "change": (latest["amount"] - previous["amount"]) if previous else None,
            }
        )
    out.sort(key=lambda r: (r["checkin"], r["nights"] or 0, r["kind"], r["source"]))
    return out


def week_price(prices: list[dict[str, Any]], iso: str) -> dict[str, Any] | None:
    """Cheapest current 7-night price whose check-in falls in ISO week `iso`."""
    monday, sunday = views.week_bounds(iso)
    hits = [
        p
        for p in prices
        if p["kind"] in WEEK_KINDS
        and p["nights"] == 7
        and monday.isoformat() <= p["checkin"] <= sunday.isoformat()
    ]
    return min(hits, key=lambda p: p["amount"]) if hits else None


def weekly_curve(prices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per ISO week of check-in: the cheapest current 7-night stay."""
    weeks: dict[str, dict[str, Any]] = {}
    for p in prices:
        if p["nights"] != 7 or p["isoWeek"] is None:
            continue
        w = weeks.get(p["isoWeek"])
        if w is None:
            weeks[p["isoWeek"]] = {**p, "starts": 1}
        else:
            w["starts"] += 1
            if p["amount"] < w["amount"]:
                weeks[p["isoWeek"]] = {**p, "starts": w["starts"]}
    return [weeks[k] for k in sorted(weeks)]


def price_from(con: sqlite3.Connection, eid: str, prices: list[dict[str, Any]]) -> dict | None:
    """Cheapest current upcoming 7-night price, else the newest undated "from" price."""
    today = date.today().isoformat()
    weeks = [p for p in prices if p["nights"] == 7 and p["checkin"] >= today]
    if weeks:
        return min(weeks, key=lambda p: p["amount"])
    row = con.execute(
        "SELECT kind, amount, currency, basis, seenAt FROM prices "
        "WHERE effective_id=? AND checkin IS NULL ORDER BY seenAt DESC LIMIT 1",
        (eid,),
    ).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------- walks


class Walks:
    """walks.yml summaries per destination, loaded lazily."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._cache: dict[str, dict[str, dict[str, Any]]] = {}

    def summary(self, destination: str | None, eid: str) -> dict[str, Any] | None:
        if not destination:
            return None
        if destination not in self._cache:
            dest = self.root / "destinations" / destination
            try:
                self._cache[destination] = walk_mod.load_summary(dest)
            except (OSError, ValueError, AttributeError):
                self._cache[destination] = {}
        return self._cache[destination].get(eid)

    def available(self, destination: str | None) -> bool:
        if not destination:
            return False
        return (self.root / "destinations" / destination / "pois" / walk_mod.WALKS_FILE).exists()


# ---------------------------------------------------------------- show


def show_data(con: sqlite3.Connection, eid: str, walks: Walks) -> dict[str, Any]:
    row = con.execute("SELECT * FROM effective WHERE id=?", (eid,)).fetchone()
    if row is None:
        raise RecordError(f"no effective record {eid!r} (see `trips list`)")
    record = dict(row)
    fields = [
        {**dict(r), "value": json.loads(r["value"])}
        for r in con.execute("SELECT * FROM effective_fields WHERE id=? ORDER BY field", (eid,))
    ]
    conflicts: dict[str, list[dict[str, Any]]] = {}
    for r in con.execute(
        "SELECT * FROM conflicts WHERE id=? ORDER BY field, chosen DESC, seenAt DESC", (eid,)
    ):
        conflicts.setdefault(r["field"], []).append({**dict(r), "value": json.loads(r["value"])})
    listings = []
    for r in con.execute(
        "SELECT * FROM listings WHERE effective_id=? ORDER BY source, sourceRef", (eid,)
    ):
        avail = json.loads(r["availability"]) if r["availability"] else None
        listings.append(
            {
                "source": r["source"],
                "sourceRef": r["sourceRef"],
                "views": json.loads(r["views"]),
                "lastSeen": r["lastSeen"],
                "availability": _availability_summary(avail, r["availabilitySeenAt"]),
            }
        )
    aliases = [
        dict(r) for r in con.execute("SELECT source, ref, url FROM aliases WHERE place=?", (eid,))
    ]
    prices = current_prices(con, eid)
    return {
        "effective": record,
        "fields": fields,
        "conflicts": conflicts,
        "aliases": aliases,
        "listings": listings,
        "prices": prices,
        "walk": walks.summary(record["destination"], eid),
    }


def _availability_summary(avail: Any, seen: str | None) -> dict[str, Any] | None:
    if not isinstance(avail, dict):
        return None
    starts = avail.get("starts")
    blocked = avail.get("blocked")
    return {
        "from": avail.get("from"),
        "to": avail.get("to"),
        "startDates": len(starts) if isinstance(starts, list | dict) else None,
        "blockedNights": len(blocked) if isinstance(blocked, list) else None,
        "seenAt": seen,
    }


def _fmt_change(value: float | None) -> str:
    return "" if value in (None, 0) else f"{value:+,.0f}".replace(",", "'")


def _fmt_value(value: Any, width: int = 48) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= width else text[: width - 1] + "…"


def _fmt_amount(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:,.0f}".replace(",", "'")


def print_show(data: dict[str, Any], all_fields: bool, all_prices: bool, out=None) -> None:
    out = out or sys.stdout
    e = data["effective"]
    kind = "implicit — no place file yet" if e["implicit"] else f"place {e['place']}"
    print(f"{e['id']}  ({kind})", file=out)
    print(
        f"  {e['name'] or '-'} — {e['locality'] or '-'}   destination: {e['destination'] or '-'}"
        f"   last seen: {e['lastSeen'] or '-'}",
        file=out,
    )
    print("\nfields", file=out)
    for f in data["fields"]:
        if not all_fields and f["field"].startswith("extra."):
            continue
        origin = (
            "place file"
            if f["origin"] == "place"
            else f"{f['fromSource']} {f['fromView']} {f['seenAt']}"
        )
        mark = "  !" if f["field"] in data["conflicts"] else ""
        print(f"  {f['field']:<16} {_fmt_value(f['value']):<48}  {origin}{mark}", file=out)
    if data["conflicts"]:
        print("\nconflicts (! above; the chosen value is listed first)", file=out)
        for name, values in data["conflicts"].items():
            for v in values:
                origin = (
                    "place file"
                    if v["origin"] == "place"
                    else f"{v['fromSource']}:{v['fromRef']} {v['fromView']} {v['seenAt']}"
                )
                chosen = "*" if v["chosen"] else " "
                print(f"  {chosen} {name:<14} {_fmt_value(v['value'], 36):<36}  {origin}", file=out)
    print("\nlistings", file=out)
    for li in data["listings"]:
        print(
            f"  {li['source']}:{li['sourceRef']}  views {','.join(li['views'])}"
            f"  last seen {li['lastSeen']}",
            file=out,
        )
        a = li["availability"]
        if a:
            print(
                f"    availability {a['from']}..{a['to']}: {a['startDates']} start dates, "
                f"{a['blockedNights']} blocked nights (seen {a['seenAt']})",
                file=out,
            )
    for alias in data["aliases"]:
        print(f"  alias {alias['source']}:{alias['ref']}", file=out)
    prices = data["prices"]
    if prices:
        p0 = prices[0]
        print(f"\nprice curve ({p0['currency'] or '?'}, basis {p0['basis'] or '?'})", file=out)
        if all_prices:
            print(
                f"  {'week':<9} {'season':<18} {'checkin':<11} {'nights':>6} {'amount':>8} "
                f"{'change':>7}  kind",
                file=out,
            )
            for p in prices:
                print(
                    f"  {p['isoWeek']:<9} {p['seasonTag']:<18} {p['checkin']:<11} "
                    f"{p['nights'] or '':>6} {_fmt_amount(p['amount']):>8} "
                    f"{_fmt_change(p['change']):>7}  {p['kind']}",
                    file=out,
                )
        else:
            weeks = weekly_curve(prices)
            print(
                "  cheapest 7-night stay per ISO week of check-in; --all-prices for every row",
                file=out,
            )
            print(
                f"  {'week':<9} {'season':<18} {'cheapest':<11} {'starts':>6} {'amount':>8} "
                f"{'change':>7}",
                file=out,
            )
            for w in weeks:
                print(
                    f"  {w['isoWeek']:<9} {w['seasonTag']:<18} {w['checkin']:<11} "
                    f"{w['starts']:>6} {_fmt_amount(w['amount']):>8} "
                    f"{_fmt_change(w['change']):>7}",
                    file=out,
                )
    else:
        print("\nprice curve: none recorded", file=out)
    w = data["walk"]
    if w and w.get("toLift"):
        t = w["toLift"]
        print(f"\nto lift: {t.get('minutes')} min via {t.get('via')} ({t.get('to')})", file=out)


# ---------------------------------------------------------------- list


def list_data(
    con: sqlite3.Connection, args: argparse.Namespace, walks: Walks
) -> tuple[list[dict[str, Any]], list[str]]:
    where, params = [], []
    if args.destination:
        where.append("destination = ?")
        params.append(args.destination)
    if args.locality:
        where.append("lower(locality) = lower(?)")
        params.append(args.locality)
    minimums = (("min_beds", "beds"), ("min_bedrooms", "bedrooms"), ("min_guests", "maxGuests"))
    for opt, col in minimums:
        value = getattr(args, opt)
        if value is not None:
            where.append(f"{col} >= ?")
            params.append(value)
    if args.pets:
        where.append("pets = ?")
        params.append(args.pets)
    if args.parking:
        where.append("hasParking = 1")
    if args.implicit is not None:
        where.append("implicit = ?")
        params.append(int(args.implicit))
    sql = "SELECT * FROM effective" + (" WHERE " + " AND ".join(where) if where else "")
    notes: list[str] = []
    rows = []
    no_walks: set[str] = set()
    for r in con.execute(sql + " ORDER BY id", params):
        rec = dict(r)
        prices = current_prices(con, rec["id"])
        if args.week:
            hit = week_price(prices, args.week)
            if hit is None:
                continue
            rec["price"] = hit
        else:
            rec["price"] = price_from(con, rec["id"], prices)
        if args.max_price is not None and (
            rec["price"] is None or rec["price"]["amount"] > args.max_price
        ):
            continue
        summary = walks.summary(rec["destination"], rec["id"])
        rec["toLift"] = (summary or {}).get("toLift")
        if args.max_to_lift is not None:
            if not walks.available(rec["destination"]):
                no_walks.add(rec["destination"] or "(no destination)")
            elif rec["toLift"] is None or rec["toLift"].get("minutes", 1e9) > args.max_to_lift:
                continue
        rows.append(rec)
    if no_walks:
        notes.append(
            "--max-to-lift skipped for "
            + ", ".join(sorted(no_walks))
            + ": no walks.yml (run `trips walk`)"
        )
    key = {
        "price": lambda r: (r["price"] is None, (r["price"] or {}).get("amount") or 0, r["id"]),
        "toLift": lambda r: (r["toLift"] is None, (r["toLift"] or {}).get("minutes") or 0, r["id"]),
        "score": lambda r: (r["score"] is None, -(r["score"] or 0), r["id"]),
        "name": lambda r: ((r["name"] or "").lower(), r["id"]),
    }[args.sort]
    rows.sort(key=key)
    return rows, notes


def print_list(rows: list[dict[str, Any]], week: str | None, out=None) -> None:
    out = out or sys.stdout
    price_head = f"price {week}" if week else "from"
    print(
        f"{'id':<46} {'name':<26} {'locality':<10} {'bedr':>4} {'guests':>6} {'park':>4} "
        f"{'pets':<9} {price_head:>12} {'toLift':>6}",
        file=out,
    )
    for r in rows:
        price = r["price"]
        amount = "" if not price else _fmt_amount(price["amount"])
        park = {1: "yes", 0: "no"}.get(r["hasParking"], "")
        lift = "" if not r["toLift"] else f"{r['toLift'].get('minutes')}"
        locality = (r["locality"] or "-")[:10]
        print(
            f"{r['id']:<46} {_fmt_value(r['name'] or '-', 26):<26} {locality:<10} "
            f"{r['bedrooms'] if r['bedrooms'] is not None else '':>4} "
            f"{r['maxGuests'] if r['maxGuests'] is not None else '':>6} {park:>4} "
            f"{(r['pets'] or '')[:9]:<9} {amount:>12} {lift:>6}",
            file=out,
        )
    print(f"\n{len(rows)} record(s)", file=out)


# ---------------------------------------------------------------- commands


def _index(args: argparse.Namespace) -> Path | None:
    try:
        return index.build(args.root, strict=args.strict).path
    except RecordError as exc:
        print(f"trips: --strict: {exc}", file=sys.stderr)
        return None


def _cmd_show(args: argparse.Namespace) -> int:
    path = _index(args)
    if path is None:
        return 1
    con = _connect(path)
    try:
        data = show_data(con, args.id, Walks(args.root))
    except RecordError as exc:
        print(f"trips show: {exc}", file=sys.stderr)
        return 1
    finally:
        con.close()
    if args.json:
        json.dump(data, sys.stdout, indent=2, ensure_ascii=False)
        print()
    else:
        print_show(data, args.all_fields, args.all_prices)
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    path = _index(args)
    if path is None:
        return 1
    con = _connect(path)
    try:
        rows, notes = list_data(con, args, Walks(args.root))
    except RecordError as exc:
        print(f"trips list: {exc}", file=sys.stderr)
        return 1
    finally:
        con.close()
    for note in notes:
        print(f"trips list: note: {note}", file=sys.stderr)
    if args.json:
        json.dump(rows, sys.stdout, indent=2, ensure_ascii=False)
        print()
    else:
        print_list(rows, args.week)
    return 0


def _iso_week(value: str) -> str:
    try:
        views.week_bounds(value)
    except RecordError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return value


def register(sub: argparse._SubParsersAction) -> None:
    s = sub.add_parser("show", help="effective record: fields with provenance, prices, walks")
    s.add_argument("id", help="place slug, or source:sourceRef for a listing without a place")
    s.add_argument("--json", action="store_true")
    s.add_argument("--all-fields", action="store_true", help="include extra.* fields")
    s.add_argument("--all-prices", action="store_true", help="not only 7-night stays")
    s.set_defaults(func=_cmd_show)

    ls = sub.add_parser("list", help="effective records as a table, with filters")
    ls.add_argument("--destination", help="destination dir name, e.g. chandolin")
    ls.add_argument("--locality")
    ls.add_argument("--min-beds", type=int)
    ls.add_argument("--min-bedrooms", type=int)
    ls.add_argument("--min-guests", type=int)
    ls.add_argument("--pets", choices=["allowed", "on-request", "forbidden", "unknown"])
    ls.add_argument("--parking", action="store_true", help="parking stated")
    ls.add_argument("--max-to-lift", type=float, metavar="MIN", help="uses walks.yml")
    ls.add_argument(
        "--week", type=_iso_week, metavar="YYYY-Www", help="7-night price with check-in that week"
    )
    ls.add_argument("--max-price", type=float)
    group = ls.add_mutually_exclusive_group()
    group.add_argument(
        "--implicit",
        dest="implicit",
        action="store_const",
        const=True,
        help="only listings without a place file",
    )
    group.add_argument(
        "--places", dest="implicit", action="store_const", const=False, help="only place files"
    )
    ls.set_defaults(implicit=None)
    ls.add_argument("--sort", choices=["price", "toLift", "score", "name"], default="name")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=_cmd_list)
