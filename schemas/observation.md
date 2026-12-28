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
| `prices` | no | list or object; always say what `includes` |
| `raw_hash` | no | hash of the raw payload, to spot upstream changes |
| `hash` | computed | `sha256` over the observed content: normalized `fields` + `availability` + `prices` (not `seenAt`, not the raw payload) |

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

Linking: once a listing is confirmed to be a known place, add
`{source, ref: sourceRef}` to that place's `aliases`. `trips dedup` proposes
such links; it never writes them.
