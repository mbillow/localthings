"""Read-only live overview readings from the Samsung MIM-E03FN Wi-Fi kit."""

import pytest

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type.ehs import REGISTRY
from custom_components.localthings.registry.capabilities.ehs import (
    _overview_number,
    _overview_running,
)
from custom_components.localthings.registry.discovery import discover

HREF = "/overview/vs/0"


def test_overview_discovery_and_values():
    # Minimal anonymized representation of the live EHS overview.
    resources = {
        HREF: {
            "rt": ["x.com.samsung.da.overview"],
            "if": ["oic.if.a"],
            "x.com.samsung.da.compwaterouttemp": "32,5",
            "x.com.samsung.da.compwaterintemp": "28,0",
            "x.com.samsung.da.lpm": "21",
            "x.com.samsung.da.outsidetemp": "-1,2",
            "x.com.samsung.da.waterpressure": "0,9",
            "x.com.samsung.da.comp": "On",
            "x.com.samsung.da.waterpump": "On",
            "x.com.samsung.da.heater": "Off",
            "x.com.samsung.da.boosterheater": "Off",
            "x.com.samsung.da.waterflowdhw": "Off",
            "x.com.samsung.da.waterflowzone1": "On",
            "x.com.samsung.da.outdoormode": "Heating",
            "x.com.samsung.da.pressureunit": "bar",
            "x.com.samsung.da.waterflowunit": "LPM",
        }
    }
    bound = discover(resources, REGISTRY.capabilities, REGISTRY.pattern_capabilities)
    assert len(REGISTRY.capabilities[HREF]) == 1
    assert len(bound) == 12
    assert all(b.capability.poll_tier == "warm" for b in bound)
    assert all(getattr(b.desc, "write_fn", None) is None for b in bound)
    assert flatten(bound, resources) == {
        "overview_flow_temperature": 32.5,
        "overview_return_temperature": 28.0,
        "overview_flow_rate": 21.0,
        "overview_outdoor_temperature": -1.2,
        "overview_water_pressure": 0.9,
        "overview_compressor": True,
        "overview_water_pump": True,
        "overview_backup_heater": False,
        "overview_booster_heater": False,
        "overview_dhw_flow": False,
        "overview_zone1_flow": True,
        "overview_operating_mode": "Heating",
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (" 28,5 ", 28.5),
        ("-1.2", -1.2),
        (0, 0.0),
        (21.2, 21.2),
        (True, None),
        (None, None),
        ("", None),
        ("invalid", None),
        ("NaN", None),
        ("Infinity", None),
    ],
)
def test_overview_number(value, expected):
    assert _overview_number(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("On", True),
        (" off ", False),
        (True, True),
        (False, False),
        ("Disable", None),
        ("unknown", None),
        (None, None),
    ],
)
def test_overview_running(value, expected):
    assert _overview_running(value) is expected


def test_overview_not_discovered_without_resource():
    assert not discover({}, REGISTRY.capabilities, REGISTRY.pattern_capabilities)
