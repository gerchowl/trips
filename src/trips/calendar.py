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
# Trailing column, auto-expanded to the widest actual price cell per build:
# "1'104/7n" is 8, add "*" for longer-than-requested, add " CHF,bare-rent" when rows mix.
PRICE_MIN_WIDTH = 8
# Terminal defaults when stdout isn't a TTY (agents paste output into chat
# where no COLUMNS is reported); --width 0 means unlimited.
NON_TTY_DEFAULT_WIDTH = 160
UNLIMITED_WIDTH = 1_000_000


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
    price: (
        dict[str, Any] | None
    )  # chosen price row (amount, currency, basis, checkin, nights, kind)
    price_longer: bool = False  # the chosen stay is longer than the requested --free range
    seen_latest: str | None = None  # the record's latest availability seenAt


@dataclass
class Matrix:
    nights: list[date]
    rows: list[Record]
    groups: list[tuple[str, list[Record]]] = field(default_factory=list)
    requested_free: set[str] = field(default_factory=set)
    arrivals_on: bool = False
    seen_oldest: str | None = None
    seen_newest: str | None = None
    price_basis_header: str = ""
    # When True, cells carry the currency/basis suffix (rows mix); otherwise
    # the header line carries one label and cells show only amount/Nn[*].
    prices_mix_label: bool = False
    name_width: int = DEFAULT_NAME_WIDTH
    price_width: int = PRICE_MIN_WIDTH
    terminal_width: int = NON_TTY_DEFAULT_WIDTH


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


# Price-row kinds we treat as a bookable stay. `cheapest` carries the cheapest
# stay starting a given day (any nights); week / quote / period / search-
# suggestion carry 7-night week prices and quotes. Undated "from" prices
# (`lowest`) are excluded on purpose — they are listed, not offered.
STAY_KINDS = (*WEEK_KINDS, "cheapest")


def _all_free(avail: dict[str, dict[str, Any]], start: date, nights: int) -> bool:
    """Every night in [start, start+nights) is `free` in `avail`."""
    for i in range(nights):
        iso = (start + timedelta(days=i)).isoformat()
        if avail.get(iso, {}).get("status") != "free":
            return False
    return True


def _price_covering_free(
    prices: list[dict[str, Any]],
    avail: dict[str, dict[str, Any]],
    free_start: date,
    free_end: date,
    currency: str | None,
) -> tuple[dict[str, Any] | None, bool]:
    """Cheapest offered stay whose check-in ≤ free_start, whose check-out ≥
    free_end, and whose nights are all free in `avail`. Returns (price, longer)
    where `longer` is True when the chosen stay runs past the requested range."""
    free_nights = (free_end - free_start).days
    best: dict[str, Any] | None = None
    for p in prices:
        if p.get("amount") is None or p.get("checkin") is None or p.get("nights") is None:
            continue
        if p["kind"] not in STAY_KINDS:
            continue
        if currency is not None and p.get("currency") != currency:
            continue
        try:
            checkin = date.fromisoformat(p["checkin"])
        except (TypeError, ValueError):
            continue
        checkout = checkin + timedelta(days=p["nights"])
        if checkin > free_start or checkout < free_end:
            continue
        if not _all_free(avail, checkin, p["nights"]):
            continue
        if best is None or p["amount"] < best["amount"]:
            best = p
    if best is None:
        return None, False
    longer = best["nights"] > free_nights
    return best, longer


