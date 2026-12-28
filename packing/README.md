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
- spare goggle lens
~ snow chains
## Evening
* card games
```

(adds two items, drops snow chains because we take the train, adds card
games under an `Evening` section)

- `~ item` (strike) removes the item from **this** list — also an item the
  overlay itself adds. Matching ignores case and extra whitespace; a `~` that
  matches nothing is reported as a warning.
- Any other list item adds: `+ item`, `- item`, `* item`, `- [ ] item` — so a
  plain Markdown list, or lines copied from a generic list, just work.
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

`trips pack` writes the checklist between whole-line
`<!-- trips:pack:start -->` and `<!-- trips:pack:end -->` markers under
`## Packing`: base first, then each list in order, then extras; duplicates are
dropped (first occurrence wins). Re-running keeps ticked `- [x]` items ticked
and changes nothing when nothing changed.

- Everything outside the markers is left untouched. Edits inside the block are
  lost (the tool lists dropped lines) — put one-off items in `## Packing extras`.
- Markers inside fenced code blocks or within a sentence don't count. Anything
  other than exactly one start line followed by one end line (or none) is an
  error, and the file is not written.
- An existing, empty `## Packing` heading gets the block; one with content but
  no markers is an error. CRLF line endings are kept.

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

`trips pack --review <trip.md>` proposes overlay changes; `--apply` makes them:

- missed item → `+ item` in the top (unsectioned) part of the overlay — or, if
  the overlay strikes it (`~ item`), deletes that strike line instead;
- unused item → `~ item` under the item's section — or, if the overlay itself
  added it, deletes that line instead;
- `@list` naming an unknown list is an error; `[ ]` boxes in the review are ignored.
