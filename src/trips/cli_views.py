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
# 7-night prices used by `list --week` / weekFrom; `cheapest` (cheapest stay starting a
# given day) is a different measure and is never mixed in.
WEEK_KINDS = ("week", "quote", "period", "search-suggestion")
DEFAULT_CURRENCY = "CHF"
SNAPSHOT_RULE = (
    "weeks missing from the latest lookup are shown as 'not offered' only inside its window"
)


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


# ---------------------------------------------------------------- prices


def current_prices(con: sqlite3.Connection, eid: str) -> list[dict[str, Any]]:
    """Dated prices as currently known, with the previous lookup's amount.

    Curve rows (`week`, `cheapest`) are tracked per listing and kind: the newest
    lookup containing that kind is authoritative for it, but only inside its own
    availability window. A check-in missing from that lookup is `not-offered`
    (amount None) inside the window; outside it, or without a window, the older
    value stays with status `older-lookup`. Quotes and period prices are current
    per (checkin, nights).
    """
    rows = [
        dict(r)
        for r in con.execute(
            "SELECT * FROM prices WHERE effective_id=? AND checkin IS NOT NULL "
            "ORDER BY source, sourceRef, kind, checkin, nights, seenAt",
            (eid,),
        )
    ]
    lookups: dict[tuple[str, str, str], dict[str, tuple]] = {}
    for r in rows:
        if r["kind"] in CURVE_KINDS:
            lookups.setdefault((r["source"], r["sourceRef"], r["kind"]), {})[r["seenAt"]] = (
                r["windowFrom"],
                r["windowTo"],
            )
    by_key: dict[tuple, list[dict[str, Any]]] = {}
    for r in rows:
        key = (r["source"], r["sourceRef"], r["kind"], r["checkin"], r["nights"])
        by_key.setdefault(key, []).append(r)
    out = []
    for history in by_key.values():
        history.sort(key=lambda r: r["seenAt"], reverse=True)
        latest = history[0]
        status, amount, previous = "current", latest["amount"], None
        if latest["kind"] in CURVE_KINDS:
            looks = lookups[(latest["source"], latest["sourceRef"], latest["kind"])]
            order = sorted(looks, reverse=True)
            newest = order[0]
            if latest["seenAt"] == newest:
                before = order[1] if len(order) > 1 else None
                previous = next((h for h in history[1:] if h["seenAt"] == before), None)
            else:
                start, end = looks[newest]
                if start and end and start <= latest["checkin"] <= end:
                    status, amount, previous = "not-offered", None, latest
                else:
                    status = "older-lookup"
        elif len(history) > 1:
            previous = history[1]
        record = {k: latest[k] for k in latest if k != "effective_id"}
        record["seasonTags"] = json.loads(latest["seasonTags"]) if latest["seasonTags"] else []
        record.update(
            amount=amount,
            status=status,
            seenAt=newest if status == "not-offered" else latest["seenAt"],
            previousAmount=previous["amount"] if previous else None,
            previousSeenAt=previous["seenAt"] if previous else None,
            change=(amount - previous["amount"]) if previous and amount is not None else None,
        )
        out.append(record)
    out.sort(key=lambda r: (r["checkin"], r["nights"] or 0, r["kind"], r["source"]))
    return out


def _offered(p: dict[str, Any]) -> bool:
    return p["amount"] is not None


def week_prices(prices: list[dict[str, Any]], iso: str) -> list[dict[str, Any]]:
    """Offered 7-night stays (week curve, quotes, period prices) whose check-in
    falls in ISO week `iso`, cheapest first. `cheapest` rows are not used."""
    hits = [
        p
        for p in prices
        if p["kind"] in WEEK_KINDS and p["nights"] == 7 and p["isoWeek"] == iso and _offered(p)
    ]
    return sorted(hits, key=lambda p: p["amount"])


