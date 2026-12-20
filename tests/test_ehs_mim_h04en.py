"""Issue #682: the MIM-H04EN EHS Wi-Fi kit and the SAC_EHS_MONO heat pump
behind it, from the reporter's 0.35.0 diagnostics."""

import json
from typing import ClassVar, cast

import pytest
from homeassistant.components.climate import (
    DEFAULT_MAX_TEMP,
    DEFAULT_MIN_TEMP,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.exceptions import ServiceValidationError

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.batch import parse_device0_batch
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import SensorDesc
from custom_components.localthings.water_heater import LocalThingsWaterHeater
from custom_components.localthings.zone_climate import LocalThingsZoneClimate
from tests.conftest import FIXTURES, _discover_full, _load_device_full

_NAME = "ehs_mim_h04en"
_DEVICE_TYPES = ("oic.wk.d", "oic.d.airconditioner")
_HEAT_PUMP = "/0a1b2c3d-0000-4000-8000-000001200000/device/0"


def _registry(resources, device_types=()):
    reg = resolve(resources, device_types=device_types)
    assert reg is not None
    return reg


def _unbound(resources, device_types=()):
    reg = _registry(resources, device_types)
    unbound = []
    discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    return reg.name, unbound


def _heat_pump():
    _, _, seeds = _load_device_full(_NAME)
    return parse_device0_batch(seeds[_HEAT_PUMP])


def _heat_pump_state():
    resources = _heat_pump()
    reg = _registry(resources)
    return flatten(discover(resources, reg.capabilities, reg.pattern_capabilities), resources)


def test_the_collections_own_batch_entry_is_not_a_resource():
    raw = json.loads((FIXTURES / f"{_NAME}_device.json").read_text())
    assert raw["device0"][0]["href"] == "/device/0"
    resources, _, _ = _load_device_full(_NAME)
    assert "/device/0" not in resources
    assert "/device/0" not in _heat_pump()


def test_the_wifi_kit_is_fully_covered():
    resources, _, _ = _load_device_full(_NAME)
    assert _unbound(resources, _DEVICE_TYPES) == ("airconditioner", [])


def test_the_heat_pump_is_fully_covered():
    assert _unbound(_heat_pump()) == ("ehs", [])


def test_the_heat_pump_materializes_behind_the_kit():
    resources, oic_res, seeds = _load_device_full(_NAME)
    _, materialized, skipped, _, name = _discover_full(resources, oic_res, seeds, _DEVICE_TYPES)
    assert name == "airconditioner"
    assert [s.key for s in materialized] == ["0a1b2c3d-0000-4000-8000-000001200000"]
    assert skipped == []


def test_the_heat_pumps_new_readings():
    state = _heat_pump_state()
    assert state["outdoor_temperature"] == 7.9
    assert state["heat_generated_kwh"] == 23294.287
    assert state["booster_heater"] is False
    assert state["three_way_valve"] == "Room"


def test_power_in_kw_is_labelled_kw():
    resources = _heat_pump()
    reg = _registry(resources)
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities)
    desc = next(b.desc for b in bound if b.desc.key == "power_watts")
    assert isinstance(desc, SensorDesc) and desc.unit_fn is not None
    rep = resources["/energy/consumption/vs/0"]
    assert flatten(bound, resources)["power_watts"] == 1.034
    assert desc.unit_fn(rep) == "kW"
    assert desc.unit_fn({**rep, "x.com.samsung.da.instantaneousPowerUnit": "W"}) == "W"
    assert desc.unit_fn({}) == "W"


def test_one_counter_is_one_energy_sensor():
    """cumulativeConsumption repeats cumulativePower on this board."""
    state = _heat_pump_state()
    assert state["energy_kwh"] == 16.839
    assert "power_energy_kwh" not in state


class _FakeCoordinator:
    device_key = "TEST-EHS-SERIAL"
    device_info: ClassVar[dict] = {}
    data: ClassVar[dict] = {}

    def __init__(self, resources):
        self.last_resources = resources
        self.commands = []

    def resource(self, href):
        return self.last_resources.get(href, {})

    def canonical_resources(self, subdevice):
        return self.last_resources

    async def async_send_command(self, bound, payload):
        self.commands.append((bound, payload))


def _bound_entity(resources, key):
    reg = _registry(resources)
    return next(
        b
        for b in discover(resources, reg.capabilities, reg.pattern_capabilities)
        if b.desc.key == key
    )


def _set_heat(resources):
    """The live unit's zone in Heat (docs/investigations/ehs-mim-h04en-setpoints.md)."""
    resources["/mode/vs/0"] = {**resources["/mode/vs/0"], "x.com.samsung.da.modes": ["Heat"]}
    resources["/temperatures/indoor/vs/0"] = {
        **resources["/temperatures/indoor/vs/0"],
        "x.com.samsung.da.desired": 45.0,
        "x.com.samsung.da.minimum": 25.0,
        "x.com.samsung.da.maximum": 65.0,
        "x.com.samsung.da.displaycondition.button": "Enable",
    }


