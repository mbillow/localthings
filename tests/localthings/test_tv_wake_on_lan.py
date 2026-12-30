"""Turning a switched-off TV on with Wake-on-LAN.

A TV that is off has no OCF stack, so the power write can't reach it; the
media player and the remote send a magic packet instead, and the
coordinator then polls quickly for the TV to come back on its new port.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components import network
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry
from smartthings_local.errors import SessionClosedError

from custom_components.localthings import wol
from custom_components.localthings.const import CONF_HOST_MAC, CONF_MAC, CONF_WAKE_MAC, DOMAIN
from custom_components.localthings.coordinator import (
    DeviceSilent,
    LocalThingsCoordinator,
    snapshot_store,
)
from custom_components.localthings.registry.capabilities.tv import HREF_AMBIENT_LIGHT
from custom_components.localthings.registry.entities import MediaPlayerDesc
from custom_components.localthings.registry.flat import BoardInStandby
from custom_components.localthings.registry.identity import DeviceIdentity
from custom_components.localthings.sensor import LocalThingsConnectionModeSensor
from custom_components.localthings.transport import AuthRejected
from scripts.device_fixtures import load_fixture
from tests.localthings import test_tv_media_player_tu7172 as tv_fixture
from tests.localthings.test_soundbar import ENTRY_DATA as SOUNDBAR_DATA
from tests.localthings.test_soundbar import FakeSoundbarSession, _push, _setup_soundbar
from tests.localthings.test_tv_media_player_tu7172 import ENTRY_DATA, MOCK_TV_DI, _setup_tv

TV_MAC = "02:00:00:00:00:01"
HOST_MAC = "02:00:00:00:00:04"
_POWER = (["sec", "tv", "switch", "binary"], {"value": True})


# --- the packet --------------------------------------------------------------


def test_magic_packet_is_six_ff_then_the_mac_sixteen_times() -> None:
    packet = wol.magic_packet("02-00-00-00-00-01")

    assert packet[:6] == b"\xff" * 6
    assert packet[6:] == bytes.fromhex("020000000001") * 16
    assert len(packet) == 102


@pytest.mark.parametrize("bad", ["", "02:00:00:00:00", "zz:00:00:00:00:01"])
def test_magic_packet_refuses_what_is_not_a_mac(bad) -> None:
    with pytest.raises(ValueError):
        wol.magic_packet(bad)


def test_send_repeats_to_every_target_and_skips_a_refusal(monkeypatch) -> None:
    sent: list[tuple[bytes, tuple[str, int]]] = []

    class _Socket:
        def __init__(self, *args) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            pass

        def setsockopt(self, *args) -> None:
            pass

        def sendto(self, payload, address) -> None:
            if address[0] == "10.9.9.9":
                raise OSError("no route")
            sent.append((payload, address))

    monkeypatch.setattr(wol.socket, "socket", _Socket)
    sleeps: list[float] = []

    count = wol.send_magic_packet(
        [TV_MAC], ["255.255.255.255", "10.9.9.9", "192.0.2.103"], sleep=sleeps.append
    )

    assert count == 6
    assert [address for _p, address in sent] == [
        ("255.255.255.255", 9),
        ("192.0.2.103", 9),
    ] * 3
    assert sleeps == [wol.WOL_INTERVAL_S] * 2
    assert all(payload == wol.magic_packet(TV_MAC) for payload, _a in sent)


async def test_targets_fall_back_to_the_limited_broadcast(hass: HomeAssistant) -> None:
    with patch(
        "homeassistant.components.network.async_get_ipv4_broadcast_addresses",
        side_effect=RuntimeError("no network"),
    ):
        assert await wol.async_targets(hass, "192.0.2.103") == [
            "255.255.255.255",
            "192.0.2.103",
        ]


async def test_targets_include_the_default_adapter_subnet_broadcast(hass: HomeAssistant) -> None:
    """HA's real helper omits the subnet broadcast with only the default adapter enabled."""
    adapters = [
        {
            "enabled": True,
            "default": True,
            "ipv4": [{"address": "192.0.2.10", "network_prefix": 24}],
        }
    ]
    with patch.object(network, "async_get_adapters", AsyncMock(return_value=adapters)):
        assert await wol.async_targets(hass, "192.0.2.103") == [
            "192.0.2.255",
            "255.255.255.255",
            "192.0.2.103",
        ]


async def test_targets_deduplicate_enabled_subnets_and_skip_disabled_adapters(
    hass: HomeAssistant,
) -> None:
    adapters = [
        {
            "enabled": True,
            "default": True,
            "ipv4": [
                {"address": "192.0.2.10", "network_prefix": 24},
                {"address": "192.0.2.11", "network_prefix": 24},
            ],
        },
        {
            "enabled": False,
            "default": False,
            "ipv4": [{"address": "198.51.100.10", "network_prefix": 24}],
        },
    ]
    with patch.object(network, "async_get_adapters", AsyncMock(return_value=adapters)):
        assert await wol.async_targets(hass, "192.0.2.103") == [
            "192.0.2.255",
            "255.255.255.255",
            "192.0.2.103",
        ]


@pytest.mark.parametrize(
    ("address", "prefix"), [("127.0.0.1", 8), ("192.0.2.10", 31), ("192.0.2.10", 32)]
)
async def test_targets_do_not_add_subnet_broadcasts_for_loopback_or_point_to_point(
    hass: HomeAssistant, address: str, prefix: int
) -> None:
    adapters = [
        {
            "enabled": True,
            "default": True,
            "ipv4": [{"address": address, "network_prefix": prefix}],
        }
    ]
    with patch.object(network, "async_get_adapters", AsyncMock(return_value=adapters)):
        assert await wol.async_targets(hass, "192.0.2.103") == [
            "255.255.255.255",
            "192.0.2.103",
        ]


# --- turn-on -----------------------------------------------------------------


def _tv_entry(hass: HomeAssistant, **extra) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, **extra},
        unique_id=f"localthings_{MOCK_TV_DI}",
        version=4,
    )
    entry.add_to_hass(hass)
    return entry


def _media_bound(coordinator):
    return next(b for b in coordinator.bound if isinstance(b.desc, MediaPlayerDesc))


def _switch_off(coordinator) -> None:
    """What a night off leaves behind: no session, failed cycles counted."""
    coordinator._session = None
    coordinator._failed_cycles = 40
    coordinator._next_rediscovery_ts = 10**9


@pytest.fixture
def packets():
    """Record magic packets instead of sending them."""
    sent: list[tuple[list[str], list[str]]] = []

    def _send(macs, targets, **kwargs):
        sent.append((list(macs), list(targets)))
        return len(targets)

    with (
        patch.object(wol, "send_magic_packet", _send),
        patch.object(wol, "async_targets", AsyncMock(return_value=["255.255.255.255"])),
    ):
        yield sent


@pytest.fixture
def no_follow():
    """Hold the post-wake loop open until the test releases it."""
    release = asyncio.Event()

    async def _follow(self, *_args) -> None:
        await release.wait()

    with patch(
        "custom_components.localthings.av.AVControl._async_follow_wake",
        _follow,
    ):
        yield release
    release.set()


async def test_an_answering_tv_that_is_on_needs_nothing(hass: HomeAssistant, packets) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    await coordinator.av.async_power_on(_media_bound(coordinator))

    assert _POWER not in session.writes
    assert packets == []


