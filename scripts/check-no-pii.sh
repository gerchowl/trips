#!/usr/bin/env bash
# Refuse personal data in the public repo. Logic: scripts/check_no_pii.py.
# Usage: check-no-pii.sh [--staged]
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
exec python3 scripts/check_no_pii.py "$@"
