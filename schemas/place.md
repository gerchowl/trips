---
"@type": Accommodation
slug: example-chalet            # stable id, never renamed
name: Chalet Example
aliases:                        # the same unit as listed on each channel
  - {source: some-agency, ref: "ABC-12", url: https://example.org/abc-12}
  - {source: airbnb, ref: "12345678", url: https://example.org/rooms/12345678}
locality: Example               # village/part of the resort, filterable
address: {locality: Example, postalCode: "0000", country: CH}
geo: {lat: null, lon: null}     # WGS84; dedup compares these
# --- core fields (null = unknown) ---
beds: 6
bedrooms: 3
maxGuests: 6
floorSize: {value: 85, unit: m2}
pets: unknown                   # allowed | forbidden | on-request | unknown
view: []                        # e.g. [valley, mountains, south-facing]
balcony: null                   # true | false | null
terrace: null
parking:                        # structured; `true|false` shorthand accepted on read
  spaces: 1                     # how many cars; 0 = none
  kind: garage                  # garage | covered | outdoor | shared-garage | public-lot | street | none | unknown
  location: on-site             # on-site | nearby | off-site
  walkMinutes: null             # if not on-site
  cost: {amount: null, currency: CHF, per: week}
  included: null                # true = in the rent, false = extra (see cost), null = unknown
  evCharging: null
  winterAccess: null            # e.g. "cleared daily", "chains needed" (free text ok)
wifi: null
fireplace: null
sauna: null
accessible: null                # step-free / wheelchair-suitable
liftWalkMinutes: null           # measured, not as advertised
# --- open map: anything else; recurring keys get promoted to core ---
extra: {}
owner: null                     # person slug, if known
lastScore: null                 # from the latest stay review
status: candidate               # candidate | stayed | avoid
---

Notes in prose: layout, quirks, what the listing omits.