async def test_a_tv_that_is_off_is_woken_once(hass: HomeAssistant, packets, no_follow) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)
    player = next(iter(hass.data["media_player"].entities))

    await player.async_turn_on()
    remote_id = hass.states.async_all("remote")[0].entity_id
    await hass.services.async_call("remote", "turn_on", {"entity_id": remote_id}, blocking=True)

    assert packets == [([TV_MAC], ["255.255.255.255"])]
    assert _POWER not in session.writes
    no_follow.set()
    await hass.async_block_till_done()


@pytest.mark.parametrize("outcome", ["success", "failure", "close"])
async def test_concurrent_wake_requests_share_startup(
    hass: HomeAssistant, packets, no_follow, outcome: str
) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)
    started, finish = asyncio.Event(), asyncio.Event()
    attempts = 0
    send_packet = wol.send_magic_packet

    async def targets(*args):
        started.set()
        await finish.wait()
        return ["255.255.255.255"]

    def send(*args):
        nonlocal attempts
        attempts += 1
        if outcome == "failure" and attempts == 1:
            raise OSError("no route")
        return send_packet(*args)

    with (
        patch.object(wol, "async_targets", AsyncMock(side_effect=targets)) as resolve,
        patch.object(wol, "send_magic_packet", send),
    ):
        first = asyncio.create_task(coordinator.av.async_power_on(_media_bound(coordinator)))
        try:
            await started.wait()
            second = asyncio.create_task(coordinator.av.async_power_on(_media_bound(coordinator)))
            await asyncio.sleep(0)
            resolve.assert_awaited_once()
            assert not second.done()
            if outcome == "close":
                coordinator.av.close()
        finally:
            finish.set()
        if outcome == "failure":
            with pytest.raises(HomeAssistantError):
                await first
        else:
            await first
        await second

    if outcome == "close":
        assert not packets
        assert coordinator.av._wake_task is None
    else:
        assert packets == [([TV_MAC], ["255.255.255.255"])]
        task = coordinator.av._wake_task
        assert task is not None
        coordinator.av.close()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()


async def test_the_registry_mac_wakes_an_entry_that_stores_none(
    hass: HomeAssistant, packets, no_follow
) -> None:
    entry = _tv_entry(hass)
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, coordinator.device_key)},
        connections={(dr.CONNECTION_NETWORK_MAC, TV_MAC)},
    )
    _switch_off(coordinator)

    await coordinator.av.async_power_on(_media_bound(coordinator))

    assert packets == [([TV_MAC], ["255.255.255.255"])]


async def test_a_tv_with_no_mac_keeps_the_write_and_its_error(hass: HomeAssistant, packets) -> None:
    entry = _tv_entry(hass)
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)

    with (
        patch.object(
            coordinator, "async_send_command", AsyncMock(side_effect=HomeAssistantError("off"))
        ),
        pytest.raises(HomeAssistantError),
    ):
        await coordinator.av.async_power_on(_media_bound(coordinator))
    assert packets == []


async def test_a_tv_switched_off_since_the_last_poll_is_woken(
    hass: HomeAssistant, packets, no_follow
) -> None:
    """The session still looks live, but the switch it last read says off."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)

    await coordinator.av.async_power_on(_media_bound(coordinator))

    assert packets == [([TV_MAC], ["255.255.255.255"])]
    assert _POWER not in session.writes


async def test_a_tv_without_a_mac_cannot_be_turned_on(hass: HomeAssistant, packets) -> None:
    """OCF can't wake a TV, so turn-on isn't offered or sent (#834)."""
    entry = _tv_entry(hass)
    session = await _setup_tv(hass, entry)
    player = next(iter(hass.data["media_player"].entities))

    assert not player.supported_features & MediaPlayerEntityFeature.TURN_ON
    with pytest.raises(ServiceValidationError):
        await player.async_turn_on()
    assert _POWER not in session.writes
    assert packets == []


async def test_a_soundbar_is_never_woken(hass: HomeAssistant, packets) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**SOUNDBAR_DATA, CONF_MAC: TV_MAC},
        unique_id="localthings_soundbar",
        version=4,
    )
    entry.add_to_hass(hass)
    await _setup_soundbar(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)

    with patch.object(coordinator, "async_send_command", AsyncMock()) as write:
        await coordinator.av.async_power_on(_media_bound(coordinator))

    write.assert_awaited_once()
    assert packets == []


async def test_after_a_wake_the_tv_is_looked_up_at_once_until_it_answers(
    hass: HomeAssistant, packets
) -> None:
    """The night's backoff must not hold the lookup back, and the loop
    ends as soon as a poll gets through."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)
    coordinator.av._WAKE_REFRESH_S = 0
    lookups_due: list[bool] = []

    async def _refresh() -> None:
        lookups_due.append(coordinator._next_rediscovery_ts == 0.0)
        if len(lookups_due) == 3:
            coordinator._session = object()
            coordinator._failed_cycles = 0

    with patch.object(coordinator, "async_refresh", _refresh):
        await coordinator.av.async_power_on(_media_bound(coordinator))
        await coordinator.av._wake_task

    assert lookups_due == [True, True, True]
    assert coordinator.av._wake_task.done()


class _Handshake:
    """A transport whose handshake is in flight; records its cancellation."""

    def __init__(self) -> None:
        self.cancelled = 0

    def cancel_connect(self) -> None:
        self.cancelled += 1


async def test_a_wake_cancels_the_handshake_in_flight_and_looks_at_once(
    hass: HomeAssistant, packets
) -> None:
    """The handshake in flight started while the TV was off; the first look
    after the packet starts at once, not after a fixed wait."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)
    coordinator.av._WAKE_REFRESH_S = 30.0
    handshake = _Handshake()
    coordinator._connecting = handshake
    looks: list[float] = []

    async def _refresh() -> None:
        looks.append(time.monotonic())
        coordinator._session = object()
        coordinator._failed_cycles = 0

    with patch.object(coordinator, "async_refresh", _refresh):
        sent = time.monotonic()
        await coordinator.av.async_power_on(_media_bound(coordinator))
        async with asyncio.timeout(5):
            await coordinator.av._wake_task

    assert handshake.cancelled == 1
    assert len(looks) == 1
    assert looks[0] - sent < 1.0


async def test_looks_after_a_wake_are_paced_only_when_they_fail_at_once(
    hass: HomeAssistant, packets
) -> None:
    """A look that fails at once waits out the rest of the pacing step; one
    that took longer than the step goes again straight away."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)
    step = 0.2
    coordinator.av._WAKE_REFRESH_S = step
    looks: list[tuple[float, float]] = []
    durations = [0.0, 0.3, 0.0]

    async def _refresh() -> None:
        start = time.monotonic()
        await asyncio.sleep(durations[len(looks)])
        looks.append((start, time.monotonic()))
        if len(looks) == len(durations):
            coordinator._session = object()
            coordinator._failed_cycles = 0

    with patch.object(coordinator, "async_refresh", _refresh):
        await coordinator.av.async_power_on(_media_bound(coordinator))
        async with asyncio.timeout(5):
            await coordinator.av._wake_task

    assert len(looks) == 3
    # Failed at once: the second look starts a step after the first began.
    assert looks[1][0] - looks[0][0] >= step - 0.02
    # Took longer than a step: the third look follows at once.
    assert looks[2][0] - looks[1][1] < step / 2


# --- a TV that is off reads as off, not unavailable -----------------------------


class _DarkTransport:
    """A switched-off TV: the handshake never completes."""

    def connect(self) -> None:
        raise TimeoutError("handshake timed out")

    def close(self) -> None:
        pass


async def _load_while_off(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Bank a snapshot with the TV on, then restart with it off."""
    await _setup_tv(hass, entry)
    await _restart_while_off(hass, entry)


