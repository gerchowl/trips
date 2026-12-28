"""`trips` command line."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import (
    __version__,
    cli_calendar,
    cli_geo,
    cli_views,
    dedup,
    diff,
    export,
    index,
    media,
    observations,
    packing,
)
from .records import RecordError


def _cmd_obs_add(args: argparse.Namespace) -> int:
    text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
    try:
        items = observations.parse_input(text)
        written, skipped = observations.add(args.root, args.source, items)
    except (RecordError, json.JSONDecodeError) as exc:
        print(f"trips obs add: rejected, nothing written: {exc}", file=sys.stderr)
        return 1
    path = observations.log_path(args.root, args.source).relative_to(args.root)
    print(f"{written} written, {skipped} duplicate(s) skipped -> {path}")
    return 0


def _build(args: argparse.Namespace) -> index.BuildResult | None:
    """Rebuild the index; bad files are skipped with a warning (fatal with --strict)."""
    try:
        return index.build(args.root, strict=args.strict)
    except RecordError as exc:
        print(f"trips: --strict: {exc}", file=sys.stderr)
        return None


def _cmd_index(args: argparse.Namespace) -> int:
    result = _build(args)
    if result is None:
        return 1
    counts = index.summary(result.path)
    print(f"{result.path.name}: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    if result.problems:
        print(f"{len(result.problems)} problem(s) skipped, see above", file=sys.stderr)
    return 0


def _cmd_dedup(args: argparse.Namespace) -> int:
    result = _build(args)  # always fresh: the index is derived data
    if result is None:
        return 1
    proposals = dedup.propose(dedup.load_units(result.path), args.max_distance, args.min_score)
    if args.json:
        json.dump([p.as_dict() for p in proposals], sys.stdout, indent=2)
        print()
        return 0
    if not proposals:
        print("no candidates")
        return 0
    for p in proposals:
        dist = "-" if p.distance_m is None else f"{p.distance_m:g} m"
        name = "-" if p.name_similarity is None else f"{p.name_similarity:.2f}"
        print(f"{p.score:.2f}  {p.a}  ~  {p.b}  (dist {dist}, name {name}, {','.join(p.flags)})")
    print("\nProposals only. Confirm a match by adding the listing as an alias of the place.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trips", description=__doc__)
    parser.add_argument("--version", action="version", version=f"trips {__version__}")
    parser.add_argument(
        "--root", type=Path, default=Path.cwd(), help="instance repo root (default: cwd)"
    )
    parser.add_argument("--strict", action="store_true", help="fail on any unreadable file or line")
    sub = parser.add_subparsers(dest="command", required=True)

    obs = sub.add_parser("obs", help="observation log").add_subparsers(dest="obs", required=True)
    add = obs.add_parser("add", help="validate and append observations")
    add.add_argument("source", help="source slug, e.g. rentalp")
    add.add_argument("file", help="JSON object, array or JSONL file; - for stdin")
    add.set_defaults(func=_cmd_obs_add)

    sub.add_parser("index", help="rebuild the SQLite index").set_defaults(func=_cmd_index)

    dd = sub.add_parser("dedup", help="propose same-unit candidates (never merges)")
    dd.add_argument("--json", action="store_true")
    dd.add_argument("--max-distance", type=float, default=dedup.DEFAULT_MAX_DISTANCE_M)
    dd.add_argument("--min-score", type=float, default=dedup.DEFAULT_MIN_SCORE)
    dd.set_defaults(func=_cmd_dedup)

    packing.register(sub)
    cli_geo.register(sub)
    cli_views.register(sub)
    cli_calendar.register(sub)
    media.register(sub)
    diff.register(sub)
    export.register(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.root = args.root.resolve()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
