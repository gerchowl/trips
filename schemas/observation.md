# Observation

One line in `observations/<source>.jsonl` (instance repo): what one channel
showed for one listing at one moment. Append-only, written by
`trips obs add <source> <file|->`; never edited by hand. Portals rarely expose
past availability or prices, so this log *is* the history.

```json
{
  "source": "some-portal",
  "sourceRef": "listing-id-on-that-channel",
  "seenAt": "2027-01-02T10:00:00+01:00",
  "fields": {
    "title": "Chalet Example",
    "coordinates": [46.0, 7.0],
    "beds": 6, "bedrooms": 3, "maxGuests": 6,
    "pets": "on-request", "balcony": true
  },
  "availability": {"from": "2027-01-02", "to": "2027-12-31", "blocked": ["2027-02-13"]},
  "prices": [{"period": ["2027-02-13", "2027-02-20"], "amount": 1800, "currency": "CHF",
              "includes": ["rent"]}],
  "raw_hash": "sha256:…",
  "hash": "sha256:…"
}
```

| key | required | meaning |
|---|---|---|
| `source` | yes | source slug; must match the file name |
| `sourceRef` | yes | the channel's own stable id for the listing |
| `seenAt` | yes | ISO 8601 **with UTC offset** |
| `fields` | yes | listing facts, normalized by the adapter to place-schema names where they exist (`beds`, `bedrooms`, `maxGuests`, `pets`, `geo` or `coordinates`, …) |
| `availability` | no | adapter-defined shape, kept verbatim |
| `prices` | no | list/object; always say what `includes` |
| `raw_hash` | no | hash of the raw payload, to spot upstream changes |
| `hash` | computed | `sha256` of canonical JSON of `fields` (keys sorted, nulls dropped, strings trimmed) |

Rules: unknown top-level keys are rejected; an import is validated as a whole
(one bad record → nothing written); a record identical in
`(sourceRef, seenAt, hash)` to a logged one is skipped.

Linking: once a listing is confirmed to be a known place, add
`{source, ref: sourceRef}` to that place's `aliases`. `trips dedup` proposes
such links; it never writes them.
