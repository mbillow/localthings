"""Platforms pick an entity class by the capability an entity came from.

A registry that wraps a capability in read_only_when or exclude_when binds a
dataclasses.replace copy, so `bound.capability is CAP` misses it (the
OT80H30's vent fan came up with no speeds, #433). bound_from still knows it.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.fan import (
    LocalThingsAirflowFan,
    LocalThingsHoodControlFan,
    LocalThingsPairedHoodFan,
    fan_entity,
)
from custom_components.localthings.number import (
    LocalThingsNumber,
    LocalThingsPairedHoodTimer,
    number_entity,
)
from custom_components.localthings.registry.by_type import airconditioner
from custom_components.localthings.registry.by_type._base import exclude_when, read_only_when
from custom_components.localthings.registry.capabilities.air_purifier import AIRFLOW_LEVEL_FAN
from custom_components.localthings.registry.capabilities.cooktop import (
    LEGACY_HOOD_MODE,
    LEGACY_HOOD_POWER,
)
from custom_components.localthings.registry.capabilities.range_hood import HOOD_STATUS
from custom_components.localthings.registry.capability import Capability
from custom_components.localthings.registry.discovery import BoundEntity, bound_from
from custom_components.localthings.registry.entities import FanDesc, NumberDesc


def _wrapped(cap: Capability) -> list[Capability]:
    never = lambda resources: False  # noqa: E731
    return [exclude_when(cap, never), *read_only_when(cap, never)]


def _bound(cap: Capability, kind: type) -> BoundEntity:
    desc = next(d for d in cap.entities if isinstance(d, kind))
    assert cap.href is not None
    return BoundEntity(href=cap.href, capability=cap, desc=desc)


@pytest.mark.parametrize(
    "cap", [LEGACY_HOOD_POWER, LEGACY_HOOD_MODE, AIRFLOW_LEVEL_FAN, HOOD_STATUS]
)
def test_a_wrapped_copy_is_still_bound_from_its_capability(cap: Capability) -> None:
    for copy in _wrapped(cap):
        assert copy is not cap
        for desc in copy.entities:
            assert bound_from(BoundEntity(href=str(cap.href), capability=copy, desc=desc), cap)


def test_another_capability_on_the_same_href_is_not() -> None:
    # The air conditioner's /mode/vs/0 numbers share LEGACY_HOOD_MODE's href.
    ac_numbers = [
        cap
        for cap in airconditioner.REGISTRY.capabilities[LEGACY_HOOD_MODE.href or ""]
        if any(isinstance(d, NumberDesc) for d in cap.entities)
    ]
    assert ac_numbers
    for cap in ac_numbers:
        assert not bound_from(_bound(cap, NumberDesc), LEGACY_HOOD_MODE)


@pytest.mark.parametrize(
    ("cap", "entity_cls"),
    [
        (LEGACY_HOOD_POWER, LocalThingsPairedHoodFan),
        (HOOD_STATUS, LocalThingsHoodControlFan),
        (AIRFLOW_LEVEL_FAN, LocalThingsAirflowFan),
    ],
)
async def test_a_wrapped_fan_keeps_its_class(
    hass: HomeAssistant, mock_entry, cap: Capability, entity_cls: type
) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    for copy in _wrapped(cap):
        if any(isinstance(d, FanDesc) for d in copy.entities):
            assert isinstance(fan_entity(coordinator, _bound(copy, FanDesc)), entity_cls)


async def test_a_wrapped_hood_timer_keeps_its_class(hass: HomeAssistant, mock_entry) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    for copy in _wrapped(LEGACY_HOOD_MODE):
        if any(isinstance(d, NumberDesc) for d in copy.entities):
            entity = number_entity(coordinator, _bound(copy, NumberDesc))
            assert isinstance(entity, LocalThingsPairedHoodTimer)


async def test_the_air_conditioners_mode_numbers_stay_plain(
    hass: HomeAssistant, mock_entry
) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    for cap in airconditioner.REGISTRY.capabilities[LEGACY_HOOD_MODE.href or ""]:
        if any(isinstance(d, NumberDesc) for d in cap.entities):
            entity = number_entity(coordinator, _bound(cap, NumberDesc))
            assert type(entity) is LocalThingsNumber
