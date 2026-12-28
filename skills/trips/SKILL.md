---
name: trips
description: Plan and book holiday rentals from a trips instance repo — search sources, draft inquiries, log quotes and deadlines, compare candidates, record the stay review. Use when the user asks to find, inquire about, compare or book accommodation, log a reply or quote, or review a stay.
---

# trips — booking workflow

Runs inside an **instance repo** (private: sources, places, people,
destinations). Schemas and templates live in `.trips/` (this generic repo,
linked by the flake). Read `.trips/schemas/README.md` before writing records.

## Hard rules

- **Draft, never send.** Inquiries and replies are drafted (file or mail
  draft); the user sends them. Never submit a booking, a payment or a form
  that commits to anything.
- **No scheduled scraping.** Searches run only when the user asks. Respect
  each source's `automation:` field: `never` → the user searches and pastes;
  `on-demand-ok` → a few pages, logged out, human pace.
- **Never log in** to a platform account in an automated browser.
- **Personal data stays in the instance repo.** Nothing about people, dates or
  prices goes into `.trips/` (public).
- Keep third-party contact data to what the booking needs.

## Workflow

1. **Plan** — create `destinations/<d>/trips/<YYYY>-W<ww>-<purpose>.md` from
   `.trips/schemas/trip.md`. Tag the season from `.trips/seasons.yml`; if the
   lead time is already short, say so first. Set `packing: [...]` (activity +
   situation lists, see `.trips/packing/README.md`) and run
   `trips pack <trip.md>`; re-run after changing lists or extras.
2. **Search** — per source listed in the destination README (local agencies
   first, platforms last). Every hit becomes/updates a `places/<slug>.md`;
   **dedupe first**: match against existing places' `aliases`, address, beds,
   photos before creating a new slug. Add the channel as an alias.
   Save what was seen (date, price per week, availability) into the place's
   log — that history is the asset; sites rarely keep it.
3. **Inquire** — draft from `.trips/templates/inquiry-<lang>.md` in the
   source's language. Log `sent` with a timestamp in the trip's candidate
   block once the user confirms they sent it.
4. **Log replies** — when the user pastes a reply or quote: extract total
   (with what it includes), `depositDue`, `freeCancelBy`; append a timestamped
   log line. Flag deadlines within 7 days.
5. **Compare** — start from `trips list` (filters: `--locality`,
   `--min-bedrooms`, `--week 2027-W07`, `--max-price`, `--sort price`, `--json`)
   and `trips show <id>` (fields with provenance, conflicts, price curve by
   season week). Table of candidates: total incl. fees, per-person, cancel
   deadline, walk minutes to lift / navette / bus (`trips walk`, see the
   map from `trips map`), parking, prior score. Recommend one, say why.

   For **availability** / "what's free around date X" questions, use
   `trips calendar --from <date> --to <date> [--free A..B] [--group-by guests
   --guest-buckets 2-4,6-10]` (all `list` filters apply, plus `--min-guests`
   / `--max-guests`, `--arrivals`, `--ascii`, `--no-color`, `--json`,
   `--width 0` for unlimited). Paste the output in a code block when
   answering — the night-by-night matrix is the point. `--free A..B`
   filters to records free on those core nights and marks the columns with
   ▼; the range may extend past `--to`. `--arrivals` highlights free
   nights where an arrival is allowed (◆). The trailing price column has no
   silent fallback:
   - With `--free A..B`: cheapest offered stay whose check-in ≤ A, whose
     check-out ≥ B, and whose nights are **all free** in the matrix;
     shown as `amount/Nn` (with `*` when the stay runs longer than
     requested); else `–`.
   - Without `--free`: the 7-night stay starting `--price-checkin` (default
     the first Saturday in range), only if those nights are free; else `–`.
   - When shown rows mix currency+basis, the header stays neutral and each
     cell gets a `CHF,listed` suffix.
6. **Book** — the user books. Then create the `stays/` record
   (`reservationStatus: confirmed`) and the deadline reminders.
7. **Review** — after checkout, prompt for the review (1–5 per field + prose)
   and update the place's `lastScore`/`status`. Ask what was **missed** and
   what went **unused**; record them in the trip's `## Packing review`, run
   `trips pack --review <trip.md>`, show the proposed overlay lines, and
   `--apply` only after the user agrees.

Keep every timestamp: whether inquiry tracking is worth its schema is decided
from this log after the first real bookings (trips#1).

## Images (`trips media pull` / `media status`)

Adapters that can expose a gallery populate `fields.images` on observations
(schema: `.trips/schemas/observation.md`). `trips media pull` downloads the
originals and re-encodes them to WebP by default, into a **gitignored**
`media/<source>/<sourceRef>/<id>-<size>.<ext>` tree, with a
`media/manifest.jsonl` that records the original `sha256` for change
detection.

- Default: `--size orig --format webp --quality 82`. Also `--format avif`
  (Pillow native) or `--format jpeg` (mozjpeg's `cjpeg`).
- Incremental: a second run downloads nothing. `--revalidate` sends
  `If-None-Match` / `If-Modified-Since`. A changed original `sha256` logs
  as `replaced`.
- Polite: per-host spacing ≥ 1.5 s, concurrency ≤ 4, sources with
  `automation: never` are refused before any request.
- `--dry-run` prints a HEAD-based size estimate. Above 500 MB, the real
  pull refuses without `--yes` (override with `--yes-threshold MB`).
- Narrow with `--only <effective-id>`, `--main-only`, `--max-files N`.
- `trips media status` reports counts (pulled, missing, replaced,
  **orphaned** = files under `media/` with no matching manifest entry)
  and bytes on disk.
- Durability: each manifest line is flushed+fsync'd right after its file
  lands on disk, so a Ctrl-C mid-run leaves a usable manifest and the
  next run resumes from there. Per-file errors (decode failures, HTTP
  errors, decompression bombs) are logged and counted; the run goes on.
- Orientation: EXIF Orientation is applied before EXIF is stripped
  (`Orientation=6` lands upright). CMYK is converted to sRGB. Skip key:
  `(source, sourceRef, id, size, format, url)` — a rotated CDN URL is
  always fetched and its bytes compared.

Copyright: photos belong to the agency/owner. The local cache is for
personal use only; never commit, never upload to a shared or public
artifact. An artifact may hotlink the remote URLs but must never host
the bytes.

## What's changed (`trips diff --since`)

`trips diff --since <YYYY-MM-DD|last|ISO>` lists what moved since that
moment: new / removed listings, changed effective fields with
provenance, newly blocked or freed nights, week-price deltas per
`(currency, basis)`, added or removed photos. The default output starts
with a summary line (counts by kind); `--verbose` adds names/localities
for added or removed listings. `--json [--pretty]` emits a versioned
envelope `{version, since, until, summary, changes}`. `--mark` stores
the run's end timestamp (full `YYYY-MM-DDTHH:MM:SSZ`) in the gitignored
`.trips-state/diff-last` so the next call can use `--since last`. The
"before" state folds observations with `seenAt < since`; "after" folds
all — same semantics as `trips show`.

## Export a snapshot (`trips export`)

`trips export --out DIR` writes `DIR/trips-export.json`: a versioned
JSON contract (see `.trips/schemas/export.md`) for frontends — one
record per effective id with fields+provenance, conflicts, availability
per night, current prices (`includes` as an array), walks, and the
gallery (local `media/` path when `trips media pull` has fetched that
size, remote URL otherwise; emitted only in the top-level `images`
list, never duplicated in `fields`). Deterministic and compact by
default; pass `--pretty` for 2-space indent, `--stamp <iso>` to pin
`generatedAt`.
