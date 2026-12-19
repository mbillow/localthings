"""A microwave vent fan speed write holds its optimistic value briefly.

TP2X_DA-KS-MICROWAVE-01031 reads a fanSpeed write back at once and pushes no
fanSpeed change, so a speed set on the panel soon after a Home Assistant
write was dropped for the whole default window (#1040).
"""

import time
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.by_type import microwave, range_hood
from custom_components.localthings.registry.discovery import BoundEntity, discover
from custom_components.localthings.registry.entities import FanDesc
from tests.conftest import _load_device
from tests.localthings.test_soundbar import ENTRY_DATA

HREF = "/hood/fanspeed/vs/0"


def _bound_fan(registry, device):
    bound = discover(_load_device(device), registry.capabilities, registry.pattern_capabilities)
    return next(b for b in bound if isinstance(b.desc, FanDesc))


FAN = _bound_fan(microwave.REGISTRY, "microwave_me7500d")
SETTLE_S = FAN.desc.write_settle_s or 0.0


@pytest.fixture
def coordinator(hass, monkeypatch):
    coordinator = LocalThingsCoordinator(
        hass, MockConfigEntry(domain="localthings", data=ENTRY_DATA)
    )
    monkeypatch.setattr(coordinator, "async_request_refresh", AsyncMock())
    for href, rep in _load_device("microwave_me7500d").items():
        coordinator._observe.apply(href, rep, source="poll")
    session = Mock()
    session.write = Mock(return_value=(0x44, None))
    coordinator._session = session
    return coordinator


def _remaining(coordinator, href):
    return coordinator._observe.settle_deadline(href) - time.monotonic()


async def test_fan_speed_write_uses_the_short_window(coordinator) -> None:
    await coordinator.async_send_command(FAN, ("speed", "4"))

    assert coordinator.resource(HREF)["x.com.samsung.da.hood.fanSpeed"] == "4"
    assert 0 < _remaining(coordinator, HREF) <= SETTLE_S


async def test_panel_change_after_the_window_is_applied(coordinator, monkeypatch) -> None:
    await coordinator.async_send_command(FAN, ("speed", "4"))

    later = time.monotonic() + SETTLE_S + 0.1
    monkeypatch.setattr("custom_components.localthings.observe.time.monotonic", lambda: later)
    coordinator._observe.apply(HREF, {"x.com.samsung.da.hood.fanSpeed": "0"}, source="sweep")

    assert coordinator.resource(HREF)["x.com.samsung.da.hood.fanSpeed"] == "0"


async def test_without_an_override_the_family_window_holds(coordinator) -> None:
    plain = replace(FAN.desc, write_settle_s=None)
    bound = BoundEntity(href=HREF, capability=FAN.capability, desc=plain)

    await coordinator.async_send_command(bound, ("speed", "4"))

    assert _remaining(coordinator, HREF) > SETTLE_S


def test_standalone_hood_keeps_the_default_window() -> None:
    hood_fan = _bound_fan(range_hood.REGISTRY, "range_hood")
    assert hood_fan.desc.write_settle_s is None
