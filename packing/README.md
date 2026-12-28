# Packing lists

Generic lists by activity or situation, combinable per trip. Instance repos
keep a **personal overlay** per list, and each trip can add its own extras.
`trips pack <trip.md>` merges everything into the trip file.

## Generic lists (this directory)

One item per line, `- [ ] item`. `## Section` headings group items and are
kept in the output; a leading `# title` line is ignored.

Activity: `ski`, `hike`, `beach`, `city`, `ski-touring`. Situation: `kids`,
`dog`. `base` applies to every trip.

## Personal overlay (instance repo: `packing/<list>.md`)

Same file name as the generic list it changes:

```markdown
# ski
+ boot heater
+ spare goggle lens
- snow chains
## Evening
+ card games
```

(adds two items, drops snow chains because we take the train, adds card
games under an `Evening` section)

- `+ item` adds; `- [ ] item` also adds (handy when copying from a generic list).
- `- item` removes the item from **this** list; matching ignores case and
  extra whitespace.
- An overlay without a generic counterpart is a personal list of its own
  (e.g. `packing/photo.md`), usable by name in trips.

## Per trip (instance repo: the trip file)

```yaml
packing: [ski, kids]
```

`base` is implied; set `noBase: true` to drop it.

```markdown
## Packing extras
- birthday present
```

`trips pack` writes `## Packing` between `<!-- trips:pack:start -->` and
`<!-- trips:pack:end -->`: base first, then each list in order, then extras;
duplicates are dropped (first occurrence wins). Re-running keeps ticked
`- [x]` items ticked and changes nothing else when nothing changed.

## Learning from trips

The stay review records what was missing or unused:

```markdown
## Packing review
missed: headlamp
missed: thermos @hike
unused: avalanche transceiver
```

`@list` picks the overlay a missed item goes to; the default is the trip's
first list after `base`.

`trips pack --review <trip.md>` proposes `+`/`-` lines for the overlays;
`--apply` appends them.
