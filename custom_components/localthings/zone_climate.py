"""Climate entity for one space-heating zone of a Samsung EHS heat pump.

Registered by climate.py's platform setup. Like water_heater.py, it binds one
resource (the zone's temperature) and reads its siblings from the coordinator
snapshot; the descriptor names the zone's power, mode and temperature hrefs,
so each zone of a multi-zone unit (issue #581) is the same class. Mode is
device-wide on EHS, so changing one zone's HVAC mode changes every zone's.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NoReturn, cast

from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import ServiceValidationError

from .const import DOMAIN
from .coordinator import LocalThingsCoordinator
from .entity import LocalThingsEntity
from .registry.capabilities.common import normalize_temp_unit
from .registry.capabilities.ehs import (
    encode_like,
    locks_in_auto,
    setpoint_bounds,
    zone_setpoint_adjustable,
)
from .registry.entities import ZoneClimateDesc

# The same mapping HA core's smartthings integration uses for EHS zones.
_DEVICE_TO_HVAC: dict[str, HVACMode] = {
    "cool": HVACMode.COOL,
    "heat": HVACMode.HEAT,
    "auto": HVACMode.AUTO,
}
_HVAC_TO_DEVICE: dict[HVACMode, str] = {
    HVACMode.COOL: "Cool",
    HVACMode.HEAT: "Heat",
    HVACMode.AUTO: "Auto",
}


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _first(value):
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


class LocalThingsZoneClimate(LocalThingsEntity, ClimateEntity):
    """One EHS zone: on/off, HVAC mode and the zone's setpoint."""

    _FEATURES = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(self, coordinator: LocalThingsCoordinator, bound) -> None:
        super().__init__(coordinator, bound)
        self._desc = cast(ZoneClimateDesc, bound.desc)

    def _rep(self, href: str) -> dict:
        return self.coordinator.resource(self._bound.subdevice.to_actual(href)) or {}

    def _is_on(self) -> bool:
        power = self._rep(self._desc.power_href).get("x.com.samsung.da.power", "")
        return str(power).lower() == "on"

    def _adjustable(self) -> bool:
        return zone_setpoint_adjustable(
            self._rep(self._desc.temperature_href), self._rep(self._desc.mode_href)
        )

    @property
    def supported_features(self) -> ClimateEntityFeature:
        if self._adjustable():
            return self._FEATURES
        return self._FEATURES & ~ClimateEntityFeature.TARGET_TEMPERATURE

    def _temperature(self, field: str):
        return _num(self._rep(self._desc.temperature_href).get(field))

    # -- temperature --------------------------------------------------------

    @property
    def native_temperature_unit(self) -> str:
        raw = self._rep(self._desc.temperature_href).get("x.com.samsung.da.unit")
        return (
            UnitOfTemperature.FAHRENHEIT
            if normalize_temp_unit(raw, "°C") == "°F"
            else UnitOfTemperature.CELSIUS
        )

    @property
    def native_current_temperature(self):
        return self._temperature("x.com.samsung.da.current")

    @property
    def native_target_temperature(self):
        if not self._adjustable():
            return None
        return self._temperature("x.com.samsung.da.desired")

    # Older cores need aliases; newer cores must not see deprecated members.
    if not TYPE_CHECKING and not hasattr(ClimateEntity, "native_temperature_unit"):
        temperature_unit = native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    @property
    def min_temp(self) -> float:
        bounds = setpoint_bounds(self._rep(self._desc.temperature_href))
        return bounds[0] if bounds else super().min_temp

    @property
    def max_temp(self) -> float:
        bounds = setpoint_bounds(self._rep(self._desc.temperature_href))
        return bounds[1] if bounds else super().max_temp

    @property
    def target_temperature_step(self) -> float:
        step = self._temperature("x.com.samsung.da.increment")
        return 0.5 if step is None else step

    # -- HVAC mode ------------------------------------------------------------

    @property
    def hvac_mode(self) -> HVACMode | None:
        if not self._is_on():
            return HVACMode.OFF
        code = _first(self._rep(self._desc.mode_href).get("x.com.samsung.da.modes"))
        return _DEVICE_TO_HVAC.get(str(code).lower()) if code is not None else None

    @property
    def hvac_modes(self) -> list[HVACMode]:
        modes = [HVACMode.OFF]
        for code in self._rep(self._desc.mode_href).get("x.com.samsung.da.supportedModes") or []:
            mode = _DEVICE_TO_HVAC.get(str(code).lower())
            if mode is not None and mode not in modes:
                modes.append(mode)
        return modes

    # -- writes ---------------------------------------------------------------

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
            return
        device = _HVAC_TO_DEVICE.get(hvac_mode)
        if device is None:
            return
        if not self._is_on():
            await self.async_turn_on()
        await self.coordinator.async_send_command(self._bound, ("mode", device))

    async def async_set_temperature(self, **kwargs) -> None:
        hvac_mode = kwargs.get("hvac_mode")
        temp = kwargs.get("temperature")
        # Refuse before the mode write, so the call isn't half applied.
        if (
            temp is not None
            and hvac_mode == HVACMode.AUTO
            and locks_in_auto(self._rep(self._desc.temperature_href))
        ):
            self._refuse_setpoint()
        if hvac_mode is not None:
            await self.async_set_hvac_mode(hvac_mode)
            if hvac_mode == HVACMode.OFF:
                return
        if temp is not None:
            if not self._adjustable():
                self._refuse_setpoint()
            sample = self._rep(self._desc.temperature_href).get("x.com.samsung.da.desired")
            await self.coordinator.async_send_command(
                self._bound, ("temperature", encode_like(temp, sample))
            )

    @staticmethod
    def _refuse_setpoint() -> NoReturn:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="setpoint_not_adjustable"
        )

    async def async_turn_on(self) -> None:
        await self.coordinator.async_send_command(self._bound, ("power", True))

    async def async_turn_off(self) -> None:
        await self.coordinator.async_send_command(self._bound, ("power", False))