def week_from(prices: list[dict[str, Any]], today: str | None = None) -> list[dict[str, Any]]:
    """Cheapest offered upcoming 7-night week price per (currency, basis)."""
    today = today or date.today().isoformat()
    best: dict[tuple, dict[str, Any]] = {}
    for p in prices:
        if p["kind"] not in WEEK_KINDS or p["nights"] != 7 or p["checkin"] < today:
            continue
        if not _offered(p):
            continue
        key = (p["currency"], p["basis"])
        if key not in best or p["amount"] < best[key]["amount"]:
            best[key] = p
    return [_price_label(best[k]) for k in sorted(best, key=lambda k: (str(k[0]), str(k[1])))]


def lowest_listed(con: sqlite3.Connection, eid: str) -> dict[str, Any] | None:
    """Newest undated "from" price (e.g. `kind: lowest`); never compared with week prices."""
    row = con.execute(
        "SELECT kind, amount, currency, basis, seenAt FROM prices "
        "WHERE effective_id=? AND checkin IS NULL ORDER BY seenAt DESC LIMIT 1",
        (eid,),
    ).fetchone()
    return dict(row) if row else None


def _price_label(p: dict[str, Any]) -> dict[str, Any]:
    keys = ("amount", "currency", "basis", "kind", "checkin", "nights", "isoWeek", "source")
    return {k: p.get(k) for k in keys}


