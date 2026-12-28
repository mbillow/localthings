"""Binary sensor platform for Local Things."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import cast

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, FINISH_SETTLE_S
from .coordinator import LocalThingsCoordinator
from .entity import LocalThingsEntity, async_add_bound_entities
from .registry.entities import BinarySensorDesc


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
        lambda b: isinstance(b.desc, BinarySensorDesc),
        lambda b: LocalThingsBinarySensor(coordinator, b),
    )


class LocalThingsBinarySensor(LocalThingsEntity, BinarySensorEntity):
    def __init__(self, coordinator: LocalThingsCoordinator, bound) -> None:
        super().__init__(coordinator, bound)
        desc: BinarySensorDesc = bound.desc
        self._attr_device_class = (
            BinarySensorDeviceClass(desc.device_class) if desc.device_class else None
        )
        self._settle_matched = False
        self._settle_until: float | None = None

    @property
    def is_on(self):
        raw = (self.coordinator.data or {}).get(self._state_key)
        desc = cast(BinarySensorDesc, self._bound.desc)
        if desc.settle_off_fn is None:
            return raw
        return self._apply_settle(raw, desc.settle_off_fn)

    def _apply_settle(self, raw, settle_off_fn: Callable[[dict], bool]):
        """Read off for FINISH_SETTLE_S after `settle_off_fn` starts matching.

        A washer and a dryer both read Finish, their last running stage for
        about 3 s, then Finish again (#1160), which turned Running back on.
        The window starts on the first match only, so a Finish the firmware
        leaves stuck can't extend it over the next cycle.
        """
        now = time.monotonic()
        matched = settle_off_fn(self.coordinator.resource(self._bound.href))
        settling = self._settle_until is not None and now < self._settle_until
        if matched and not self._settle_matched and not settling:
            self._settle_until = now + FINISH_SETTLE_S
            settling = True
        self._settle_matched = matched
        return False if raw and settling else raw
