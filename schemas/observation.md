# Observation

One line in `observations/<source>.jsonl` (instance repo): what one channel
showed for one listing, in one kind of lookup, at one moment. Append-only,
written by `trips obs add <source> <file|->`; never edited by hand. Portals
rarely expose past availability or prices, so this log *is* the history.

## Views

`view` says which lookup produced the observation. Observations of different
views of the same listing are never compared with each other (`latest()`,
`changed()` and the duplicate check all key on `source`, `sourceRef`, `view`).

| view | from | typically carries |
|---|---|---|
| `search` | a result list | a few `fields` (name, coordinates, counts, "from" price) |
| `detail` (default) | the listing page | full `fields`, `availability` |
| `quote` | a price for given dates | `prices`; `fields` empty or only name/url |

Search result:

```json
{"source": "some-portal", "sourceRef": "listing-1", "view": "search",
 "seenAt": "2027-01-02T10:00:00+01:00",
 "fields": {"title": "Chalet Example", "coordinates": [46.0, 7.0], "maxGuests": 6}}
```

Listing detail:

```json
{"source": "some-portal", "sourceRef": "listing-1", "view": "detail",
 "seenAt": "2027-01-02T10:01:00+01:00",
 "fields": {"title": "Chalet Example", "coordinates": [46.0, 7.0],
            "beds": 6, "bedrooms": 3, "maxGuests": 6,
            "pets": "on-request", "balcony": true, "parking": true},
 "availability": {"from": "2027-01-02", "to": "2027-12-31", "blocked": ["2027-02-13"]}}
```

Quote:

```json
{"source": "some-portal", "sourceRef": "listing-1", "view": "quote",
 "seenAt": "2027-01-02T10:02:00+01:00",
 "fields": {"url": "https://example.org/listing-1"},
 "prices": [{"period": ["2027-02-13", "2027-02-20"], "amount": 1800, "currency": "CHF",
             "includes": ["rent"]}]}
```

## Keys

| key | required | meaning |
|---|---|---|
| `source` | yes | source slug; must match the file name |
| `sourceRef` | yes | the channel's own stable id for the listing |
| `seenAt` | yes | extended ISO 8601 **with offset**; stored as UTC (`…Z`) |
| `view` | no | `search` \| `detail` \| `quote`; default `detail` |
| `fields` | yes | listing facts, normalized by the adapter to place-schema names where they exist (`beds`, `bedrooms`, `maxGuests`, `pets`, `parking`, `geo` or `coordinates`, …) |
| `availability` | no | object or list, adapter-defined shape |
| `prices` | no | list or object; always say what `includes`; entry forms below |
| `fields.images` | no | gallery: `[{id, main, aspect, url, sizes: {lg, md, sm}}]` — see "Images" |
| `raw_hash` | no | hash of the raw payload, to spot upstream changes |
| `hash` | computed | `sha256` over the observed content: normalized `fields` + `availability` + `prices` (not `seenAt`, not the raw payload). Always computed on the **decoded** shape — never on the compact v2 storage form — so migrating between storage versions never renumbers hashes. |
| `schemaVersion` | no | storage version. `2` marks a stored line (compact `availability`/`prices`, or a `same_as` stub). Only `trips obs migrate` still reads a schemaVersion-1 line; every other reader refuses it with `observations/<file> is schemaVersion 1 — run \`trips obs migrate <source>\``. |

## Price entries

