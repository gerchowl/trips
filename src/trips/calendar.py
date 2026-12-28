"""`trips calendar`: ASCII night-by-night availability matrix over effective records.

For questions like "which flats are free Thu 28 Jan – Mon 1 Feb, 2 or 6-10 guests,
and how booked is the week around it?". Reads the derived `availability` table
(see `views.availability_rows`): one row per observable night per effective
record, built from the single newest `detail` lookup across the record's
listings (documented in `schemas/observation.md`).
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from . import seasons
from .cli_views import WEEK_KINDS, Walks, current_prices
from .records import RecordError, read_frontmatter

# Cell glyphs, UTF-8 (default). The matcher below falls back to ASCII when the
# terminal isn't UTF-8 or --ascii is passed.
G_BLOCKED = "■"  # ■
G_FREE = "·"  # ·
G_UNKNOWN = "?"
G_ARRIVAL = "◆"  # ◆
G_MARK = "▼"  # ▼ requested-free marker in the header
# ASCII fallback (`--ascii` or non-UTF terminal)
A_BLOCKED = "#"
A_FREE = "."
A_UNKNOWN = "?"
A_ARRIVAL = "*"
A_MARK = "v"

ANSI_RESET = "\x1b[0m"
ANSI = {
    "blocked": "\x1b[31m",  # red
    "free": "\x1b[32m",  # green
    "unknown": "\x1b[90m",  # gray
    "arrival": "\x1b[36m",  # cyan
    "weekend": "\x1b[33m",  # yellow weekday/day numbers
    "mark": "\x1b[1;35m",  # bold magenta ▼
}

WEEKDAY_2 = ("Mo", "Tu", "We", "Th", "Fr", "Sa", "Su")
MONTH_NAMES = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
DEFAULT_NIGHTS = 14
MIN_NAME_WIDTH = 8
DEFAULT_NAME_WIDTH = 20
LABEL_GUESTS_WIDTH = 3  # "10p" fits
LABEL_LOC_WIDTH = 2
PRICE_TRAILING_WIDTH = 7


@dataclass
class Record:
    eid: str
    name: str
    locality: str | None
    code: str  # locality code
    guests: int | None
    nights: dict[
        str, dict[str, Any]
    ]  # ISO night -> {status, arrival, seenAt, windowFrom, windowTo}
    price: dict[str, Any] | None  # chosen price row with amount/currency/basis/checkin/kind
    seen_latest: str | None  # the record's latest availability seenAt


@dataclass
class Matrix:
    nights: list[date]
    rows: list[Record]
    groups: list[tuple[str, list[Record]]] = field(default_factory=list)
    requested_free: set[str] = field(default_factory=set)
    arrivals_on: bool = False
    legend_seen_at: str | None = None
    price_basis_header: str = ""
    name_width: int = DEFAULT_NAME_WIDTH
    terminal_width: int = 80


# ---------------------------------------------------------------- data


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise RecordError(f"not a YYYY-MM-DD date: {value!r} ({exc})") from exc


def parse_range(spec: str) -> tuple[date, date]:
    """`YYYY-MM-DD..YYYY-MM-DD`; end exclusive (nights = range(start, end))."""
    if ".." not in spec:
        raise RecordError(f"range must be A..B: {spec!r}")
    a, b = spec.split("..", 1)
    start, end = _date(a), _date(b)
    if end <= start:
        raise RecordError(f"range end must be after start: {spec!r}")
    return start, end


def parse_guest_buckets(spec: str) -> list[tuple[int, int]]:
    buckets = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" not in part:
            raise RecordError(f"guest bucket must be LO-HI: {part!r}")
        lo_s, hi_s = part.split("-", 1)
        try:
            lo, hi = int(lo_s), int(hi_s)
        except ValueError as exc:
            raise RecordError(f"guest bucket must be LO-HI integers: {part!r}") from exc
        if lo > hi:
            raise RecordError(f"guest bucket LO > HI: {part!r}")
        buckets.append((lo, hi))
    if not buckets:
        raise RecordError("no guest buckets")
    return buckets


def locality_codes(root: Path, destinations: set[str]) -> dict[str, str]:
    """Per-destination locality -> 2+ letter code, from the destination README
    frontmatter's `localityCodes:` mapping if present. Codes are joined with the
    destination name so two destinations never clash."""
    out: dict[str, str] = {}
    for dest in destinations:
        readme = root / "destinations" / dest / "README.md"
        if not readme.exists():
            continue
        try:
            fm = read_frontmatter(readme) or {}
        except (RecordError, OSError, UnicodeDecodeError, ValueError):
            continue
        codes = fm.get("localityCodes")
        if isinstance(codes, dict):
            for locality, code in codes.items():
                if isinstance(locality, str) and isinstance(code, str):
                    out[f"{dest}|{locality.lower()}"] = code
    return out


def _code_for(locality: str | None, destination: str | None, codes: dict[str, str]) -> str:
    if not locality:
        return "--"
    key = f"{destination or ''}|{locality.lower()}"
    code = codes.get(key)
    if code:
        return code[:LABEL_LOC_WIDTH].ljust(LABEL_LOC_WIDTH)
    return locality[:LABEL_LOC_WIDTH].ljust(LABEL_LOC_WIDTH)


def _short_name(name: str) -> str:
    """Drop everything after the first " - " (platforms append city/region there)."""
    if not name:
        return ""
    idx = name.find(" - ")
    return name[:idx].rstrip() if idx > 0 else name


def _first_saturday(nights: list[date]) -> date | None:
    for d in nights:
        if d.weekday() == 5:  # Saturday
            return d
    return None


def _price_for_saturday(prices: list[dict[str, Any]], sat: date, currency: str) -> dict | None:
    iso = seasons.iso_week(sat)
    hits = [
        p
        for p in prices
        if p["kind"] in WEEK_KINDS
        and p["nights"] == 7
        and p["isoWeek"] == iso
        and p["checkin"] == sat.isoformat()
        and p.get("amount") is not None
        and (currency is None or p["currency"] == currency)
    ]
    hits.sort(key=lambda p: p["amount"])
    return hits[0] if hits else None


def _week_from(prices: list[dict[str, Any]], today: str, currency: str) -> dict | None:
    best = None
    for p in prices:
        if (
            p["kind"] not in WEEK_KINDS
            or p["nights"] != 7
            or (p["checkin"] or "") < today
            or p.get("amount") is None
            or (currency is not None and p["currency"] != currency)
        ):
            continue
        if best is None or p["amount"] < best["amount"]:
            best = p
    return best


def build_matrix(
    con,
    args,
    walks: Walks,
    root: Path,
) -> tuple[Matrix, list[str]]:
    """Build a Matrix for the arg range, reusing `list_data` filters.

    Returns (matrix, notes); notes are printed to stderr by the caller.
    """
    from argparse import Namespace

    from .cli_views import list_data  # avoid import cycle at module load

    # list_data sorts by `args.sort` with its own small vocabulary
    # (price|toLift|score|name); the calendar's own sort runs below. Call it
    # with a neutral sort and otherwise the same filter args.
    list_args = Namespace(**{**vars(args), "sort": "name"})
    rows, notes = list_data(con, list_args, walks)
    nights = [args.from_ + timedelta(days=i) for i in range((args.to - args.from_).days)]
    night_iso = {d.isoformat() for d in nights}

    destinations = {r.get("destination") or "" for r in rows}
    codes = locality_codes(root, {d for d in destinations if d})

    # Pull availability rows once for all effectives in range
    ids = [r["id"] for r in rows]
    avail: dict[str, dict[str, dict[str, Any]]] = {i: {} for i in ids}
    if ids and nights:
        qmarks = ",".join("?" * len(ids))
        q = (
            "SELECT effective_id, night, status, arrival, seenAt, windowFrom, windowTo "
            f"FROM availability WHERE effective_id IN ({qmarks}) "  # noqa: S608
            "AND night >= ? AND night <= ?"
        )
        for r in con.execute(q, [*ids, nights[0].isoformat(), nights[-1].isoformat()]):
            avail[r[0]][r[1]] = {
                "status": r[2],
                "arrival": bool(r[3]),
                "seenAt": r[4],
                "windowFrom": r[5],
                "windowTo": r[6],
            }

    # Latest availability seenAt per record (for the header line)
    latest: dict[str, str] = {}
    if ids:
        qmarks = ",".join("?" * len(ids))
        q = (
            "SELECT effective_id, max(seenAt) FROM availability "
            f"WHERE effective_id IN ({qmarks}) GROUP BY effective_id"  # noqa: S608
        )
        for eid, seen in con.execute(q, ids):
            latest[eid] = seen

    # Requested-free filter
    requested_free: set[str] = set()
    if args.free:
        start, end = parse_range(args.free)
        requested_free = {
            (start + timedelta(days=i)).isoformat() for i in range((end - start).days)
        }
        rows = [
            r
            for r in rows
            if all(avail[r["id"]].get(n, {}).get("status") == "free" for n in requested_free)
        ]

    # Guest min/max (--max-guests only here; --min-guests comes from list filters)
    max_g = getattr(args, "max_guests", None)
    if max_g is not None:
        rows = [r for r in rows if r.get("maxGuests") is None or r["maxGuests"] <= max_g]

    # Price for trailing column
    today = date.today().isoformat()
    sat = _first_saturday(nights) if args.price_checkin is None else args.price_checkin
    currency = getattr(args, "currency", None)
    rec_rows: list[Record] = []
    blocked_counts: dict[str, int] = {}
    price_basis = ""
    for r in rows:
        prices = current_prices(con, r["id"])
        price = None
        if sat is not None:
            price = _price_for_saturday(prices, sat, currency)
        if price is None:
            price = _week_from(prices, today, currency)
        if price and not price_basis:
            price_basis = (
                f"weekSat {sat.isoformat()}"
                if sat and price.get("checkin") == sat.isoformat()
                else "weekFrom"
            )
            price_basis += f" {price.get('currency') or '?'}"
            if price.get("basis"):
                price_basis += f", {price['basis']}"
        rec = Record(
            eid=r["id"],
            name=_short_name(r.get("name") or r["id"]),
            locality=r.get("locality"),
            code=_code_for(r.get("locality"), r.get("destination"), codes),
            guests=r.get("maxGuests"),
            nights=avail[r["id"]],
            price=price,
            seen_latest=latest.get(r["id"]),
        )
        rec_rows.append(rec)
        blocked_counts[rec.eid] = sum(
            1 for n in night_iso if rec.nights.get(n, {}).get("status") == "blocked"
        )

    # Sort: within each group, most blocked first, then price.
    sort = args.sort

    def _sort_key(rec: Record):
        blocked = -blocked_counts.get(rec.eid, 0)
        amount = rec.price["amount"] if rec.price else float("inf")
        name = (rec.name or "").lower()
        if sort == "price":
            return (rec.price is None, amount, blocked, name)
        if sort == "name":
            return (name, blocked, amount)
        return (blocked, rec.price is None, amount, name)

    rec_rows.sort(key=_sort_key)

    # Group
    groups: list[tuple[str, list[Record]]] = []
    if args.group_by == "none":
        groups = [("", rec_rows)]
    elif args.group_by == "locality":
        by: dict[str, list[Record]] = {}
        for rec in rec_rows:
            by.setdefault(rec.locality or "(no locality)", []).append(rec)
        groups = sorted(by.items(), key=lambda kv: kv[0])
    elif args.group_by == "guests":
        buckets = parse_guest_buckets(args.guest_buckets) if args.guest_buckets else [(1, 99)]
        by_bucket: dict[tuple[int, int], list[Record]] = {b: [] for b in buckets}
        for rec in rec_rows:
            g = rec.guests
            placed = False
            for b in buckets:
                if g is not None and b[0] <= g <= b[1]:
                    by_bucket[b].append(rec)
                    placed = True
                    break
            if not placed:
                continue  # records outside buckets dropped (documented)
        groups = [(f"{lo}–{hi} guests", by_bucket[(lo, hi)]) for lo, hi in buckets]
    else:  # defensive
        groups = [("", rec_rows)]

    seen_latest = max(
        (rec.seen_latest for group in groups for rec in group[1] if rec.seen_latest),
        default=None,
    )
    mat = Matrix(
        nights=nights,
        rows=[rec for _, group in groups for rec in group],
        groups=groups,
        requested_free=requested_free,
        arrivals_on=bool(getattr(args, "arrivals", False)),
        legend_seen_at=seen_latest,
        price_basis_header=price_basis or "no price",
    )
    return mat, notes


# ---------------------------------------------------------------- render


def _use_color(args) -> bool:
    if args.ascii or args.no_color or os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty()


def _color(text: str, key: str, on: bool) -> str:
    if not on or key not in ANSI:
        return text
    return f"{ANSI[key]}{text}{ANSI_RESET}"


def _glyphs(args) -> dict[str, str]:
    if args.ascii:
        return {
            "blocked": A_BLOCKED,
            "free": A_FREE,
            "unknown": A_UNKNOWN,
            "arrival": A_ARRIVAL,
            "mark": A_MARK,
        }
    return {
        "blocked": G_BLOCKED,
        "free": G_FREE,
        "unknown": G_UNKNOWN,
        "arrival": G_ARRIVAL,
        "mark": G_MARK,
    }


def _label_fixed(rec: Record, name_width: int) -> str:
    name = rec.name
    if len(name) > name_width:
        name = name[: name_width - 1] + "…"  # …
    guests = f"{rec.guests}p" if rec.guests else "-"
    return f"{rec.code:<{LABEL_LOC_WIDTH}} {name:<{name_width}} {guests:>{LABEL_GUESTS_WIDTH}}"


def _fit_name_width(mat: Matrix, width: int) -> int:
    """Width budget for the name column; shrinks first when the terminal is narrow.

    Fixed layout per row:
       <2 code> <1 sp> <name_width> <1 sp> <3 guests> <3 gap> <3n-1 matrix> <3 gap> <price>
    """
    nights = len(mat.nights)
    fixed = (
        LABEL_LOC_WIDTH
        + 1
        + 1
        + LABEL_GUESTS_WIDTH
        + 3
        + (3 * nights - 1 if nights > 0 else 0)
        + 3
        + PRICE_TRAILING_WIDTH
    )
    cap = max(
        (len(rec.name) for rec in mat.rows),
        default=DEFAULT_NAME_WIDTH,
    )
    # Target width: longest actual name, bounded below by the readability
    # floor and above by the default. Shrink only if the terminal is narrow.
    name_width = min(max(cap, MIN_NAME_WIDTH), DEFAULT_NAME_WIDTH)
    if fixed + name_width > width:
        name_width = width - fixed
    return name_width


def render(mat: Matrix, args, out=None) -> None:
    out = out or sys.stdout
    width = shutil.get_terminal_size(fallback=(100, 24)).columns
    if args.width:
        width = args.width
    name_width = _fit_name_width(mat, width)
    if name_width < MIN_NAME_WIDTH:
        raise RecordError(
            f"terminal too narrow for {len(mat.nights)} nights at width {width}; "
            "narrow --from..--to or pass --width"
        )
    mat.name_width = name_width
    mat.terminal_width = width
    color = _use_color(args)
    glyphs = _glyphs(args)

    # Line 1: "availability as seen ..., per listing latest detail lookup"
    seen = mat.legend_seen_at or "none"
    print(f"availability as seen {seen}, per listing latest detail lookup", file=out)

    label_pad = LABEL_LOC_WIDTH + 1 + mat.name_width + 1 + LABEL_GUESTS_WIDTH + 3  # +3 gap

    # Optional month-name banner on multi-month ranges
    months = sorted({(d.year, d.month) for d in mat.nights})
    if len(months) > 1:
        print(" " * label_pad + _month_line(mat), file=out)
    elif mat.nights:
        d = mat.nights[0]
        tag = f"{MONTH_NAMES[d.month - 1]} {d.year}"
        print(" " * label_pad + tag, file=out)

    # Weekday row + trailing price-basis header
    print(
        " " * label_pad + _join_slots(_weekday_slots(mat, color)) + f"   {mat.price_basis_header}",
        file=out,
    )
    print(" " * label_pad + _join_slots(_day_slots(mat, color)), file=out)
    if mat.requested_free:
        print(" " * label_pad + _join_slots(_mark_slots(mat, glyphs, color)), file=out)

    first_group = True
    for group_name, recs in mat.groups:
        if group_name and not first_group:
            print(file=out)
        if group_name:
            print(f"# {group_name}  ({len(recs)})", file=out)
        first_group = False
        for rec in recs:
            label = _label_fixed(rec, mat.name_width)
            body = _join_slots(_body_slots(rec, mat, glyphs, color))
            price = _price_cell(rec)
            print(f"{label}   {body}   {price:>{PRICE_TRAILING_WIDTH}}", file=out)
        if not recs:
            print("(no records)", file=out)

    # Legend
    legend_bits = [
        f"{glyphs['blocked']} blocked",
        f"{glyphs['free']} free",
        f"{glyphs['unknown']} no data",
        f"{glyphs['mark']} requested free",
    ]
    if mat.arrivals_on:
        legend_bits.append(f"{glyphs['arrival']} arrival allowed")
    print("\nlegend: " + "  ".join(legend_bits), file=out)
    if args.ascii:
        print("(ASCII mode)", file=out)


def _join_slots(slots: list[str]) -> str:
    """Join 2-char slots with single-space separators (grid width = 3n - 1)."""
    return " ".join(slots)


def _month_line(mat: Matrix) -> str:
    """Month-name banner for ranges that cross a month boundary.

    One left-aligned label per contiguous month-run, drawn directly on the
    matrix grid (each night is 2 chars; nights are separated by 1 space).
    """
    n = len(mat.nights)
    if n == 0:
        return ""
    buf = [" "] * (3 * n - 1)
    runs: list[tuple[int, int, str]] = []
    cur_key: tuple[int, int] | None = None
    start = 0
    for i, d in enumerate(mat.nights):
        key = (d.year, d.month)
        if cur_key is None:
            cur_key = key
        elif key != cur_key:
            runs.append((start, i, f"{MONTH_NAMES[cur_key[1] - 1]} {cur_key[0]}"))
            cur_key = key
            start = i
    if cur_key is not None:
        runs.append((start, n, f"{MONTH_NAMES[cur_key[1] - 1]} {cur_key[0]}"))
    for s, e, label in runs:
        offset = 3 * s
        width = 3 * (e - s) - 1  # last night contributes 2 chars, no trailing space
        text = label[:width]
        for i, ch in enumerate(text):
            buf[offset + i] = ch
    return "".join(buf)


def _weekday_slots(mat: Matrix, color: bool) -> list[str]:
    out = []
    for d in mat.nights:
        wd = WEEKDAY_2[d.weekday()]
        if color and d.weekday() >= 5:
            wd = _color(wd, "weekend", True)
        out.append(wd)
    return out


def _day_slots(mat: Matrix, color: bool) -> list[str]:
    out = []
    for d in mat.nights:
        text = f"{d.day:>2}"
        if color and d.weekday() >= 5:
            text = _color(text, "weekend", True)
        out.append(text)
    return out


def _mark_slots(mat: Matrix, glyphs: dict[str, str], color: bool) -> list[str]:
    out = []
    for d in mat.nights:
        if d.isoformat() in mat.requested_free:
            g = glyphs["mark"]
            text = f" {g}"
            if color:
                text = " " + _color(g, "mark", True)
        else:
            text = "  "
        out.append(text)
    return out


def _body_slots(rec: Record, mat: Matrix, glyphs: dict[str, str], color: bool) -> list[str]:
    out = []
    for d in mat.nights:
        iso = d.isoformat()
        info = rec.nights.get(iso)
        if info is None:
            glyph, key = glyphs["unknown"], "unknown"
        elif info["status"] == "blocked":
            glyph, key = glyphs["blocked"], "blocked"
        else:
            if mat.arrivals_on and info.get("arrival"):
                glyph, key = glyphs["arrival"], "arrival"
            else:
                glyph, key = glyphs["free"], "free"
        text = f" {glyph}"
        if color:
            text = " " + _color(glyph, key, True)
        out.append(text)
    return out


def _price_cell(rec: Record) -> str:
    if not rec.price or rec.price.get("amount") is None:
        return "–"  # en dash
    amount = rec.price["amount"]
    return f"{int(round(amount)):,}".replace(",", "'")


# ---------------------------------------------------------------- JSON


def to_json(mat: Matrix) -> dict[str, Any]:
    return {
        "nights": [d.isoformat() for d in mat.nights],
        "requestedFree": sorted(mat.requested_free),
        "seenAt": mat.legend_seen_at,
        "priceBasis": mat.price_basis_header,
        "arrivalsOn": mat.arrivals_on,
        "groups": [
            {
                "label": name,
                "records": [
                    {
                        "id": rec.eid,
                        "name": rec.name,
                        "locality": rec.locality,
                        "code": rec.code.strip(),
                        "guests": rec.guests,
                        "seenAt": rec.seen_latest,
                        "price": rec.price,
                        "nights": [
                            {
                                "night": d.isoformat(),
                                **(rec.nights.get(d.isoformat()) or {"status": "unknown"}),
                            }
                            for d in mat.nights
                        ],
                    }
                    for rec in recs
                ],
            }
            for name, recs in mat.groups
        ],
    }
