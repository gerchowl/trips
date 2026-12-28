"""Packing lists: generic lists + personal overlays + per-trip extras -> trip checklist.

Merge order for a trip with ``packing: [ski, kids]``:

1. ``base`` (implied unless the trip sets ``noBase: true``), then each listed list:
   the generic list ``<generic-dir>/<list>.md`` with the personal overlay
   ``<overlay-dir>/<list>.md`` applied (``+ item`` adds, ``- item`` removes);
2. the trip's own ``## Packing extras``.

Items are deduplicated across lists by normalized text (first occurrence wins).
The result is written between ``<!-- trips:pack:start -->`` and
``<!-- trips:pack:end -->`` in the trip file; ticked items stay ticked.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .records import RecordError, read_frontmatter

START = "<!-- trips:pack:start -->"
END = "<!-- trips:pack:end -->"
EXTRAS_HEADING = "Packing extras"
REVIEW_HEADING = "Packing review"
PACKING_HEADING = "Packing"

_CHECK = re.compile(r"^\s*[-*]\s+\[( |x|X)\]\s+(?P<text>.+?)\s*$")
_PLAIN = re.compile(r"^\s*[-*]\s+(?P<text>.+?)\s*$")
_ADD = re.compile(r"^\s*\+\s+(?P<text>.+?)\s*$")
_H2 = re.compile(r"^##\s+(?P<title>.+?)\s*$")
_SUBHEAD = re.compile(r"^#{2,6}\s+(?P<title>.+?)\s*$")


class PackingError(ValueError):
    """A packing list or trip file cannot be used."""


def key(text: str) -> str:
    """Identity of an item: case- and whitespace-insensitive."""
    return " ".join(text.split()).casefold()


@dataclass
class Item:
    text: str
    source: str  # list name, or "extras"
    section: str | None = None


@dataclass
class Overlay:
    adds: list[Item] = field(default_factory=list)
    removes: set[str] = field(default_factory=set)


def parse_generic(path: Path, name: str) -> list[Item]:
    """`- [ ] item` (or `- item`) lines; `## section` headings group them; `# title` ignored."""
    items: list[Item] = []
    section: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            continue
        head = _SUBHEAD.match(line)
        if head:
            section = head["title"]
            continue
        m = _CHECK.match(line) or _PLAIN.match(line)
        if m:
            items.append(Item(m["text"], name, section))
    return items


def parse_overlay(path: Path, name: str) -> Overlay:
    """`+ item` adds, `- item` removes; `- [ ] item` also adds (copied from a generic list)."""
    overlay = Overlay()
    section: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            continue
        head = _SUBHEAD.match(line)
        if head:
            section = head["title"]
            continue
        if m := _ADD.match(line) or _CHECK.match(line):
            overlay.adds.append(Item(m["text"], name, section))
        elif m := _PLAIN.match(line):
            overlay.removes.add(key(m["text"]))
    return overlay


def available_lists(generic_dir: Path, overlay_dir: Path) -> list[str]:
    names = {
        p.stem
        for d in (generic_dir, overlay_dir)
        if d.is_dir()
        for p in d.glob("*.md")
        if p.stem.lower() != "readme"
    }
    return sorted(names)


def load_list(name: str, generic_dir: Path, overlay_dir: Path) -> list[Item]:
    generic, personal = generic_dir / f"{name}.md", overlay_dir / f"{name}.md"
    if not generic.is_file() and not personal.is_file():
        lists = ", ".join(available_lists(generic_dir, overlay_dir)) or "none"
        raise PackingError(f"unknown packing list {name!r}; available: {lists}")
    items = parse_generic(generic, name) if generic.is_file() else []
    if personal.is_file():
        overlay = parse_overlay(personal, name)
        # removals win, also over the overlay's own `+` lines
        items = [i for i in items + overlay.adds if key(i.text) not in overlay.removes]
    return items


# --- trip file -----------------------------------------------------------------------------


def sections(text: str) -> dict[str, list[str]]:
    """Lines under each `## heading` (up to the next `## ` heading), outside the generated block."""
    out: dict[str, list[str]] = {}
    current: str | None = None
    in_block = False
    for line in text.splitlines():
        if line.strip() == START:
            in_block = True
            continue
        if line.strip() == END:
            in_block = False
            continue
        if in_block:
            continue
        h = _H2.match(line)
        if h:
            current = h["title"]
            out.setdefault(current, [])
        elif current is not None:
            out[current].append(line)
    return out


def trip_lists(trip: Path) -> list[str]:
    meta = read_frontmatter(trip) or {}
    raw = meta.get("packing") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise PackingError(f"{trip}: `packing` must be a list of list names")
    names = [] if meta.get("noBase") is True else ["base"]
    for name in raw:
        if name not in names:
            names.append(name)
    return names


def extras(text: str) -> list[Item]:
    items = []
    for line in sections(text).get(EXTRAS_HEADING, []):
        m = _CHECK.match(line) or _PLAIN.match(line)
        if m:
            items.append(Item(m["text"], "extras"))
    return items


def merge(lists: list[str], generic_dir: Path, overlay_dir: Path, extra: list[Item]) -> list[Item]:
    seen: set[str] = set()
    merged: list[Item] = []
    for item in [i for name in lists for i in load_list(name, generic_dir, overlay_dir)] + extra:
        k = key(item.text)
        if k not in seen:
            seen.add(k)
            merged.append(item)
    return merged


def ticked(text: str) -> set[str]:
    """Keys of items ticked inside the generated block."""
    start, end = text.find(START), text.find(END)
    if start == -1 or end == -1 or end < start:
        return set()
    done = set()
    for line in text[start:end].splitlines():
        m = _CHECK.match(line)
        if m and line.split("[", 1)[1][0] in "xX":
            done.add(key(m["text"]))
    return done


def render(items: list[Item], done: set[str]) -> str:
    lines = [START]
    source = section = None
    for item in items:
        if item.source != source:
            source, section = item.source, None
            lines += ["", f"### {source}"]
        if item.section and item.section != section:
            section = item.section
            lines += ["", f"#### {section}"]
        mark = "x" if key(item.text) in done else " "
        lines.append(f"- [{mark}] {item.text}")
    lines += ["", END]
    return "\n".join(lines)


def apply_block(text: str, block: str) -> str:
    """Replace the generated block, or insert `## Packing` + block."""
    start, end = text.find(START), text.find(END)
    if start != -1 and end > start:
        return text[:start] + block + text[end + len(END) :]
    insert = f"## {PACKING_HEADING}\n\n{block}\n"
    m = re.search(rf"^## {re.escape(EXTRAS_HEADING)}\s*$", text, flags=re.M)
    if m:
        return text[: m.start()] + insert + "\n" + text[m.start() :]
    return text.rstrip("\n") + "\n\n" + insert


def pack(trip: Path, generic_dir: Path, overlay_dir: Path) -> tuple[str, str]:
    """Return (old text, new text) of the trip file."""
    text = trip.read_text(encoding="utf-8")
    items = merge(trip_lists(trip), generic_dir, overlay_dir, extras(text))
    return text, apply_block(text, render(items, ticked(text)))


# --- review -> overlay proposals ------------------------------------------------------------


def review_entries(text: str) -> tuple[list[tuple[str, str | None]], list[str]]:
    """`missed: item [@list]` / `unused: item` lines, or a `missed:` line followed by `- item`s."""
    missed: list[tuple[str, str | None]] = []
    unused: list[str] = []
    mode: str | None = None
    for line in sections(text).get(REVIEW_HEADING, []):
        if not line.strip():
            continue
        m = re.match(r"^\s*(?:[-*]\s+)?(missed|unused)\s*:\s*(?P<rest>.*)$", line, flags=re.I)
        if m:
            mode, rest = m[1].lower(), m["rest"].strip()
        elif mode and (bullet := _PLAIN.match(line)):
            rest = bullet["text"]
        else:
            mode = None
            continue
        if not rest:
            continue
        if mode == "missed":
            target = re.search(r"\s@(?P<list>[\w-]+)\s*$", rest)
            item = rest[: target.start()].strip() if target else rest
            missed.append((item, target["list"] if target else None))
        else:
            unused.append(rest)
    return missed, unused


@dataclass
class Proposal:
    overlay: str  # list name -> <overlay-dir>/<list>.md
    line: str  # "+ item" or "- item"
    note: str | None = None


def review(trip: Path, generic_dir: Path, overlay_dir: Path) -> tuple[list[Proposal], list[str]]:
    """Proposals for overlay files, plus notes about entries that map to nothing."""
    text = trip.read_text(encoding="utf-8")
    lists = trip_lists(trip)
    merged = {key(i.text): i for i in merge(lists, generic_dir, overlay_dir, extras(text))}
    primary = next((n for n in lists if n != "base"), lists[0] if lists else "base")
    missed, unused = review_entries(text)
    proposals: list[Proposal] = []
    notes: list[str] = []
    for item, target in missed:
        if key(item) in merged:
            notes.append(f"missed {item!r} is already on the {merged[key(item)].source} list")
            continue
        proposals.append(Proposal(target or primary, f"+ {item}"))
    for item in unused:
        hit = merged.get(key(item))
        if hit is None:
            notes.append(f"unused {item!r} is not on any list of this trip")
        elif hit.source == "extras":
            notes.append(f"unused {item!r} was a one-off extra; nothing to change")
        else:
            proposals.append(Proposal(hit.source, f"- {item}"))
    return proposals, notes


def apply_proposals(proposals: list[Proposal], overlay_dir: Path) -> list[Path]:
    """Append proposal lines to overlay files, skipping lines already present."""
    touched: list[Path] = []
    for name in dict.fromkeys(p.overlay for p in proposals):
        path = overlay_dir / f"{name}.md"
        existing = path.read_text(encoding="utf-8") if path.is_file() else f"# {name}\n"
        have = {" ".join(line.split()).casefold() for line in existing.splitlines()}
        new = [p.line for p in proposals if p.overlay == name]
        new = [line for line in new if " ".join(line.split()).casefold() not in have]
        if not new:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(existing.rstrip("\n") + "\n" + "\n".join(new) + "\n", encoding="utf-8")
        touched.append(path)
    return touched


# --- CLI ------------------------------------------------------------------------------------


def _run(args: argparse.Namespace) -> int:
    generic = args.generic_dir or args.root / ".trips" / "packing"
    overlay = args.overlay_dir or args.root / "packing"
    trip = args.trip
    try:
        if args.review:
            proposals, notes = review(trip, generic, overlay)
            for note in notes:
                print(f"note: {note}", file=sys.stderr)
            if not proposals:
                print("no overlay changes proposed")
                return 0
            for p in proposals:
                print(f"{(overlay / (p.overlay + '.md'))}: {p.line}")
            if args.apply:
                for path in apply_proposals(proposals, overlay):
                    print(f"updated {path}")
            else:
                print("\nProposals only; rerun with --apply to append them.")
            return 0
        old, new = pack(trip, generic, overlay)
    except (PackingError, RecordError, OSError) as exc:
        print(f"trips pack: {exc}", file=sys.stderr)
        return 1
    if args.dry_run:
        start, end = new.find(START), new.find(END)
        print(new[start : end + len(END)])
        return 0
    if new != old:
        trip.write_text(new, encoding="utf-8")
        print(f"packed {trip}")
    else:
        print(f"{trip}: up to date")
    return 0


def register(sub: argparse._SubParsersAction) -> None:
    """Add the `pack` subcommand to the `trips` CLI."""
    p = sub.add_parser("pack", help="merge packing lists into a trip checklist")
    p.add_argument("trip", type=Path, help="trip Markdown file")
    p.add_argument("--generic-dir", type=Path, default=None, help="default: <root>/.trips/packing")
    p.add_argument("--overlay-dir", type=Path, default=None, help="default: <root>/packing")
    p.add_argument("--dry-run", action="store_true", help="print the checklist, write nothing")
    p.add_argument(
        "--review", action="store_true", help="propose overlay +/- lines from ## Packing review"
    )
    p.add_argument("--apply", action="store_true", help="with --review: append the proposals")
    p.set_defaults(func=_run)