`trips index` normalizes every entry to `{checkin, nights, amount, currency,
basis, includes, kind}` and tags it with the ISO week of `checkin` and its
season tag from `seasons.yml` (Easter: Easter Sunday's ISO week and the next).

| form | meaning |
|---|---|
| `{period: [checkin, checkout], amount, currency, basis, includes}` | a quote (or a period price from a search) |
| `{kind: week, checkin, amount}` | season curve: one week from `checkin`; nights = the curve note's `weekNights`, else 7 |
| `{kind: cheapest, checkin, nights, amount}` | cheapest stay starting `checkin` |
| `{kind: curve-note, currency, basis, includes, weekNights}` | defaults for the curve entries of the same observation; not a price |
| `{kind: lowest, amount, currency, basis}` | an undated "from" price |

Entries without a numeric `amount` or with an invalid date are skipped.
Each row also stores `seasonTags`, every tag the stay's nights touch (a stay
from 19 December gets `winter-offpeak` and `christmas-newyear`), and the
availability window (`from`/`to`) of the same lookup.

Currencies and bases are never mixed: `trips show` prints one curve per
(measure, currency, basis), where measure `week` is the week curve plus quotes
and period prices, and `cheapest` is the cheapest stay starting that day.
`trips list` shows `weekFrom` (cheapest upcoming 7-night week price, labelled
with currency and basis) apart from `lowestListed` (undated "from" price);
`--max-price`, `--week` and `--sort price` compare in one `--currency`
(default CHF) and leave out records priced only in others, with a note.
`--week YYYY-Www` matches 7-night stays whose **check-in** falls in that ISO
week; `cheapest` rows are not used.

Snapshots: the newest lookup of a listing that contains a curve kind (`week`
and `cheapest` tracked separately) is authoritative for that kind, but only
inside its own availability window. A check-in missing from it is
`not-offered` inside the window; outside it, or when the lookup has no window,
the older value stays (status `older-lookup`). Changes are against the lookup
before.

## Rules

- Unknown top-level keys are rejected; an import is validated as a whole (one
  bad record → nothing written).
- A record equal in (`sourceRef`, `view`, `seenAt` as an instant, `hash`) to a
  logged one is skipped, so re-imports are harmless.
- Lines are separated by `\n` only; strings may contain any Unicode, including
  U+2028/U+2029.
- A broken line (truncated write, invalid UTF-8) is reported as `file:line`
  and ignored; it never blocks appends. `--strict` makes it fatal.
- Dedup takes a listing's identity (name, coordinates, counts) from its latest
  `detail`, else its latest `search` observation, never from a `quote`.

Derived views (`trips index`, never edited by hand): a **listing** is the
current state of one `(source, sourceRef)` — per field the newest value of the
best view (detail > search > quote). An **effective** record is what
`trips show` / `trips list` display: per place, the place file's own facts win,
then the best and newest value across its aliased listings; a listing without a
place is an implicit record with id `source:sourceRef`. Differences are kept
in `conflicts`, never resolved silently: `kind: override` where the place file
says one thing and a listing another (the place file wins; `trips show` prints
"… says X, you say Y"), `kind: conflict` where listings disagree within one
view (detail vs detail, search vs search; a listing's search vs its own detail
is expected and not counted). Numeric strings compare as numbers; names, urls,
addresses, `extra.*` and geo within 50 m are not counted.

**Availability**: `trips index` expands the newest `detail` observation's
`availability` block into an `availability (effective_id, night, status,
arrival, seenAt, source, sourceRef, windowFrom, windowTo)` table, one row
per observable night. Rule for effective records with more than one aliased
listing: **the single newest informative `detail` lookup wins** — the other
listings' availabilities are ignored for the matrix. Rationale: detail
availability blocks from different channels disagree often (a listing can
be blocked on one portal and free on another while the owner syncs
calendars); taking the freshest truth beats merging them into noise.
A "degenerate" lookup (declares a window but lists no blocked nights and no
start dates) is skipped in favour of an earlier informative one — otherwise
an empty refresh would silently erase a real block. `arrival=1` is set only
for `starts[]` entries that carry at least one offer: a non-empty `nights`
list (new shape) or a non-empty `bookableEnds` list (legacy shape); a bare
date without either is **not** an arrival. `trips calendar` reads this
table; nights outside the window render as "no data".

