"""Light platform for LocalThings."""

from __future__ import annotations

from typing import cast

from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN
from .coordinator import LocalThingsCoordinator
from .entity import LocalThingsEntity, async_add_bound_entities
from .registry.discovery import BoundEntity
from .registry.entities import LightDesc


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_bound_entities(
        entry,
        coordinator,
        async_add_entities,
        lambda b: isinstance(b.desc, LightDesc),
        lambda b: LocalThingsLight(coordinator, b),
    )


def assumed_light_signal(device_key: str, bound: BoundEntity) -> str:
    """Dispatcher signal for an assumed-state light whose lamp other commands
    on the same subdevice switch too (the ARTIK051 hood's fan, #1044)."""
    return f"{DOMAIN}_assumed_light_{device_key}_{bound.subdevice.key}"


class LocalThingsLight(LocalThingsEntity, LightEntity, RestoreEntity):
    def __init__(self, coordinator: LocalThingsCoordinator, bound) -> None:
        super().__init__(coordinator, bound)
        desc = cast(LightDesc, bound.desc)
        self._supports_brightness = desc.supports_brightness
        color_mode = ColorMode.BRIGHTNESS if self._supports_brightness else ColorMode.ONOFF
        self._attr_color_mode = color_mode
        self._attr_supported_color_modes = {color_mode}
        self._attr_assumed_state = desc.assumed_state
        self._assumed_on: bool | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if not self._attr_assumed_state:
            return
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                assumed_light_signal(self.coordinator.device_key, self._bound),
                self._assumed_elsewhere,
            )
        )
        # An assumed state is the last command, so it survives a restart.
        last = await self.async_get_last_state()
        if last is not None and last.state in (STATE_ON, STATE_OFF):
            self._assumed_on = last.state == STATE_ON

    @property
    def is_on(self) -> bool | None:
        if self._attr_assumed_state:
            return self._assumed_on
        value = (self.coordinator.data or {}).get(self._state_key)
        return bool(value) if value is not None else None

    @property
    def brightness(self) -> int | None:
        if not self._supports_brightness:
            return None
        value = (self.coordinator.data or {}).get(self._state_key)
        return int(value) if value is not None else None

    async def async_turn_on(self, **kwargs) -> None:
        payload: int | bool = True
        if self._supports_brightness:
            # No brightness given means "just turn on": a lamp already on
            # keeps its level.
            # HA 2027.1 deprecates ATTR_BRIGHTNESS for an enum that the oldest
            # core in hacs.json lacks (#1397).
            payload = kwargs.get("brightness", self.brightness or 255)
        sent = await self.coordinator.async_send_command(self._bound, payload)
        self._assume(sent, True)

    async def async_turn_off(self, **kwargs) -> None:
        sent = await self.coordinator.async_send_command(
            self._bound, 0 if self._supports_brightness else False
        )
        self._assume(sent, False)

    @callback
    def _assumed_elsewhere(self, on: bool) -> None:
        self._assumed_on = on
        self.async_write_ha_state()

    def _assume(self, sent: bool, on: bool) -> None:
        if sent and self._attr_assumed_state:
            self._assumed_on = on
            self.async_write_ha_state()
