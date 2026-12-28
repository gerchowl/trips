# trips

Generic layer for organizing recurring holiday-rental bookings with an AI
agent (Claude Code): a workflow skill, schemas, templates, generic packing
lists, and notes on platforms that work anywhere.

Your own data — sources, places, people, destinations — lives in a private
**instance repo** that consumes this one as a flake input:

```nix
inputs.trips.url = "github:gerchowl/trips";
# devShell: shellHook = trips.lib.shellHook;   packages = [ trips.packages.${system}.tools ];
```

Pin a release with `github:gerchowl/trips/v0.1.0` (tags come from
release-please); bump with `nix flake update trips`.

The shell hook links the skill into `.claude/skills/trips` and this repo into
`.trips/`. Iterate locally with
`use flake . --override-input trips path:$HOME/Projects/trips` in `.envrc`.

Layout: `skills/` · `schemas/` · `templates/` · `packing/` · `sources/` ·
`seasons.yml` · `scripts/check-no-pii.sh` (pre-commit guard — this repo is public).

Design: #1.