async def _restart_while_off(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    with patch(
        "custom_components.localthings.coordinator.create_transport",
        return_value=_DarkTransport(),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        # The first refresh is a background task, which block_till_done
        # doesn't wait for; whichever finishes first, the entities show off.
        await hass.data[DOMAIN][entry.entry_id].async_refresh()
        await hass.async_block_till_done()


def _state(hass: HomeAssistant, domain: str):
    return hass.states.async_all(domain)[0]


async def test_a_tv_loaded_while_off_shows_off_and_can_be_woken(
    hass: HomeAssistant, packets, no_follow
) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _load_while_off(hass, entry)

    assert _state(hass, "media_player").state == "off"
    assert _state(hass, "remote").state == "off"
    # Everything else would only show what the TV said before it went off.
    others = [s for s in hass.states.async_all() if s.domain not in ("media_player", "remote")]
    assert others
    assert all(s.state == "unavailable" for s in others)

    await hass.services.async_call(
        "media_player",
        "turn_on",
        {"entity_id": _state(hass, "media_player").entity_id},
        blocking=True,
    )
    assert packets == [([TV_MAC], ["255.255.255.255"])]


async def test_a_tv_with_no_mac_loaded_while_off_stays_unavailable(hass: HomeAssistant) -> None:
    """Nothing could turn it on, so off would be a promise it can't keep."""
    entry = _tv_entry(hass)
    await _load_while_off(hass, entry)

    assert _state(hass, "media_player").state == "unavailable"
    assert _state(hass, "remote").state == "unavailable"


async def test_a_tv_that_goes_dark_shows_off_not_its_last_state(hass: HomeAssistant) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    player = next(iter(hass.data["media_player"].entities))
    assert player.state != "off"  # the fixture's TV is on

    coordinator._failed_cycles = 1  # the cached state is all that's left

    assert player.available
    assert player.state == "off"


async def test_a_tv_with_no_mac_that_goes_dark_is_unavailable(hass: HomeAssistant) -> None:
    """Neither off (nothing could wake it) nor its last state, nor its sensors'."""
    entry = _tv_entry(hass)
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert coordinator._flat

    def _dark():
        coordinator._handshake_failed = True
        raise TimeoutError("handshake timed out")

    with (
        patch.object(coordinator, "_poll_once", side_effect=_dark),
        patch.object(coordinator, "_close_session"),
    ):
        await coordinator.async_refresh()

    entities = [e for platform in ("media_player", "sensor") for e in hass.data[platform].entities]
    assert entities
    assert not any(entity.available for entity in entities)


async def test_a_routine_reconnect_does_not_flicker_the_tv_off(hass: HomeAssistant) -> None:
    """Close, pause, handshake: no session for a moment, but nothing failed."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    player = next(iter(hass.data["media_player"].entities))

    coordinator._session = None
    assert not coordinator.av.reads_as_off()
    assert player.state != "off"

    coordinator._handshake_failed = True  # the TV went dark under the reconnect
    assert coordinator.av.reads_as_off()


# --- network standby -----------------------------------------------------------

_SWITCH = "/sec/tv/switch/binary"
_ILLUMINANCE = HREF_AMBIENT_LIGHT
_ILLUMINANCE_ALIAS = f"/{MOCK_TV_DI}{_ILLUMINANCE}"


def _others(hass: HomeAssistant) -> list:
    return [
        s
        for s in hass.states.async_all()
        if s.domain not in ("media_player", "remote") and not s.entity_id.endswith("last_response")
    ]


async def test_a_tv_in_standby_reads_off_without_an_error(hass: HomeAssistant, caplog) -> None:
    """Between its periodic wakes from standby the TV answers its switch,
    off: shown off, its other entities unavailable, the session kept, and
    no error logged for it."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert all(s.state != "unavailable" for s in _others(hass))
    session.resources[_SWITCH] = {"value": False}
    session.reads.clear()

    with patch(
        "custom_components.localthings.coordinator.create_transport", return_value=session
    ) as connect:
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    connect.assert_not_called()
    assert _ILLUMINANCE not in session.reads
    assert coordinator._session is session
    assert _state(hass, "media_player").state == "off"
    assert _state(hass, "remote").state == "off"
    assert _others(hass)
    assert all(s.state == "unavailable" for s in _others(hass))
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    session.resources[_SWITCH] = {"value": True}
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert not coordinator._standby_cycle
    assert _state(hass, "media_player").state != "off"
    assert all(s.state != "unavailable" for s in _others(hass))


async def _setup_tv_with_illuminance(hass, entry, rep):
    session = tv_fixture.FakeTvSession()
    session.resources[_ILLUMINANCE] = rep
    session.resources[_ILLUMINANCE_ALIAS] = {"brightness.lux": 999}
    links: list[dict] = [{"href": href} for href in session.resources]
    links.append({"href": _SWITCH, "if": ["oic.if.a"]})
    identity = replace(tv_fixture._IDENTITY, raw={"/oic/res": links})
    with (
        patch.object(tv_fixture, "FakeTvSession", return_value=session),
        patch.object(tv_fixture, "_IDENTITY", identity),
        patch.object(LocalThingsCoordinator, "_run_subpolls", new_callable=AsyncMock),
    ):
        await _setup_tv(hass, entry)
        coordinator = hass.data[DOMAIN][entry.entry_id]
        if not coordinator._discovered:
            await coordinator.async_refresh()
            await hass.async_block_till_done()
    return session


def _illuminance(hass: HomeAssistant):
    (sensor,) = [
        state
        for state in hass.states.async_all("sensor")
        if state.entity_id.endswith("_illuminance")
    ]
    return sensor


def _ambient_level_registry_entry(hass: HomeAssistant, entry: MockConfigEntry):
    return next(
        (
            row
            for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
            if row.unique_id.endswith("_ambient_light_level")
        ),
        None,
    )


@pytest.mark.parametrize("level", [None, False, -1, 2.5, "2"])
async def test_tv_does_not_register_invalid_ambient_level(hass: HomeAssistant, level) -> None:
    entry = _tv_entry(hass)
    await _setup_tv_with_illuminance(hass, entry, {"brightness.lux": 72, "brightness.level": level})
    assert _ambient_level_registry_entry(hass, entry) is None
    assert _illuminance(hass).state == "72"


async def test_tv_ambient_level_is_opt_in_and_uses_the_same_get(hass: HomeAssistant) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv_with_illuminance(hass, entry, {"brightness.lux": 72})
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert _ambient_level_registry_entry(hass, entry) is None

    coordinator._session.resources[_ILLUMINANCE] = {"brightness.lux": 72, "brightness.level": 2}
    await coordinator._async_read_per_href([_ILLUMINANCE], {"timeout": 1, "budget": 1})
    await hass.async_block_till_done()
    row = _ambient_level_registry_entry(hass, entry)
    assert row is not None
    assert row.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert row.original_name == "Ambient light level"
    assert hass.states.get(row.entity_id) is None

    assert await hass.config_entries.async_unload(entry.entry_id)
    er.async_get(hass).async_update_entity(row.entity_id, disabled_by=None)
    session = await _setup_tv_with_illuminance(
        hass, entry, {"brightness.lux": 72, "brightness.level": 2}
    )
    coordinator = hass.data[DOMAIN][entry.entry_id]
    state = hass.states.get(row.entity_id)
    assert state is not None and state.state == "2"
    assert "unit_of_measurement" not in state.attributes

    session.resources[_ILLUMINANCE] = {"brightness.lux": 65}
    await coordinator._async_read_per_href([_ILLUMINANCE], {"timeout": 1, "budget": 1})
    await hass.async_block_till_done()
    state = hass.states.get(row.entity_id)
    assert state is not None and state.state == "unavailable"
    assert _illuminance(hass).state == "65"

    session.resources[_SWITCH] = {"value": False}
    for rep, lux, level in (
        ({"brightness.lux": 20, "brightness.level": 0}, "20", "0"),
        ({"brightness.level": 4}, "unavailable", "4"),
        ({"brightness.lux": 3, "brightness.level": True}, "3", "unavailable"),
        ({"brightness.lux": 5, "brightness.level": 8}, "5", "8"),
        ({"brightness.lux": 1}, "1", "unavailable"),
    ):
        session.resources[_ILLUMINANCE] = rep
        session.reads.clear()
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert session.reads == [_SWITCH, _ILLUMINANCE]
        state = hass.states.get(row.entity_id)
        assert state is not None and state.state == level
        assert _illuminance(hass).state == lux
        assert _state(hass, "media_player").state == "off"
    assert _ambient_level_registry_entry(hass, entry).unique_id == row.unique_id

    session.resources[_ILLUMINANCE] = {"brightness.lux": 7, "brightness.level": 2}
    read = session.read

    def read_with_push(path, timeout=None):
        if "/" + "/".join(path) == _ILLUMINANCE:
            coordinator._observe.apply(_ILLUMINANCE, {"brightness.level": 9}, "observe")
        return read(path, timeout)

    with patch.object(session, "read", side_effect=read_with_push):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    state = hass.states.get(row.entity_id)
    assert state is not None and state.state == "unavailable"
    assert _illuminance(hass).state == "7"
    assert coordinator.resource(_ILLUMINANCE)["brightness.level"] == 9


@pytest.mark.parametrize("silent", [False, True])
async def test_tv_illuminance_standby_and_return(hass: HomeAssistant, silent: bool) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv_with_illuminance(hass, entry, {"brightness.lux": 72})
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert _illuminance(hass).state == "72"
    entity_id = _illuminance(hass).entity_id
    if silent:
        del session.resources[_SWITCH]
    else:
        session.resources[_SWITCH] = {"value": False}
    session.resources[_ILLUMINANCE] = {"brightness.lux": 0, "brightness.level": 0}
    coordinator._announces = True
    session.reads.clear()
    with patch("custom_components.localthings.coordinator.create_transport") as connect:
        await coordinator.async_refresh()
        await coordinator.async_refresh()  # An unchanged value is a fresh read.
        await hass.async_block_till_done()
        connect.assert_not_called()
    assert session.reads == [_SWITCH, _ILLUMINANCE] * 2
    assert coordinator._session is session
    assert coordinator._failed_cycles == 2
    assert coordinator.update_interval.total_seconds() == 60
    assert _illuminance(hass).state == "0"
    assert _state(hass, "media_player").state == "off"
    assert all(s.state == "unavailable" for s in _others(hass) if s.entity_id != entity_id)
    assert not session.writes

    session.resources[_SWITCH] = {"value": True}
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert not coordinator._standby_cycle
    assert coordinator._standby_light is None
    assert coordinator.resource(_SWITCH)["if"] == ["oic.if.a"]
    assert _state(hass, "media_player").state != "off"
    assert _illuminance(hass).entity_id == entity_id
    assert all(s.state != "unavailable" for s in _others(hass))

    session.resources[_SWITCH] = {"value": False}
    session.resources[_ILLUMINANCE] = {"brightness.lux": 19.5}
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _illuminance(hass).state == "19.5"


@pytest.mark.parametrize(
    "response",
    [
        (0x45, {"brightness.level": 2}),
        *(
            (0x45, {"brightness.lux": value})
            for value in (False, None, -1, "72", float("nan"), float("inf"))
        ),
        (0x81, {"brightness.lux": 20}),
        (0x84, None),
        (0xA0, None),
        TimeoutError(),
        SessionClosedError(),
    ],
)
async def test_tv_illuminance_is_unavailable_on_a_missed_read(
    hass: HomeAssistant, response
) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv_with_illuminance(hass, entry, {"brightness.lux": 72})
    coordinator = hass.data[DOMAIN][entry.entry_id]
    session.resources[_SWITCH] = {"value": False}
    await coordinator.async_refresh()
    assert _illuminance(hass).state == "72"
    coordinator._announces = True
    session.reads.clear()
    read = session.read

    def read_with_failure(path, timeout=None):
        if "/" + "/".join(path) == _ILLUMINANCE:
            session.reads.append(_ILLUMINANCE)
            if isinstance(response, Exception):
                raise response
            return response
        return read(path, timeout)

    with patch.object(session, "read", side_effect=read_with_failure):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert session.reads == [_SWITCH, _ILLUMINANCE]
    assert _illuminance(hass).state == "unavailable"
    assert coordinator.update_interval.total_seconds() == 60
    assert _state(hass, "media_player").state == "off"

    if coordinator._session is None:
        coordinator._session = session
    session.resources[_ILLUMINANCE] = {"brightness.lux": 12}
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _illuminance(hass).state == "12"
    assert coordinator.update_interval.total_seconds() == 120


async def test_tv_illuminance_stub_does_not_enable_standby_read(hass: HomeAssistant) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv_with_illuminance(hass, entry, {"href": _ILLUMINANCE})
    coordinator = hass.data[DOMAIN][entry.entry_id]
    session.resources[_SWITCH] = {"value": False}
    session.resources[_ILLUMINANCE] = {"brightness.lux": 72}
    session.reads.clear()
    await coordinator.async_refresh()
    assert session.reads == [_SWITCH]


async def test_tv_illuminance_expires_between_polls(hass: HomeAssistant) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv_with_illuminance(hass, entry, {"brightness.lux": 72})
    coordinator = hass.data[DOMAIN][entry.entry_id]
    session.resources[_SWITCH] = {"value": False}
    with patch("custom_components.localthings.coordinator.async_call_later") as call_later:
        await coordinator.async_refresh()
        assert _illuminance(hass).state == "72"
        _, delay, expire = call_later.call_args.args
        assert delay > coordinator.update_interval.total_seconds()
        expire(None)
    assert _illuminance(hass).state == "unavailable"
    assert _state(hass, "media_player").state == "off"


async def test_tv_illuminance_reads_at_most_once_across_reconnect(hass: HomeAssistant) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv_with_illuminance(hass, entry, {"brightness.lux": 72})
    coordinator = hass.data[DOMAIN][entry.entry_id]
    del session.resources[_SWITCH]
    del session.resources[_ILLUMINANCE]
    session.reads.clear()

    def reconnect() -> None:
        session.resources[_SWITCH] = {"value": False}
        session.resources[_ILLUMINANCE] = {"brightness.lux": 80}
        coordinator._session = session

    with (
        patch.object(coordinator, "_connect_session", side_effect=reconnect) as connect,
        patch.object(coordinator, "_RECONNECT_PAUSE_S", 0),
    ):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    connect.assert_called_once()
    assert session.reads == [_SWITCH, _ILLUMINANCE, _SWITCH]
    assert _illuminance(hass).state == "unavailable"


async def test_tv_illuminance_does_not_hide_authentication_failure(hass: HomeAssistant) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv_with_illuminance(hass, entry, {"brightness.lux": 72})
    coordinator = hass.data[DOMAIN][entry.entry_id]
    session.resources[_SWITCH] = {"value": False}
    await coordinator.async_refresh()
    assert _illuminance(hass).state == "72"

    with patch.object(session, "read", side_effect=AuthRejected("test")) as read:
        await coordinator.async_refresh()
    read.assert_called_once()
    assert isinstance(coordinator.last_exception, ConfigEntryAuthFailed)
    assert _illuminance(hass).state == "unavailable"
    assert coordinator._session is None


@pytest.mark.parametrize("closed", [False, True], ids=["newer-observe", "session-dropped"])
async def test_tv_illuminance_discarded_poll_does_not_refresh(
    hass: HomeAssistant, closed: bool
) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv_with_illuminance(hass, entry, {"brightness.lux": 72})
    coordinator = hass.data[DOMAIN][entry.entry_id]
    session.resources[_SWITCH] = {"value": False}
    session.resources[_ILLUMINANCE] = {"brightness.lux": 15}
    read = session.read

    def read_with_race(path, timeout=None):
        if "/" + "/".join(path) == _ILLUMINANCE:
            if closed:
                coordinator._close_session()
            else:
                coordinator._observe.apply(_ILLUMINANCE, {"brightness.lux": 90}, "observe")
        return read(path, timeout)

    with patch.object(session, "read", side_effect=read_with_race):
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert coordinator.resource(_ILLUMINANCE)["brightness.lux"] == (72 if closed else 90)
    assert _illuminance(hass).state == "unavailable"


async def test_tv_illuminance_is_not_fresh_from_offline_snapshot(hass: HomeAssistant) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv_with_illuminance(hass, entry, {"brightness.lux": 72})
    coordinator = hass.data[DOMAIN][entry.entry_id]
    identity = coordinator._identity
    session.resources[_SWITCH] = {"value": False}
    await coordinator.async_refresh()
    assert _illuminance(hass).state == "72"
    await _restart_while_off(hass, entry)
    assert _illuminance(hass).state == "unavailable"

    coordinator = hass.data[DOMAIN][entry.entry_id]
    session.reads.clear()
    with (
        patch("custom_components.localthings.coordinator.create_transport", return_value=session),
        patch("custom_components.localthings.coordinator.read_identity", return_value=identity),
    ):
        await coordinator.async_refresh()
        assert _ILLUMINANCE not in session.reads
        assert _illuminance(hass).state == "unavailable"
        session.resources[_SWITCH] = {"value": True}
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert _state(hass, "media_player").state != "off"
        assert _ILLUMINANCE not in session.reads
        await coordinator.async_refresh()
        await hass.async_block_till_done()
    assert _illuminance(hass).state == "72"


@pytest.mark.parametrize(
    ("error", "traced"),
    [
        (TimeoutError("timed out"), False),
        (ConnectionError("refused"), False),
        (DeviceSilent("no answer"), False),
        (BoardInStandby("reads off"), False),
        (KeyError("bug"), True),
    ],
    ids=["timeout", "refused", "silent", "standby", "unexpected"],
)
async def test_a_tv_going_dark_logs_no_traceback(
    hass: HomeAssistant, caplog, error: Exception, traced: bool
) -> None:
    """Off, asleep or refusing is routine and logs one line per cycle; only an
    unexpected error carries its traceback, even at debug."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    with caplog.at_level(logging.DEBUG):
        for _ in range(2):
            coordinator._device_unreachable("device unreachable", error)

    assert any(r.exc_info for r in caplog.records) is traced


@pytest.mark.parametrize(
    ("switch", "reconnects"), [(False, False), (True, True)], ids=["read-off", "read-on"]
)
async def test_a_tv_gone_silent_after_reading_off_is_not_reconnected(
    hass: HomeAssistant, switch: bool, reconnects: bool
) -> None:
    """Standby ends in dark: a switch that last read off means the silence is
    the TV, not the session, so no reconnect that could only time out. A
    switch last read on keeps the routine reconnect."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    # The session too: a background read still in flight from setup would
    # otherwise put the session's own switch value back in the cache.
    session.resources[_SWITCH] = {"value": switch}
    coordinator._observe.apply(_SWITCH, {"value": switch}, source="poll")

    with (
        patch.object(session, "read", side_effect=TimeoutError("timed out")),
        patch(
            "custom_components.localthings.coordinator.create_transport", return_value=session
        ) as connect,
        patch.object(coordinator, "_RECONNECT_PAUSE_S", 0),
        patch.object(coordinator, "_poll_once", wraps=coordinator._poll_once) as poll,
    ):
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert connect.called is reconnects
    assert poll.call_count == (2 if reconnects else 1)
    assert coordinator._failed_cycles == 1
    assert _state(hass, "media_player").state == "off"


async def _in_standby(hass: HomeAssistant):
    """A woken-in-standby TV: its switch reads off on a session kept open."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator.av._WAKE_REFRESH_S = 0.0
    session.resources[_SWITCH] = {"value": False}
    await coordinator.async_refresh()
    assert coordinator._standby_cycle
    assert coordinator._session is session
    return coordinator, session


async def _turn_on(hass: HomeAssistant, coordinator) -> None:
    await hass.services.async_call(
        "media_player", "turn_on", {"entity_id": _state(hass, "media_player").entity_id}
    )
    await hass.async_block_till_done()
    async with asyncio.timeout(5):
        await coordinator.av._wake_task


async def test_a_tv_awake_in_standby_is_switched_on_over_ocf(
    hass: HomeAssistant, packets, caplog
) -> None:
    """The magic packet does nothing to a TV awake in network standby; the
    switch write on the session that read it does, and that session is kept."""
    coordinator, session = await _in_standby(hass)

    with (
        patch(
            "custom_components.localthings.coordinator.create_transport", return_value=session
        ) as connect,
        caplog.at_level(logging.INFO),
    ):
        await _turn_on(hass, coordinator)

    assert len(packets) == 1
    assert session.writes == [_POWER]
    connect.assert_not_called()
    assert coordinator._failed_cycles == 0
    assert _state(hass, "media_player").state != "off"
    assert "TV answered after Wake-on-LAN" in caplog.text


@pytest.mark.parametrize(
    ("first", "writes"),
    [((0x80, None), 1), ((None, TimeoutError("timed out")), 2)],
    ids=["refused", "lost"],
)
async def test_a_switch_on_is_sent_again_only_when_unanswered(
    hass: HomeAssistant, packets, first, writes: int
) -> None:
    """An unanswered write is sent again on the next look; a refused one is
    not repeated in the same standby wake."""
    coordinator, session = await _in_standby(hass)
    code, error = first
    real_write = session.write
    real_refresh = coordinator.async_refresh
    calls: list[float | None] = []
    looks = 0

    def _write(path, body, timeout=None):
        calls.append(timeout)
        if len(calls) == 1:
            if error is not None:
                raise error
            return code, None
        return real_write(path, body, timeout)

    async def _look() -> None:
        nonlocal looks
        looks += 1
        if looks == 4:  # turned on some other way, so the loop ends
            session.resources[_SWITCH] = {"value": True}
        await real_refresh()

    with (
        patch.object(session, "write", _write),
        patch.object(coordinator, "async_refresh", _look),
    ):
        await _turn_on(hass, coordinator)

    assert len(calls) == writes
    assert calls[0] == coordinator.av._STANDBY_WRITE_TIMEOUT_S
    assert coordinator._failed_cycles == 0
    assert len(packets) == 1


async def test_a_tv_back_in_standby_before_the_write_gets_the_packet_again(
    hass: HomeAssistant, packets
) -> None:
    """A packet sent while the TV was awake in standby was ignored: once the
    TV has gone dark it is sent again, and once only."""
    coordinator, session = await _in_standby(hass)
    real_read = session.read
    dark = False

    real_refresh = coordinator.async_refresh
    dark_looks = 0

    async def _look() -> None:
        nonlocal dark, dark_looks
        if dark and len(packets) >= 2:
            # Still dark for two more looks after the packet, then up.
            dark_looks += 1
            if dark_looks > 2:
                dark = False
                session.resources[_SWITCH] = {"value": True}
        await real_refresh()

    def _read(path, timeout=None):
        if dark:
            raise TimeoutError("timed out")
        return real_read(path, timeout)

    def _write(path, body, timeout=None):
        nonlocal dark
        dark = True
        raise TimeoutError("timed out")

    with (
        patch.object(session, "read", _read),
        patch.object(session, "write", _write),
        patch.object(coordinator, "async_refresh", _look),
        patch("custom_components.localthings.coordinator.create_transport", return_value=session),
    ):
        await _turn_on(hass, coordinator)

    assert len(packets) == 2
    assert packets[0] == packets[1]
    assert coordinator._failed_cycles == 0


async def test_an_accepted_switch_on_is_looked_at_without_a_pause(
    hass: HomeAssistant, packets
) -> None:
    """The TV is coming on: the next look follows the write at once."""
    coordinator, _session = await _in_standby(hass)
    coordinator.av._WAKE_REFRESH_S = 30.0

    async with asyncio.timeout(5):
        await _turn_on(hass, coordinator)

    assert coordinator._failed_cycles == 0


async def test_each_standby_wake_gets_its_own_switch_on(hass: HomeAssistant, packets) -> None:
    """A write refused in one standby wake is tried again in the next one,
    after the TV has gone dark in between."""
    coordinator, session = await _in_standby(hass)
    real_read = session.read
    real_write = session.write
    real_refresh = coordinator.async_refresh
    writes: list[int] = []
    looks = 0
    dark = False

    def _read(path, timeout=None):
        if dark:
            raise TimeoutError("timed out")
        return real_read(path, timeout)

    def _write(path, body, timeout=None):
        writes.append(looks)
        if len(writes) == 1:
            return 0x80, None
        return real_write(path, body, timeout)

    async def _look() -> None:
        nonlocal looks, dark
        looks += 1
        dark = looks == 2
        await real_refresh()

    with (
        patch.object(session, "read", _read),
        patch.object(session, "write", _write),
        patch.object(coordinator, "async_refresh", _look),
        patch("custom_components.localthings.coordinator.create_transport", return_value=session),
    ):
        await _turn_on(hass, coordinator)

    assert writes == [1, 3]
    assert len(packets) == 2
    assert coordinator._failed_cycles == 0


async def test_a_standby_answer_after_a_reconnect_keeps_its_session(
    hass: HomeAssistant,
) -> None:
    """A poll that fails, reconnects and then reads standby is a standby
    cycle like any other: the session that read it stays for the switch write."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    session = await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    session.resources[_SWITCH] = {"value": False}
    real_poll = coordinator._poll_once
    polls = 0

    def _poll():
        nonlocal polls
        polls += 1
        if polls == 1:
            raise TimeoutError("timed out")
        return real_poll()

    with (
        patch.object(coordinator, "_poll_once", _poll),
        patch.object(coordinator, "_RECONNECT_PAUSE_S", 0),
        patch("custom_components.localthings.coordinator.create_transport", return_value=session),
    ):
        await coordinator.async_refresh()

    assert polls == 2
    assert coordinator._standby_cycle
    assert coordinator._session is session
    assert coordinator._failed_cycles == 1


async def test_the_connection_sensor_of_a_dark_tv_is_unavailable(hass: HomeAssistant) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    sensor = LocalThingsConnectionModeSensor(coordinator)  # disabled by default
    assert sensor.available

    coordinator._device_unreachable("device unreachable", TimeoutError("timed out"))

    assert coordinator.last_update_success
    assert not sensor.available


@pytest.mark.parametrize(("standby", "closed"), [(True, False), (False, True)])
async def test_a_wake_keeps_only_a_session_that_just_read_standby(
    hass: HomeAssistant, packets, standby: bool, closed: bool
) -> None:
    """The follow-up drops a stale session but not one the TV answers in
    standby, which the switch write needs."""
    coordinator, session = await _in_standby(hass)
    coordinator._standby_cycle = standby
    seen: list[object] = []

    async def _look() -> None:
        seen.append(coordinator._session)
        coordinator._session = session
        coordinator._failed_cycles = 0

    with patch.object(coordinator, "async_refresh", _look):
        await _turn_on(hass, coordinator)

    assert seen == [None if closed else session]


async def test_a_registry_mac_added_later_is_seen(hass: HomeAssistant) -> None:
    """The registry lookup is cached until the device registry changes."""
    entry = _tv_entry(hass)
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert not coordinator.av.wakeable()

    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, coordinator.device_key)},
        connections={(dr.CONNECTION_NETWORK_MAC, TV_MAC)},
    )
    await hass.async_block_till_done()

    assert coordinator.av.wakeable()


