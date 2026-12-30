"""Vacuum platform for Samsung robot vacuums (issue #659).

State and commands are `<Group>_<Value>` tokens on `/mode/vs/0`; see
registry/capabilities/robot_vacuum.py for the vocabulary. Each feature is
offered only when the robot lists its token in supportedModes.
"""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.components.vacuum import (
    StateVacuumEntity,
    VacuumActivity,
    VacuumEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import LocalThingsCoordinator
from .entity import LocalThingsEntity, async_add_bound_entities
from .registry.capabilities import robot_vacuum as rv
from .registry.entities import VacuumDesc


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
        lambda b: isinstance(b.desc, VacuumDesc),
        lambda b: LocalThingsVacuum(coordinator, b),
    )


# A robot still unchanged after this many looks, this far apart, has ignored
# the Control_* command.
_CONTROL_CHECKS = 5
_CONTROL_CHECK_S = 2.0


class LocalThingsVacuum(LocalThingsEntity, StateVacuumEntity):
    """A robot vacuum driven through its /mode/vs/0 tokens."""

    def __init__(self, coordinator: LocalThingsCoordinator, bound) -> None:
        super().__init__(coordinator, bound)
        self._attr_name = None
        self._paused_program = rv.START_PROGRAM

    @property
    def _rep(self) -> dict:
        return self._resources.get(self._bound.href) or {}

    def _supports(self, group: str, value: str) -> bool:
        return rv.supports(self._rep, group, value)

    @property
    def supported_features(self) -> VacuumEntityFeature:
        features = VacuumEntityFeature.STATE | VacuumEntityFeature.SEND_COMMAND
        for feature, group, value in (
            (VacuumEntityFeature.START, rv.CLEANING, rv.START_PROGRAM),
            (VacuumEntityFeature.STOP, rv.CLEANING, rv.STOP_PROGRAM),
            (VacuumEntityFeature.PAUSE, rv.CONTROL, "Pause"),
            (VacuumEntityFeature.RETURN_HOME, rv.CONTROL, "Homing"),
        ):
            if self._supports(group, value):
                features |= feature
        if rv.spot_program(self._rep) is not None:
            features |= VacuumEntityFeature.CLEAN_SPOT
        if rv.fan_speed_list(self._rep):
            features |= VacuumEntityFeature.FAN_SPEED
        return features

    @property
    def activity(self) -> VacuumActivity | None:
        value = rv.activity(self._rep)
        return VacuumActivity(value) if value is not None else None

    @property
    def fan_speed(self) -> str | None:
        return rv.fan_speed(rv.group_value(self._rep, rv.TURBO))

    @property
    def fan_speed_list(self) -> list[str]:
        return rv.fan_speed_list(self._rep)

    async def _send(self, group: str, value: str, optimistic_body: dict | None = None) -> None:
        if not self._supports(group, value):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="vacuum_unsupported_command",
                translation_placeholders={"command": f"{group}_{value}"},
            )
        await self.coordinator.async_send_command(
            self._bound, (group, value), optimistic_body=optimistic_body
        )

    async def _send_control(
        self,
        value: str,
        ignored: tuple[VacuumActivity, ...],
        program: str,
        optimistic_body: dict | None = None,
    ) -> None:
        """Send Control_<value>, then Cleaning_<program> if the robot is still
        in one of the `ignored` states.

        A 9040 and two 9300 POWERbots accept Control_Pause and keep cleaning.
        On a 9300, Control_Cleaning did nothing either, while Cleaning_Stop
        paused it and Cleaning_Auto resumed (#1209). They list both tokens as
        supported, so only what the robot does next tells. A failed read is no
        evidence, so it sends nothing."""
        # Counted before the send: a newer command can go out while it waits.
        ours = self._movement_writes() + 1
        await self._send(rv.CONTROL, value)
        if not self._supports(rv.CLEANING, program):
            return
        activity = None
        for _ in range(_CONTROL_CHECKS):
            await asyncio.sleep(_CONTROL_CHECK_S)
            if self._movement_writes() != ours:
                return
            activity = await self._read_activity()
            if activity is not None and activity not in ignored:
                return
        if activity is not None and self._movement_writes() == ours:
            await self._send(rv.CLEANING, program, optimistic_body)

    def _movement_writes(self) -> int:
        return self.coordinator.mode_writes(self._bound.href, (rv.CONTROL, rv.CLEANING))

    async def _read_activity(self) -> str | None:
        """What the robot reports now, past the cache's assumed state."""
        try:
            _code, rep, _body = await self.coordinator.async_raw_read(self._bound.href)
        except HomeAssistantError:
            return None
        return rv.activity(rep)

    async def async_start(self) -> None:
        # From a pause, resume the run.
        if self.activity == VacuumActivity.PAUSED and self._supports(rv.CONTROL, "Cleaning"):
            await self._send_control(
                "Cleaning", (VacuumActivity.PAUSED, VacuumActivity.IDLE), self._paused_program
            )
            return
        await self._send(rv.CLEANING, rv.START_PROGRAM)

    async def async_stop(self, **kwargs: Any) -> None:
        self._paused_program = rv.START_PROGRAM
        await self._send(rv.CLEANING, rv.STOP_PROGRAM)

    async def async_pause(self) -> None:
        # Stop replaces the program the robot reports, so keep it for resuming.
        program = rv.group_value(self._rep, rv.CLEANING)
        if program not in (None, rv.STOP_PROGRAM):
            self._paused_program = program
        await self._send_control(
            "Pause",
            (VacuumActivity.CLEANING,),
            rv.STOP_PROGRAM,
            # The robot reports a pause after this Stop, not idle.
            {rv.MODES_FIELD: [f"{rv.CLEANING}_{rv.STOP_PROGRAM}", f"{rv.CONTROL}_Pause"]},
        )

    async def async_return_to_base(self, **kwargs: Any) -> None:
        self._paused_program = rv.START_PROGRAM
        await self._send(rv.CONTROL, "Homing")

    async def async_clean_spot(self, **kwargs: Any) -> None:
        await self._send(rv.CLEANING, rv.spot_program(self._rep) or rv.SPOT_PROGRAMS[0])

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        value = rv.turbo_value(fan_speed, self._rep)
        if value is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="vacuum_unsupported_fan_speed",
                translation_placeholders={"fan_speed": fan_speed},
            )
        await self._send(rv.TURBO, value)

    async def async_send_command(
        self,
        command: str,
        params: dict[str, Any] | list[Any] | None = None,
        **kwargs: Any,
    ) -> None:
        """Send any token the robot lists in supportedModes, e.g.
        `Cleaning_Repeat` or `Control_Point`. Tokens take no parameters."""
        if params:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="vacuum_command_params",
            )
        group, _, value = command.rpartition("_")
        await self._send(group, value)