async def test_mim_dhw_setpoint_is_sent_as_a_number():
    resources = _heat_pump()
    coordinator = _FakeCoordinator(resources)
    entity = LocalThingsWaterHeater(
        cast(LocalThingsCoordinator, coordinator), _bound_entity(resources, "water_heater")
    )
    await entity.async_set_temperature(temperature=51)
    _, (kind, value) = coordinator.commands[-1]
    assert (kind, value) == ("temperature", 51.0)
    assert isinstance(value, float)


async def test_mim_zone_setpoint_is_sent_as_a_number():
    resources = _heat_pump()
    _set_heat(resources)
    coordinator = _FakeCoordinator(resources)
    entity = LocalThingsZoneClimate(
        cast(LocalThingsCoordinator, coordinator), _bound_entity(resources, "zone_climate")
    )
    await entity.async_set_temperature(temperature=23)
    _, (kind, value) = coordinator.commands[-1]
    assert (kind, value) == ("temperature", 23.0)
    assert isinstance(value, float)


def test_mim_zone_number_setpoint_is_sent_as_a_number():
    resources = _heat_pump()
    bound = _bound_entity(resources, "zone_target_temperature")
    _, body = bound.desc.write_fn(23, resources["/temperatures/indoor/vs/0"])
    assert body == {"x.com.samsung.da.desired": 23.0}
    assert isinstance(body["x.com.samsung.da.desired"], float)


def _zone_climate(resources):
    coordinator = _FakeCoordinator(resources)
    entity = LocalThingsZoneClimate(
        cast(LocalThingsCoordinator, coordinator), _bound_entity(resources, "zone_climate")
    )
    return entity, coordinator


def test_mim_auto_zone_is_not_adjustable():
    entity, _ = _zone_climate(_heat_pump())
    assert not entity.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE
    assert entity.native_target_temperature is None
    assert (entity.min_temp, entity.max_temp) == (DEFAULT_MIN_TEMP, DEFAULT_MAX_TEMP)


async def test_set_temperature_when_not_adjustable_raises():
    entity, coordinator = _zone_climate(_heat_pump())
    with pytest.raises(ServiceValidationError) as err:
        await entity.async_set_temperature(temperature=23)
    assert err.value.translation_key == "setpoint_not_adjustable"
    assert coordinator.commands == []


def test_zone_setpoint_follows_mode_change():
    resources = _heat_pump()
    entity, _ = _zone_climate(resources)
    _set_heat(resources)
    assert entity.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE
    assert (entity.min_temp, entity.max_temp) == (25.0, 65.0)
    assert entity.native_target_temperature == 45.0


def test_mim_dhw_range_unchanged():
    resources = _heat_pump()
    entity = LocalThingsWaterHeater(
        cast(LocalThingsCoordinator, _FakeCoordinator(resources)),
        _bound_entity(resources, "water_heater"),
    )
    assert (entity.min_temp, entity.max_temp) == (36.0, 55.0)


def test_mim_zone_locks_as_soon_as_mode_reads_auto():
    # The unit keeps reporting Heat's range for ~20 s after a switch to Auto,
    # while the mode write is already in the cache.
    resources = _heat_pump()
    _set_heat(resources)
    resources["/mode/vs/0"] = {**resources["/mode/vs/0"], "x.com.samsung.da.modes": ["Auto"]}
    entity, _ = _zone_climate(resources)
    assert not entity.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE
    assert entity.native_target_temperature is None


async def test_switching_to_auto_with_a_temperature_writes_nothing():
    resources = _heat_pump()
    _set_heat(resources)
    entity, coordinator = _zone_climate(resources)

    async def send(bound, payload):
        # The coordinator applies a mode write to its cache before the next call.
        coordinator.commands.append((bound, payload))
        if payload[0] == "mode":
            resources["/mode/vs/0"] = {
                **resources["/mode/vs/0"],
                "x.com.samsung.da.modes": [payload[1]],
            }

    coordinator.async_send_command = send
    with pytest.raises(ServiceValidationError):
        await entity.async_set_temperature(hvac_mode=HVACMode.AUTO, temperature=40)
    assert coordinator.commands == []


async def test_switching_from_auto_to_heat_with_a_temperature_writes_both():
    entity, coordinator = _zone_climate(resources := _heat_pump())

    async def send(bound, payload):
        # The coordinator's refresh after the mode write reads Heat's unlocked rep.
        coordinator.commands.append((bound, payload))
        if payload == ("mode", "Heat"):
            _set_heat(resources)

    coordinator.async_send_command = send
    await entity.async_set_temperature(hvac_mode=HVACMode.HEAT, temperature=40)
    assert [payload for _, payload in coordinator.commands] == [
        ("mode", "Heat"),
        ("temperature", 40.0),
    ]


def test_legacy_zone_number_refuses_while_locked():
    resources = _heat_pump()
    desc = _bound_entity(resources, "zone_target_temperature").desc
    rep = resources["/temperatures/indoor/vs/0"]
    assert desc.validate_fn(23, rep, resources) == "setpoint_not_adjustable"
    _set_heat(resources)
    assert desc.validate_fn(23, resources["/temperatures/indoor/vs/0"], resources) is None
