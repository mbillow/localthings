"""A running total that steps back a little is held (issue #1384)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.capabilities.common import ENERGY_METER
from custom_components.localthings.registry.discovery import BoundEntity
from custom_components.localthings.sensor import LocalThingsSensor


def _published(key: str, readings: list) -> list:
    desc = next(e for e in ENERGY_METER.entities if e.key == key)
    assert ENERGY_METER.href is not None
    coordinator = SimpleNamespace(device_key="TEST-SERIAL", data={})
    sensor = LocalThingsSensor(
        cast(LocalThingsCoordinator, coordinator),
        BoundEntity(href=ENERGY_METER.href, capability=ENERGY_METER, desc=desc),
    )
    published = []
    for reading in readings:
        coordinator.data = {key: reading}
        published.append(sensor.native_value)
    return published


@pytest.mark.parametrize(
    ("readings", "published"),
    [
        # The reporter's fridge: down 100 Wh, then up from there.
        ([577.709, 577.609, 577.7, 577.8], [577.709, 577.709, 577.709, 577.8]),
        # A meter reset passes through, and counting goes on from it.
        ([8.161, 0.0, 0.2], [8.161, 0.0, 0.2]),
        # An unknown reading stays unknown and doesn't end the hold.
        ([577.709, None, 577.609], [577.709, None, 577.709]),
    ],
)
def test_a_total_only_steps_back_for_a_reset(readings, published) -> None:
    assert _published("energy_kwh", readings) == published


def test_a_measurement_may_fall() -> None:
    assert _published("power_watts", [100.0, 99.0]) == [100.0, 99.0]
