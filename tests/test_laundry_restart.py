"""Start restarts a finished cycle that the appliance still reports active (#463)."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings.const import (
    CONF_BYPASS_REMOTE_CONTROL,
    CONF_HOST,
    CONF_PORT,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_LEGACY_HTTP,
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
    def __init__(self, read_states: list[str] | None = None) -> None:
        self.post_calls: list[tuple[list[str], dict]] = []
        self.events: list[tuple[str, str]] = []
        self.read_states = list(read_states or ["Ready"])
        self.write_codes: list[int] = []

    def write(self, path_segs, body, timeout=None):
        self.post_calls.append((list(path_segs), body))
        self.events.append(("write", body[f"{DA}state"]))
        code = self.write_codes.pop(0) if self.write_codes else 0x44
        return code, None

    def read(self, path_segs, timeout=None):
        state = self.read_states.pop(0) if len(self.read_states) > 1 else self.read_states[0]
        self.events.append(("read", state))
        return 0x45, {f"{DA}state": state}

    def pace(self) -> None:
        pass

    def diagnostics(self) -> dict:
        return {}


def _coordinator(hass: HomeAssistant, transport: str | None = None) -> LocalThingsCoordinator:
    data = {CONF_HOST: "10.0.0.199", CONF_PORT: 49154}
    if transport is not None:
        data[CONF_TRANSPORT] = transport
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=data,
        options={CONF_BYPASS_REMOTE_CONTROL: True},
        unique_id="localthings_DRYER-RESTART-TEST",
    )
    entry.add_to_hass(hass)
    coordinator = LocalThingsCoordinator(hass, entry)
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


def _finished_bound() -> tuple[BoundEntity, ButtonDesc]:
    start = next(
        e for e in OPERATIONAL_STATE.entities if e.key == "start" and isinstance(e, ButtonDesc)
    )
    return BoundEntity(href=STATE_HREF, capability=OPERATIONAL_STATE, desc=start), start


async def test_start_stops_then_starts_a_finished_active_dryer(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)
    coordinator._FOLLOW_UP_POLL_S = 0.0
    session = _FakeSendSession(read_states=["Run", "Ready"])
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(
        STATE_HREF,
        {f"{DA}state": "Run", f"{DA}progress": "Finish"},
        source="poll",
    )
    bound, start = _finished_bound()

    await coordinator.async_send_command(bound, start.payload)

    assert session.post_calls == [
        (SEGS, {f"{DA}state": "Ready"}),
        (SEGS, {f"{DA}state": "Run"}),
    ]
    # Run only goes out after a live read shows the stop took effect.
    assert session.events == [
        ("write", "Ready"),
        ("read", "Run"),
        ("read", "Ready"),
        ("write", "Run"),
    ]


async def test_start_reports_when_the_appliance_never_leaves_run(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)
    coordinator._FOLLOW_UP_WAIT_S = 0.0
    session = _FakeSendSession(read_states=["Run"])
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(
        STATE_HREF,
        {f"{DA}state": "Run", f"{DA}progress": "Finish"},
        source="poll",
    )
    bound, start = _finished_bound()

    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_send_command(bound, start.payload)

    assert err.value.translation_key == "command_failed"
    assert session.post_calls == [(SEGS, {f"{DA}state": "Ready"})]


async def test_start_reports_a_failed_restart_write(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)
    session = _FakeSendSession()
    session.write_codes = [0x44, 0x85]
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(
        STATE_HREF,
        {f"{DA}state": "Run", f"{DA}progress": "Finish"},
        source="poll",
    )
    bound, start = _finished_bound()

    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_send_command(bound, start.payload)

    assert err.value.translation_key == "command_refused"
    assert session.post_calls == [
        (SEGS, {f"{DA}state": "Ready"}),
        (SEGS, {f"{DA}state": "Run"}),
    ]


async def test_start_on_legacy_http_sends_plain_run(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, transport=TRANSPORT_LEGACY_HTTP)
    session = _FakeSendSession()
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(
        STATE_HREF,
        {f"{DA}state": "Run", f"{DA}progress": "Finish"},
        source="poll",
    )
    bound, start = _finished_bound()

    await coordinator.async_send_command(bound, start.payload)

    assert session.post_calls == [(SEGS, {f"{DA}state": "Run"})]
    assert not any(kind == "read" for kind, _ in session.events)
