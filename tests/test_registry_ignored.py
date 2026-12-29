"""Tests that known-noise hrefs don't show up as coverage gaps.

Each device-type registry folds in registry.capabilities.ignored.IGNORED so
that Bixby/voice/network/OTA housekeeping resources aren't reported as
unbound. This guards two things at once: that the ignored hrefs are
actually suppressed, and (via a plain import) that no ignored href
collides with a real capability declared elsewhere for the same family.
"""

import json
from pathlib import Path

import pytest

from custom_components.localthings.registry.batch import parse_device0_batch
from custom_components.localthings.registry.by_type import (
    _REGISTRY_BY_KEY,
    dishwasher,
    refrigerator,
    washer,
)
from custom_components.localthings.registry.capabilities.ignored import IGNORED

FIXTURES = Path(__file__).resolve().parent / "fixtures"

_IGNORED_HREFS = {cap.href for cap in IGNORED}


def _load(name: str) -> dict:
    data = json.loads((FIXTURES / name).read_text())
    return parse_device0_batch(data["device0"])


def _unbound_hrefs(resources, registry) -> list[str]:
    unbound = []
    from custom_components.localthings.registry.discovery import discover

    discover(resources, registry.capabilities, registry.pattern_capabilities, log=unbound.append)
    return unbound


def test_ignored_hrefs_absent_from_dishwasher_gaps():
    resources = _load("dishwasher_device.json")
    unbound = _unbound_hrefs(resources, dishwasher.REGISTRY)
    present_ignored = _IGNORED_HREFS & set(unbound)
    assert not present_ignored, f"ignored hrefs leaked into gap report: {present_ignored}"


def test_ignored_hrefs_absent_from_refrigerator_gaps():
    resources = _load("refrigerator_device.json")
    unbound = _unbound_hrefs(resources, refrigerator.REGISTRY)
    present_ignored = _IGNORED_HREFS & set(unbound)
    assert not present_ignored, f"ignored hrefs leaked into gap report: {present_ignored}"


def test_dishwasher_fixture_has_no_remaining_gaps():
    """Sanity check that the gap mechanism isn't silencing everything.

    Every href in the dishwasher fixture is now either mapped to a
    capability or listed in capabilities.ignored — if this starts failing
    because a genuinely new gap appeared, that's the interesting case to
    look at (add the href to ignored.py or map it, don't just delete this
    assertion).
    """
    resources = _load("dishwasher_device.json")
    unbound = set(_unbound_hrefs(resources, dishwasher.REGISTRY))
    assert unbound == set()


class TestWasherIgnoredHrefs:
    def test_washer_hrefs_are_ignored(self):
        from custom_components.localthings.registry.capabilities.ignored import IGNORED

        ignored_hrefs = {cap.href for cap in IGNORED}
        for href in (
            "/st/washercourse/vs/0",
            "/wm/welcomemsg/vs/0",
            "/wm/personalcourse/vs/0",
            "/energy/consumption/0",
            "/cycleinterface/vs/0",
            "/drlc/0",
            "/operational/state/0",
        ):
            assert href in ignored_hrefs, f"{href} should be in ignored.IGNORED"


def test_misspelled_remote_control_href_is_not_a_gap():
    """A WW90DG6U85LBU1 serves /remotectrl/vsvs beside /remotectrl/vs/0 (#1022)."""
    resources = _load("washer_device.json")
    resources["/remotectrl/vsvs"] = {"x.com.samsung.da.remoteControlEnabled": "true"}
    assert "/remotectrl/vsvs" not in _unbound_hrefs(resources, washer.REGISTRY)


# Read off a washer and a dryer on DA_WM_TP1_21_COMMON (20313441 / 20313541,
# firmware 260716). Many other types list the same hrefs in /oic/res.
_ADVERTISED = {
    "/multidevice/vs/0": {"x.com.samsung.da.numofsubdevice": "1"},
    "/devicelog/connectioninfo": {
        "x.com.samsung.devicelog.version": "1.0",
        "x.com.samsung.devicelog.connectioninfo": "**REDACTED**",
    },
    "/calmconnection/command": {
        "x.com.samsung.calmconnection.supportcommands": ["restartThing", "updateWifi"]
    },
}


@pytest.mark.parametrize("name", sorted(_REGISTRY_BY_KEY))
def test_advertised_plumbing_is_covered_on_every_type(name):
    """Any appliance can serve these, so none may report them as a gap, poll
    them, or ask for them unlisted on a max_fragment_length board."""
    registry = _REGISTRY_BY_KEY[name]
    assert not set(_ADVERTISED) & set(_unbound_hrefs(_ADVERTISED, registry))
    assert {cap.poll_tier for href in _ADVERTISED for cap in registry.capabilities[href]} == {
        "never"
    }
    assert set(_ADVERTISED) <= registry.advertised_only_hrefs