def curve_groups(prices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """7-night prices per (measure, currency, basis), one row per ISO week of check-in.

    measure `week`: week curve, quotes, period prices; measure `cheapest`: the
    cheapest stay starting that day. Groups are never merged, so one column
    always holds one currency and one basis.
    """
    groups: dict[tuple, dict[str, dict[str, Any]]] = {}
    for p in prices:
        if p["nights"] != 7 or p["isoWeek"] is None:
            continue
        measure = "cheapest" if p["kind"] == "cheapest" else "week"
        weeks = groups.setdefault((measure, p["currency"], p["basis"]), {})
        w = weeks.get(p["isoWeek"])
        if w is None:
            weeks[p["isoWeek"]] = {**p, "starts": 1}
            continue
        w["starts"] += 1
        better = _offered(p) and (not _offered(w) or p["amount"] < w["amount"])
        if better:
            weeks[p["isoWeek"]] = {**p, "starts": w["starts"]}
    out = []
    for (measure, currency, basis), weeks in sorted(
        groups.items(), key=lambda kv: tuple(str(v) for v in kv[0])
    ):
        out.append(
            {
                "measure": measure,
                "currency": currency,
                "basis": basis,
                "weeks": [weeks[k] for k in sorted(weeks)],
            }
        )
    return out


def weekly_curve(prices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Back-compat: the week rows of every group, each labelled with its group."""
    return [w for g in curve_groups(prices) for w in g["weeks"]]


# ---------------------------------------------------------------- walks


def lift_minutes(to_lift: Any) -> float | None:
    """toLift minutes as a number; None for a missing row or null/invalid minutes."""
    if not isinstance(to_lift, dict):
        return None
    value = to_lift.get("minutes")
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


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

    def minutes(self, destination: str | None, eid: str) -> float | None:
        return lift_minutes((self.summary(destination, eid) or {}).get("toLift"))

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
    overrides: dict[str, list[dict[str, Any]]] = {}
    for r in con.execute(
        "SELECT * FROM conflicts WHERE id=? ORDER BY field, chosen DESC, seenAt DESC", (eid,)
    ):
        target = overrides if r["kind"] == "override" else conflicts
        target.setdefault(r["field"], []).append({**dict(r), "value": json.loads(r["value"])})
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
        "overrides": overrides,
        "aliases": aliases,
        "listings": listings,
        "prices": prices,
        "curve": curve_groups(prices),
        "lowestListed": lowest_listed(con, eid),
        "snapshotRule": SNAPSHOT_RULE,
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


def _origin(v: dict[str, Any], ref: bool = False) -> str:
    if v["origin"] == "place":
        return "place file"
    who = f"{v['fromSource']}:{v['fromRef']}" if ref else v["fromSource"]
    return f"{who} {v['fromView']} {v['seenAt']}"


def _label(currency: Any, basis: Any) -> str:
    return f"{currency or '?'}, basis {basis or '?'}"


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
    print("\nfields  (! = listings disagree, ≠ = place file overrides a listing)", file=out)
    for f in data["fields"]:
        if not all_fields and f["field"].startswith("extra."):
            continue
        mark = "  !" if f["field"] in data["conflicts"] else ""
        mark += "  ≠" if f["field"] in data.get("overrides", {}) else ""
        print(f"  {f['field']:<16} {_fmt_value(f['value']):<48}  {_origin(f)}{mark}", file=out)
    if data.get("overrides"):
        print("\noverrides (the place file wins)", file=out)
        for name, values in data["overrides"].items():
            mine = next((v for v in values if v["origin"] == "place"), None)
            for v in values:
                if v["origin"] == "place":
                    continue
                print(
                    f"  {name}: {v['fromSource']}:{v['fromRef']} {v['fromView']} says "
                    f"{_fmt_value(v['value'], 30)}, you say "
                    f"{_fmt_value(mine['value'] if mine else None, 30)}",
                    file=out,
                )
    if data["conflicts"]:
        print("\nconflicts between listings (* = preferred: best view, newest)", file=out)
        for name, values in data["conflicts"].items():
            for v in values:
                chosen = "*" if v["chosen"] else " "
                print(
                    f"  {chosen} {name:<14} {_fmt_value(v['value'], 36):<36}  {_origin(v, True)}",
                    file=out,
                )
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
    low = data.get("lowestListed")
    if low:
        print(
            f'\nlowest listed (undated "from" price, not a week price): '
            f"{_fmt_amount(low['amount'])} {_label(low['currency'], low['basis'])}",
            file=out,
        )
    prices = data["prices"]
    if not prices:
        print("\nprice curve: none recorded", file=out)
    elif all_prices:
        print("\nall dated prices", file=out)
        print(
            f"  {'week':<9} {'season (stay)':<30} {'checkin':<11} {'nights':>6} {'amount':>8} "
            f"{'cur':<4} {'basis':<18} {'change':>7}  kind / status",
            file=out,
        )
        for p in prices:
            tags = ",".join(p["seasonTags"]) or (p["seasonTag"] or "")
            amount = _fmt_amount(p["amount"]) if _offered(p) else "—"
            print(
                f"  {p['isoWeek']:<9} {tags[:30]:<30} {p['checkin']:<11} "
                f"{p['nights'] or '':>6} {amount:>8} {p['currency'] or '?':<4} "
                f"{(p['basis'] or '?')[:18]:<18} {_fmt_change(p['change']):>7}  "
                f"{p['kind']} / {p['status']}",
                file=out,
            )
    else:
        for g in data["curve"]:
            what = (
                "cheapest 7-night stay starting that week (not used by list --week)"
                if g["measure"] == "cheapest"
                else "7-night week price, cheapest check-in of the week"
            )
            print(f"\nprice curve — {_label(g['currency'], g['basis'])}: {what}", file=out)
            print(
                f"  {'week':<9} {'season':<18} {'checkin':<11} {'starts':>6} {'amount':>8} "
                f"{'change':>7}",
                file=out,
            )
            for w in g["weeks"]:
                amount = _fmt_amount(w["amount"]) if _offered(w) else "not offered"
                note = "  (older lookup)" if w["status"] == "older-lookup" else ""
                print(
                    f"  {w['isoWeek']:<9} {w['seasonTag']:<18} {w['checkin']:<11} "
                    f"{w['starts']:>6} {amount:>8} {_fmt_change(w['change']):>7}{note}",
                    file=out,
                )
        if not data["curve"]:
            print("\nprice curve: no 7-night prices (--all-prices for the rest)", file=out)
        print(f"  {SNAPSHOT_RULE}; --all-prices for every row", file=out)
    w = data["walk"]
    if w and w.get("toLift"):
        t = w["toLift"]
        minutes = lift_minutes(t)
        shown = "?" if minutes is None else f"{minutes:g}"
        print(f"\nto lift: {shown} min via {t.get('via')} ({t.get('to')})", file=out)


# ---------------------------------------------------------------- list


def _min_clause(col: str, include_unknown: bool) -> str:
    return f"({col} >= ? OR {col} IS NULL)" if include_unknown else f"{col} >= ?"


def list_data(
    con: sqlite3.Connection, args: argparse.Namespace, walks: Walks
) -> tuple[list[dict[str, Any]], list[str]]:
    unknown = getattr(args, "include_unknown", False)
    currency = getattr(args, "currency", None) or DEFAULT_CURRENCY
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
            where.append(_min_clause(col, unknown))
            params.append(value)
    if args.pets:
        where.append("(pets = ? OR pets IS NULL OR pets = 'unknown')" if unknown else "pets = ?")
        params.append(args.pets)
    if args.parking:
        where.append("(hasParking = 1 OR hasParking IS NULL)" if unknown else "hasParking = 1")
    if args.implicit is not None:
        where.append("implicit = ?")
        params.append(int(args.implicit))
    sql = "SELECT * FROM effective" + (" WHERE " + " AND ".join(where) if where else "")
    compares = args.max_price is not None or args.sort == "price" or bool(args.week)
    notes: list[str] = []
    rows = []
    no_walks: dict[str, int] = {}
    missing_walk = other_currency = no_week = 0
    for r in con.execute(sql + " ORDER BY id", params):
        rec = dict(r)
        prices = current_prices(con, rec["id"])
        rec["weekFrom"] = week_from(prices)
        rec["lowestListed"] = lowest_listed(con, rec["id"])
        if args.week:
            hits = week_prices(prices, args.week)
            mine = [p for p in hits if p["currency"] == currency]
            rec["weekPrice"] = _price_label(mine[0]) if mine else None
            if not mine:
                if hits:
                    other_currency += 1
                else:
                    no_week += 1
                continue
            rec["price"] = rec["weekPrice"]
        else:
            mine = [p for p in rec["weekFrom"] if p["currency"] == currency]
            rec["price"] = min(mine, key=lambda p: p["amount"]) if mine else None
            if compares and rec["price"] is None and rec["weekFrom"]:
                other_currency += 1
                continue
        if args.max_price is not None and (
            rec["price"] is None or rec["price"]["amount"] > args.max_price
        ):
            continue
        rec["toLift"] = (walks.summary(rec["destination"], rec["id"]) or {}).get("toLift")
        if args.max_to_lift is not None:
            minutes = lift_minutes(rec["toLift"])
            if not walks.available(rec["destination"]):
                key = rec["destination"] or "(no destination)"
                no_walks[key] = no_walks.get(key, 0) + 1
            elif minutes is None:
                missing_walk += 1
                if not unknown:
                    continue
            elif minutes > args.max_to_lift:
                continue
        rows.append(rec)
    if no_walks:
        where_ = ", ".join(f"{k} ({v})" for k, v in sorted(no_walks.items()))
        notes.append(f"--max-to-lift not applied to {where_}: no walks.yml (run `trips walk`)")
    if missing_walk:
        fate = "kept (--include-unknown)" if unknown else "excluded"
        notes.append(f"{missing_walk} record(s) have no toLift in walks.yml: {fate}")
    if other_currency:
        notes.append(
            f"{other_currency} record(s) priced only in other currencies excluded "
            f"(prices compared in {currency}; see --currency)"
        )
    if no_week:
        notes.append(f"{no_week} record(s) have no 7-night price with check-in in {args.week}")
    key = {
        "price": lambda r: (r["price"] is None, (r["price"] or {}).get("amount") or 0, r["id"]),
        "toLift": lambda r: (
            lift_minutes(r.get("toLift")) is None,
            lift_minutes(r.get("toLift")) or 0,
            r["id"],
        ),
        "score": lambda r: (r["score"] is None, -(r["score"] or 0), r["id"]),
        "name": lambda r: (r["name"] is None, (r["name"] or "").lower(), r["id"]),
    }[args.sort]
    if args.sort == "toLift":
        for rec in rows:
            rec.setdefault("toLift", None)
    rows.sort(key=key)
    return rows, notes


def _money(p: dict[str, Any] | None) -> str:
    if not p:
        return ""
    return f"{_fmt_amount(p['amount'])} {p['currency'] or '?'}"


def print_list(
    rows: list[dict[str, Any]], week: str | None, out=None, currency: str = DEFAULT_CURRENCY
) -> None:
    out = out or sys.stdout
    price_head = f"week {week}" if week else "weekFrom"
    print(
        f"{'id':<46} {'name':<26} {'locality':<10} {'bedr':>4} {'guests':>6} {'park':>4} "
        f"{'pets':<9} {price_head:>14} {'basis':<18} {'lowestListed':>13} {'toLift':>6}",
        file=out,
    )
    for r in rows:
        price = r.get("price")
        if price is None and r.get("weekFrom"):
            price = r["weekFrom"][0]  # other currency: shown, labelled, never compared
        park = {1: "yes", 0: "no"}.get(r["hasParking"], "")
        minutes = lift_minutes(r.get("toLift"))
        lift = "" if minutes is None else f"{minutes:g}"
        locality = (r["locality"] or "-")[:10]
        print(
            f"{r['id']:<46} {_fmt_value(r['name'] or '-', 26):<26} {locality:<10} "
            f"{r['bedrooms'] if r['bedrooms'] is not None else '':>4} "
            f"{r['maxGuests'] if r['maxGuests'] is not None else '':>6} {park:>4} "
            f"{(r['pets'] or '')[:9]:<9} {_money(price):>14} "
            f"{((price or {}).get('basis') or '')[:18]:<18} "
            f"{_money(r.get('lowestListed')):>13} {lift:>6}",
            file=out,
        )
    print(
        f"\n{len(rows)} record(s); weekFrom = cheapest upcoming 7-night week price "
        f'(compared in {currency}); lowestListed = undated "from" price',
        file=out,
    )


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
        print_list(rows, args.week, currency=args.currency)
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
    unknown = "records where it is unknown are excluded (see --include-unknown)"
    ls.add_argument("--min-beds", type=int, help=unknown)
    ls.add_argument("--min-bedrooms", type=int, help=unknown)
    ls.add_argument("--min-guests", type=int, help=unknown)
    ls.add_argument(
        "--pets", choices=["allowed", "on-request", "forbidden", "unknown"], help=unknown
    )
    ls.add_argument("--parking", action="store_true", help="parking stated; " + unknown)
    ls.add_argument(
        "--max-to-lift",
        type=float,
        metavar="MIN",
        help="toLift minutes from walks.yml; destinations without one are not filtered, "
        "records without a walk are excluded (see --include-unknown)",
    )
    ls.add_argument(
        "--include-unknown",
        action="store_true",
        help="keep records whose value is unknown for --min-*, --pets, --parking, --max-to-lift",
    )
    ls.add_argument(
        "--week",
        type=_iso_week,
        metavar="YYYY-Www",
        help="7-night stays (week curve, quotes, period prices; not `cheapest` rows) whose "
        "check-in falls in this ISO week",
    )
    ls.add_argument("--max-price", type=float, help="in --currency, on the week price")
    ls.add_argument(
        "--currency",
        default=DEFAULT_CURRENCY,
        help="currency for --max-price, --week and --sort price (default CHF); "
        "records priced only in other currencies are excluded",
    )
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
