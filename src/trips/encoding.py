"""Storage format v2: compact encoding of availability/prices plus `same-as` stubs.

**Lossless by construction.** For every observation `x`, writing
`encode_obs(x)` and reading `decode_obs(encode_obs(x))` returns an object
that is **exactly** equal to `x` when compared as canonical JSON with sorted
keys and **list order preserved**. Anything that would not round-trip
(unknown keys, non-standard shapes, out-of-range `nights`, duplicate
checkins, mixed kinds) is kept verbatim in an ordered passthrough slot — the
encoder never drops data.

Readers call `decode_obs(obs)` once at the log-reader boundary; the rest of
the codebase (index, views, calendar) keeps seeing the adapter-facing shape.
`encode_obs(obs)` is called on write. A `same_as` stub is a tiny record that
points at a prior full observation with the same content hash; `resolve_stub`
hydrates it back into a full observation using an in-file index.

See `schemas/observation.md` for the on-disk shapes.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

SCHEMA_VERSION = 2

# Allowed keys in an availability start entry — anything else forces passthrough.
_KNOWN_START_KEYS = {"date", "dayOffset", "nights", "minNights", "bookableEnds"}
# Allowed top-level availability keys we can lift into the compact shape — the
# rest is stashed under `extra` verbatim.
_KNOWN_AVAIL_KEYS = {"from", "to", "blocked", "starts", "granularity", "encoding"}


def _d(s: str) -> date:
    return date.fromisoformat(s)


def _s(d: date) -> str:
    return d.isoformat()


# ----------------------------------------------------------------- availability


def _is_sorted_unique(xs: list[str]) -> bool:
    for i in range(1, len(xs)):
        if xs[i - 1] >= xs[i]:
            return False
    return True


def _runs(dates: list[str]) -> list[list[Any]]:
    """`['2027-02-13','2027-02-14','2027-02-16']` -> `[['2027-02-13',2],['2027-02-16',1]]`.
    Caller must pass a strictly-ascending unique list (the `_is_sorted_unique`
    check lives at the encode boundary)."""
    if not dates:
        return []
    out: list[list[Any]] = []
    start = _d(dates[0])
    length = 1
    prev = start
    for s in dates[1:]:
        d = _d(s)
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
    """`[5,6,7,9,10]` -> bitmask integer. Caller must pass ints in [0, 62]
    ascending unique; otherwise the encoder falls back to passthrough."""
    m = 0
    for n in nights:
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


def _nights_compactable(nights: Any) -> bool:
    """True iff `nights` can round-trip through the bitmask: a list of ints in
    [0, 62], strictly ascending, no duplicates."""
    if not isinstance(nights, list):
        return False
    prev = -1
    for n in nights:
        if not isinstance(n, int) or isinstance(n, bool):
            return False
        if n <= prev or n < 0 or n > 62:
            return False
        prev = n
    return True


def _encode_start(st: Any, b: date) -> list[Any] | dict[str, Any]:
    """Return a compact row or `{"v": verbatim}` passthrough.

    Shapes (first that matches wins):
      [off, rawOff, mask]                    — modern simple
      [off, rawOff, 0, []]                   — explicit empty-nights flag
      [off, rawOff, 0, minNights, [endOff…]] — legacy bookableEnds+minNights
    """
    if not isinstance(st, dict):
        return {"v": st}
    keys = set(st.keys())
    if keys - _KNOWN_START_KEYS:
        return {"v": st}
    if "date" not in st or "dayOffset" not in st:
        # The compact row shape carries exactly `date` + `dayOffset`; if either
        # is absent we passthrough so decoding never fabricates a key.
        return {"v": st}
    date_s = st["date"]
    if not isinstance(date_s, str):
        return {"v": st}
    try:
        off = (_d(date_s) - b).days
    except ValueError:
        return {"v": st}
    raw_off = st["dayOffset"]
    if not isinstance(raw_off, int) or isinstance(raw_off, bool):
        return {"v": st}
    has_nights = "nights" in st
    nights = st.get("nights", []) if has_nights else []
    has_ends = "bookableEnds" in st
    has_min = "minNights" in st
    if has_ends:
        # Legacy compact row carries NO `nights` key on decode, so only
        # compact when the input also has none; otherwise passthrough.
        if has_nights:
            return {"v": st}
        if not has_min:
            return {"v": st}
        ends = st.get("bookableEnds") or []
        if not isinstance(ends, list) or not all(isinstance(e, str) for e in ends):
            return {"v": st}
        try:
            end_offs = [(_d(e) - b).days for e in ends]
        except ValueError:
            return {"v": st}
        min_n = st.get("minNights", 0)
        if not isinstance(min_n, int) or isinstance(min_n, bool):
            return {"v": st}
        # Preserve the bookableEnds order verbatim (we don't re-sort).
        return [off, raw_off, 0, min_n, end_offs]
    if has_min:
        # minNights without bookableEnds: not a known row shape.
        return {"v": st}
    # Pure nights path (modern) or explicit empty.
    if has_nights and nights == []:
        # Distinguishable row: nights was explicitly the empty list.
        return [off, raw_off, 0, []]
    if not _nights_compactable(nights):
        return {"v": st}
    return [off, raw_off, _pack_nights(nights)]


def _decode_start(row: Any, b: date) -> dict[str, Any]:
    if isinstance(row, dict) and "v" in row:
        return row["v"]
    if not isinstance(row, list) or len(row) < 3:
        raise ValueError(f"unknown compact start row shape: {row!r}")
    off, raw_off = row[0], row[1]
    d = _s(b + timedelta(days=off))
    if len(row) == 3:
        return {"date": d, "dayOffset": raw_off, "nights": _unpack_nights(row[2])}
    if len(row) == 4 and row[2] == 0 and row[3] == []:
        return {"date": d, "dayOffset": raw_off, "nights": []}
    if len(row) == 5 and row[2] == 0:
        _mask, min_n, end_offs = row[2], row[3], row[4]
        ends = [_s(b + timedelta(days=e)) for e in end_offs]
        # Legacy shape never had a `nights` key in production data — if an
        # entry does carry one, the encoder keeps it as passthrough.
        return {
            "date": d,
            "dayOffset": raw_off,
            "minNights": min_n,
            "bookableEnds": ends,
        }
    raise ValueError(f"unknown compact start row shape: {row!r}")


def encode_availability(av: Any, base: str | None = None) -> dict[str, Any]:
    """Base-anchored compact availability, or `{"v": verbatim}` passthrough when
    the input doesn't fit the compact shape (list-shaped availability,
    `granularity` other than `night`, non-string `from`, …)."""
    if not isinstance(av, dict):
        return {"v": av}
    g = av.get("granularity")
    if g not in (None, "night"):
        return {"v": av}
    from_s = av.get("from")
    to_s = av.get("to")
    if not isinstance(from_s, str) or not isinstance(to_s, str):
        return {"v": av}
    chosen_base = base if isinstance(base, str) else from_s
    try:
        b = _d(chosen_base)
    except ValueError:
        return {"v": av}
    has_blocked = "blocked" in av
    has_starts = "starts" in av
    blocked = av["blocked"] if has_blocked else []
    starts_in = av["starts"] if has_starts else []
    if has_blocked and (
        not isinstance(blocked, list) or not all(isinstance(x, str) for x in blocked)
    ):
        return {"v": av}
    if has_starts and not isinstance(starts_in, list):
        return {"v": av}
    # Blocked: RLE only when strictly ascending unique; else verbatim list.
    if has_blocked:
        if _is_sorted_unique(blocked):
            blocked_out: Any = _runs(blocked)
        else:
            blocked_out = {"v": blocked}
    # Starts: per-row passthrough preserves original order.
    starts_out: list[Any] = [_encode_start(st, b) for st in starts_in] if has_starts else []
    out: dict[str, Any] = {
        "base": _s(b),
        "from": from_s,
        "to": to_s,
    }
    if has_blocked:
        out["blocked"] = blocked_out
    if has_starts:
        out["starts"] = starts_out
    # Mark absence of either key explicitly so decode can round-trip it.
    missing: list[str] = []
    if not has_blocked:
        missing.append("blocked")
    if not has_starts:
        missing.append("starts")
    if missing:
        out["absent"] = missing
    if g == "night":
        out["g"] = "n"
    if "encoding" in av:
        out["enc_note"] = av["encoding"]
    extra = {k: v for k, v in av.items() if k not in _KNOWN_AVAIL_KEYS}
    if extra:
        out["extra"] = extra
    return out


def decode_availability(enc: dict[str, Any]) -> Any:
    if "v" in enc and "base" not in enc:
        return enc["v"]
    b = _d(enc["base"])
    out: dict[str, Any] = {
        "from": enc["from"],
        "to": enc["to"],
    }
    if enc.get("g") == "n":
        out["granularity"] = "night"
    if "enc_note" in enc:
        out["encoding"] = enc["enc_note"]
    absent = set(enc.get("absent", []))
    if "blocked" not in absent:
        blocked_enc = enc.get("blocked", [])
        if isinstance(blocked_enc, dict) and "v" in blocked_enc:
            out["blocked"] = list(blocked_enc["v"])
        else:
            out["blocked"] = _unruns(blocked_enc)
    if "starts" not in absent:
        out["starts"] = [_decode_start(row, b) for row in enc.get("starts", [])]
    if "extra" in enc:
        for k, v in enc["extra"].items():
            out[k] = v
    return out


def is_compact_availability(av: Any) -> bool:
    """A v2 compact availability object carries `base`; a full passthrough
    carries only `v`. v1 never has either shape."""
    if not isinstance(av, dict):
        return False
    return "base" in av or (set(av.keys()) == {"v"})


# ---------------------------------------------------------------------- prices


def _encode_price(p: Any, b: date) -> list[Any]:
    """Return one row: `["w", off, amt]`, `["c", off, amt, nights]`,
    `["n", {verbatim curve-note}]`, `["l", {verbatim lowest}]`, or
    `["v", verbatim]` for anything the compact form cannot express."""
    if not isinstance(p, dict):
        return ["v", p]
    k = p.get("kind")
    if k == "week":
        if set(p.keys()) != {"kind", "checkin", "amount"}:
            return ["v", p]
        checkin = p.get("checkin")
        amount = p.get("amount")
        if not isinstance(checkin, str) or not isinstance(amount, int | float):
            return ["v", p]
        try:
            off = (_d(checkin) - b).days
        except ValueError:
            return ["v", p]
        return ["w", off, amount]
    if k == "cheapest":
        allowed = {"kind", "checkin", "amount", "nights"}
        if set(p.keys()) - allowed:
            return ["v", p]
        checkin = p.get("checkin")
        amount = p.get("amount")
        nights = p.get("nights")
        if not isinstance(checkin, str) or not isinstance(amount, int | float):
            return ["v", p]
        if nights is not None and not (isinstance(nights, int) and not isinstance(nights, bool)):
            return ["v", p]
        try:
            off = (_d(checkin) - b).days
        except ValueError:
            return ["v", p]
        return ["c", off, amount, nights]
    # curve-note / lowest / anything else: keep verbatim, order preserved.
    return ["v", p]


def _decode_price(row: list[Any], b: date) -> Any:
    tag = row[0]
    if tag == "w":
        return {"kind": "week", "checkin": _s(b + timedelta(days=row[1])), "amount": row[2]}
    if tag == "c":
        out: dict[str, Any] = {
            "kind": "cheapest",
            "checkin": _s(b + timedelta(days=row[1])),
            "amount": row[2],
        }
        if row[3] is not None:
            out["nights"] = row[3]
        return out
    if tag == "v":
        return row[1]
    raise ValueError(f"unknown compact price row tag: {tag!r}")


def encode_prices(prices: Any, base: str | None = None) -> dict[str, Any]:
    """Columnar per-entry rows. Prices that aren't `week` or `cheapest`
    (curve-note, lowest, period quote, unknown) become `["v", verbatim]`
    rows — order is preserved exactly. If `prices` is not a list, the whole
    section is kept verbatim."""
    if not isinstance(prices, list):
        return {"v": prices}
    # Choose base from the first compactable checkin, else from `base` arg,
    # else epoch (unused if there are no compactable rows).
    if not isinstance(base, str):
        picked = None
        for p in prices:
            if isinstance(p, dict) and p.get("kind") in ("week", "cheapest"):
                c = p.get("checkin")
                if isinstance(c, str):
                    picked = c
                    break
        base = picked or "1970-01-01"
    try:
        b = _d(base)
    except ValueError:
        return {"v": prices}
    rows = [_encode_price(p, b) for p in prices]
    return {"base": base, "rows": rows}


def decode_prices(enc: Any) -> Any:
    if isinstance(enc, dict) and "v" in enc and "base" not in enc:
        return enc["v"]
    b = _d(enc["base"])
    return [_decode_price(row, b) for row in enc.get("rows", [])]


def is_compact_prices(pr: Any) -> bool:
    if not isinstance(pr, dict):
        return False
    return ("base" in pr and "rows" in pr) or (set(pr.keys()) == {"v"})


# ---------------------------------------------------------- observation shim


def encode_obs(obs: dict[str, Any], base: str | None = None) -> dict[str, Any]:
    """Return a copy of `obs` with availability/prices in the compact v2 form
    and `schemaVersion: 2` set. Unknown top-level keys and `fields` pass
    through verbatim — the encoder never drops data."""
    out = dict(obs)
    av_base = (
        base or (obs.get("availability", {}) or {}).get("from")
        if isinstance(obs.get("availability"), dict)
        else base
    )
    if "availability" in out and not is_compact_availability(out["availability"]):
        out["availability"] = encode_availability(out["availability"], av_base)
    if "prices" in out and not is_compact_prices(out["prices"]):
        out["prices"] = encode_prices(out["prices"], av_base)
    out["schemaVersion"] = SCHEMA_VERSION
    return out


def decode_obs(obs: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of `obs` with availability/prices in the adapter-facing
    shape. Idempotent: a v1 observation (no `base`, prices as list) is
    returned as-is apart from the copy. Stubs are left alone — call
    `resolve_stub` for those."""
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
    The stub's own `raw_hash` wins over the source's — it reflects the upstream
    payload at the stub's `seenAt`, not the source's."""
    out = dict(source_obs)
    out["source"] = stub["source"]
    out["sourceRef"] = stub["sourceRef"]
    out["view"] = stub.get("view", source_obs.get("view"))
    out["seenAt"] = stub["seenAt"]
    out["hash"] = stub["same_as"]
    out["same_as"] = stub["same_as"]
    if "raw_hash" in stub:
        out["raw_hash"] = stub["raw_hash"]
    elif "raw_hash" in source_obs:
        out["raw_hash"] = source_obs["raw_hash"]
    return out
