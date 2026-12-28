# Export schema

`trips export --out <dir>` writes `<dir>/trips-export.json`: one file, one
object, versioned, deterministic (sorted everywhere), consumed by frontends
without access to the index.

## Contract

```json
{
  "contract": {
    "name": "trips/export",
    "version": "MAJOR.MINOR.PATCH",
    "generatedAt": "2027-01-02T10:00:00Z"
  },
  "counts": {"records": 12},
  "records": [ Record, ... ]
}
```

- `contract.version` is semver. Consumers refuse an unknown MAJOR; a new
  MINOR adds fields without breaking existing readers; a new PATCH is
  a doc/semantics fix. Current: **1.0.0**.
- `generatedAt` is UTC `...Z`. Pass `--stamp <iso>` to pin it (reproducible
  snapshots).
- Output is `sort_keys=True` JSON, compact by default (no whitespace) —
  pass `--pretty` for 2-space indent. The same index always produces
  byte-for-byte the same file (modulo `generatedAt`).

## Record

Shape of one entry in `records`:

| key | type | meaning |
|---|---|---|
| `id` | string | place slug, or `source:sourceRef` for a listing without a place |
| `implicit` | bool | `true` when no place file exists yet (id is `source:sourceRef`) |
| `place` | string \| null | place slug, when a place file exists |
| `destination` | string \| null | destination directory name (`chandolin`, …) |
| `name` | string \| null | title the folds settled on |
| `locality` | string \| null | locality the folds settled on |
| `geo` | `{lat, lon}` \| null | coordinates, when known |
| `beds`, `bedrooms`, `maxGuests` | int \| null | normalized counts |
| `numberOfRooms` | number \| null | Swiss half rooms (e.g. 5.5) |
| `pets` | `allowed` \| `forbidden` \| `on-request` \| `unknown` \| null | |
| `hasParking` | bool \| null | parking stated |
| `status` | string \| null | place frontmatter's `status` |
| `score` | number \| null | `lastScore` from the place file |
| `lastSeen` | string \| null | newest observation `seenAt` of any aliased listing |
| `fields` | Field[] | every effective field with provenance (see below); `images` is **not** in this list — it has its own top-level array |
| `conflicts` | Conflict[] | place-file override + listing-vs-listing disagreements |
| `listings` | Listing[] | aliased listings (source, sourceRef, views seen, lastSeen) |
| `availability` | Night[] | one row per observable night (see below) |
| `prices` | Price[] | current dated prices (quotes, period, week curve, cheapest) |
| `weekFrom` | Price[] | cheapest upcoming 7-night week price per (currency, basis) |
| `lowestListed` | Price \| null | newest undated "from" price |
| `walk` | Walk \| null | `walks.yml` row for this effective id, if any |
| `toLiftMinutes` | number \| null | `walk.toLift.minutes` extracted |
| `images` | Image[] | gallery; local path when pulled, else only the remote URLs |

### Field

```json
{"field": "bedrooms", "value": 3, "origin": "listing",
 "fromSource": "rentalp", "fromRef": "abc-def",
 "fromView": "detail", "seenAt": "2027-01-02T10:00:00Z"}
```

`origin` is `place` (the place file won) or `listing` (a channel observation
won); `fromSource`/`fromRef`/`fromView`/`seenAt` are populated only for
`listing` origins.

### Conflict

```json
{"field": "maxGuests", "kind": "conflict", "value": 6,
 "origin": "listing", "fromSource": "...", "fromRef": "...",
 "fromView": "detail", "seenAt": "2027-01-02T10:00:00Z",
 "chosen": true}
```

`kind`:

- `override` — the place file says X and a listing says Y; the place file
  wins (`chosen: true` row is the place file).
- `conflict` — listings disagree within one view (detail vs. detail, search
  vs. search); `chosen: true` is the preferred listing (best view, newest).

A listing's `search` vs. its own `detail` is **expected** and never
reported.

### Night

```json
{"night": "2027-02-13", "status": "blocked", "arrival": false,
 "source": "rentalp", "sourceRef": "...",
 "windowFrom": "2027-01-02", "windowTo": "2027-12-31"}
```

`status` is `free` or `blocked`. `arrival: true` when the lookup lists this
date as a bookable start.

### Price

```json
{"kind": "week", "checkin": "2027-02-13", "nights": 7,
 "amount": 1800.0, "currency": "CHF", "basis": "bare-rent",
 "includes": ["rent"], "isoWeek": "2027-W07", "seasonTag": "winter-peak",
 "status": "current", "seenAt": "2027-01-02T10:00:00Z",
 "source": "rentalp", "sourceRef": "..."}
```

`includes` is a JSON array (parsed from the SQLite column's canonical-JSON
string on export); null when the entry carried no `includes`.

Currencies and bases are never mixed by the fold: one row = one `(currency,
basis)`. `kind` is `week`, `cheapest`, `quote`, `period`, `search-suggestion`
or `lowest`. `status` is `current`, `not-offered` (inside the newest
window, no price listed for that checkin) or `older-lookup`.

### Image

```json
{"id": "98382b35-...-...",
 "main": true,
 "aspect": "120:79",
 "sizes": {
   "orig": {
     "url": "https://cdn.example.org/.../98382b35-....jpg",
     "local": "media/rentalp/<ref>/98382b35-....orig.webp",
     "width": 2400, "height": 1580, "format": "webp",
     "bytes": 337100, "originalSha256": "sha256:..."},
   "lg":   {"url": "https://cdn.example.org/.../98382b35-....-1200px.jpg"},
   "md":   {"url": "https://cdn.example.org/.../98382b35-....-800px.jpg"},
   "sm":   {"url": "https://cdn.example.org/.../98382b35-....-400px.jpg"}
 }}
```

- `local` is the path relative to the export directory, present only when
  `trips media pull` has already fetched that size.
- A size with no entry in `sizes` was not offered by the source.
- Copyright: an artifact reading this file **must hotlink** `sizes.<x>.url`;
  it must not inline or host `sizes.<x>.local` bytes.

### Walk

Directly the entry in the destination's `walks.yml` (when present): an
object with `toLift: {minutes, via, to}` and whatever else the walk pipeline
writes. Consumers that only need the lift distance can read `toLiftMinutes`.

## Determinism

- Records are sorted by `id`; inside each record, every list is sorted
  (fields by `field`, availability by night, listings by source+ref,
  conflicts by `(field, kind, chosen desc, seenAt desc)`).
- `json.dumps(sort_keys=True, ensure_ascii=False, indent=2)` is the on-disk
  form. A re-run over the same observations and the same `--stamp` yields a
  file with identical sha256.
- Change `generatedAt` with `--stamp YYYY-MM-DDTHH:MM:SSZ` for reproducible
  snapshots (CI, goldens).
