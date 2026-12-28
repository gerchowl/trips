from __future__ import annotations

import pytest

from trips import observations
from trips.records import RecordError, fields_hash

from .conftest import obs


def test_hash_ignores_key_order_whitespace_and_nulls():
    a = {"title": "Chalet Alpha ", "beds": 6, "view": None, "geo": {"lat": 1, "lon": 2}}
    b = {"geo": {"lon": 2, "lat": 1}, "beds": 6, "title": "Chalet Alpha"}
    assert fields_hash(a) == fields_hash(b)
    assert fields_hash(a) != fields_hash({**b, "beds": 7})


def test_add_appends_and_skips_exact_duplicates(instance):
    item = obs("portal-y", "uuid-1", "Chalet Alpha", 46.2101, 7.5302)
    assert observations.add(instance, "portal-y", [item]) == (1, 0)
    assert observations.add(instance, "portal-y", [item]) == (0, 1)
    logged = observations.read_log(observations.log_path(instance, "portal-y"))
    assert len(logged) == 1 and logged[0]["hash"].startswith("sha256:")


@pytest.mark.parametrize(
    "bad",
    [
        {"sourceRef": "x", "seenAt": "2026-12-01T10:00:00+01:00"},  # no fields
        {"sourceRef": "x", "seenAt": "2026-12-01T10:00:00", "fields": {}},  # no offset
        {"sourceRef": "", "seenAt": "2026-12-01T10:00:00+01:00", "fields": {}},
        {"sourceRef": "x", "seenAt": "2026-12-01T10:00:00+01:00", "fields": {}, "oops": 1},
        {"source": "other", "sourceRef": "x", "seenAt": "2026-12-01T10:00:00+01:00", "fields": {}},
    ],
)
def test_invalid_observation_rejected_and_nothing_written(instance, bad):
    good = obs("portal-y", "uuid-1", "Chalet Alpha", 46.2101, 7.5302)
    with pytest.raises(RecordError):
        observations.add(instance, "portal-y", [good, bad])
    assert not observations.log_path(instance, "portal-y").exists()


def test_parse_input_accepts_object_array_and_jsonl():
    assert len(observations.parse_input('{"a": 1}')) == 1
    assert len(observations.parse_input('[{"a": 1}, {"a": 2}]')) == 2
    assert len(observations.parse_input('{"a": 1}\n{"a": 2}\n')) == 2
