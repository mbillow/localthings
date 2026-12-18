"""NZ64N7757GK cooktop (ARTIK051_GB_CT_001) with a paired NK24N9804VB hood.

The hood is /device/1 over OCF. Its slot repeats the cooktop's own
/information/vs/0 and never reads back the fan or light, so it must bind as a
hood with write-only controls rather than as a second cooktop.
"""

from typing import ClassVar, cast

from homeassistant.core import HomeAssistant, State
from pytest_homeassistant_custom_component.common import mock_restore_cache

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.fan import LocalThingsAssumedHoodFan
from custom_components.localthings.light import LocalThingsLight
from custom_components.localthings.registry.capabilities.cooktop import (
    ARTIK051_HOOD_MODE,
    ARTIK051_HOOD_POWER,
    LEGACY_HOOD_MODE,
    LEGACY_HOOD_POWER,
    is_artik051_hood_slot,
)
from custom_components.localthings.registry.entities import FanDesc, LightDesc
from custom_components.localthings.registry.subdevices import Subdevice
from tests.conftest import _discover_full, _load_device_full

NAME = "cooktop_artik051_gb_ct_hood"
HOOD = Subdevice(kind="indexed", key="1", seed_path=("device", "1"))


def _discover():
    resources, oic_res, seeds = _load_device_full(NAME)
    bound, materialized, _skipped, full, _name = _discover_full(resources, oic_res, seeds)
    return bound, materialized, full


def test_the_hood_is_subdevice_1_with_hood_entities_only():
    bound, materialized, _full = _discover()

    assert [s.key for s in materialized] == ["1"]
    hood_keys = {b.desc.key for b in bound if b.subdevice.key == "1"}
    assert hood_keys == {
        "alarm_code",
        "cloud_connected",
        "paired_hood_fan",
        "paired_hood_light",
        "paired_hood_model",
    }
    hood_caps = {b.capability for b in bound if b.subdevice.key == "1"}
    assert ARTIK051_HOOD_POWER in hood_caps and ARTIK051_HOOD_MODE in hood_caps
    assert LEGACY_HOOD_POWER not in hood_caps and LEGACY_HOOD_MODE not in hood_caps


# The same slot, read after a Home Assistant restart: a shorter options list
# without Bluetooth, reporting Lamp_NotSupported while the light worked.
_SHORT_OPTIONS = [
    "DeviceType_NK7000MM_VT",
    "FanSpeed_5",
    "Lamp_NotSupported",
    "ShutOffTimerState_Ready",
]


def test_the_hood_binds_the_same_from_its_short_read():
    resources, oic_res, seeds = _load_device_full(NAME)
    seed = [
        {**e, "rep": {"x.com.samsung.da.options": _SHORT_OPTIONS}}
        if e.get("href") == "/mode/vs/1"
        else e
        for e in seeds["/device/1"]
    ]
    bound, _materialized, _skipped, _full, _name = _discover_full(
        resources, oic_res, {"/device/1": seed}
    )

    hood_keys = {b.desc.key for b in bound if b.subdevice.key == "1"}
    assert {"paired_hood_fan", "paired_hood_light", "paired_hood_model"} <= hood_keys


def test_the_cooktop_keeps_its_burners():
    bound, _materialized, full = _discover()

    assert not is_artik051_hood_slot(full)
    main_keys = {b.desc.key for b in bound if b.subdevice.key != "1"}
    assert {"any_burner_active", "burner_0_state", "power_switch"} <= main_keys
    assert not any(k.startswith("paired_hood_") for k in main_keys)


def test_a_cooktop_without_an_nk_model_is_not_a_hood():
    information = {"x.com.samsung.da.description": "ARTIK051_GLOBAL_COOKTOP"}
    cooktop = {"x.com.samsung.da.options": ["DeviceType_NV6000N-/EU3"]}
    hood = {"x.com.samsung.da.options": ["DeviceType_NK7000MM_VT"]}

    assert not is_artik051_hood_slot({"/information/vs/0": information, "/mode/vs/0": cooktop})
    assert is_artik051_hood_slot({"/information/vs/0": information, "/mode/vs/0": hood})
    tp6x = {"x.com.samsung.da.description": "TP6X_CT_16K_HOOD"}
    assert not is_artik051_hood_slot({"/information/vs/0": tp6x, "/mode/vs/0": hood})


def test_the_writes_go_to_the_hood_slot_without_remote_control_or_readback():
    (fan,) = ARTIK051_HOOD_POWER.entities
    light = next(d for d in ARTIK051_HOOD_MODE.entities if d.key == "paired_hood_light")
    assert isinstance(fan, FanDesc) and fan.write_fn is not None
    assert isinstance(light, LightDesc) and light.write_fn is not None

    for desc in (fan, light):
        assert desc.assumed_state
        assert not desc.needs_remote_control
        assert desc.command_fn is not None and desc.command_fn(True)

    assert fan.write_fn(("power", True), {}) == (
        ["power", "vs", "0"],
        {"x.com.samsung.da.power": "On"},
    )
    assert fan.write_fn(("speed", "2"), {}) == (
        ["mode", "vs", "0"],
        {"x.com.samsung.da.options": ["FanSpeed_2"]},
    )
    assert light.write_fn(True, {}) == (
        ["mode", "vs", "0"],
        {"x.com.samsung.da.options": ["Lamp_On"]},
    )
    assert HOOD.to_actual("/mode/vs/0") == "/mode/vs/1"
    assert HOOD.to_actual("/power/vs/0") == "/power/vs/1"


