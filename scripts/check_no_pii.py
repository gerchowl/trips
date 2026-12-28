#!/usr/bin/env python3
"""Refuse personal data in this PUBLIC repo: emails, phone numbers, IBANs.

Usage: check_no_pii.py [--staged]   (--staged scans the index, as committed)

Stdlib only, so the pre-commit hook needs nothing but python3. The allowlist
applies per match, never per line: a real number next to an example.org
address is still flagged.
"""

from __future__ import annotations

import re
import subprocess
import sys

# Paths never scanned: lock files (package hashes) and the scanner's own tests,
# which must contain must-catch samples.
EXCLUDE = re.compile(
    r"(^|/)[^/]*\.lock$"
    r"|^scripts/check_no_pii\.py$|^tests/test_pii\.py$"
    r"|^\.github/agent-blocklist\.toml$"  # devkit-managed list of bot identities
)

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
EMAIL_ALLOW = re.compile(
    r"@(?:[a-z0-9-]+\.)*(?:example\.(?:org|com|net)|noreply\.github\.com)$|noreply", re.I
)

# Digits with phone-style separators; the shape is checked after matching.
# Not preceded by a digit, nor by "<digit>." / "<digit>:" (decimals, times).
PHONE = re.compile(r"(?<![0-9])(?<![0-9][.:,])(?:\+|00)?[0-9](?:[ \-/.()]{0,3}[0-9]){7,18}")
HEX = set("0123456789abcdefABCDEF")
LONG_HEX = 32  # sha/md5-length hex runs are hashes, not numbers


def _in_long_hex(text: str, start: int, end: int) -> bool:
    i, j = start, end
    while i > 0 and text[i - 1] in HEX:
        i -= 1
    while j < len(text) and text[j] in HEX:
        j += 1
    run = text[i:j]
    return len(run) >= LONG_HEX and all(c in HEX for c in run)


def _phone_shape(raw: str) -> bool:
    digits = re.sub(r"[^0-9]", "", raw)
    if raw.startswith("+"):
        return 9 <= len(digits) <= 15
    if digits.startswith("00"):
        return 11 <= len(digits) <= 17
    return digits.startswith("0") and digits[1:2] != "0" and 9 <= len(digits) <= 16


def _iban_ok(candidate: str) -> bool:
    s = candidate.upper()
    rearranged = s[4:] + s[:4]
    try:
        number = int("".join(str(int(c, 36)) for c in rearranged))
    except ValueError:
        return False
    return number % 97 == 1


def _ibans(text: str) -> list[str]:
    found = []
    for m in re.finditer(r"(?i)(?=([a-z]{2}[0-9]{2}))", text):
        start = m.start()
        # glued to a word: only after an "IBAN" prefix (hashes, words)
        if start > 0 and text[start - 1].isalpha() and not text[:start].upper().endswith("IBAN"):
            continue
        if start > 0 and text[start - 1].isdigit():
            continue  # inside a number or hash
        chars, i = [], start
        while i < len(text) and len(chars) < 34:
            c = text[i]
            if c.isalnum():
                chars.append(c)
            elif c != " " or (i + 1 < len(text) and not text[i + 1].isalnum()):
                break
            i += 1
        for n in range(len(chars), 14, -1):
            if _in_long_hex(text, start, start + n):
                break
            if _iban_ok("".join(chars[:n])):
                found.append("".join(chars[:n]))
                break
    return found


def scan_text(text: str) -> list[tuple[str, str]]:
    """(kind, match) for every likely personal datum in text."""
    hits: list[tuple[str, str]] = []
    for m in EMAIL.finditer(text):
        if not EMAIL_ALLOW.search(m.group()):
            hits.append(("email", m.group()))
    for m in PHONE.finditer(text):
        if _phone_shape(m.group()) and not _in_long_hex(text, m.start(), m.end()):
            hits.append(("phone", m.group().strip()))
    for iban in _ibans(text):
        hits.append(("iban", iban))
    return hits


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def main(argv: list[str]) -> int:
    staged = "--staged" in argv
    if staged:
        names = _git("diff", "--cached", "--name-only", "--diff-filter=ACM", "-z")
    else:
        names = _git("ls-files", "-z")
    bad = 0
    for name in filter(None, names.decode().split("\0")):
        if EXCLUDE.search(name):
            continue
        blob = _git("show", f":{name}") if staged else open(name, "rb").read()
        if b"\0" in blob:
            continue  # binary
        for lineno, line in enumerate(blob.decode("utf-8", "replace").splitlines(), 1):
            for kind, match in scan_text(line):
                if not bad:
                    print("check-no-pii: possible personal data in a PUBLIC repo:", file=sys.stderr)
                # Location and kind only: never echo the datum itself into logs.
                column = line.find(match) + 1
                print(f"{name}:{lineno}:{column}: {kind}", file=sys.stderr)
                bad += 1
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
