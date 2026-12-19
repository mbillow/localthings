"""Read-only live overview readings from the Samsung MIM-E03FN Wi-Fi kit."""

import pytest

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type.ehs import REGISTRY
from custom_components.localthings.registry.capabilities.ehs import (
    _overview_number,
    _overview_running,
)
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import BinarySensorDesc, SensorDesc
from tests.conftest import _load_device

HREF = "/overview/vs/0"


def _state(resources):
    bound = discover(resources, REGISTRY.capabilities, REGISTRY.pattern_capabilities)
    return flatten(bound, resources)


def test_overview_discovery_and_values():
    resources = _load_device("ehs_mim_e03fn")
    bound = discover({HREF: resources[HREF]}, REGISTRY.capabilities, REGISTRY.pattern_capabilities)
    assert len(REGISTRY.capabilities[HREF]) == 1
    assert len(bound) == 12
    assert all(b.capability.poll_tier == "warm" for b in bound)
    assert all(getattr(b.desc, "write_fn", None) is None for b in bound)
    assert flatten(bound, resources) == {
        "flow_temperature": 33.5,
        "return_temperature": 31.5,
        "flow_rate": 21.0,
        "outdoor_temperature": 1.6,
        "water_pressure": 1.6,
        "compressor": True,
        "water_pump": True,
        "backup_heater": False,
        "booster_heater": False,
        "dhw_flow": False,
        "zone1_flow": True,
        "outdoor_operating_mode": "heating",
    }


def test_overview_descriptors():
    rep = _load_device("ehs_mim_e03fn")[HREF]
    entities = REGISTRY.capabilities[HREF][0].entities
    sensors = {d.key: d for d in entities if isinstance(d, SensorDesc)}
    binary = {d.key: d for d in entities if isinstance(d, BinarySensorDesc)}

    def unit(key):
        fn = sensors[key].unit_fn
        assert fn is not None
        return fn(rep)

    assert unit("water_pressure") == "bar"
    assert unit("flow_rate") == "L/min"
    rep.update(
        {
            "x.com.samsung.da.pressureunit": "kPa",
            "x.com.samsung.da.waterflowunit": "GPM",
        }
    )
    assert unit("water_pressure") == "kPa"
    assert unit("flow_rate") == "gal/min"
    for field in ("x.com.samsung.da.pressureunit", "x.com.samsung.da.waterflowunit"):
        del rep[field]
    assert unit("water_pressure") == "bar"
    assert unit("flow_rate") == "L/min"
    for key in ("dhw_flow", "zone1_flow"):
        assert binary[key].device_class is None
    for key in ("water_pump", "compressor", "booster_heater", "backup_heater"):
        assert binary[key].device_class == "running"
    assert sensors["outdoor_operating_mode"].device_class == "enum"
    assert "heating" in sensors["outdoor_operating_mode"].options


def test_overview_temperature_units_from_siblings():
    resources = _load_device("ehs_mim_e03fn")
    assert "x.com.samsung.da.unit" not in resources[HREF]
    entities = REGISTRY.capabilities[HREF][0].entities
    sensors = {d.key: d for d in entities if isinstance(d, SensorDesc)}
    for key in ("flow_temperature", "return_temperature", "outdoor_temperature"):
        fn = sensors[key].resource_unit_fn
        assert fn is not None
        assert fn(resources) == "°C"
        cycle = {"/ehscycle/vs/0": {"unit": "Fahrenheit"}}
        assert fn({**resources, **cycle}) == "°F"
        outside = {"/temperatures/outside/vs/0": {"x.com.samsung.da.unit": "Fahrenheit"}}
        assert fn({HREF: resources[HREF], **outside}) == "°F"


def test_partial_overview_prefers_each_live_reading_independently():
    resources = _load_device("ehs_mim_e03fn")
    resources["/temperatures/outside/vs/0"] = {"x.com.samsung.da.current": 12}
    resources["/controllerstatus/ehs/vs/0"] = {"x.com.samsung.da.ehs.boosterHeater": True}
    state = _state(resources)
    assert state["outdoor_temperature"] == 1.6
    assert state["booster_heater"] is False
    assert "cycle_outdoor_temperature" not in state
    for field in ("outsidetemp", "compwaterintemp", "boosterheater"):
        del resources[HREF]["x.com.samsung.da." + field]
    state = _state(resources)
    assert state["outdoor_temperature"] == 12
    assert state["booster_heater"] is True
    assert "cycle_outdoor_temperature" not in state
    assert "cycle_return_temperature" in state
    assert "return_temperature" not in state
    assert "cycle_flow_temperature" not in state
    assert "cycle_flow_rate" not in state
    assert state["flow_temperature"] == 33.5
    del resources["/temperatures/outside/vs/0"]
    assert "cycle_outdoor_temperature" in _state(resources)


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


def test_mim_e03fn_binds_or_ignores_every_href():
    # #1118: the six option hrefs raised the incomplete-coverage repair.
    resources = _load_device("ehs_mim_e03fn")
    unbound = []
    discover(resources, REGISTRY.capabilities, REGISTRY.pattern_capabilities, log=unbound.append)
    assert unbound == []