class _FakeCoordinator:
    device_key = "TEST-COOKTOP"
    data: ClassVar[dict] = {}

    def __init__(self, sent=True):
        self.commands = []
        self._sent = sent

    def resource(self, href):
        return {}

    def canonical_resources(self, subdevice):
        assert subdevice.key == "1"
        # What the slot always reads, light and fan on or off.
        return {
            "/power/vs/0": {"x.com.samsung.da.power": "Off"},
            "/mode/vs/0": {"x.com.samsung.da.options": ["FanSpeed_0", "Lamp_Off"]},
        }

    def device_info_for(self, subdevice):
        return {}

    def async_add_listener(self, update_callback, context=None):
        return lambda: None

    async def async_send_command(self, bound, payload):
        self.commands.append(payload)
        return self._sent


def _entity(cls, key, sent=True, hass=None, coordinator=None):
    bound, _materialized, _full = _discover()
    hood_bound = next(b for b in bound if b.desc.key == key)
    coordinator = coordinator or _FakeCoordinator(sent)
    entity = cls(cast(LocalThingsCoordinator, coordinator), hood_bound)
    entity.async_write_ha_state = lambda: None
    if hass is not None:
        entity.hass = hass
    return entity, coordinator


async def test_the_light_shows_the_last_command():
    light, coordinator = _entity(LocalThingsLight, "paired_hood_light")
    assert light.assumed_state
    assert light.is_on is None

    await light.async_turn_on()
    assert light.is_on is True
    await light.async_turn_off()
    assert light.is_on is False
    assert coordinator.commands == [True, False]


async def test_a_failed_light_write_changes_nothing():
    light, _coordinator = _entity(LocalThingsLight, "paired_hood_light", sent=False)

    await light.async_turn_on()

    assert light.is_on is None


async def test_the_fan_shows_the_last_command(hass: HomeAssistant):
    fan, coordinator = _entity(LocalThingsAssumedHoodFan, "paired_hood_fan", hass=hass)
    assert fan.assumed_state
    assert fan.is_on is None and fan.percentage is None

    await fan.async_set_percentage(50)
    assert coordinator.commands == [("power", True), ("speed", "2")]
    assert fan.is_on is True and fan.percentage == 50

    # Power On again: the hood may have been switched off on its own buttons.
    await fan.async_set_percentage(100)
    assert coordinator.commands[-2:] == [("power", True), ("speed", "4")]
    assert fan.percentage == 100

    await fan.async_turn_off()
    assert coordinator.commands[-1] == ("power", False)
    assert fan.is_on is False and fan.percentage == 0


async def test_turning_the_fan_on_always_sends_power_on(hass: HomeAssistant):
    fan, coordinator = _entity(LocalThingsAssumedHoodFan, "paired_hood_fan", hass=hass)

    await fan.async_turn_on()
    await fan.async_turn_on()

    assert coordinator.commands == [("power", True), ("power", True)]
    assert fan.percentage == 25


async def test_the_light_always_sends_its_command():
    light, coordinator = _entity(LocalThingsLight, "paired_hood_light")

    await light.async_turn_on()
    await light.async_turn_on()

    assert coordinator.commands == [True, True]


async def test_the_fan_restores_its_last_command(hass: HomeAssistant):
    fan, _coordinator = _entity(LocalThingsAssumedHoodFan, "paired_hood_fan")
    fan.hass = hass
    fan.entity_id = "fan.test_hood"
    mock_restore_cache(hass, [State(fan.entity_id, "on", {"percentage": 75})])

    await fan.async_added_to_hass()

    assert fan.is_on is True
    assert fan.percentage == 75


async def test_the_light_restores_its_last_command(hass: HomeAssistant):
    light, _coordinator = _entity(LocalThingsLight, "paired_hood_light")
    light.hass = hass
    light.entity_id = "light.test_hood"
    mock_restore_cache(hass, [State(light.entity_id, "on")])

    await light.async_added_to_hass()

    assert light.is_on is True


async def test_an_unknown_last_state_stays_unknown(hass: HomeAssistant):
    fan, _coordinator = _entity(LocalThingsAssumedHoodFan, "paired_hood_fan")
    fan.hass = hass
    fan.entity_id = "fan.test_hood"
    mock_restore_cache(hass, [State(fan.entity_id, "unavailable")])

    await fan.async_added_to_hass()

    assert fan.is_on is None


async def test_a_speed_after_a_failed_power_on_is_not_sent():
    fan, coordinator = _entity(LocalThingsAssumedHoodFan, "paired_hood_fan", sent=False)

    await fan.async_set_percentage(75)

    assert coordinator.commands == [("power", True)]
    assert fan.is_on is None


async def test_the_light_follows_the_fan_starting_and_stopping(hass: HomeAssistant):
    """On the NK24N9804VB, starting the fan switches the lamp on and stopping
    it switches the lamp off (#1044)."""
    fan, coordinator = _entity(LocalThingsAssumedHoodFan, "paired_hood_fan", hass=hass)
    light, _ = _entity(LocalThingsLight, "paired_hood_light", hass=hass, coordinator=coordinator)
    light.entity_id = "light.test_hood"
    await light.async_added_to_hass()

    await fan.async_set_percentage(75)
    assert light.is_on is True

    # A lamp switched off while the fan runs stays off through a speed change.
    await light.async_turn_off()
    await fan.async_set_percentage(100)
    assert light.is_on is False

    await fan.async_turn_off()
    assert light.is_on is False
    await fan.async_turn_on()
    assert light.is_on is True
    await fan.async_turn_off()
    assert light.is_on is False
