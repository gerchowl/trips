"""`trips export --out DIR`: versioned JSON contract for frontends.

Issue #23. Writes `DIR/trips-export.json` plus a small manifest file,
deterministically (sorted everywhere), so the same index produces byte-for-byte
the same file.

Two consumers in mind:

- a **self-hosted static page** that reads local media files (path strings);
- a **private artifact** that hotlinks the remote URLs because it cannot host
  bytes (copyright).

The schema is documented in `schemas/export.md`. The file carries
`contract.version`; consumers should refuse unknown majors.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import index, media
from .cli_views import Walks, current_prices, lift_minutes, lowest_listed, week_from
from .records import RecordError

CONTRACT_VERSION = "1.0.0"
EXPORT_FILE = "trips-export.json"


def _parse_includes(value: Any) -> Any:
    """`current_prices` passes `includes` through as a canonical-JSON string
    (because that's how the SQLite column stores it). The GUI wants an
    array, so parse it; pass non-strings through unchanged.
    """
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


# ---------------------------------------------------------------- shape


def _load_manifest(media_root: Path) -> dict[tuple, dict[str, Any]]:
    """Latest manifest entry per (source, sourceRef, id, size), any format."""
    out: dict[tuple, dict[str, Any]] = {}
    for e in media.read_manifest(media_root):
        key = (e.get("source"), e.get("sourceRef"), e.get("id"), e.get("size"))
        out[key] = e
    return out


def _image_local_path(e: dict[str, Any], media_root: Path, out_dir: Path) -> str | None:
    fmt = e.get("format")
    ext = {"webp": "webp", "avif": "avif", "jpeg": "jpg"}.get(fmt or "", fmt or "bin")
    if fmt == "passthrough":
        from urllib.parse import urlparse

        path = urlparse(e.get("url") or "").path
        ext = (path.rsplit(".", 1)[-1] or "bin").lower()
    rel = Path(e["source"]) / e["sourceRef"] / f"{e['id']}-{e['size']}.{ext}"
    abs_path = media_root / rel
    if not abs_path.exists():
        return None
    try:
        # Posix-like relative path for the consumer; relative to the export dir.
        return (abs_path.resolve().relative_to(out_dir.resolve())).as_posix()
    except ValueError:
        # out_dir is not a parent; fall back to the path relative to media_root.
        return (Path("media") / rel).as_posix()


def _image_entry(
    img: dict[str, Any],
    source: str,
    source_ref: str,
    manifest: dict[tuple, dict[str, Any]],
    media_root: Path,
    out_dir: Path,
) -> dict[str, Any]:
    """Build the export entry for one image: always list sizes; include local
    path when pulled, else only the remote URLs (copyright: never host bytes
    the user didn't opt into)."""
    sizes_remote = img.get("sizes") or {}
    sizes: dict[str, dict[str, Any]] = {}
    for size in ("orig", "lg", "md", "sm"):
        url = img.get("url") if size == "orig" else sizes_remote.get(size)
        if not isinstance(url, str):
            continue
        entry: dict[str, Any] = {"url": url}
        key = (source, source_ref, img.get("id"), size)
        manifest_row = manifest.get(key)
        if manifest_row:
            local = _image_local_path(manifest_row, media_root, out_dir)
            if local is not None:
                entry["local"] = local
                if manifest_row.get("width"):
                    entry["width"] = manifest_row["width"]
                if manifest_row.get("height"):
                    entry["height"] = manifest_row["height"]
                if manifest_row.get("format"):
                    entry["format"] = manifest_row["format"]
                if manifest_row.get("outputBytes"):
                    entry["bytes"] = manifest_row["outputBytes"]
                if manifest_row.get("sha256"):
                    entry["originalSha256"] = manifest_row["sha256"]
        sizes[size] = entry
    return {
        "id": img.get("id"),
        "main": bool(img.get("main")),
        "aspect": img.get("aspect"),
        "sizes": sizes,
    }


def _record_dict(
    con: sqlite3.Connection, eid: str, row: dict[str, Any], walks: Walks
) -> dict[str, Any]:
    fields = [
        {
            "field": r["field"],
            "value": json.loads(r["value"]),
            "origin": r["origin"],
            "fromSource": r["fromSource"],
            "fromRef": r["fromRef"],
            "fromView": r["fromView"],
            "seenAt": r["seenAt"],
        }
        # `images` is emitted at the top level of the record instead, so the
        # same list does not appear twice in one record.
        for r in con.execute(
            "SELECT * FROM effective_fields WHERE id=? AND field != 'images' ORDER BY field",
            (eid,),
        )
    ]
    conflicts = [
        {
            "field": r["field"],
            "kind": r["kind"],
            "value": json.loads(r["value"]),
            "origin": r["origin"],
            "fromSource": r["fromSource"],
            "fromRef": r["fromRef"],
            "fromView": r["fromView"],
            "seenAt": r["seenAt"],
            "chosen": bool(r["chosen"]),
        }
        for r in con.execute(
            "SELECT * FROM conflicts WHERE id=? ORDER BY field, kind, chosen DESC, seenAt DESC",
            (eid,),
        )
    ]
    listings = [
        {
            "source": r["source"],
            "sourceRef": r["sourceRef"],
            "views": json.loads(r["views"]),
            "lastSeen": r["lastSeen"],
        }
        for r in con.execute(
            "SELECT * FROM listings WHERE effective_id=? ORDER BY source, sourceRef", (eid,)
        )
    ]
    nights = [
        {
            "night": r["night"],
            "status": r["status"],
            "arrival": bool(r["arrival"]),
            "source": r["source"],
            "sourceRef": r["sourceRef"],
            "windowFrom": r["windowFrom"],
            "windowTo": r["windowTo"],
        }
        for r in con.execute(
            "SELECT * FROM availability WHERE effective_id=? ORDER BY night", (eid,)
        )
    ]
    prices = current_prices(con, eid)
    prices_out = [
        {
            "kind": p["kind"],
            "checkin": p["checkin"],
            "nights": p["nights"],
            "amount": p["amount"],
            "currency": p["currency"],
            "basis": p["basis"],
            "includes": _parse_includes(p.get("includes")),
            "isoWeek": p["isoWeek"],
            "seasonTag": p["seasonTag"],
            "status": p["status"],
            "seenAt": p["seenAt"],
            "source": p["source"],
            "sourceRef": p["sourceRef"],
        }
        for p in prices
    ]
    walk = walks.summary(row.get("destination"), eid)
    to_lift_minutes = lift_minutes((walk or {}).get("toLift"))
    return {
        "id": eid,
        "implicit": bool(row["implicit"]),
        "place": row["place"],
        "destination": row["destination"],
        "name": row["name"],
        "locality": row["locality"],
        "geo": (
            {"lat": row["lat"], "lon": row["lon"]}
            if row["lat"] is not None and row["lon"] is not None
            else None
        ),
        "beds": row["beds"],
        "bedrooms": row["bedrooms"],
        "maxGuests": row["maxGuests"],
        "numberOfRooms": row["numberOfRooms"],
        "pets": row["pets"],
        "hasParking": bool(row["hasParking"]) if row["hasParking"] is not None else None,
        "status": row["status"],
        "score": row["score"],
        "lastSeen": row["lastSeen"],
        "fields": fields,
        "conflicts": conflicts,
        "listings": listings,
        "availability": nights,
        "prices": prices_out,
        "weekFrom": week_from(prices),
        "lowestListed": lowest_listed(con, eid),
        "walk": walk,
        "toLiftMinutes": to_lift_minutes,
    }


# ---------------------------------------------------------------- entry


def build_export(
    root: Path,
    index_path: Path,
    out_dir: Path,
    media_root: Path | None = None,
) -> dict[str, Any]:
    """Return the full export dict; the CLI writes it to `out_dir/trips-export.json`.

    Pure function: no writes, no state. The record list is sorted by id, and
    every list within a record is sorted, so a re-run over the same index
    produces an identical dict.
    """
    media_root = media_root or (root / media.MEDIA_DIR)
    manifest = _load_manifest(media_root)
    con = sqlite3.connect(index_path)
    con.row_factory = sqlite3.Row
    try:
        walks = Walks(root)
        records: list[dict[str, Any]] = []
        for row in con.execute("SELECT * FROM effective ORDER BY id"):
            row_d = dict(row)
            record = _record_dict(con, row_d["id"], row_d, walks)
            # Attach images (gallery) with local path when pulled. Read
            # `images` directly from effective_fields so _record_dict can
            # safely drop it from its `fields` list (no double emission).
            images_row = con.execute(
                "SELECT value, fromSource, fromRef FROM effective_fields "
                "WHERE id=? AND field='images'",
                (row_d["id"],),
            ).fetchone()
            images_out: list[dict[str, Any]] = []
            if images_row:
                try:
                    value = json.loads(images_row["value"])
                except json.JSONDecodeError:
                    value = None
                src = images_row["fromSource"]
                ref = images_row["fromRef"]
                if isinstance(value, list) and src and ref:
                    for img in value:
                        if isinstance(img, dict):
                            images_out.append(
                                _image_entry(img, src, ref, manifest, media_root, out_dir)
                            )
            record["images"] = images_out
            records.append(record)

        return {
            "contract": {
                "name": "trips/export",
                "version": CONTRACT_VERSION,
                "generatedAt": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            "counts": {"records": len(records)},
            "records": records,
        }
    finally:
        con.close()


def write_export(
    root: Path,
    out_dir: Path,
    *,
    strict: bool = False,
    media_root: Path | None = None,
    stamp: str | None = None,
    pretty: bool = False,
) -> tuple[Path, int, str]:
    """Write `out_dir/trips-export.json` atomically. Returns (path, bytes, sha256).

    `stamp` overrides `contract.generatedAt` (so tests get a stable hash).
    `pretty` indents with 2 spaces for human-readable snapshots; the default
    is compact JSON (smaller, faster to parse).
    """
    idx = index.build(root, strict=strict)
    out_dir.mkdir(parents=True, exist_ok=True)
    data = build_export(root, idx.path, out_dir, media_root=media_root)
    if stamp is not None:
        data["contract"]["generatedAt"] = stamp
    if pretty:
        body = json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2)
    else:
        body = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    path = out_dir / EXPORT_FILE
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(body + "\n", encoding="utf-8")
    tmp.replace(path)
    return path, len(body) + 1, "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def _cmd_export(args: argparse.Namespace) -> int:
    root: Path = args.root
    try:
        path, size, sha = write_export(
            root,
            Path(args.out),
            strict=args.strict,
            stamp=args.stamp,
            pretty=args.pretty,
        )
    except RecordError as exc:
        print(f"trips export: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {path} ({size:,} bytes, {sha})")
    return 0


def register(sub) -> None:
    p = sub.add_parser(
        "export",
        help="write a versioned JSON contract for frontends (deterministic)",
    )
    p.add_argument("--out", required=True, help="output directory")
    p.add_argument(
        "--stamp",
        default=None,
        help="override contract.generatedAt (for reproducible snapshots)",
    )
    p.add_argument(
        "--pretty",
        action="store_true",
        help="2-space indent (readable); default is compact JSON",
    )
    p.set_defaults(func=_cmd_export)
