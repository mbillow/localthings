"""Issue #984: a legacy /airflow/vs/0 board offers the fan speeds and swing
directions it lists, and the whole scale only when it lists none."""

from custom_components.localthings.climate import AIRFLOW_HREF, LocalThingsClimate
from custom_components.localthings.registry.entities import ClimateDesc
from tests.test_subdevice_discovery import _coordinator, _discover

_AC = ("oic.wk.d", "oic.d.airconditioner")


async def _climate(hass, fixture, device_types=()):
    coordinator = _coordinator(hass)
    await _discover(coordinator, fixture, device_types)
    bound = next(b for b in coordinator.bound if isinstance(b.desc, ClimateDesc))
    return coordinator, LocalThingsClimate(coordinator, bound)


async def test_listed_speeds_and_directions_are_the_options(hass):
    _, entity = await _climate(hass, "airconditioner_aim_h04n_system_ac", _AC)
    assert entity.fan_modes == ["auto", "low", "medium", "high"]
    assert entity.swing_modes == ["vertical", "off"]


async def test_a_partial_update_keeps_the_listed_options(hass):
    coordinator, entity = await _climate(hass, "airconditioner_aim_h04n_system_ac", _AC)
    coordinator._observe.apply(AIRFLOW_HREF, {"x.com.samsung.da.speedLevel": "2"}, source="observe")
    assert entity.fan_modes == ["auto", "low", "medium", "high"]


async def test_a_board_listing_nothing_offers_the_whole_scale(hass):
    _, entity = await _climate(hass, "airconditioner_artik051_dongle_fac_18k")
    assert entity.fan_modes == ["auto", "low", "medium", "high", "turbo"]
    assert entity.swing_modes == ["off", "both", "vertical", "horizontal"]


async def test_a_speed_set_from_the_remote_outside_the_list_is_offered(hass):
    coordinator, entity = await _climate(hass, "airconditioner_aim_h04n_system_ac", _AC)
    coordinator._observe.apply(AIRFLOW_HREF, {"x.com.samsung.da.speedLevel": "4"}, source="observe")
    assert entity.fan_mode == "turbo"
    assert entity.fan_modes == ["auto", "low", "medium", "high", "turbo"]


async def test_a_list_of_unknown_codes_falls_back_to_the_whole_scale(hass):
    coordinator, entity = await _climate(hass, "airconditioner_aim_h04n_system_ac", _AC)
    coordinator._observe.apply(
        AIRFLOW_HREF, {"x.com.samsung.da.supportedSpeedLevels": ["11", "12"]}, source="poll"
    )
    assert entity.fan_modes == ["auto", "low", "medium", "high", "turbo"]