# --- every MAC the board reports, and the projector (#1054) -------------------

WIRED_MAC = "02:00:00:00:00:02"


def test_send_covers_each_mac_once_per_round(monkeypatch) -> None:
    sent: list[tuple[bytes, tuple[str, int]]] = []

    class _Socket:
        def __init__(self, *args) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            pass

        def setsockopt(self, *args) -> None:
            pass

        def sendto(self, payload, address) -> None:
            sent.append((payload, address))

    monkeypatch.setattr(wol.socket, "socket", _Socket)

    count = wol.send_magic_packet(
        [TV_MAC, WIRED_MAC, TV_MAC], ["255.255.255.255"], packets=2, sleep=lambda _s: None
    )

    assert count == 4
    assert [payload for payload, _a in sent] == [
        wol.magic_packet(TV_MAC),
        wol.magic_packet(WIRED_MAC),
    ] * 2


async def test_the_board_s_wired_and_wifi_macs_are_woken_too(
    hass: HomeAssistant, packets, no_follow
) -> None:
    """A wired set can be stored under its Wi-Fi MAC (#1054), so the packet
    also goes to both MACs /sec/tv/deviceinfo reports, each once."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)
    resource = coordinator.resource
    info = {
        "x.com.samsung.tv.wifimac": TV_MAC.upper().replace(":", "-"),
        "x.com.samsung.tv.ethmac": WIRED_MAC,
        "x.com.samsung.tv.p2pmac": "02:00:00:00:00:03",
    }

    def _resource(href: str) -> dict:
        return info if href == "/sec/tv/deviceinfo" else resource(href)

    with patch.object(coordinator, "resource", _resource):
        await coordinator.av.async_power_on(_media_bound(coordinator))

    assert packets == [([TV_MAC, WIRED_MAC], ["255.255.255.255"])]


async def test_after_a_restart_with_the_tv_off_the_snapshot_macs_are_woken(
    hass: HomeAssistant, packets, no_follow, hass_storage
) -> None:
    """The entry holds a wired TV's Wi-Fi MAC and nothing live names the
    other one, so it comes from the discovery snapshot (#1202)."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    stored = hass_storage[snapshot_store(hass, entry).key]["data"]["resources"]
    stored["/sec/tv/deviceinfo"] = {
        "x.com.samsung.tv.wifimac": TV_MAC,
        "x.com.samsung.tv.ethmac": WIRED_MAC,
    }

    with patch(
        "custom_components.localthings.coordinator.create_transport",
        side_effect=OSError("off"),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        assert not coordinator.resource("/sec/tv/deviceinfo")

        await coordinator.av.async_power_on(_media_bound(coordinator))

    assert packets == [([TV_MAC, WIRED_MAC], ["255.255.255.255"])]


async def test_unusable_board_macs_are_skipped(hass: HomeAssistant, packets, no_follow) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)
    resource = coordinator.resource
    info = {
        "x.com.samsung.tv.wifimac": "**REDACTED**",
        "x.com.samsung.tv.ethmac": "00:00:00:00:00:00",
    }

    def _resource(href: str) -> dict:
        return info if href == "/sec/tv/deviceinfo" else resource(href)

    with patch.object(coordinator, "resource", _resource):
        await coordinator.av.async_power_on(_media_bound(coordinator))

    assert packets == [([TV_MAC], ["255.255.255.255"])]


def test_the_arp_table_gives_the_mac_behind_a_host(tmp_path, monkeypatch) -> None:
    table = tmp_path / "arp"
    table.write_text(
        "IP address       HW type     Flags       HW address            Mask     Device\n"
        "192.0.2.1        0x1         0x2         02:00:00:00:00:99     *        eth0\n"
        "192.0.2.103      0x1         0x0         00:00:00:00:00:00     *        wlan0\n"
        "192.0.2.103      0x1         0x2         02:00:00:00:00:04     *        eth0\n"
    )
    monkeypatch.setattr(wol, "_ARP_TABLE", table)
    assert wol.neighbor_mac("192.0.2.103") == "02:00:00:00:00:04"
    assert wol.neighbor_mac("192.0.2.10") is None

    monkeypatch.setattr(wol, "_ARP_TABLE", tmp_path / "missing")
    assert wol.neighbor_mac("192.0.2.103") is None


async def test_the_mac_behind_the_host_is_learned_and_woken(
    hass: HomeAssistant, packets, no_follow
) -> None:
    """#1248: a dual-Wi-Fi TV reports only the radio that doesn't wake it."""
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    with patch.object(wol, "neighbor_mac", return_value=HOST_MAC):
        await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    # A new entry's family is known only after its first poll.
    await coordinator.async_refresh()
    assert entry.data[CONF_HOST_MAC] == HOST_MAC

    _switch_off(coordinator)
    await coordinator.av.async_power_on(_media_bound(coordinator))

    assert packets == [([TV_MAC, HOST_MAC], ["255.255.255.255"])]


async def _enter_wake_mac(hass: HomeAssistant, entry, user_input: dict) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "wake_mac"}
    )
    return dict(await hass.config_entries.options.async_configure(result["flow_id"], user_input))


