"""Stopping an oven or a programmed cook also clears its cook timers."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.localthings.const import (
    CONF_HOST,
    CONF_LEAF_CERT_PEM,
    CONF_LEAF_KEY_PEM,
    CONF_PORT,
    DOMAIN,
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


def _model_resources(model):
    return {"/information/vs/0": {PREFIX + "modelNum": model}}


def test_normal_oven_stop_clears_both_timers():
    assert oven.OVEN_STOP_BUTTON.write_fn is not None
    assert oven.OVEN_STOP_BUTTON.write_fn("Ready", {}) == (
        ["operational", "state", "vs", "0"],
        {
            PREFIX + "state": "Ready",
            PREFIX + "operationTime": "00:00:00",
            PREFIX + "remainingTime": "00:00:00",
        },
    )
    assert oven._oven_stop_write("Ready", {}, resources=_model_resources("NV7000BS|ET5|5002")) == (
        ["operational", "state", "vs", "0"],
        {
            PREFIX + "state": "Ready",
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
def test_other_models_clear_both_timers(model):
    _path, body = oven._oven_stop_write("Ready", {}, resources=_model_resources(model))
    assert body == {
        PREFIX + "state": "Ready",
        PREFIX + "operationTime": "00:00:00",
        PREFIX + "remainingTime": "00:00:00",
    }


def test_lcd_ov_wall_16k_stop_omits_remaining_time():
    _path, body = oven._oven_stop_write(
        "Ready",
        {},
        resources=_model_resources("LCD_OV_WALL_16K|40401841|5002011e011023550100000000000000"),
    )
    assert body == {
        PREFIX + "state": "Ready",
        PREFIX + "operationTime": "00:00:00",
    }


def test_oven_stop_keeps_its_remote_control_waiver_and_identity():
    assert oven.OVEN_STOP_BUTTON.key == "stop"
    assert oven.OVEN_STOP_BUTTON.payload == "Ready"
    assert oven.OVEN_STOP_BUTTON.needs_remote_control is False
    assert oven.OVEN_STOP_BUTTON is not STOP_BUTTON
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
        ["operational", "state", "vs", "0"],
        {PREFIX + "state": "Ready"},
    )
    assert any(e is STOP_BUTTON for e in OPERATIONAL_STATE.entities)


def _scheduled_upper():
    return {
        **UPPER,
        "Operation": {
            **UPPER["Operation"],
            "state": "Ready",
            "operationTime": "00:30:00",
            "remainingTime": "00:30:00",
        },
        "Oven": {**UPPER["Oven"], "state": "End"},
    }


def _normal_routes():
    upper = {**_scheduled_upper(), "description": "NV7000BS"}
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


async def test_normal_oven_stop_clears_cache_and_entity_state(hass: HomeAssistant):
    coordinator = await _discovered(hass, _normal_routes())
    stop = next(
        b for b in coordinator.bound if b.subdevice == MAIN and b.desc is oven.OVEN_STOP_BUTTON
    )
    before = coordinator.resource(STATE_HREF)
    assert before is not None
    assert before[PREFIX + "operationTime"] == "00:30:00"
    _FakeConnection.log.clear()

    await coordinator.async_send_command(stop, oven.OVEN_STOP_BUTTON.payload)

    assert _puts() == [
        (
            "/devices/0",
            {
                "Device": {
                    "Operation": {
                        "state": "Ready",
                        "operationTime": "00:00:00",
                        "remainingTime": "00:00:00",
                    }
                }
            },
        )
    ]
    actual = coordinator.resource(STATE_HREF)
    assert actual is not None
    assert actual[PREFIX + "state"] == "Ready"
    assert actual[PREFIX + "operationTime"] == "00:00:00"
    assert actual[PREFIX + "remainingTime"] == "00:00:00"
    state = flatten(coordinator.bound, coordinator.entity_resources())
    assert state["cook_time"] == 0
    assert state["operation_time_minutes"] == 0


async def test_lcd_ov_wall_16k_stop_omits_remaining_time_on_the_wire(hass: HomeAssistant):
    coordinator = await _discovered(hass, _routes(divided=False, upper=_scheduled_upper()))
    stop = next(
        b for b in coordinator.bound if b.subdevice == MAIN and b.desc is oven.OVEN_STOP_BUTTON
    )
    _FakeConnection.log.clear()

    await coordinator.async_send_command(stop, oven.OVEN_STOP_BUTTON.payload)

    assert _puts() == [
        (
            "/devices/0",
            {
                "Device": {
                    "Operation": {
                        "state": "Ready",
                        "operationTime": "00:00:00",
                    }
                }
            },
        )
    ]
    actual = coordinator.resource(STATE_HREF)
    assert actual is not None
    assert actual[PREFIX + "state"] == "Ready"
    assert actual[PREFIX + "operationTime"] == "00:00:00"
    state = flatten(coordinator.bound, coordinator.entity_resources())
    assert state["cook_time"] == 0
    assert state["operation_time_minutes"] == 0


class _FakeSendSession:
    def __init__(self, readback=None):
        self.post_calls: list[tuple[list[str], dict]] = []
        self.readback = readback or {}
        self.reads: list[list[str]] = []

    def write(self, path_segs, body, timeout=None):
        self.post_calls.append((list(path_segs), body))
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


async def test_stop_optimistically_clears_timers_before_a_poll(hass: HomeAssistant):
    coordinator = _coordinator(hass)
    session = _FakeSendSession()
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(
        STATE_HREF,
        {
            PREFIX + "state": "End",
            PREFIX + "operationTime": "00:30:00",
            PREFIX + "remainingTime": "00:30:00",
        },
        source="poll",
    )
    bound = BoundEntity(
        href=STATE_HREF, capability=oven.OVEN_OPERATIONAL_STATE, desc=oven.OVEN_STOP_BUTTON
    )

    await coordinator.async_send_command(bound, oven.OVEN_STOP_BUTTON.payload)

    assert session.post_calls == [
        (
            ["operational", "state", "vs", "0"],
            {
                PREFIX + "state": "Ready",
                PREFIX + "operationTime": "00:00:00",
                PREFIX + "remainingTime": "00:00:00",
            },
        )
    ]
    cached = coordinator.resource(STATE_HREF)
    assert cached is not None
    assert cached[PREFIX + "state"] == "Ready"
    assert cached[PREFIX + "operationTime"] == "00:00:00"
    assert cached[PREFIX + "remainingTime"] == "00:00:00"


async def test_remote_control_off_confirmation_only_requires_ready(hass: HomeAssistant):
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
    coordinator._observe.apply(
        STATE_HREF,
        {PREFIX + "state": "Run", PREFIX + "operationTime": "00:30:00"},
        source="poll",
    )
    bound = BoundEntity(
        href=STATE_HREF, capability=oven.OVEN_OPERATIONAL_STATE, desc=oven.OVEN_STOP_BUTTON
    )

    assert await coordinator.async_send_command(bound, oven.OVEN_STOP_BUTTON.payload)
    assert session.reads == [["operational", "state", "vs", "0"]]


async def test_remote_control_off_confirmation_still_requires_ready(hass: HomeAssistant):
    coordinator = _coordinator(hass)
    session = _FakeSendSession(
        readback={PREFIX + "state": "Run", PREFIX + "operationTime": "00:30:00"}
    )
    coordinator._session = cast(Transport, session)
    coordinator._observe.apply(
        "/remotectrl/vs/0", {PREFIX + "remoteControlEnabled": "false"}, source="poll"
    )
    coordinator._observe.apply(
        STATE_HREF,
        {PREFIX + "state": "Run", PREFIX + "operationTime": "00:30:00"},
        source="poll",
    )
    bound = BoundEntity(
        href=STATE_HREF, capability=oven.OVEN_OPERATIONAL_STATE, desc=oven.OVEN_STOP_BUTTON
    )

    with pytest.raises(HomeAssistantError) as err:
        await coordinator.async_send_command(bound, oven.OVEN_STOP_BUTTON.payload)

    assert err.value.translation_key == "command_not_confirmed"
