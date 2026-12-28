# Schemas

One Markdown file per record, YAML frontmatter + free prose. Readable with
`grep`/`yq`; no editor plugin required.

Conventions
- Keys follow schema.org where a term exists (`LodgingReservation`,
  `Accommodation`): `checkinTime`, `checkoutTime`, `reservationStatus`,
  `numberOfRooms`, `floorSize`, `address`. Own keys use the same camelCase.
- Every datetime is ISO 8601 with an explicit offset, plus `tz:` (IANA) on the
  record: `2027-02-13T16:00+01:00`, `tz: Europe/Zurich`.
- Money: `{amount: 1800, currency: CHF, includes: [cleaning, linen, fees]}` —
  always the total actually payable, list what it includes.
- References between records are slugs: `source: rentalp`, `place: lac-noir-24`.
- Season keys: `<year>-W<iso-week>` plus a tag from `seasons.yml`.

Records: [place](place.md) · [observation](observation.md) · [source](source.md) · [trip](trip.md) ·
[stay](stay.md) · [person](person.md)

Place core fields: `beds`, `bedrooms`, `maxGuests`, `floorSize`,
`pets` (`allowed | forbidden | on-request | unknown`), `view` (list),
`balcony`, `terrace`, `parking` (structured, below), `wifi`, `fireplace`, `sauna`, `accessible`,
`locality`, `geo`. `null` means unknown — never guess. Anything else goes in
the open `extra:` map; a key that keeps recurring there is promoted to core.

## Parking

```yaml
parking:
  spaces: 1          # cars; 0 = none
  kind: garage       # garage | covered | outdoor | shared-garage | public-lot | street | none | unknown
  location: on-site  # on-site | nearby | off-site
  walkMinutes: null  # if not on-site
  cost: {amount: null, currency: CHF, per: week}
  included: null     # true = in the rent, false = extra (see cost), null = unknown
  evCharging: null
  winterAccess: null # free text: cleared, chains needed, ...
```

Adapters that only know a boolean (e.g. a portal's `withParking`) may write
`parking: true|false`; readers normalize `true` to `{spaces: null, kind: unknown}`
and `false` to `{spaces: 0, kind: none}`. Unknown keys or kinds are rejected.

## Timestamps and hashing

- Observation `seenAt` must be extended ISO 8601 with an offset; it is stored
  normalized to UTC (`2026-12-01T09:00:00Z`) and compared as an instant.
- The observation `hash` covers the observed content (`fields`, `availability`,
  `prices`) after normalization: NFC-trimmed strings, integral floats as ints
  (`6.0` = `6`), nulls dropped, keys sorted, YAML sets as sorted lists.
  NaN/infinity and binary values are rejected.

## Tooling

In an instance repo shell (`trips` on PATH from this flake):

- `trips obs add <source> <file|->` — validate and append observations
- `trips index` — rebuild `.trips-index.sqlite` (derived, gitignore it)
- `trips dedup [--json] [--max-distance M] [--min-score S]` — propose
  same-unit pairs from distance, bed/room/guest counts and name similarity;
  never merges
- `--strict` (any command): fail on an unreadable place file or log line
  instead of skipping it with a warning

Python helpers for adapters and the watch: `trips.observations.latest(root,
source, sourceRef, view="detail")` and `changed(root, obs)` (content hash
differs from the latest logged observation of the same listing and view).

## Destinations, POIs and walks

A destination README's frontmatter configures the geo tooling:

```yaml
bbox: [46.20, 7.56, 46.26, 7.62]        # south, west, north, east
navetteOperators: [Example Tourist Office]  # bus stops run by these = navette stops
funicularOperators: [Example Funicular Co]  # railway stations run by these = funicular
```

Bus stops whose operator looks like a tourist office are navette stops even
without the list.

- `trips pois fetch <dest> [--from-file overpass.json]` — one Overpass query
  over `bbox` → `<dest>/pois/pois.yml` (+ cached raw JSON). Kinds:
  `lift-station`, `beginner-lift` (served only by magic carpets / rope tows),
  `funicular-station`, `navette-stop`, `bus-stop`, `rail-station`. Entries
  with `manual: true` survive rebuilds; a manual entry with an `osmId`
  replaces the generated one. A cached pull without line geometry cannot name
  unnamed stations reliably — prefer the live query.
- `trips walk <dest> [--per-kind N] [--ski-boots [F]] [--no-elevation]` —
  shortest walk from every place with `geo` to the nearest N POIs per kind:
  footway graph from one Overpass pull (cached), heights from the swisstopo
  profile service (one call per route, cached), minutes by Tobler's hiking
  function. Output `<dest>/pois/walks.yml`: `place, poi, poiKind, minutes,
  meters, ascentM, descentM, winter (groomed|unverified), engine, line`.
  `winter: groomed` only when every segment is a tagged winter path.
- `trips map <dest> [-o map.html]` — static Leaflet page: places (popup with
  beds, parking, status, nearest walk per kind), POIs by kind, walk lines;
  swisstopo national map tiles.

Attribution when sharing outputs: © swisstopo; © OpenStreetMap contributors
(ODbL). Do not embed OpenSnowMap tiles.