Linking: once a listing is confirmed to be a known place, add
`{source, ref: sourceRef}` to that place's `aliases`. `trips dedup` proposes
such links; it never writes them.

## Images

Adapters that can expose a listing's gallery include it under `fields.images`:

```json
"images": [
  {"id": "98382b35-7e28-45ed-8ffa-f6d4e14a95ae",
   "main": true,
   "aspect": "120:79",
   "url": "https://cdn.example.org/i/98382b35-7e28-45ed-8ffa-f6d4e14a95ae.jpg",
   "sizes": {
     "lg": "https://cdn.example.org/i/98382b35-7e28-45ed-8ffa-f6d4e14a95ae-1200px.jpg",
     "md": "https://cdn.example.org/i/98382b35-7e28-45ed-8ffa-f6d4e14a95ae-800px.jpg",
     "sm": "https://cdn.example.org/i/98382b35-7e28-45ed-8ffa-f6d4e14a95ae-400px.jpg"}}
]
```

- `id` is stable per photo (the CDN's UUID when it offers one; else
  `sha256(url)[:16]` with `idFrom: url-hash`). Must not depend on query
  strings — those rotate.
- `main` marks the gallery's hero image.
- `aspect` is `w:h` as integers if the source reports it.
- `url` is the original; `sizes` are pre-computed variants.
- Gallery order counts: `images` is part of the observation hash, so a
  reorder registers as a new observation.

Effective fold: `images` behaves like any other field. The newest observation
that **carried** images wins (a later observation that lacks the field does
not clear it — see `fold_listings` in `src/trips/views.py`). `trips media
pull` reads `effective_fields.images` and downloads files to a local,
gitignored tree (`media/<source>/<sourceRef>/<id>-<size>.<ext>`).

Copyright: photos belong to the agency or owner. The local cache is for
personal use only; never commit (not even to a private repo), never upload
into a shared or public artifact. An artifact may hotlink the remote URLs
but must never host the bytes.

## Storage format v2 (compact encoding + `same-as` stubs, issue #21)

Every stored line is schemaVersion 2 (compact `availability`/`prices` or a
`same_as` stub). The only reader that still reads schemaVersion 1 is
`trips obs migrate` — everything else (`trips obs add`, `trips index`,
`trips show` / `list` / `calendar`, `trips diff`, `trips export`, dedup)
refuses a v1 line with:

    observations/<source>.jsonl is schemaVersion 1 — run `trips obs migrate <source>`

A log must be migrated before it can be read or appended to.

**Adapter-facing input vs stored shape.** `trips obs add` accepts the
expanded JSON shape — adapters write
`{fields:{…}, availability:{starts:[{date,dayOffset,nights:[…]}], blocked:[…]}, prices:[{kind,…}]}`
exactly as they do today. The adapter never has to know about `base`, bit
masks or run-length lists. `obs add` validates on the expanded shape,
computes `hash` on it, and encodes to the compact form below before writing.
Readers decode back to the same expanded shape, so every consumer downstream
of `iter_log` / `iter_observations` keeps seeing one familiar shape.

**Compact `availability`.** Base-anchored columns replace the verbose shape:

```json
"availability": {
  "base": "2027-01-02", "from": "2027-01-02", "to": "2027-12-10", "g": "n",
  "blocked": [["2027-02-13", 5], ["2027-03-02", 1]],
  "starts":  [[0, 2, 1073758336], [2, 2, 1073742208]]
}
```

