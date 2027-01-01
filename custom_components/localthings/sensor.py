"""Sensor platform for Local Things."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import cast

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import finish
from .const import (
    CONF_FINISH_TIME_HYSTERESIS_MINUTES,
    DEFAULT_FINISH_TIME_HYSTERESIS_MINUTES,
    DOMAIN,
    FINISH_SETTLE_S,
)
from .coordinator import LocalThingsCoordinator
from .entity import LocalThingsEntity, async_add_bound_entities
from .observe import MODE_OBSERVE, MODE_PARTIAL, MODE_POLL
from .registry.capabilities.tv import AMBIENT_LIGHT
from .registry.discovery import bound_from
from .registry.entities import SensorDesc
from .registry.subdevices import MAIN

# Home Assistant's own line between a wobble and a meter reset.
_RESET_FRACTION = 0.9

# finish_time's deadband as a share of what remains, and its floor, which
# absorbs a seconds board's arrival jitter near the end (#772).
_DEADBAND_FRACTION = 0.05
_DEADBAND_FLOOR = timedelta(seconds=2)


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
        lambda b: isinstance(b.desc, SensorDesc),
        lambda b: (
            _StandbyIlluminanceSensor(coordinator, b)
            if bound_from(b, AMBIENT_LIGHT)
            else LocalThingsSensor(coordinator, b)
        ),
        extra=(
            LocalThingsConnectionModeSensor(coordinator),
            LocalThingsLastResponseSensor(coordinator),
        ),
    )


class LocalThingsSensor(LocalThingsEntity, RestoreSensor):
    def __init__(self, coordinator: LocalThingsCoordinator, bound) -> None:
        super().__init__(coordinator, bound)
        desc = cast(SensorDesc, bound.desc)
        self._attr_native_unit_of_measurement = desc.unit
        self._attr_device_class = (
            SensorDeviceClass(desc.device_class) if desc.device_class else None
        )
        self._attr_state_class = SensorStateClass(desc.state_class) if desc.state_class else None
        # Always set for static options; callable options are resolved from the
        # live canonical resource snapshot in the property below.
        self._attr_options = (
            None if callable(desc.options) else list(desc.options) if desc.options else None
        )
        self._hysteresis_value = None
        self._total_value: float | None = None
        self._sticky_value = None
        self._sticky_until: float | None = None
        self._sticky_spent = False
        self._sticky_armed_at: float | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # A dip that spans a restart is booked like any other (#1384).
        if self._attr_state_class != SensorStateClass.TOTAL_INCREASING:
            return
        last = await self.async_get_last_sensor_data()
        if (
            last is not None
            and isinstance(last.native_value, (int, float))
            and last.native_unit_of_measurement == self.native_unit_of_measurement
        ):
            self._total_value = last.native_value

    @property
    def native_unit_of_measurement(self):
        desc = cast(SensorDesc, self._bound.desc)
        if desc.resource_unit_fn is not None:
            return desc.resource_unit_fn(self._resources)
        if desc.unit_fn is not None:
            return desc.unit_fn(self.coordinator.resource(self._bound.href))
        return self._attr_native_unit_of_measurement

    @property
    def options(self):
        """Declared options, plus whatever this device is actually reporting.

        HA raises for an enum state outside `options`, which would turn any
        device value we don't have a translation for into a broken entity --
        the opposite of this registry's rule that an unrecognized value
        renders raw. Admitting the live value keeps it displayable; it just
        shows untranslated (PR #341 review).
        """
        desc = cast(SensorDesc, self._bound.desc)
        declared = (
            list(desc.options(self._resources) or [])
            if callable(desc.options)
            else self._attr_options
        )
        if declared is None:
            return None
        value = self.native_value
        if not isinstance(value, str) or value in declared:
            return declared
        return [*declared, value]

    @property
    def native_value(self):
        raw = (self.coordinator.data or {}).get(self._state_key)
        desc = cast(SensorDesc, self._bound.desc)
        if desc.sticky_fn is not None:
            raw = self._apply_sticky(raw, desc)
        if desc.state_class == "total_increasing":
            return self._hold_small_dip(raw)
        if not desc.hysteresis:
            return raw
        return self._apply_hysteresis(raw)

    def _hold_small_dip(self, raw):
        """Keep a running total from stepping back a little. An AILITE_REF_25K
        fridge's lifetime energy drops 3-150 Wh when its other counter resets
        (#1384), and Home Assistant books that as negative energy: it takes only
        a fall of more than 10% as a meter reset. Such a fall passes through."""
        last = self._total_value
        if isinstance(raw, (int, float)):
            if last is not None and last * _RESET_FRACTION <= raw < last:
                return last
            self._total_value = raw
        return raw

    def _apply_sticky(self, raw, desc: SensorDesc):
        """Freeze this entity at a value for up to `desc.sticky_seconds`
        after `desc.sticky_fn` next stops matching this href's live rep
        (issue #345 -- see operational.py's `_just_finished` for the
        motivating case). Entity-instance state only, exactly like
        `_hysteresis_value` above -- never written back to the coordinator
        cache, so write_fn, diagnostics, and the observe-mode sweep
        comparison keep seeing real device data throughout.

        `sticky_fn`/`sticky_bypass_fn` read this href's live rep rather
        than the already-computed `raw`, so they can key on fields rep_fn
        has collapsed away -- but they never compute a value. `raw` and
        the frozen `sticky_value` are the only things returned here, so a
        held entity and a free-running one agree on what "live" means; a
        hook that broke that rule caused issue #358.

        At most one window per `sticky_bypass_fn` cycle: arming marks the
        hold spent, and only the bypass clears that. So a `sticky_fn` that
        keeps matching (firmware leaving the field stuck -- the quirk
        `_completion_minutes` works around) can't extend the window, and
        one flapping in and out can't restart it either, before or after
        expiry. Expiry alone doesn't re-open the door: without something
        the calibre of "a new cycle is actually running" in between, a
        second Finish is the same Finish, and re-arming on it would strobe
        the entity between held and live once per window -- exactly the
        repeated announcements #345 and #358 are about.

        `sticky_bypass_fn` drops the hold and returns `raw`, for when "not
        sticky right now" is ambiguous between "went idle, honor the hold"
        and "genuinely moved on to new data". It is both the early release
        and the only re-arm, so it should demand positive evidence of that
        move; when unsure, letting the window run out is the cheaper
        mistake.
        """
        assert desc.sticky_fn is not None  # native_value only calls this when set
        rep = self.coordinator.resource(self._bound.href)
        now = time.monotonic()

        if desc.sticky_fn(rep):
            if not self._sticky_spent:
                self._sticky_value = (
                    desc.sticky_value_fn(rep) if desc.sticky_value_fn is not None else raw
                )
                self._sticky_until = now + desc.sticky_seconds
                self._sticky_spent = True
                self._sticky_armed_at = now
        elif (
            desc.sticky_bypass_fn is not None
            and desc.sticky_bypass_fn(rep)
            and not self._settling(now)
        ):
            self._sticky_until = None
            self._sticky_spent = False
            self._sticky_armed_at = None
            return raw

        holding = self._sticky_until is not None and now < self._sticky_until
        return self._sticky_value if holding else raw

    def _settling(self, now: float) -> bool:
        """Whether the hold was armed too recently for a bypass to be a new
        cycle. #1160's dryer read Finish, then its last running stage
        (Cooling, state still Run) for 3 s, then Finish again: a bypass
        honoured then released the hold and announced Finish twice. Nobody
        unloads, reloads and starts an appliance within this window."""
        armed = self._sticky_armed_at
        return armed is not None and now - armed < FINISH_SETTLE_S

    def _apply_hysteresis(self, raw):
        """Hold the last value this entity actually reported until a new one
        differs by at least the threshold (a deadband, not a debounce).

        finish_time is timed from each reading's arrival (finish.py), so what
        is left to absorb is the appliance revising its own estimate (#239).
        The threshold scales with the cycle -- about 5% of what remains, at
        least the board's resolution -- with the option as its ceiling, so a
        two-hour wash still gets 3 minutes and a three-minute cook a few
        seconds (#772). A cycle ending or starting always passes through.
        """
        assert self.coordinator.config_entry is not None
        ceiling_min = self.coordinator.config_entry.options.get(
            CONF_FINISH_TIME_HYSTERESIS_MINUTES, DEFAULT_FINISH_TIME_HYSTERESIS_MINUTES
        )
        if ceiling_min and raw is not None and self._hysteresis_value is not None:
            rep = self.coordinator.entity_rep(self._bound.href)
            remaining = max(raw - dt_util.utcnow(), timedelta(0))
            floor = max(finish.resolution(rep), _DEADBAND_FLOOR)
            threshold = min(
                timedelta(minutes=ceiling_min), max(floor, remaining * _DEADBAND_FRACTION)
            )
            if abs(raw - self._hysteresis_value) < threshold:
                return self._hysteresis_value
        self._hysteresis_value = raw
        return raw


class _StandbyIlluminanceSensor(LocalThingsSensor):
    """Show the TV's fresh standby sample while its other entities are off."""

    @property
    def available(self) -> bool:
        return super().available or (
            self.coordinator.standby_lux is not None
            and self.coordinator.provides(self._bound, self._bound_id)
        )

    @property
    def native_value(self):
        lux = self.coordinator.standby_lux
        return super().native_value if lux is None else lux


class LocalThingsConnectionModeSensor(CoordinatorEntity[LocalThingsCoordinator], SensorEntity):
    """Diagnostic sensor exposing whether this device is currently
    receiving push notifications (observe mode), polled with a few pushed
    states (partial), or polled only.
    Disabled by default — it's for troubleshooting, not everyday use."""

    _attr_has_entity_name = True
    _attr_translation_key = "connection_mode"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [MODE_OBSERVE, MODE_PARTIAL, MODE_POLL]  # noqa: RUF012 -- HA `_attr_*` convention

    def __init__(self, coordinator: LocalThingsCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.device_key}_connection_mode"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info_for(MAIN)

    @property
    def available(self) -> bool:
        # A TV switched off is not a failed update (coordinator._device_unreachable).
        return super().available and not self.coordinator.av.unreachable()

    @property
    def native_value(self) -> str:
        return self.coordinator.observe_mode


class LocalThingsLastResponseSensor(CoordinatorEntity[LocalThingsCoordinator], RestoreSensor):
    """When the appliance last answered a poll or sent a notification (issue
    #648). Entities keep their last values while it is unreachable (issue
    #295), so this is how an automation tells stale values from live ones.
    Stays available, and is restored across a restart, for the same reason;
    disabled by default like the connection-mode sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_response"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: LocalThingsCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.device_key}_last_response"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # A restart while the appliance is dark would otherwise read unknown
        # next to entities rehydrated with stale values.
        if self.coordinator.last_response is None:
            last = await self.async_get_last_sensor_data()
            if last is not None and isinstance(last.native_value, datetime):
                self.coordinator.last_response = last.native_value

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info_for(MAIN)

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_response
