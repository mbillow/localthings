"""Stopping an oven stays state=Ready, then clears stale timers best-effort."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings.const import (
    CONF_HOST,
    CONF_LEAF_CERT_PEM,
    CONF_LEAF_KEY_PEM,
    CONF_PORT,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_LEGACY_HTTP,
)
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import (
    dishwasher as dishwasher_registry,
)
from custom_components.localthings.registry.by_type import (
    dryer as dryer_registry,
)
from custom_components.localthings.registry.by_type import (
    microwave as microwave_registry,
)
from custom_components.localthings.registry.by_type import (
    oven as oven_registry,
)
from custom_components.localthings.registry.by_type import (
    range as range_registry,
)
from custom_components.localthings.registry.by_type import (
    washer as washer_registry,
)
from custom_components.localthings.registry.capabilities import oven
from custom_components.localthings.registry.capabilities.operational import (
    OPERATIONAL_STATE,
    STOP_BUTTON,
)
from custom_components.localthings.registry.discovery import BoundEntity
from custom_components.localthings.registry.subdevices import MAIN
from custom_components.localthings.transport import Transport
from tests.test_legacy_http_lower_cavity import (
    FIXTURE,
    PREFIX,
    UPPER,
    _discovered,
    _fake_https,  # noqa: F401 -- installs the fake legacy transport
    _FakeConnection,
    _routes,
)

STATE_HREF = "/operational/state/vs/0"
OPERATION_SEGS = ["operational", "state", "vs", "0"]


def _model_resources(model):
    return {"/information/vs/0": {PREFIX + "modelNum": model}}


def _scheduled_rep():
    return {
        PREFIX + "state": "End",
        PREFIX + "operationTime": "00:30:00",
        PREFIX + "remainingTime": "00:30:00",
    }


def test_oven_stop_writes_only_ready():
    assert oven.OVEN_STOP_BUTTON.write_fn is not None
    assert oven.OVEN_STOP_BUTTON.write_fn is STOP_BUTTON.write_fn
    assert oven.OVEN_STOP_BUTTON.write_fn("Ready", {}) == (
        OPERATION_SEGS,
        {PREFIX + "state": "Ready"},
    )


def test_follow_up_clears_both_timers_for_normal_oven():
    assert oven.OVEN_STOP_BUTTON.follow_up_fn is not None
    assert oven.OVEN_STOP_BUTTON.follow_up_fn(
        "Ready", _scheduled_rep(), _model_resources("NV7000BS|ET5|5002")
    ) == (
        OPERATION_SEGS,
        {
            PREFIX + "operationTime": "00:00:00",
            PREFIX + "remainingTime": "00:00:00",
        },
    )


@pytest.mark.parametrize(
    "model",
    [
        None,
        123,
        "NV7000BS|ET5|5002",
        "LCD_OV_WALL|1|2",
        "LCD_OV_WALL_16K_OTHER|1|2",
        "TP2X_KS_WALLOVEN|1|2",
    ],
)
def test_follow_up_clears_both_timers_for_other_models(model):
    _path, body = oven._oven_clear_timers_follow_up(
        "Ready", _scheduled_rep(), _model_resources(model)
    )
    assert body == {
        PREFIX + "operationTime": "00:00:00",
        PREFIX + "remainingTime": "00:00:00",
    }


def test_follow_up_lcd_ov_wall_16k_omits_remaining_time():
    _path, body = oven._oven_clear_timers_follow_up(
        "Ready",
        _scheduled_rep(),
        _model_resources("LCD_OV_WALL_16K|40401841|5002011e011023550100000000000000"),
    )
    assert body == {PREFIX + "operationTime": "00:00:00"}


@pytest.mark.parametrize(
    "rep",
    [
        {},
        {PREFIX + "state": "Ready", PREFIX + "operationTime": "00:00:00"},
        {
            PREFIX + "state": "Ready",
            PREFIX + "operationTime": "00:00:00",
            PREFIX + "remainingTime": "00:00:00",
        },
    ],
)
def test_follow_up_skips_when_timers_are_already_zero(rep):
    assert oven._oven_clear_timers_follow_up("Ready", rep, {}) is None


def test_oven_stop_keeps_its_remote_control_waiver_and_identity():
    assert oven.OVEN_STOP_BUTTON.key == "stop"
    assert oven.OVEN_STOP_BUTTON.payload == "Ready"
    assert oven.OVEN_STOP_BUTTON.needs_remote_control is False
    assert oven.OVEN_STOP_BUTTON is not STOP_BUTTON
    assert not hasattr(oven.OVEN_STOP_BUTTON, "confirm_body_fn")
    others = [e for e in oven.OVEN_OPERATIONAL_STATE.entities if e is not oven.OVEN_STOP_BUTTON]
    assert others
    assert all(e.needs_remote_control for e in others)


def _stop_entities(registry):
    return {
        desc
        for caps in registry.capabilities.values()
        for cap in caps
        for desc in cap.entities
        if desc.key == "stop"
    }


def test_oven_families_use_oven_stop_while_laundry_keeps_shared_stop():
    assert _stop_entities(oven_registry.REGISTRY) == {oven.OVEN_STOP_BUTTON}
    assert _stop_entities(range_registry.REGISTRY) == {oven.OVEN_STOP_BUTTON}
    assert _stop_entities(microwave_registry.REGISTRY) == {oven.OVEN_STOP_BUTTON}
    assert _stop_entities(washer_registry.REGISTRY) == {STOP_BUTTON}
    assert _stop_entities(dryer_registry.REGISTRY) == {STOP_BUTTON}
    assert _stop_entities(dishwasher_registry.REGISTRY) == {STOP_BUTTON}
    assert STOP_BUTTON.write_fn is not None
    assert STOP_BUTTON.write_fn("Ready", {}) == (
        OPERATION_SEGS,
        {PREFIX + "state": "Ready"},
    )
    assert any(e is STOP_BUTTON for e in OPERATIONAL_STATE.entities)


def _scheduled_upper(operation_state="End"):
    return {
        **UPPER,
        "Operation": {
            **UPPER["Operation"],
            "state": operation_state,
            "operationTime": "00:30:00",
            "remainingTime": "00:30:00",
        },
        "Oven": {**UPPER["Oven"], "state": "End"},
    }


def _normal_routes(*, operation_state="End"):
    upper = {**_scheduled_upper(operation_state), "description": "NV7000BS"}
    info = FIXTURE["device0_information"]
    normal_info = {
        **info,
        "Information": {
            **info["Information"],
            "description": "NV7000BS",
            "modelID": "NV7000BS|ET5|5002011e011023550100000000000000",
        },
    }
    routes = _routes(divided=False, upper=upper)
    routes["/devices/0/information"] = (200, normal_info)
    return routes


def _puts():
    return [(path, body) for method, path, body, _ in _FakeConnection.log if method == "PUT"]


async def test_legacy_8888_stop_sends_only_ready_without_timer_follow_up(hass: HomeAssistant):
    coordinator = await _discovered(hass, _normal_routes())
    hass.config_entries.async_update_entry(
        coordinator._entry,
        data={**coordinator._entry.data, CONF_TRANSPORT: TRANSPORT_LEGACY_HTTP},
    )
    stop = next(
        b for b in coordinator.bound if b.subdevice == MAIN and b.desc is oven.OVEN_STOP_BUTTON
    )
    _FakeConnection.log.clear()

    await coordinator.async_send_command(stop, oven.OVEN_STOP_BUTTON.payload)

    assert _puts() == [
        (
            "/devices/0",
            {"Device": {"Operation": {"state": "Ready"}}},
        )
    ]


async def test_legacy_8888_idle_guard_skips_stop_and_does_not_send_timer_clear(
    hass: HomeAssistant,
):
    coordinator = await _discovered(hass, _normal_routes(operation_state="Ready"))
    hass.config_entries.async_update_entry(
        coordinator._entry,
        data={**coordinator._entry.data, CONF_TRANSPORT: TRANSPORT_LEGACY_HTTP},
    )
    stop = next(
        b for b in coordinator.bound if b.subdevice == MAIN and b.desc is oven.OVEN_STOP_BUTTON
    )
    _FakeConnection.log.clear()

    await coordinator.async_send_command(stop, oven.OVEN_STOP_BUTTON.payload)

    assert _puts() == []


class _FakeSendSession:
    supports_observe = True

    def __init__(self, readback=None, write_results=None):
        self.post_calls: list[tuple[list[str], dict]] = []
        self.readback = readback or {}
        self.reads: list[list[str]] = []
        self.write_results = list(write_results or [])

    def write(self, path_segs, body, timeout=None):
        self.post_calls.append((list(path_segs), body))
        if self.write_results:
            return self.write_results.pop(0)
        return 0x44, None

    def read(self, path_segs, timeout=None):
        self.reads.append(list(path_segs))
        return 0x45, self.readback

    def pace(self):
        pass

    def diagnostics(self):
        return {}


def _coordinator(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "10.0.0.199",
            CONF_PORT: 49154,
            CONF_LEAF_CERT_PEM: (
                "-----BEGIN CERTIFICATE-----\nTEST-LEAF\n-----END CERTIFICATE-----"
            ),
            CONF_LEAF_KEY_PEM: (
                "-----BEGIN PRIVATE KEY-----\nTEST-LEAF-KEY\n-----END PRIVATE KEY-----"
            ),
        },
        unique_id="localthings_OVEN-STOP-TEST",
    )
    entry.add_to_hass(hass)
    coordinator = LocalThingsCoordinator(hass, entry)
    coordinator.async_request_refresh = AsyncMock()
    return coordinator


def _stop_bound():
    return BoundEntity(
        href=STATE_HREF, capability=oven.OVEN_OPERATIONAL_STATE, desc=oven.OVEN_STOP_BUTTON
    )


async def test_stop_sends_ready_then_best_effort_timer_clear(hass: HomeAssistant):
    coordinator = _coordinator(hass)
    session = _FakeSendSession()
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(STATE_HREF, _scheduled_rep(), source="poll")

    await coordinator.async_send_command(_stop_bound(), oven.OVEN_STOP_BUTTON.payload)

    assert session.post_calls == [
        (OPERATION_SEGS, {PREFIX + "state": "Ready"}),
        (
            OPERATION_SEGS,
            {
                PREFIX + "operationTime": "00:00:00",
                PREFIX + "remainingTime": "00:00:00",
            },
        ),
    ]
    cached = coordinator.resource(STATE_HREF)
    assert cached is not None
    assert cached[PREFIX + "state"] == "Ready"
    assert cached[PREFIX + "operationTime"] == "00:00:00"
    assert cached[PREFIX + "remainingTime"] == "00:00:00"

    descriptions = {e.key: e for e in oven.OVEN_OPERATIONAL_STATE.entities}
    entities = [
        BoundEntity(href=STATE_HREF, capability=oven.OVEN_OPERATIONAL_STATE, desc=descriptions[k])
        for k in ("cook_time", "operation_time_minutes")
    ]
    state = flatten(entities, coordinator.entity_resources())
    assert state["cook_time"] == 0
    assert state["operation_time_minutes"] == 0


async def test_lcd_follow_up_omits_remaining_time(hass: HomeAssistant):
    coordinator = _coordinator(hass)
    session = _FakeSendSession()
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(STATE_HREF, _scheduled_rep(), source="poll")
    coordinator._observe.apply(
        "/information/vs/0",
        {PREFIX + "modelNum": "LCD_OV_WALL_16K|40401841|5002011e011023550100000000000000"},
        source="poll",
    )

    await coordinator.async_send_command(_stop_bound(), oven.OVEN_STOP_BUTTON.payload)

    assert session.post_calls == [
        (OPERATION_SEGS, {PREFIX + "state": "Ready"}),
        (OPERATION_SEGS, {PREFIX + "operationTime": "00:00:00"}),
    ]


async def test_follow_up_failure_does_not_fail_stop(hass: HomeAssistant, caplog):
    coordinator = _coordinator(hass)
    session = _FakeSendSession(write_results=[(0x44, None), (0x80, None)])
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(STATE_HREF, _scheduled_rep(), source="poll")

    with caplog.at_level("WARNING", logger="custom_components.localthings"):
        assert await coordinator.async_send_command(_stop_bound(), oven.OVEN_STOP_BUTTON.payload)

    assert len(session.post_calls) == 2
    assert session.post_calls[0] == (OPERATION_SEGS, {PREFIX + "state": "Ready"})
    assert "best-effort follow-up write" in caplog.text
    cached = coordinator.resource(STATE_HREF)
    assert cached is not None
    assert cached[PREFIX + "state"] == "Ready"
    assert cached[PREFIX + "operationTime"] == "00:30:00"


async def test_follow_up_skipped_when_timers_already_clear(hass: HomeAssistant):
    coordinator = _coordinator(hass)
    session = _FakeSendSession()
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(
        STATE_HREF,
        {
            PREFIX + "state": "End",
            PREFIX + "operationTime": "00:00:00",
            PREFIX + "remainingTime": "00:00:00",
        },
        source="poll",
    )

    await coordinator.async_send_command(_stop_bound(), oven.OVEN_STOP_BUTTON.payload)

    assert session.post_calls == [(OPERATION_SEGS, {PREFIX + "state": "Ready"})]


async def test_remote_control_off_confirms_ready_then_clears_timers(hass: HomeAssistant):
    coordinator = _coordinator(hass)
    session = _FakeSendSession(
        readback={
            PREFIX + "state": "Ready",
            PREFIX + "operationTime": "00:30:00",
            PREFIX + "remainingTime": "00:30:00",
        }
    )
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(
        "/remotectrl/vs/0", {PREFIX + "remoteControlEnabled": "false"}, source="poll"
    )
    coordinator._observe.apply(STATE_HREF, _scheduled_rep(), source="poll")

    assert await coordinator.async_send_command(_stop_bound(), oven.OVEN_STOP_BUTTON.payload)
    assert session.reads == [OPERATION_SEGS]
    assert session.post_calls == [
        (OPERATION_SEGS, {PREFIX + "state": "Ready"}),
        (
            OPERATION_SEGS,
            {
                PREFIX + "operationTime": "00:00:00",
                PREFIX + "remainingTime": "00:00:00",
            },
        ),
    ]


async def test_remote_control_off_confirmation_still_requires_ready(hass: HomeAssistant):
    coordinator = _coordinator(hass)
    session = _FakeSendSession(
        readback={PREFIX + "state": "Run", PREFIX + "operationTime": "00:30:00"}
    )
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(
        "/remotectrl/vs/0", {PREFIX + "remoteControlEnabled": "false"}, source="poll"
    )
    coordinator._observe.apply(STATE_HREF, _scheduled_rep(), source="poll")

    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_send_command(_stop_bound(), oven.OVEN_STOP_BUTTON.payload)

    assert err.value.translation_key == "command_not_confirmed"
    assert session.post_calls == [(OPERATION_SEGS, {PREFIX + "state": "Ready"})]
