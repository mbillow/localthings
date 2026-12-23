"""A wash setting changed on the panel soon after a Home Assistant write shows
at once, instead of after the settle window (#1040)."""

from unittest.mock import AsyncMock, Mock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.capabilities.washer import WASHER_SETTINGS
from custom_components.localthings.registry.discovery import BoundEntity
from tests.localthings.test_soundbar import ENTRY_DATA

HREF = "/washer/vs/0"


@pytest.mark.parametrize(
    ("key", "field", "old", "written", "panel"),
    [
        ("wash_temperature", "x.com.samsung.da.waterTemperature", "40", "60", "30"),
        ("spin_speed", "x.com.samsung.da.spinLevel", "800", "1000", "1200"),
        ("rinse_cycles", "x.com.samsung.da.rinseCycles", "2", "3", "4"),
        ("soil_level", "x.com.samsung.da.soilLevel", "Normal", "Heavy", "Light"),
    ],
)
async def test_a_panel_change_ends_the_settle_window(
    hass, monkeypatch, key, field, old, written, panel
) -> None:
    coordinator = LocalThingsCoordinator(
        hass, MockConfigEntry(domain="localthings", data=ENTRY_DATA)
    )
    monkeypatch.setattr(coordinator, "async_request_refresh", AsyncMock())
    coordinator._session = Mock(write=Mock(return_value=(0x44, None)))
    observe = coordinator._observe
    observe.apply(HREF, {field: old}, source="poll")
    desc = next(e for e in WASHER_SETTINGS.entities if e.key == key)

    await coordinator.async_send_command(
        BoundEntity(href=HREF, capability=WASHER_SETTINGS, desc=desc), written
    )

    assert not observe.apply(HREF, {field: old}, source="observe")
    assert coordinator.resource(HREF)[field] == written
    assert observe.apply(HREF, {field: panel}, source="observe")
    assert coordinator.resource(HREF)[field] == panel