async def test_a_mac_the_user_set_is_the_only_one_woken(
    hass: HomeAssistant, packets, no_follow
) -> None:
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC, CONF_HOST_MAC: HOST_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)

    result = await _enter_wake_mac(hass, entry, {CONF_WAKE_MAC: "02:00"})
    assert result["errors"] == {CONF_WAKE_MAC: "invalid_mac"}
    assert CONF_WAKE_MAC not in entry.options

    await _enter_wake_mac(hass, entry, {CONF_WAKE_MAC: " 02-00-00-00-00-05 "})
    assert entry.options[CONF_WAKE_MAC] == "02:00:00:00:00:05"
    await coordinator.av.async_power_on(_media_bound(coordinator))
    assert packets.pop() == (["02:00:00:00:00:05"], ["255.255.255.255"])
    # The same address again waits for the wake in progress; another replaces it.
    await coordinator.av.async_power_on(_media_bound(coordinator))
    assert packets == []

    await _enter_wake_mac(hass, entry, {})
    assert CONF_WAKE_MAC not in entry.options
    await coordinator.av.async_power_on(_media_bound(coordinator))
    assert packets.pop() == ([TV_MAC, HOST_MAC], ["255.255.255.255"])


async def test_the_learned_mac_wakes_a_tv_that_reports_none(
    hass: HomeAssistant, packets, no_follow
) -> None:
    entry = _tv_entry(hass, **{CONF_HOST_MAC: HOST_MAC})
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _switch_off(coordinator)

    await coordinator.av.async_power_on(_media_bound(coordinator))

    assert packets == [([HOST_MAC], ["255.255.255.255"])]


