"""Start restarts a finished cycle that the appliance still reports active (#463)."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings.const import (
    CONF_BYPASS_REMOTE_CONTROL,
    CONF_HOST,
    CONF_PORT,
    DOMAIN,
)
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.capabilities.operational import OPERATIONAL_STATE
from custom_components.localthings.registry.discovery import BoundEntity
from custom_components.localthings.registry.entities import ButtonDesc
from custom_components.localthings.transport import Transport

STATE_HREF = "/operational/state/vs/0"
SEGS = ["operational", "state", "vs", "0"]
DA = "x.com.samsung.da."


class _FakeSendSession:
    def __init__(self) -> None:
        self.post_calls: list[tuple[list[str], dict]] = []

    def write(self, path_segs, body, timeout=None):
        self.post_calls.append((list(path_segs), body))
        return 0x44, None

    def read(self, path_segs, timeout=None):
        return 0x45, {}

    def pace(self) -> None:
        pass

    def diagnostics(self) -> dict:
        return {}


def _coordinator(hass: HomeAssistant) -> LocalThingsCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "10.0.0.199", CONF_PORT: 49154},
        options={CONF_BYPASS_REMOTE_CONTROL: True},
        unique_id="localthings_DRYER-RESTART-TEST",
    )
    entry.add_to_hass(hass)
    coordinator = LocalThingsCoordinator(hass, entry)
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


async def test_start_stops_then_starts_a_finished_active_dryer(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)
    session = _FakeSendSession()
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(
        STATE_HREF,
        {f"{DA}state": "Run", f"{DA}progress": "Finish"},
        source="poll",
    )
    start = next(
        e for e in OPERATIONAL_STATE.entities if e.key == "start" and isinstance(e, ButtonDesc)
    )
    bound = BoundEntity(href=STATE_HREF, capability=OPERATIONAL_STATE, desc=start)

    await coordinator.async_send_command(bound, start.payload)

    assert session.post_calls == [
        (SEGS, {f"{DA}state": "Ready"}),
        (SEGS, {f"{DA}state": "Run"}),
    ]