- `blocked`: either RLE `[[isoDate, runLength], …]` when the input is strictly
  ascending unique, or `{"v": [verbatim dates…]}` passthrough preserving the
  original list order. Absence on input stays absence on output (tracked
  under the compact object's `absent` key).
- `starts[i]` in its three canonical shapes:
  - `[dayOffsetFromBase, rentalpRawOffset, nightsBitmask]` — modern; the bitmask packs sorted `nights: […]` as bits 1..62.
  - `[off, rawOff, 0, []]` — explicit empty-nights flag.
  - `[off, rawOff, 0, minNights, [endOff, …]]` — legacy `bookableEnds + minNights` (no `nights` key).
  - Anything else — `{"v": {verbatim start entry}}` passthrough at its original position so list order round-trips exactly.
- `"g": "n"` marks `granularity: "night"`. Any unknown top-level key on the
  source `availability` is preserved verbatim under `extra`.
- When the input `availability` isn't a dict, or `granularity` is something
  other than `night`, the whole section is kept verbatim as `{"v": <original>}`.

**Compact `prices`.** Prices stay a strictly ordered list of rows; the two
compressible kinds (`week`, `cheapest`) fold into base-anchored rows,
everything else — curve-note, lowest, period quote, unknown kind, extra
per-row keys (`currency`, `includes`, `onDemand`, …), duplicate checkins,
second `lowest` — is stored verbatim at its original position:

```json
"prices": {
  "base": "2027-01-02",
  "rows": [
    ["v", {"kind": "curve-note", "currency": "CHF", "basis": "total", "weekNights": 7, "includes": ["rent"]}],
    ["v", {"kind": "lowest", "amount": 1393, "currency": "CHF"}],
    ["w", 0, 1814],
    ["c", 0, 1234, 6],
    ["w", 7, 1300],
    ["c", 7, 980, 5]
  ]
}
```

Row tags: `"w"` = `[off, amount]` for a bare `week`;
`"c"` = `[off, amount, nights|null]` for a bare `cheapest`;
`"v"` = `[verbatim]` for anything else. If the input `prices` isn't a list,
the whole section is kept as `{"v": <original>}`.

**`same-as` stubs.** A weekly re-lookup whose content hash equals the previous
same-key full observation collapses to a tiny line:

```json
{"schemaVersion": 2, "source": "rentalp", "sourceRef": "<uuid>",
 "view": "detail", "seenAt": "2027-02-07T10:00:00Z",
 "same_as": "sha256:…", "raw_hash": "sha256:…"}
```

~150 bytes. `trips index` resolves stubs in file order: for each line,
`same_as` is looked up against prior lines with the same
`(source, sourceRef, view)` and the matching `hash` — `trips --strict index`
fails on a stub whose referent is not in the file. Normal appends can never
produce a dangling stub; a stub only happens when the matching full
observation is already earlier in the log.

`changed()` is unchanged: a stub's `same_as` **is** the prior hash, so
"no change" falls out for free. Stubs carry their own `raw_hash` when the
input provided one, so upstream-payload drift is still detectable.

**Migration.** `trips obs migrate <source>` rewrites
`observations/<source>.jsonl` from v1 to v2. Guarantees:

- Lossless and exact: every line's `decode(encode(x))` equals `x` as
  canonical JSON with keys sorted and **list order preserved**. The encoder
  never drops data — unknown keys and non-standard shapes pass through
  verbatim via `{"v": …}`.
- The stored `hash` is preserved line-for-line; `content_hash` is always
  computed on the decoded content, so the compact / expanded boundary never
  renumbers hashes.
- Pre-write verification: `obs add` and `migrate` both run
  `encode → decode → compare` for every line before writing. On any mismatch
  nothing is written and the offending line is named in the error.
- Atomic under an exclusive sidecar lock (`<file>.lock`, `fcntl.flock`) —
  migrate holds it from read to rename, so a concurrent `obs add` waits.
- `--check` verifies the round-trip without writing; non-zero exit on any
  mismatch.
- Truncated-tail handling: a half-written final line causes migrate to refuse
  with its line number; `--drop-truncated-tail` drops only that final line
  (noted before dropping).
- Pre-migration backup at `$TMPDIR/trips-obs-migrate/<name>.<UTC>.v1.bak`,
  timestamped, never overwritten. A migrate on an already-v2 file is a no-op
  and writes no backup.
- Stubs are only produced by `trips obs add` going forward, never by migration.