def _price_at_checkin(
    prices: list[dict[str, Any]],
    avail: dict[str, dict[str, Any]],
    checkin: date,
    nights: int,
    currency: str | None,
) -> dict[str, Any] | None:
    """Cheapest 7-night week-style price with that exact check-in, whose
    nights are all free in `avail`. Returns None otherwise."""
    if not _all_free(avail, checkin, nights):
        return None
    iso = checkin.isoformat()
    hits = [
        p
        for p in prices
        if p.get("amount") is not None
        and p.get("checkin") == iso
        and p.get("nights") == nights
        and p["kind"] in WEEK_KINDS
        and (currency is None or p.get("currency") == currency)
    ]
    hits.sort(key=lambda p: p["amount"])
    return hits[0] if hits else None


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

    # Requested-free range. Can extend past --to; we load availability for the
    # union of the display range and the free range so --free beyond --to still
    # filters correctly (nights the matrix never shows are still used for the
    # free-check and for the price-covering stay search).
    free_start: date | None = None
    free_end: date | None = None
    free_iso: set[str] = set()
    if args.free:
        free_start, free_end = parse_range(args.free)
        free_iso = {
            (free_start + timedelta(days=i)).isoformat()
            for i in range((free_end - free_start).days)
        }
    # Availability query spans display ∪ free range
    spanned_lo = min(nights[0], free_start) if free_start else nights[0]
    spanned_hi = max(nights[-1], free_end - timedelta(days=1)) if free_end else nights[-1]

    destinations = {r.get("destination") or "" for r in rows}
    codes = locality_codes(root, {d for d in destinations if d})

    ids = [r["id"] for r in rows]
    avail: dict[str, dict[str, dict[str, Any]]] = {i: {} for i in ids}
    if ids and nights:
        qmarks = ",".join("?" * len(ids))
        q = (
            "SELECT effective_id, night, status, arrival, seenAt, windowFrom, windowTo "
            f"FROM availability WHERE effective_id IN ({qmarks}) "  # noqa: S608
            "AND night >= ? AND night <= ?"
        )
        for r in con.execute(q, [*ids, spanned_lo.isoformat(), spanned_hi.isoformat()]):
            avail[r[0]][r[1]] = {
                "status": r[2],
                "arrival": bool(r[3]),
                "seenAt": r[4],
                "windowFrom": r[5],
                "windowTo": r[6],
            }

    # Oldest+newest availability seenAt per record (for the header line)
    latest: dict[str, str] = {}
    oldest: dict[str, str] = {}
    if ids:
        qmarks = ",".join("?" * len(ids))
        q = (
            "SELECT effective_id, min(seenAt), max(seenAt) FROM availability "
            f"WHERE effective_id IN ({qmarks}) GROUP BY effective_id"  # noqa: S608
        )
        for eid, mn, mx in con.execute(q, ids):
            oldest[eid] = mn
            latest[eid] = mx

    # Requested-free filter: drop records that have any blocked/unknown night in the range.
    if free_iso:
        rows = [
            r
            for r in rows
            if all(avail[r["id"]].get(n, {}).get("status") == "free" for n in free_iso)
        ]

    # Guest min/max (--max-guests only here; --min-guests comes from list filters)
    max_g = getattr(args, "max_guests", None)
    if max_g is not None:
        rows = [r for r in rows if r.get("maxGuests") is None or r["maxGuests"] <= max_g]

    # Price for trailing column: no silent fallback.
    # With --free A..B: cheapest stay (week / quote / period / cheapest) whose
    #   checkin ≤ A and checkout ≥ B and whose nights are all free in `avail`.
    # Without --free: 7-night stay starting --price-checkin (default: first
    #   Saturday in range) and only if those 7 nights are free; else "–".
    currency = getattr(args, "currency", None)
    nights_week = 7
    checkin_default = _first_saturday(nights) if args.price_checkin is None else args.price_checkin
    rec_rows: list[Record] = []
    blocked_counts: dict[str, int] = {}
    for r in rows:
        prices = current_prices(con, r["id"])
        rec_avail = avail[r["id"]]
        price: dict[str, Any] | None = None
        longer = False
        if free_start is not None and free_end is not None:
            price, longer = _price_covering_free(prices, rec_avail, free_start, free_end, currency)
        elif checkin_default is not None:
            price = _price_at_checkin(prices, rec_avail, checkin_default, nights_week, currency)
        rec = Record(
            eid=r["id"],
            name=_short_name(r.get("name") or r["id"]),
            locality=r.get("locality"),
            code=_code_for(r.get("locality"), r.get("destination"), codes),
            guests=r.get("maxGuests"),
            nights=rec_avail,
            price=price,
            price_longer=longer,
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
            for b in buckets:
                if g is not None and b[0] <= g <= b[1]:
                    by_bucket[b].append(rec)
                    break
        groups = [(f"{lo}–{hi} guests", by_bucket[(lo, hi)]) for lo, hi in buckets]
    else:  # defensive
        groups = [("", rec_rows)]

    # Header "as seen" spans oldest..newest across shown rows
    shown_ids = {rec.eid for _, recs in groups for rec in recs}
    newest_values = [s for eid, s in latest.items() if eid in shown_ids]
    oldest_values = [s for eid, s in oldest.items() if eid in shown_ids]
    seen_newest = max(newest_values) if newest_values else None
    seen_oldest = min(oldest_values) if oldest_values else None

    # Price header label: use a single header label when every shown row has
    # the same currency+basis; otherwise leave the header neutral and suffix
    # each row's cell with its own currency+basis.
    pairs = {
        (rec.price["currency"], rec.price.get("basis"))
        for _, recs in groups
        for rec in recs
        if rec.price is not None
    }
    prices_mix = len(pairs) > 1
    if free_start is not None and free_end is not None:
        rule = f"cheapest stay covering {free_start}..{free_end}"
    elif checkin_default is not None:
        rule = f"week from {checkin_default} ({nights_week}n)"
    else:
        rule = "no price"
    if not prices_mix and pairs:
        cur, basis = next(iter(pairs))
        rule += f"  [{cur or '?'}, {basis or '?'}]"

    mat = Matrix(
        nights=nights,
        rows=[rec for _, recs in groups for rec in recs],
        groups=groups,
        requested_free=free_iso,
        arrivals_on=bool(getattr(args, "arrivals", False)),
        seen_oldest=seen_oldest,
        seen_newest=seen_newest,
        price_basis_header=rule,
        prices_mix_label=prices_mix,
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


def _price_cell(rec: Record, mix: bool) -> str:
    """Price cell text: `1'104/7n` (or `1'104/7n*` for longer-than-requested
    stays). With mixed currencies/bases the suffix is appended."""
    if not rec.price or rec.price.get("amount") is None:
        return "–"  # en dash
    amount = int(round(rec.price["amount"]))
    body = f"{amount:,}".replace(",", "'")
    body += f"/{rec.price['nights']}n"
    if rec.price_longer:
        body += "*"
    if mix:
        cur = rec.price.get("currency") or "?"
        basis = rec.price.get("basis") or "?"
        body += f" {cur},{basis}"
    return body


def _resolve_width(args) -> int:
    """`--width 0` → unlimited; otherwise the explicit value, else the
    terminal size, else 160 when stdout isn't a TTY (agents paste it)."""
    if args.width is not None:
        return UNLIMITED_WIDTH if args.width == 0 else args.width
    if not sys.stdout.isatty():
        return NON_TTY_DEFAULT_WIDTH
    cols = shutil.get_terminal_size(fallback=(NON_TTY_DEFAULT_WIDTH, 24)).columns
    return cols or NON_TTY_DEFAULT_WIDTH


def _fit_widths(mat: Matrix, width: int) -> tuple[int, int]:
    """Width budget: compute (name_width, price_width).

    Layout per row:
       <2 code> <1 sp> <name_width> <1 sp> <3 guests> <3 gap> <3n-1 matrix>
       <3 gap> <price_width>
    The weekday/basis header line adds `price_basis_header` after the matrix;
    its length is included in the fit so the name column shrinks first when
    the header wouldn't fit.
    """
    nights = len(mat.nights)
    matrix_w = 3 * nights - 1 if nights > 0 else 0
    cells = [_price_cell(rec, mat.prices_mix_label) for group in mat.groups for rec in group[1]]
    price_natural = max((len(c) for c in cells), default=PRICE_MIN_WIDTH)
    price_width = max(PRICE_MIN_WIDTH, price_natural)
    header_tail = len(mat.price_basis_header)  # appended after matrix
    # Fixed cost excluding the name column
    fixed = LABEL_LOC_WIDTH + 1 + 1 + LABEL_GUESTS_WIDTH + 3 + matrix_w + 3
    # Right-of-matrix must also host the longer of (price_width, header_tail)
    trailing = max(price_width, header_tail)
    cap = max((len(rec.name) for rec in mat.rows), default=DEFAULT_NAME_WIDTH)
    name_width = min(max(cap, MIN_NAME_WIDTH), DEFAULT_NAME_WIDTH)
    if fixed + name_width + trailing > width:
        name_width = width - fixed - trailing
    return name_width, price_width


def render(mat: Matrix, args, out=None) -> None:
    out = out or sys.stdout
    width = _resolve_width(args)
    name_width, price_width = _fit_widths(mat, width)
    if name_width < MIN_NAME_WIDTH:
        raise RecordError(
            f"terminal too narrow for {len(mat.nights)} nights at width {width}; "
            "narrow --from..--to or pass --width"
        )
    mat.name_width = name_width
    mat.price_width = price_width
    mat.terminal_width = width
    color = _use_color(args)
    glyphs = _glyphs(args)

    # Line 1: availability seen range across the shown rows
    if mat.seen_oldest and mat.seen_newest and mat.seen_oldest != mat.seen_newest:
        seen_line = f"availability seen {mat.seen_oldest} (oldest) … {mat.seen_newest} (newest)"
    elif mat.seen_newest:
        seen_line = f"availability as seen {mat.seen_newest}"
    else:
        seen_line = "availability: no data"
    print(f"{seen_line}, per listing latest detail lookup", file=out)

    label_pad = LABEL_LOC_WIDTH + 1 + mat.name_width + 1 + LABEL_GUESTS_WIDTH + 3  # +3 gap

    months = sorted({(d.year, d.month) for d in mat.nights})
    if len(months) > 1:
        print(" " * label_pad + _month_line(mat), file=out)
    elif mat.nights:
        d = mat.nights[0]
        tag = f"{MONTH_NAMES[d.month - 1]} {d.year}"
        print(" " * label_pad + tag, file=out)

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
            price = _price_cell(rec, mat.prices_mix_label)
            print(f"{label}   {body}   {price:>{mat.price_width}}", file=out)
        if not recs:
            print("(no records)", file=out)

    legend_bits = [
        f"{glyphs['blocked']} blocked",
        f"{glyphs['free']} free",
        f"{glyphs['unknown']} no data",
    ]
    if mat.requested_free:
        legend_bits.append(f"{glyphs['mark']} requested free")
    if mat.arrivals_on:
        legend_bits.append(f"{glyphs['arrival']} arrival allowed")
    if any(rec.price_longer for rec in mat.rows):
        legend_bits.append("* stay longer than requested")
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


# ---------------------------------------------------------------- JSON


def to_json(mat: Matrix) -> dict[str, Any]:
    return {
        "nights": [d.isoformat() for d in mat.nights],
        "requestedFree": sorted(mat.requested_free),
        "seenAtOldest": mat.seen_oldest,
        "seenAtNewest": mat.seen_newest,
        "priceRule": mat.price_basis_header,
        "pricesMixLabel": mat.prices_mix_label,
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
                        "priceLonger": rec.price_longer,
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
