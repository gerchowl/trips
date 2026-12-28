---
"@type": Accommodation
slug: example-chalet            # stable id, never renamed
name: Chalet Example
aliases:                        # the same unit as listed on each channel
  - {source: some-agency, ref: "ABC-12", url: https://example.org/abc-12}
  - {source: airbnb, ref: "12345678", url: https://example.org/rooms/12345678}
address: {locality: Example, postalCode: "0000", country: CH}
geo: {lat: null, lon: null}
numberOfRooms: 3
beds: 6
floorSize: {value: 85, unit: m2}
liftWalkMinutes: null           # measured, not as advertised
owner: null                     # person slug, if known
amenities: [wifi, fireplace, dishwasher, parking]
lastScore: null                 # from the latest stay review
status: candidate               # candidate | stayed | avoid
---

Notes in prose: layout, quirks, what the listing omits.
