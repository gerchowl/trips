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
bbox: [46.20, 7.56, 46.26, 7.62]            # south, west, north, east
navetteOperators: [Example Tourist Office]  # bus stops run by these = navette stops
funicularOperators: [Example Funicular Co]  # railway stations run by these = funicular
boardingPoints:                             # optional override, see below
  - Example Chairlift Bottom                # POI name, alias or osmId from pois.yml
  - {name: Example Funicular, geo: {lat: 46.0, lon: 7.0}}   # or explicit coordinates
navette: {headwayMinutes: 15, rideMinutes: 5}   # rough; defaults shown
```

Bus stops are navette stops when their operator is listed or looks like a tourist office,
their name says navette/shuttle/ski bus, or they belong to a bus route relation with such an
operator.

### `trips pois fetch <dest> [--from-file overpass.json]`

One Overpass query over `bbox` → `<dest>/pois/pois.yml` (+ cached raw JSON). Kinds:
`lift-station`, `beginner-lift` (boards only magic carpets / rope tows), `funicular-station`,
`lift-top`, `navette-stop`, `bus-stop`, `rail-station`.

Boarding vs. top: an explicit `aerialway:station=bottom|middle|top` wins (middle counts as a
top). Otherwise a station boards if it is the first node of a lift or funicular way it serves
(OSM draws them uphill); when both ends carry `ele` and disagree, the lower one boards. Other
ends become `lift-top`: kept for the map, never a walking target. Without line geometry (a
cached pull with centers only) a station keeps its kind with `roleUnknown: true`; for
funicular stations of one operator the lowest boards. Zip lines are ignored.

Duplicates merge (other names kept as `aliases`): same kind and same `uic_ref`, within 25 m,
or at the same end of a shared line within 80 m.

Manual entries survive rebuilds; a manual entry with an `osmId` replaces the generated one.
Example — navette stops that OSM does not tag as such:

```yaml
pois:
  - {kind: navette-stop, name: Example Square, geo: {lat: 46.0, lon: 7.0},
     osmId: manual/example-square, manual: true}
  - {kind: navette-stop, name: Example Chapel, operator: Example Tourist Office,
     geo: {lat: 46.001, lon: 7.002}, osmId: node/123, manual: true}   # corrects node/123
```

### `boardingPoints` override

Where local knowledge says which stations actually take you up (e.g. one chairlift bottom
and one funicular bottom), list them. `walk` then uses exactly these as lift targets
(`poiKind: boarding-point`) and ignores automatic station detection; navette and bus stops
are routed as usual. A string must match a POI name, alias or osm id (station kinds win
over stops of the same name); a mapping with `geo` is used as given. Unknown names fail.

### `trips walk <dest> [--per-kind N] [--ski-boots [F]] [--no-elevation] [--date D]`

Footway graph from one Overpass pull (cached per bbox: changing `bbox` refetches), ways
with `foot=no`, `access=no|private` (unless `foot=yes|designated|permissive`) or
`sac_scale` from `demanding_mountain_hiking` up are left out; main roads without a sidewalk
cost 1.5× their length. Starts and targets snap to the footway network (fragments under 20
nodes are skipped; snaps over 50 m warn). For each kind the shortest routes get a swisstopo
height profile (one cached call each) and are ranked by **walking minutes** (Tobler's hiking
function × the ski-boot factor), not by metres.

`<dest>/pois/walks.yml`:

- `walks:` — `place, poi, poiKind, minutes, meters, ascentM, descentM, snapMeters,
  atBoardingPoint` (a navette/bus stop within 150 m of a boarding point) `, boardingPoint,
  winter (groomed|unverified), engine, line`. `winter: groomed` only when every segment is
  a tagged winter path.
- `places:` — per place `toLift = min(direct walk to the nearest boarding point, walk to the
  nearest navette stop + headway/2 + ride)` with `via: walk|navette`. The navette numbers
  are rough estimates from the destination's `navette:`; stops already at a boarding point
  count as the direct walk.

### Navette timetable `<dest>/pois/navette.yml` (optional)

```yaml
lines:
  - name: Example Navette
    loop: true
    loopMinutes: 20            # needed to ride "around" a loop
    stops:                     # in running order
      - {name: Example Square, offsetMinutes: 0}
      - {name: Example Lift, osmName: Example Lift Stop, offsetMinutes: 6}
      - {name: Example Chapel, offsetMinutes: 11, inferred: true}
    periods:
      - {name: main, headwayMinutes: 20, firstDeparture: "08:30", lastDeparture: "17:30",
         default: true}
      - {name: holidays, from: 2026-12-20, to: 2027-01-04, headwayMinutes: 10}
```

When present, `toLift` takes the ride as the offset difference from the walked-to stop to a
stop at a boarding point (loop-aware; out-and-back lines use the return leg) and the wait as
half the headway of the period active on `--date` (default: the `default: true` / `main`
period). Stops match POIs by `name` or `osmName`. Missing offsets or headways fall back to
the README `navette:` estimate; `inferred: true` on a line, stop or period is carried into
the output. `toLift.source` says which was used (`timetable` | `estimate`).

### `trips map <dest> [-o map.html]`

Static Leaflet page: places (popup: to-lift time and how, beds, parking, status, nearest
walk per kind, "(at lift)" stops), POIs by kind (tops dimmed), walk lines; swisstopo
national map tiles.

Attribution when sharing outputs: © swisstopo; © OpenStreetMap contributors
(ODbL). Do not embed OpenSnowMap tiles.
