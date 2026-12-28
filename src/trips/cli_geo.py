"""`trips pois fetch`, `trips walk`, `trips map` — registered into the main parser."""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path
from urllib.error import URLError

from . import map as mapview
from . import pois, walk
from .records import RecordError

FROM_INDEX_HELP = "every effective record in the destination (listings too), not only place files"


def _positive(value: str) -> float:
    number = float(value)
    if not number > 0:
        raise argparse.ArgumentTypeError(f"must be > 0: {value}")
    return number


def _dest(path: str) -> Path:
    dest = Path(path).resolve()
    if not dest.is_dir():
        raise argparse.ArgumentTypeError(f"not a directory: {path}")
    return dest


def _fail(command: str, exc: Exception) -> int:
    print(f"trips {command}: {exc}", file=sys.stderr)
    return 1


def _cmd_pois_fetch(args: argparse.Namespace) -> int:
    try:
        path, generated, manual = pois.fetch(args.destination, args.from_file)
    except (RecordError, URLError, OSError, ValueError) as exc:
        return _fail("pois fetch", exc)
    counts: dict[str, int] = {}
    for p in pois.load_pois(args.destination):
        counts[p["kind"]] = counts.get(p["kind"], 0) + 1
    summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
    print(f"{path}: {generated} generated + {manual} manual ({summary})")
    return 0


def _cmd_walk(args: argparse.Namespace) -> int:
    try:
        data, source = walk.footways(args.destination, args.footways_file)
        engine = walk.OsmGraphEngine(walk.build_graph(data))
        elevation = (
            walk.NoElevation()
            if args.no_elevation
            else walk.SwisstopoProfile(args.destination / pois.POIS_DIR / "elevation-cache.json")
        )
        walks = walk.compute(
            args.destination,
            engine,
            elevation,
            per_kind=args.per_kind,
            factor=args.ski_boots,
            warn=lambda msg: print(f"trips walk: warning: {msg}", file=sys.stderr),
            from_index=args.from_index,
        )
        summary = walk.to_lift(
            walks,
            pois.load_destination(args.destination),
            timetable=walk.load_timetable(args.destination),
            at_boarding=walk.boarding_names(args.destination),
            on=args.date,
        )
        kept = 0
        if not args.from_index:
            walks, summary, kept = walk.keep_implicit(args.destination, walks, summary)
        path = walk.write_walks(args.destination, walks, source, summary)
    except (RecordError, URLError, OSError, ValueError) as exc:
        return _fail("walk", exc)
    places = len({w["place"] for w in walks})
    calls = getattr(elevation, "calls", 0)
    print(f"{path}: {len(walks)} walks for {places} place(s); {calls} elevation call(s)")
    if kept:
        print(
            f"trips walk: kept {kept} implicit record(s) from the previous walks.yml unchanged; "
            "use --from-index to recompute them",
            file=sys.stderr,
        )
    return 0


def _cmd_map(args: argparse.Namespace) -> int:
    try:
        path = mapview.write(args.destination, args.output, from_index=args.from_index)
    except (RecordError, OSError, ValueError) as exc:
        return _fail("map", exc)
    print(path)
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("pois", help="points of interest (lifts, navette, bus)").add_subparsers(
        dest="pois", required=True
    )
    fetch = p.add_parser("fetch", help="build pois.yml from OpenStreetMap (one Overpass query)")
    fetch.add_argument("destination", type=_dest, help="destination dir, e.g. destinations/x")
    fetch.add_argument("--from-file", type=Path, help="use a cached Overpass JSON, no network")
    fetch.set_defaults(func=_cmd_pois_fetch)

    w = sub.add_parser("walk", help="walking routes from places to the nearest POIs")
    w.add_argument("destination", type=_dest)
    w.add_argument("--from-index", action="store_true", help=FROM_INDEX_HELP)
    w.add_argument("--per-kind", type=int, default=walk.DEFAULT_PER_KIND, help="POIs per kind")
    w.add_argument(
        "--ski-boots",
        type=_positive,
        nargs="?",
        const=walk.SKI_BOOTS_FACTOR,
        default=1.0,
        help=f"minutes multiplier (flag alone: {walk.SKI_BOOTS_FACTOR})",
    )
    w.add_argument("--no-elevation", action="store_true", help="flat time estimate, no network")
    w.add_argument("--footways-file", type=Path, help="cached Overpass footway JSON")
    w.add_argument(
        "--date",
        type=date.fromisoformat,
        help="navette timetable period for this day (default: the main period)",
    )
    w.set_defaults(func=_cmd_walk)

    m = sub.add_parser("map", help="static HTML map of places, POIs and walks")
    m.add_argument("destination", type=_dest)
    m.add_argument("--from-index", action="store_true", help=FROM_INDEX_HELP)
    m.add_argument("-o", "--output", type=Path, help="default: <destination>/pois/map.html")
    m.set_defaults(func=_cmd_map)
