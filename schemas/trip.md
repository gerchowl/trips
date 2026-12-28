---
slug: 2027-W07-ski
destination: example
purpose: [ski]                  # ski | hike | ...
season: {week: 2027-W07, tag: february-sports}
checkinTime: null               # once decided
checkoutTime: null
tz: Europe/Zurich
party: [me]                     # person slugs
budget: {amount: null, currency: CHF}
packing: [ski]                  # packing lists to merge for this trip
chosen: null                    # place slug
---

## Candidates

One block per place considered. The log timestamps every transition — it is
the data for deciding whether inquiry tracking earns a schema (trips#1).

### example-chalet (via some-agency)
- quote: {amount: 1800, currency: CHF, includes: [cleaning, linen]}
- depositDue: null
- freeCancelBy: null
- log:
  - 2027-01-02T10:00+01:00 sent inquiry
  - 2027-01-03T09:12+01:00 reply: available, quote above

## Decision

Why this one, what lost.

## Cost split

| person | share | paid |
|---|---|---|
