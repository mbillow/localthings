"""Issue #983: the preset control is offered only where there are presets."""

from homeassistant.components.climate import ClimateEntityFeature

from custom_components.localthings.climate import LocalThingsClimate
from custom_components.localthings.registry.entities import ClimateDesc
from tests.test_subdevice_discovery import _coordinator, _discover

_AC = ("oic.wk.d", "oic.d.airconditioner")


async def _climate(hass, fixture, device_types=()) -> LocalThingsClimate:
    coordinator = _coordinator(hass)
    await _discover(coordinator, fixture, device_types)
    bound = next(b for b in coordinator.bound if isinstance(b.desc, ClimateDesc))
    return LocalThingsClimate(coordinator, bound)


async def test_a_system_ac_indoor_unit_without_presets_offers_no_preset_control(hass):
    entity = await _climate(hass, "airconditioner_aim_h04n_system_ac", _AC)
    assert entity.preset_modes == []
    assert not entity.supported_features & ClimateEntityFeature.PRESET_MODE


async def test_a_unit_with_convenient_modes_keeps_its_preset_control(hass):
    entity = await _climate(hass, "airconditioner_tp2x_rac_20k")
    assert entity.preset_modes
    assert entity.supported_features & ClimateEntityFeature.PRESET_MODE