async def test_a_mac_the_user_set_wakes_a_tv_that_reports_none(hass: HomeAssistant) -> None:
    entry = _tv_entry(hass)
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert not coordinator.av.wakeable()

    hass.config_entries.async_update_entry(entry, options={CONF_WAKE_MAC: HOST_MAC})

    assert coordinator.av.wakeable()


async def _setup_display(hass: HomeAssistant, fixture_name: str, model: str, **extra):
    entry = _tv_entry(hass, model=model, **extra)
    fixture = load_fixture(fixture_name)
    session = FakeSoundbarSession()
    session.resources = fixture.resources
    identity = DeviceIdentity(
        manufacturer="Samsung Electronics",
        model=model,
        name=model,
        serial=None,
        device_id=MOCK_TV_DI,
        device_types=fixture.device_types,
        raw={"/oic/res": [{"href": href} for href in session.resources]},
    )
    with (
        patch(
            "custom_components.localthings.coordinator.create_transport",
            return_value=session,
        ),
        patch(
            "custom_components.localthings.coordinator.read_identity",
            return_value=identity,
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][entry.entry_id]
    # One still running would undo the readings these tests push.
    task, coordinator._subpoll_task = coordinator._subpoll_task, None
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return coordinator, session


async def _setup_projector(hass: HomeAssistant, **extra):
    coordinator, session = await _setup_display(
        hass, "projector_sp_lsp9tfax_standby", "SP-LSP9TFAX", **extra
    )
    assert coordinator.device_type_name == "projector"
    return coordinator, session


async def test_a_monitor_can_wake_after_a_restart_while_off(hass: HomeAssistant, packets) -> None:
    coordinator, session = await _setup_display(
        hass, "monitor_ls32am702", "LS32AM702", **{CONF_MAC: TV_MAC}
    )
    identity = coordinator._identity
    entry = coordinator._entry
    await _restart_while_off(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]

    player = _state(hass, "media_player")
    assert player.state == "off"
    assert player.attributes["supported_features"] & MediaPlayerEntityFeature.TURN_ON
    assert _state(hass, "remote").state == "off"
    with (
        patch("custom_components.localthings.coordinator.create_transport", return_value=session),
        patch("custom_components.localthings.coordinator.read_identity", return_value=identity),
    ):
        await _turn_on(hass, coordinator)
    assert packets == [([TV_MAC], ["255.255.255.255"])]
    assert _state(hass, "media_player").state == "on"


@pytest.mark.parametrize(
    ("live_power", "writable", "expect_write"),
    [(False, True, True), (True, True, False), (False, False, False)],
)
async def test_monitor_switch_write_requires_a_fresh_writable_off_reading(
    hass: HomeAssistant, packets, live_power: bool, writable: bool, expect_write: bool
) -> None:
    coordinator, session = await _setup_display(hass, "monitor_ls32am702", "LS32AM702")
    player = next(iter(hass.data["media_player"].entities))
    assert player.supported_features & MediaPlayerEntityFeature.TURN_OFF
    assert not player.supported_features & MediaPlayerEntityFeature.TURN_ON

    await _enter_wake_mac(hass, coordinator._entry, {CONF_WAKE_MAC: HOST_MAC})
    assert player.supported_features & MediaPlayerEntityFeature.TURN_ON
    _push(coordinator, _SWITCH, {"value": False})
    session.resources[_SWITCH]["value"] = live_power
    if not writable:
        session.resources[_SWITCH]["if"] = ["oic.if.baseline"]
    session.reads.clear()
    await _turn_on(hass, coordinator)

    assert packets == [([HOST_MAC], ["255.255.255.255"])]
    assert coordinator._session is session
    assert _SWITCH in session.reads
    assert session.writes == ([_POWER] if expect_write else [])
    assert player.state == ("on" if live_power or expect_write else "off")
    assert coordinator._awake_href() is None


async def test_a_monitor_that_went_silent_does_not_wait_out_the_reconnect_pause(
    hass: HomeAssistant, packets, monkeypatch
) -> None:
    coordinator, session = await _setup_display(
        hass, "monitor_ls32am702", "LS32AM702", **{CONF_MAC: TV_MAC}
    )
    _push(coordinator, _SWITCH, {"value": False})
    monkeypatch.setattr(coordinator.av, "_WAKE_REFRESH_S", 0)
    monkeypatch.setattr(coordinator, "_RECONNECT_PAUSE_S", 60)
    stale = FakeSoundbarSession()
    coordinator._session = stale
    with (
        patch.object(stale, "read", side_effect=TimeoutError),
        patch("custom_components.localthings.coordinator.create_transport", return_value=session),
    ):
        await _turn_on(hass, coordinator)

    assert coordinator._session is session
    assert _state(hass, "media_player").state == "on"
    assert _POWER not in session.writes


async def test_a_silent_monitor_retries_until_it_answers_without_a_switch_write(
    hass: HomeAssistant, packets, monkeypatch
) -> None:
    coordinator, session = await _setup_display(
        hass, "monitor_ls32am702", "LS32AM702", **{CONF_MAC: TV_MAC}
    )
    _switch_off(coordinator)
    _push(coordinator, "/sec/tv/onsupport", {"x.com.samsung.tv.onsupport": False})
    _push(coordinator, "/sec/tv/deviceinfo", {"x.com.samsung.tv.onsupport": False})
    monkeypatch.setattr(coordinator.av, "_WAKE_REFRESH_S", 0)
    player = _state(hass, "media_player")
    assert player.state == "off"
    assert player.attributes["supported_features"] & MediaPlayerEntityFeature.TURN_ON
    with (
        patch(
            "custom_components.localthings.coordinator.create_transport",
            side_effect=[_DarkTransport(), session],
        ) as create,
        patch.object(coordinator, "_rediscover_port", return_value=None),
    ):
        await _turn_on(hass, coordinator)

    assert create.call_count == 2
    assert all(
        call.kwargs["handshake_timeout"] == coordinator.av.coming_on.QUICK_HANDSHAKE_S
        for call in create.call_args_list
    )
    assert packets == [([TV_MAC], ["255.255.255.255"])]
    assert _POWER not in session.writes
    assert _state(hass, "media_player").state == "on"


async def test_a_projector_in_standby_is_woken_by_wake_on_lan(
    hass: HomeAssistant, packets, no_follow
) -> None:
    """It answers in standby with its switch off; the packet, not a switch
    write, turns it on (#1054)."""
    _, session = await _setup_projector(hass, **{CONF_MAC: TV_MAC})
    player = _state(hass, "media_player")
    assert player.state == "off"
    assert player.attributes["supported_features"] & MediaPlayerEntityFeature.TURN_ON

    await hass.services.async_call(
        "media_player", "turn_on", {"entity_id": player.entity_id}, blocking=True
    )

    assert packets == [([TV_MAC], ["255.255.255.255"])]
    assert _POWER not in session.writes


async def test_a_projector_with_no_mac_offers_no_turn_on(hass: HomeAssistant) -> None:
    await _setup_projector(hass)

    features = _state(hass, "media_player").attributes["supported_features"]
    assert not features & MediaPlayerEntityFeature.TURN_ON


async def test_a_woken_projector_keeps_its_session_and_polls_on(
    hass: HomeAssistant, packets
) -> None:
    """It stays reachable in standby, so no follow-up closes its session or
    starves the sub-poll that reads its switch (#1054)."""
    coordinator, session = await _setup_projector(hass, **{CONF_MAC: TV_MAC})
    live = coordinator._session
    player = _state(hass, "media_player")

    await hass.services.async_call(
        "media_player", "turn_on", {"entity_id": player.entity_id}, blocking=True
    )

    assert packets == [([TV_MAC], ["255.255.255.255"])]
    assert coordinator.av._wake_task is None
    assert coordinator._session is live

    session.resources["/sec/tv/switch/binary"]["value"] = True
    session.reads.clear()
    await coordinator.async_refresh()
    task = coordinator._subpoll_task
    assert task is not None
    async with asyncio.timeout(5):
        await task
    await hass.async_block_till_done()
    assert "/sec/tv/switch/binary" in session.reads
    assert _state(hass, "media_player").state != "off"


@pytest.fixture
async def loaded_off(hass: HomeAssistant):
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _load_while_off(hass, entry)
    return hass.data[DOMAIN][entry.entry_id]


async def _asked_twice(coordinator, elapsed: float) -> tuple[list, float]:
    """Two turn-ons `elapsed` seconds apart, the TV silent throughout."""
    sent = []
    macs = [TV_MAC]
    with (
        patch.object(wol, "send_magic_packet", side_effect=lambda *a: sent.append(a) or 1),
        patch.object(wol, "async_targets", AsyncMock(return_value=["255.255.255.255"])),
        patch.object(coordinator, "async_refresh", AsyncMock()),
        patch.object(coordinator.av, "_WAKE_REFRESH_S", 0.01),
    ):
        await coordinator.av._async_wake_on_lan(macs)
        task = coordinator.av._wake_task
        coordinator.av._woken_at = first = time.monotonic() - elapsed
        await coordinator.av._async_wake_on_lan(macs)
        await asyncio.sleep(0.05)
        assert coordinator.av._wake_task is task
        assert not task.done()
        task.cancel()
    return sent, coordinator.av._woken_at - first


async def test_a_turn_on_asked_again_sends_another_packet(loaded_off) -> None:
    sent, extended = await _asked_twice(loaded_off, 15)

    assert len(sent) == 2
    assert extended == pytest.approx(15, abs=1)


async def test_turn_ons_asked_together_share_one_packet(loaded_off) -> None:
    sent, extended = await _asked_twice(loaded_off, 1)

    assert len(sent) == 1
    assert extended == 0
