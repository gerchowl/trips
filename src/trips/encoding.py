"""Storage format v2: compact encoding of availability/prices plus `same-as` stubs.

Lossless over the three live starter shapes (modern `{date,dayOffset,nights}`,
legacy `nights: []` flag, and the oldest `bookableEnds+minNights` form).

Readers call `decode_obs(obs)` once at the log-reader boundary; the rest of the
codebase (index, views, calendar) keeps seeing today's in-memory shape.
`encode_obs(obs)` is called on write. A `same_as` stub is a tiny record that
points at a prior full observation with the same content hash; `resolve_stub`
hydrates it back into a full observation using an in-file index.

See `schemas/observation.md` for the on-disk shapes.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

SCHEMA_VERSION = 2


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _s(d: date) -> str:
    return d.isoformat()


# ---------------------------------------------------------------- availability


def _runs(dates: list[str]) -> list[list[Any]]:
    """`['2027-02-13','2027-02-14','2027-02-16']` -> `[['2027-02-13',2],['2027-02-16',1]]`."""
    if not dates:
        return []
    ds = sorted({_d(x) for x in dates})
    out: list[list[Any]] = []
    start = ds[0]
    length = 1
    prev = ds[0]
    for d in ds[1:]:
        if d == prev + timedelta(days=1):
            length += 1
        else:
            out.append([_s(start), length])
            start = d
            length = 1
        prev = d
    out.append([_s(start), length])
    return out


def _unruns(rl: list[list[Any]]) -> list[str]:
    out: list[str] = []
    for s, n in rl:
        d = _d(s)
        for i in range(n):
            out.append(_s(d + timedelta(days=i)))
    return out


def _pack_nights(nights: list[int]) -> int:
    """`[5,6,7,9,10]` -> bitmask integer. Legal nights are 1..30, fits in 32-bit."""
    m = 0
    for n in nights:
        if not isinstance(n, int) or n < 0 or n > 62:
            raise ValueError(f"nights entry out of range (0..62): {n!r}")
        m |= 1 << n
    return m


def _unpack_nights(m: int) -> list[int]:
    out: list[int] = []
    i = 0
    while m:
        if m & 1:
            out.append(i)
        m >>= 1
        i += 1
    return out


def encode_availability(av: dict[str, Any], base: str | None = None) -> dict[str, Any]:
    """Base-anchored compact availability.

    Starter shapes for `starts[i]`:

    - `[off, rawOff, nightsBitmask]`                            # modern
    - `[off, rawOff, 0, []]`                                    # explicit empty nights flag
    - `[off, rawOff, 0, minNights, [endOff, endOff, ...]]`      # legacy: bookableEnds+minNights

    `off` is days from `base`; `rawOff` is the source's opaque `dayOffset`.
    Blocked nights are run-length encoded as `[isoDate, runLength]`.
    """
    base = base or av["from"]
    b = _d(base)
    out: dict[str, Any] = {"base": _s(b), "from": av["from"], "to": av["to"]}
    if av.get("granularity") == "night":
        out["g"] = "n"
    if "encoding" in av:
        out["enc_note"] = av["encoding"]
    out["blocked"] = _runs(av.get("blocked", []))
    starts: list[list[Any]] = []
    for st in av.get("starts", []):
        d = _d(st["date"])
        off = (d - b).days
        raw_off = st.get("dayOffset", 0)
        if "bookableEnds" in st:
            end_offs = [(_d(e) - b).days for e in st["bookableEnds"]]
            starts.append([off, raw_off, 0, st.get("minNights", 0), end_offs])
        else:
            nights = st.get("nights", [])
            if "nights" in st and not nights:
                starts.append([off, raw_off, 0, []])
            else:
                starts.append([off, raw_off, _pack_nights(nights)])
    out["starts"] = starts
    return out


def decode_availability(enc: dict[str, Any]) -> dict[str, Any]:
    b = _d(enc["base"])
    av: dict[str, Any] = {
        "from": enc["from"],
        "to": enc["to"],
        "blocked": _unruns(enc.get("blocked", [])),
        "starts": [],
    }
    if enc.get("g") == "n":
        av["granularity"] = "night"
    if "enc_note" in enc:
        av["encoding"] = enc["enc_note"]
    for row in enc.get("starts", []):
        off, raw_off = row[0], row[1]
        d = _s(b + timedelta(days=off))
        if len(row) == 3:
            mask = row[2]
            av["starts"].append({"date": d, "dayOffset": raw_off, "nights": _unpack_nights(mask)})
        elif len(row) == 4:
            av["starts"].append({"date": d, "dayOffset": raw_off, "nights": []})
        elif len(row) == 5:
            _mask, min_n, end_offs = row[2], row[3], row[4]
            ends = [_s(b + timedelta(days=e)) for e in end_offs]
            av["starts"].append(
                {
                    "date": d,
                    "dayOffset": raw_off,
                    "minNights": min_n,
                    "bookableEnds": ends,
                    "nights": [],
                }
            )
        else:
            raise ValueError(f"unknown compact starts row shape, {len(row)} cols: {row!r}")
    return av


def is_compact_availability(av: Any) -> bool:
    """A v2 compact availability object carries `base`; v1 never does."""
    return isinstance(av, dict) and "base" in av and "starts" in av


# ---------------------------------------------------------------------- prices


def encode_prices(prices: list[dict[str, Any]], base: str | None = None) -> dict[str, Any]:
    """Columnar per-checkin rows; header entries (`curve-note`, `lowest`,
    period quotes) are kept as-is.

    `rows[i]`: `[dayOffsetFromBase, weekAmount|null, cheapestAmount|null, cheapestNights|null]`.
    """
    note = None
    lowest = None
    quotes: list[dict[str, Any]] = []
    by_checkin: dict[int, list[Any]] = {}
    all_dates: list[str] = []
    for p in prices:
        k = p.get("kind")
        if k in ("week", "cheapest"):
            all_dates.append(p["checkin"])
    if base is None:
        base = min(all_dates) if all_dates else "1970-01-01"
    b = _d(base)
    for p in prices:
        k = p.get("kind")
        if k == "curve-note":
            note = p
        elif k == "lowest":
            lowest = p
        elif k == "week":
            off = (_d(p["checkin"]) - b).days
            row = by_checkin.setdefault(off, [None, None, None])
            row[0] = p["amount"]
        elif k == "cheapest":
            off = (_d(p["checkin"]) - b).days
            row = by_checkin.setdefault(off, [None, None, None])
            row[1] = p["amount"]
            row[2] = p.get("nights")
        else:
            quotes.append(p)
    rows = sorted([[off, *vals] for off, vals in by_checkin.items()])
    out: dict[str, Any] = {"base": base, "rows": rows}
    if note is not None:
        out["note"] = note
    if lowest is not None:
        out["lowest"] = lowest
    if quotes:
        out["quotes"] = quotes
    return out


def decode_prices(enc: dict[str, Any]) -> list[dict[str, Any]]:
    b = _d(enc["base"])
    out: list[dict[str, Any]] = []
    if "note" in enc:
        out.append(enc["note"])
    if "lowest" in enc:
        out.append(enc["lowest"])
    for q in enc.get("quotes", []):
        out.append(q)
    for off, wk, cheap, cheap_nights in enc.get("rows", []):
        d = _s(b + timedelta(days=off))
        if wk is not None:
            out.append({"kind": "week", "checkin": d, "amount": wk})
        if cheap is not None:
            row: dict[str, Any] = {"kind": "cheapest", "checkin": d, "amount": cheap}
            if cheap_nights is not None:
                row["nights"] = cheap_nights
            out.append(row)
    return out


def is_compact_prices(pr: Any) -> bool:
    """A v2 compact prices object carries `base` and `rows`; v1 is a list."""
    return isinstance(pr, dict) and "rows" in pr and "base" in pr


# ---------------------------------------------------------- observation shim


def encode_obs(obs: dict[str, Any], base: str | None = None) -> dict[str, Any]:
    """Return a copy of `obs` with availability/prices in the compact v2 form and
    `schemaVersion: 2` set."""
    out = dict(obs)
    base = base or (obs.get("availability", {}) or {}).get("from")
    if isinstance(out.get("availability"), dict) and not is_compact_availability(
        out["availability"]
    ):
        out["availability"] = encode_availability(out["availability"], base)
    if isinstance(out.get("prices"), list):
        out["prices"] = encode_prices(out["prices"], base)
    out["schemaVersion"] = SCHEMA_VERSION
    return out


def decode_obs(obs: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of `obs` with availability/prices in today's shape.

    Idempotent: a v1 observation (no `base`, prices as list) is returned as-is
    apart from the copy. Stubs are left alone — call `resolve_stub` for those.
    """
    out = dict(obs)
    out.pop("schemaVersion", None)
    av = out.get("availability")
    if is_compact_availability(av):
        out["availability"] = decode_availability(av)
    pr = out.get("prices")
    if is_compact_prices(pr):
        out["prices"] = decode_prices(pr)
    return out


def is_stub(obs: dict[str, Any]) -> bool:
    return "same_as" in obs


def resolve_stub(stub: dict[str, Any], source_obs: dict[str, Any]) -> dict[str, Any]:
    """Hydrate a `same_as` stub with the content of the observation it refers to.

    `seenAt` comes from the stub; `fields`/`availability`/`prices`/`hash` come
    from `source_obs` (which must have been decoded already). `source_obs` is
    typically the previous full observation with the matching content hash.
    """
    out = dict(source_obs)
    out["source"] = stub["source"]
    out["sourceRef"] = stub["sourceRef"]
    out["view"] = stub.get("view", source_obs.get("view"))
    out["seenAt"] = stub["seenAt"]
    out["hash"] = stub["same_as"]
    out["same_as"] = stub["same_as"]
    return out
