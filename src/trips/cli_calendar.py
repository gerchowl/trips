"""`trips calendar`: ASCII night-by-night availability matrix.

Reuses `trips list` filters; adds night-range and grouping. See
`src/trips/calendar.py` for the renderer and data model.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

from . import calendar as cal
from . import index
from .cli_views import DEFAULT_CURRENCY, Walks
from .records import RecordError


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {value!r} ({exc})") from exc


def _index_is_fresh(root: Path) -> bool:
    """True iff `.trips-index.sqlite` is newer than every source file it
    derives from (observations, place frontmatter, destination READMEs,
    seasons.yml). Keeps `trips calendar` fast on an unchanged repo."""
    idx = root / index.INDEX_NAME
    if not idx.exists():
        return False
    idx_mtime = idx.stat().st_mtime
    patterns = (
        "observations/*.jsonl",
        "destinations/*/places/*.md",
        "destinations/*/README.md",
    )
    for pattern in patterns:
        for p in root.glob(pattern):
            try:
                if p.stat().st_mtime > idx_mtime:
                    return False
            except FileNotFoundError:
                continue
    seasons_yml = root / "seasons.yml"
    if seasons_yml.exists() and seasons_yml.stat().st_mtime > idx_mtime:
        return False
    return True


def _cmd_calendar(args: argparse.Namespace) -> int:
    if args.reindex or not _index_is_fresh(args.root):
        try:
            result = index.build(args.root, strict=args.strict)
        except RecordError as exc:
            print(f"trips: --strict: {exc}", file=sys.stderr)
            return 1
        index_path = result.path
    else:
        index_path = args.root / index.INDEX_NAME
    # list_data expects a handful of attrs it looks up with getattr()/attribute;
    # calendar inherits all list filters, so we fill the gaps the list parser
    # would otherwise default.
    args.from_ = args.from_date
    args.to = args.to_date or (args.from_date + timedelta(days=cal.DEFAULT_NIGHTS))
    args.week = None  # calendar is not weekly
    args.max_price = None
    # Keep `args.sort` for the calendar's own ordering (blocked|price|name);
    # list_data is called with a neutral sort via build_matrix.
    con = _connect(index_path)
    try:
        mat, notes = cal.build_matrix(con, args, Walks(args.root), args.root)
    except RecordError as exc:
        print(f"trips calendar: {exc}", file=sys.stderr)
        return 1
    finally:
        con.close()
    for note in notes:
        print(f"trips calendar: note: {note}", file=sys.stderr)
    if args.json:
        json.dump(cal.to_json(mat), sys.stdout, indent=2, ensure_ascii=False)
        print()
        return 0
    try:
        cal.render(mat, args)
    except RecordError as exc:
        print(f"trips calendar: {exc}", file=sys.stderr)
        return 1
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    c = sub.add_parser(
        "calendar",
        help="night-by-night availability matrix across effective records",
        description=__doc__,
    )
    c.add_argument(
        "--from", dest="from_date", type=_parse_date, required=True, help="YYYY-MM-DD, first night"
    )
    c.add_argument(
        "--to",
        dest="to_date",
        type=_parse_date,
        help="YYYY-MM-DD, end (exclusive). Default: 14 nights from --from",
    )
    c.add_argument(
        "--free",
        metavar="A..B",
        help="require every night in [A, B) free; A..B may extend past --to",
    )
    c.add_argument("--arrivals", action="store_true", help="mark arrival-allowed free nights")
    c.add_argument("--ascii", action="store_true", help="ASCII-safe glyphs (#.?*)")
    c.add_argument("--no-color", action="store_true", help="disable ANSI color even on a TTY")
    c.add_argument("--json", action="store_true", help="emit the matrix as JSON data")
    c.add_argument(
        "--width",
        type=int,
        help="override terminal width (columns); 0 means unlimited",
    )
    c.add_argument(
        "--reindex",
        action="store_true",
        help="force an index rebuild; by default the index is reused when "
        "newer than every observation/place/README",
    )
    # Trailing price column choice
    c.add_argument(
        "--price-checkin",
        type=_parse_date,
        metavar="DATE",
        help="pick the 7-night week price with this check-in (default: first "
        "Saturday in range); the stay must be free in the availability matrix",
    )
    # --- list filters, reused ---
    c.add_argument("--destination")
    c.add_argument("--locality")
    c.add_argument("--min-beds", type=int)
    c.add_argument("--min-bedrooms", type=int)
    c.add_argument("--min-guests", type=int)
    c.add_argument("--max-guests", type=int)
    c.add_argument("--pets", choices=["allowed", "on-request", "forbidden", "unknown"])
    c.add_argument("--parking", action="store_true")
    c.add_argument("--max-to-lift", type=float, metavar="MIN")
    c.add_argument("--include-unknown", action="store_true")
    c.add_argument(
        "--currency",
        default=DEFAULT_CURRENCY,
        help=f"currency for the trailing price column (default {DEFAULT_CURRENCY})",
    )
    group = c.add_mutually_exclusive_group()
    group.add_argument("--implicit", dest="implicit", action="store_const", const=True)
    group.add_argument("--places", dest="implicit", action="store_const", const=False)
    c.set_defaults(implicit=None)
    # Grouping
    c.add_argument(
        "--group-by",
        choices=["none", "locality", "guests"],
        default="none",
    )
    c.add_argument(
        "--guest-buckets",
        default="2-4,6-10",
        help="comma-separated LO-HI buckets when --group-by=guests; records "
        "outside every bucket are dropped",
    )
    c.add_argument(
        "--sort",
        choices=["blocked", "price", "name"],
        default="blocked",
        help="within each group (default: most blocked nights in range first)",
    )
    c.set_defaults(func=_cmd_calendar)
