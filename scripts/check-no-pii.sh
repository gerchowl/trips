#!/usr/bin/env bash
# Refuse personal data in the public repo: emails, phone numbers, IBANs.
# Usage: check-no-pii.sh [--staged]   (--staged checks the index, as committed)
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
scope=()
[[ "${1:-}" == "--staged" ]] && scope=(--cached)
pattern='[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|(^|[^0-9A-Za-z])(\+[0-9]{2}[ 0-9]{8,}|0[0-9]{2} ?[0-9]{3} ?[0-9]{2} ?[0-9]{2})([^0-9A-Za-z]|$)|(^|[^0-9A-Za-z])[A-Z]{2}[0-9]{2}( ?[0-9A-Z]{4}){3,}'
# example.org / example.com addresses are allowed placeholders.
hits=$(git grep ${scope[@]+"${scope[@]}"} -nIE "$pattern" -- . ':!scripts/check-no-pii.sh' ':!*.lock' \
  | grep -vE '@example\.(org|com)|noreply|\[bot\]' || true)
if [[ -n "$hits" ]]; then
  echo "check-no-pii: possible personal data in a PUBLIC repo:" >&2
  echo "$hits" >&2
  exit 1
fi
