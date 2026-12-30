"""A TV back from off shows on from its switch read; its full read follows."""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from datetime import timedelta
from itertools import pairwise
from unittest.mock import AsyncMock, Mock, patch

from homeassistant.core import HomeAssistant

from custom_components.localthings import probing, wol
from custom_components.localthings.const import DOMAIN, SUMMARY_INTERVAL_S
from custom_components.localthings.registry.by_type import _REGISTRY_BY_KEY
from custom_components.localthings.transport import AuthRejected, DtlsTransport, create_transport
from tests.localthings.test_tv_announce import _entry
from tests.localthings.test_tv_media_player_tu7172 import _IDENTITY, ENTRY_DATA, _setup_tv

SWITCH = "/sec/tv/switch/binary"


@contextmanager
def _transport(session):
    with (
        patch(
            "custom_components.localthings.coordinator.create_transport", return_value=session
        ) as create,
        patch("custom_components.localthings.coordinator.read_identity", return_value=_IDENTITY),
    ):
        yield create


def _handshake_timeouts(create) -> list:
    return [call.kwargs["handshake_timeout"] for call in create.call_args_list]


async def _dark(coordinator, session, monkeypatch, cycles: int = 2) -> None:
    """Cycles that find the TV gone, as when it is off."""

    def dark():
        raise RuntimeError("session is closed")

    poll_once = coordinator._poll_once
    with _transport(session):
        monkeypatch.setattr(coordinator, "_poll_once", dark)
        for _ in range(cycles):
            await coordinator.async_refresh()
        monkeypatch.setattr(coordinator, "_poll_once", poll_once)
    coordinator._session = session


async def _back_from_off(hass: HomeAssistant, monkeypatch):
    """A TV after a dark spell, answering again."""
    entry = _entry(hass)
    session = await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    await _dark(coordinator, session, monkeypatch)
    session.reads.clear()
    return coordinator, session


def _full(coordinator) -> set[str]:
    """What a full read covers: the hot and warm hrefs have their own sub-polls."""
    return (
        {bound.href for bound in coordinator.bound}
        - set(coordinator._hot_hrefs)
        - set(coordinator._warm_hrefs)
        - {SWITCH}
    )


def _player_state(hass: HomeAssistant) -> str:
    state = hass.states.get(hass.states.async_all("media_player")[0].entity_id)
    assert state is not None
    return state.state


