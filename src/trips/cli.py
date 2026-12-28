"""`trips` command line."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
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


def _signed_pct(before: int, after: int) -> str:
    """Format the size change as "−50.0 %" (minus sign U+2212, not ASCII +/-)."""
    if before == 0:
        return "+0.0 %"
    pct = 100.0 * (after - before) / before
    sign = "−" if pct < 0 else "+"
    return f"{sign}{abs(pct):.1f} %"


def _cmd_obs_migrate(args: argparse.Namespace) -> int:
    """Migrate observations/<source>.jsonl from v1 to v2 (compact encoding).

    Lossless: every line round-trips (decoded v2 == v1 as canonical JSON with
    list order preserved); stored `hash` is kept as-is. With `--check`,
    nothing is written and a non-zero exit code means at least one line would
    fail the round-trip. A `.v1.bak` is kept under `$TMPDIR` with a UTC
    timestamp and never overwrites a previous backup; a no-op migrate on an
    all-v2 file writes no backup.
    """
    path = observations.log_path(args.root, args.source)
    if not path.exists():
        print(f"trips obs migrate: no log at {path}", file=sys.stderr)
        return 1
    backup_dir = None
    if not args.check:
        tmp_root = os.environ.get("TMPDIR") or tempfile.gettempdir()
        backup_dir = Path(tmp_root) / "trips-obs-migrate"
    try:
        result = observations.migrate_file(
            path,
            check=args.check,
            backup_dir=backup_dir,
            drop_truncated_tail=args.drop_truncated_tail,
        )
    except observations.TruncatedTail as exc:
        print(f"trips obs migrate: {path.relative_to(args.root)}: {exc}", file=sys.stderr)
        return 1
    except observations.MigrateMismatch as exc:
        print(f"trips obs migrate: {path.relative_to(args.root)}: {exc}", file=sys.stderr)
        return 1
    rel = path.relative_to(args.root)
    before, after = result["before_bytes"], result["after_bytes"]
    size_change = _signed_pct(before, after)
    if args.check:
        verb = "would migrate" if result["ok"] else "would abort"
    else:
        verb = "migrated" if result["migrated"] else "no-op (already v2)"
    print(f"trips obs migrate: {verb} {rel}: {before} → {after} bytes ({size_change})")
    for p in result["problems"]:
        print(f"trips obs migrate: {rel}: {p}", file=sys.stderr)
    if not args.check and result.get("backup_path"):
        print(f"trips obs migrate: v1 backup at {result['backup_path']}", file=sys.stderr)
    return 0


def _cmd_obs_show_v1(_: argparse.Namespace) -> int:
    """Private helper used only by `--strict` paths that don't go through
    migrate: refuse with the migration hint. Unused — kept to keep the
    v1-refusal contract explicit if a future command needs it."""
    return 1


def _build(args: argparse.Namespace) -> index.BuildResult | None:
    """Rebuild the index; bad files are skipped with a warning (fatal with --strict)."""
    try:
        return index.build(args.root, strict=args.strict)
    except RecordError as exc:
        print(f"trips: --strict: {exc}", file=sys.stderr)
        return None


def _cmd_index(args: argparse.Namespace) -> int:
    # A v1 observation log is always fatal — even without --strict — and must
    # never produce a (possibly empty) index. Pre-scan for the migration hint
    # so a casual `trips index` on a pre-migration repo exits non-zero without
    # touching the existing index file.
    for p in sorted(args.root.glob("observations/*.jsonl")):
        read_problems: list[str] = []
        _ = list(observations.iter_log(p, problems=read_problems))
        for msg in read_problems:
            if "schemaVersion 1" in msg:
                print(f"trips index: {msg}", file=sys.stderr)
                return 1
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

    migrate = obs.add_parser(
        "migrate", help="rewrite observations/<source>.jsonl in the compact v2 format"
    )
    migrate.add_argument("source", help="source slug, e.g. rentalp")
    migrate.add_argument(
        "--check",
        action="store_true",
        help="verify lossless round-trip only; write nothing; non-zero exit on mismatch",
    )
    migrate.add_argument(
        "--drop-truncated-tail",
        action="store_true",
        help="drop the final line if it is unreadable (truncated crash tail); "
        "only the final non-blank line, printed before dropping",
    )
    migrate.set_defaults(func=_cmd_obs_migrate)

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
