"""Every fixture, discovered the way the coordinator would, against its golden.

A golden lists the entities a device gets and what each one computes from the
dump. After an intended change, run `scripts/triage_dump.py golden` and read
the diff: every changed line is a change on that appliance.
"""

import json

import pytest

from scripts.device_fixtures import (
    FIXTURE_KEYS,
    FIXTURES,
    GOLDEN,
    IDENTITY_KEYS,
    describe,
    discover_fixture,
    fixture_names,
    format_fixture,
    format_golden,
    golden_path,
    load_fixture,
    residue,
)

# Hrefs known to be unbound; an entry here needs a reason.
_KNOWN_GAPS = {
    # No capability yet for either (see tests/test_airconditioner_cac.py).
    "airconditioner_cac": ["/settings/sound/optimization/vs/0", "/smartsensingcooling/vs/0"],
}


@pytest.mark.parametrize("name", fixture_names())
def test_fixture_matches_its_golden(name):
    text = golden_path(name).read_text(encoding="utf-8")
    actual = describe(discover_fixture(load_fixture(name)))
    # Through JSON, so a tuple compares equal to the list it is stored as.
    assert json.loads(json.dumps(actual)) == json.loads(text)
    assert format_golden(actual) == text


@pytest.mark.parametrize("name", fixture_names())
def test_fixture_is_typed_and_fully_bound(name):
    found = discover_fixture(load_fixture(name))
    assert found.device_type is not None
    assert found.unbound == _KNOWN_GAPS.get(name, [])


@pytest.mark.parametrize("name", fixture_names())
def test_fixture_follows_the_format(name):
    raw = load_fixture(name).raw
    assert set(raw) <= set(FIXTURE_KEYS)
    assert set(raw.get("identity", {})) <= set(IDENTITY_KEYS)
    assert raw["notes"] and all(isinstance(note, str) and note for note in raw["notes"])
    assert (FIXTURES / f"{name}_device.json").read_text(encoding="utf-8") == format_fixture(raw)
    assert residue(raw) == []


def test_every_golden_has_a_fixture():
    assert sorted(path.stem for path in GOLDEN.glob("*.json")) == fixture_names()