async def test_a_tv_back_from_off_shows_on_from_its_switch_read(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    assert _player_state(hass) == "off"

    await coordinator.async_refresh()

    assert session.reads == [SWITCH]
    assert _player_state(hass) not in ("off", "unavailable")
    assert coordinator.update_interval == timedelta(
        seconds=coordinator.av.coming_on.FULL_READ_SOON_S
    )


async def test_its_full_read_follows_in_the_next_cycle(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    await coordinator.async_refresh()
    session.reads.clear()

    await coordinator.async_refresh()

    assert session.reads[0] == SWITCH
    assert _full(coordinator) <= set(session.reads)
    assert coordinator.update_interval == timedelta(seconds=SUMMARY_INTERVAL_S)

    session.reads.clear()
    await coordinator.async_refresh()

    assert session.reads == [SWITCH]


async def test_a_failed_full_read_is_run_again(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    await coordinator.async_refresh()
    await _dark(coordinator, session, monkeypatch, cycles=1)
    await coordinator.async_refresh()
    session.reads.clear()

    await coordinator.async_refresh()

    assert _full(coordinator) <= set(session.reads)


async def test_the_summary_interval_returns_after_a_failed_full_read(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    await coordinator.async_refresh()
    await _dark(coordinator, session, monkeypatch, cycles=1)
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(
        seconds=coordinator.av.coming_on.FULL_READ_SOON_S
    )

    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=SUMMARY_INTERVAL_S)


async def test_an_interval_set_elsewhere_is_left_alone(hass: HomeAssistant, monkeypatch) -> None:
    """Only the fast interval the turn-on set is undone."""
    coordinator, _session = await _back_from_off(hass, monkeypatch)
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    other = timedelta(seconds=coordinator.av.coming_on.FULL_READ_SOON_S)
    coordinator.update_interval = other

    await coordinator.async_refresh()

    assert coordinator.update_interval == other


async def test_a_tv_back_in_standby_is_not_shown_on(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    session.resources[SWITCH] = {"value": False}

    await coordinator.async_refresh()

    assert session.reads == [SWITCH]
    assert not coordinator.av.coming_on.full_read_due
    assert _player_state(hass) == "off"


def test_only_the_tv_family_has_an_awake_href() -> None:
    """Other families have none, so they are read in full when back from off."""
    families = {
        name: registry.awake_href
        for name, registry in _REGISTRY_BY_KEY.items()
        if registry.awake_href
    }
    assert families == {"tv": SWITCH}


async def test_a_wake_makes_the_handshakes_short(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    player = hass.states.async_all("media_player")[0].entity_id

    with (
        _transport(session) as create,
        patch.object(wol, "send_magic_packet", return_value=1),
        patch.object(wol, "async_targets", AsyncMock(return_value=["255.255.255.255"])),
    ):
        await hass.services.async_call(
            "media_player", "turn_on", {"entity_id": player}, blocking=True
        )
        async with asyncio.timeout(5):
            await coordinator.av._wake_task

    assert _handshake_timeouts(create) == [coordinator.av.coming_on.QUICK_HANDSHAKE_S]


async def test_an_announcement_makes_the_handshakes_short(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    coordinator._session = None

    with _transport(session) as create:
        coordinator.async_device_announced()
        async with asyncio.timeout(5):
            await coordinator._announce_task

    assert _handshake_timeouts(create) == [coordinator.av.coming_on.QUICK_HANDSHAKE_S]
    left = coordinator.av.coming_on._quick_until - time.monotonic()
    assert coordinator.av.coming_on.WINDOW_S - 5 < left <= coordinator.av.coming_on.WINDOW_S


async def test_other_handshakes_keep_the_library_timeout(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    coordinator.av.coming_on.expect_on()
    coordinator.av.coming_on._quick_until = time.monotonic() - 0.01
    coordinator._session = None

    with _transport(session) as create:
        await coordinator.async_refresh()

    assert _handshake_timeouts(create) == [None]


async def test_only_a_tv_gets_short_handshakes(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, _session = await _back_from_off(hass, monkeypatch)
    coordinator.device_type_name = "soundbar"

    coordinator.av.coming_on.expect_on()

    assert coordinator.av.coming_on._quick_until == 0.0


def test_an_entry_transport_takes_the_handshake_timeout() -> None:
    transport = create_transport(ENTRY_DATA, handshake_timeout=5.0)

    assert isinstance(transport, DtlsTransport)
    assert transport._handshake_timeout == 5.0


async def test_an_announcement_from_a_tv_that_answers_opens_no_window(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, _session = await _back_from_off(hass, monkeypatch)
    await coordinator.async_refresh()
    assert not coordinator._failed_cycles

    coordinator.async_device_announced()

    assert coordinator.av.coming_on._quick_until == 0.0


def _dark_for(coordinator, monkeypatch, n: int) -> list[int]:
    """The first `n` polls find nothing; returns the poll counter."""
    polls = [0]
    poll_once = coordinator._poll_once

    def poll():
        polls[0] += 1
        if polls[0] <= n:
            raise RuntimeError("session is closed")
        return poll_once()

    monkeypatch.setattr(coordinator, "_poll_once", poll)
    monkeypatch.setattr(coordinator.av.coming_on, "LOOK_AGAIN_S", 0.01)
    return polls


async def _announce(coordinator, session) -> None:
    with _transport(session):
        coordinator.async_device_announced()
        async with asyncio.timeout(5):
            await coordinator._announce_task


async def test_an_announced_look_is_repeated_until_the_tv_answers(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    polls = _dark_for(coordinator, monkeypatch, 2)

    await _announce(coordinator, session)

    assert polls[0] == 3
    assert not coordinator._failed_cycles


async def test_an_announced_look_is_repeated_a_bounded_number_of_times(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    polls = _dark_for(coordinator, monkeypatch, 10_000)

    await _announce(coordinator, session)

    assert polls[0] == coordinator.av.coming_on.LOOKS
    assert coordinator._failed_cycles


async def test_an_announced_look_stops_at_standby(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    session.resources[SWITCH] = {"value": False}
    polls = _dark_for(coordinator, monkeypatch, 0)

    await _announce(coordinator, session)

    assert polls[0] == 1
    assert coordinator._standby_cycle


async def test_an_announced_look_stops_when_the_window_closes(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    monkeypatch.setattr(coordinator.av.coming_on, "WINDOW_S", 0.2)
    polls = _dark_for(coordinator, monkeypatch, 10_000)

    await _announce(coordinator, session)

    assert 2 <= polls[0] < 10_000
    assert coordinator._failed_cycles


async def test_an_announced_look_leaves_repeats_to_a_running_wake(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    polls = _dark_for(coordinator, monkeypatch, 2)
    wake = asyncio.get_running_loop().create_future()
    coordinator.av._wake_task = wake

    await _announce(coordinator, session)
    wake.cancel()

    assert polls[0] == 1


async def test_an_announced_look_does_not_repeat_once_the_window_closed_meanwhile(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    polls = _dark_for(coordinator, monkeypatch, 10_000)
    monkeypatch.setattr(coordinator.av.coming_on, "WINDOW_S", 0.2)
    monkeypatch.setattr(coordinator.av.coming_on, "LOOK_AGAIN_S", 0.3)

    await _announce(coordinator, session)

    assert polls[0] == 1


async def test_each_repeated_look_may_look_up_the_port_again(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    lookup_due: list[bool] = []
    poll_once = coordinator._poll_once
    polls = [0]

    def poll():
        polls[0] += 1
        lookup_due.append(coordinator._next_rediscovery_ts == 0.0)
        if polls[0] <= 2:
            coordinator._next_rediscovery_ts = 10**9  # a lookup backs itself off
            raise TimeoutError("handshake timed out")
        return poll_once()

    monkeypatch.setattr(coordinator, "_poll_once", poll)
    monkeypatch.setattr(coordinator.av.coming_on, "LOOK_AGAIN_S", 0.01)

    await _announce(coordinator, session)

    assert lookup_due == [True, True, True]


async def test_a_slow_look_is_repeated_at_once(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    starts: list[float] = []
    poll_once = coordinator._poll_once

    def poll():
        starts.append(time.monotonic())
        if len(starts) == 1:
            time.sleep(0.4)  # a handshake that ran into its timeout
            raise TimeoutError("handshake timed out")
        return poll_once()

    monkeypatch.setattr(coordinator, "_poll_once", poll)
    monkeypatch.setattr(coordinator.av.coming_on, "LOOK_AGAIN_S", 0.3)

    await _announce(coordinator, session)

    assert len(starts) == 2
    assert starts[1] - starts[0] < 0.55


async def test_a_refused_credential_ends_the_repeats(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    polls = [0]

    def poll():
        polls[0] += 1
        raise AuthRejected("401")

    monkeypatch.setattr(coordinator, "_poll_once", poll)
    monkeypatch.setattr(coordinator.av.coming_on, "LOOK_AGAIN_S", 0.01)
    hint = Mock(return_value=probing.CredentialHint())
    monkeypatch.setattr(probing, "read_credential_hint", hint)

    await _announce(coordinator, session)
    await hass.async_block_till_done()

    assert polls[0] == 1


async def test_every_repeated_look_keeps_its_gap(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    starts: list[float] = []
    poll_once = coordinator._poll_once

    def poll():
        starts.append(time.monotonic())
        if len(starts) <= 3:
            raise TimeoutError("handshake timed out")  # a cut handshake, at once
        return poll_once()

    monkeypatch.setattr(coordinator, "_poll_once", poll)
    monkeypatch.setattr(coordinator.av.coming_on, "LOOK_AGAIN_S", 0.2)

    await _announce(coordinator, session)

    assert len(starts) == 4
    gaps = [b - a for a, b in pairwise(starts)]
    assert min(gaps) >= 0.15, gaps


async def test_a_tv_on_from_network_standby_shows_on_from_its_switch_read(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _back_from_off(hass, monkeypatch)
    session.resources[SWITCH] = {"value": False}
    await coordinator.async_refresh()
    assert coordinator._standby_cycle
    session.resources[SWITCH] = {"value": True}
    session.reads.clear()

    await coordinator.async_refresh()

    assert session.reads == [SWITCH]
    assert _player_state(hass) not in ("off", "unavailable")

    session.reads.clear()
    await coordinator.async_refresh()

    assert _full(coordinator) <= set(session.reads)
