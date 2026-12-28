"""Table-driven tests for scripts/check_no_pii.py (this file is excluded from the scan)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "check_no_pii", Path(__file__).parent.parent / "scripts" / "check_no_pii.py"
)
pii = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pii)

MUST_CATCH = [
    "tel: +41 79 123 45 67",
    "tel: +41791234567",
    "tel: 079 123 45 67",
    "tel: 0791234567",
    "tel: 0041791234567",
    "tel: 0041 79 123 45 67",
    "tel: +41 (0)79 123 45 67",
    "tel: 079/123 45 67",
    "tel: 079-123-45-67",
    "tel: +41-79-123-45-67",
    "tel: 079 123 4567",
    "Tel0791234567",
    "0791234567h",
    "call 0791234567x",
    "+41791234567ext",
    '"telephone":"+41 79 123 45 67"',
    "tel: 044 123 45 67",
    "tel: 044 1234567",
    "iban: CH93 0076 2011 6238 5295 7",
    "iban: CH9300762011623852957",
    "IBANCH9300762011623852957",
    "x_CH9300762011623852957",
    "iban: ch93 0076 2011 6238 5295 7",
    "iban: DE89 3704 0044 0532 0130 00",
    "mail jane.doe@gmail.com",
    "see https://example.org/x  call 079 123 45 67",
    "someone@example.org or 079 123 45 67",
    "noreply@github.com, also 0791234567",
    "Zimmer 3 079 123 45 67",
    "ref1 079 123 45 67",
    "079\u00a0123\u00a045\u00a067",  # no-break spaces
    "079\u202f123\u202f45\u202f67",  # narrow no-break spaces
    "079\u2007123 45 67",  # figure space
    "079\u2013123\u201345\u201367",  # en dashes
    "\uff10\uff17\uff19 \uff11\uff12\uff13 \uff14\uff15 \uff16\uff17",  # fullwidth
    "\u0660\u0667\u0669\u0661\u0662\u0663\u0664\u0665\u0666\u0667",  # Arabic-Indic
    "+41.79.123.45.67",
    '{"phone":"0791234567"}',
    "[call](tel:+41791234567)",
    "Tel:0791234567",
    "iban: CH93-0076-2011-6238-5295-7",
    "bob@noreplyfoo.ch",
    "bob@example.org.evil.ch",
    "alic\u00e9@gmail.com",
    "mailto:bob@gmx.ch",
]

MUST_ALLOW = [
    'sdist = { url = "https://files.pythonhosted.org/packages/d8/53/'
    '6f443c9a4a8358a93a6792e2acffb9d9d5cb0a5cfd8802644b7b1c9a02e4/colorama-0.4.6.tar.gz", '
    'hash = "sha256:08695f5cb7ed6e0531a20572697297273c47b8cae5a63ffc6d6ed5c201be6e44" }',
    "sha256:97c4f3b1f3c7414aa36465e09b8220f1d03627993bd51b1282e193753c80557b",
    "commit 3d3c42e5aac5ba805825da76410c181273ba90b1",
    "seenAt: 2026-12-01T10:00:00+01:00",
    "upload-time = 2022-10-25T02:36:22.414Z",
    "ts 2026-12-28T14:15:36.0123456789Z",
    "coordinates: [46.2101, 7.5302]",
    "geo: {lat: 46.21018, lon: 7.53025}",
    "price: 1814 CHF, deposit CHF 300, linen CHF 45",
    "amount: 1'800",
    "id 360d4d59-2680-4f1b-aaaf-80799b07d053",
    "someone@example.org",
    "41898282+github-actions[bot]@users.noreply.github.com",
    "postalCode: 3961, week 2027-W07",
    "version 0.13.4 and 1.20.0",
    "1.0.0-rc.1",
    "20261201T100000Z",
    "lon: 7.0791234567",  # decimal fraction, not a number start
    "coordinates: [46.2291712, 7.3456789]",
    "CHF 1'814.50",
    "noreply@example.org",
    "no-reply@agency-mail.ch",
    "41898282+github-actions[bot]@users.noreply.github.com",
]


@pytest.mark.parametrize("line", MUST_CATCH)
def test_must_catch(line):
    assert pii.scan_text(line), line


@pytest.mark.parametrize("line", MUST_ALLOW)
def test_must_allow(line):
    assert pii.scan_text(line) == [], line


def test_allowlist_is_per_match():
    hits = pii.scan_text("someone@example.org, private@gmail.com")
    assert hits == [("email", "private@gmail.com")]


def test_only_known_lock_files_and_own_tests_excluded():
    for path in ("uv.lock", "flake.lock", "package-lock.json", "sub/uv.lock", "tests/test_pii.py"):
        assert pii.EXCLUDE.search(path), path
    for path in ("schemas/place.md", "contacts.lock", "notes/booking.lock"):
        assert not pii.EXCLUDE.search(path), path
