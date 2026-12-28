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

Records: [place](place.md) · [source](source.md) · [trip](trip.md) ·
[stay](stay.md) · [person](person.md)
