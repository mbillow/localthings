"""TV keys to a TV that is off fail at once, unless a turn-on is on its way."""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

from custom_components.localthings import probing
from custom_components.localthings.const import DOMAIN
from tests.localthings.test_tv_announce import _entry
from tests.localthings.test_tv_media_player_tu7172 import FakeTvSession, _setup_tv

SWITCH = "/sec/tv/switch/binary"
REMOTE_PATH = ["sec", "tv", "remotecontrol"]


def _keys(session: FakeTvSession) -> list[str]:
    return [
        body["x.com.samsung.tv.keyvalue"] for path, body in session.writes if path == REMOTE_PATH
    ]


async def _press(hass: HomeAssistant, *keys: str) -> None:
    entity_id = hass.states.async_all("remote")[0].entity_id
    await hass.services.async_call(
        "remote", "send_command", {"entity_id": entity_id, "command": list(keys)}, blocking=True
    )


async def _setup(hass: HomeAssistant):
    """A TV with a MAC to wake: its remote stays callable while the TV is off."""
    entry = _entry(hass)
    session = await _setup_tv(hass, entry)
    return hass.data[DOMAIN][entry.entry_id], session


async def _standby(coordinator, session) -> None:
    """One poll that reads the TV's switch off (network standby)."""
    session.resources[SWITCH] = {"value": False}
    await coordinator.async_refresh()


@pytest.mark.parametrize("kind", ["standby", "no_handshake", "two_failed_polls"])
async def test_a_key_to_a_tv_that_is_off_fails_at_once(hass: HomeAssistant, kind: str) -> None:
    coordinator, session = await _setup(hass)
    if kind == "standby":
        await _standby(coordinator, session)
    elif kind == "no_handshake":
        coordinator._session = None
        coordinator._handshake_failed = True
    else:
        for _ in range(2):
            coordinator._device_unreachable("poll failed", TimeoutError("timed out"))

    with pytest.raises(HomeAssistantError) as err:
        async with asyncio.timeout(1):
            await _press(hass, "KEY_VOLUP")

    assert err.value.translation_key == "tv_off"
    assert _keys(session) == []


async def test_one_failed_poll_of_a_tv_that_answers_does_not_refuse_keys(
    hass: HomeAssistant,
) -> None:
    coordinator, session = await _setup(hass)
    coordinator._device_unreachable("poll failed", TimeoutError("timed out"))

    await _press(hass, "KEY_VOLUP")

    assert _keys(session) == ["KEY_VOLUP"]


async def test_a_key_to_a_tv_that_is_on_goes_out(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)
    session.resources[SWITCH] = {"value": True}
    await coordinator.async_refresh()

    await _press(hass, "KEY_VOLUP")

    assert _keys(session) == ["KEY_VOLUP"]


@pytest.mark.parametrize("task", ["wake", "announce"])
async def test_a_key_during_a_turn_on_waits_for_the_tv_to_answer(
    hass: HomeAssistant, task: str
) -> None:
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)
    release = asyncio.Event()

    async def _turn_on() -> None:
        await release.wait()
        session.resources[SWITCH] = {"value": True}
        await coordinator.async_refresh()

    in_flight = asyncio.get_running_loop().create_task(_turn_on())
    if task == "wake":
        coordinator.av._wake_task = in_flight
    else:
        coordinator._announce_task = in_flight
    press = asyncio.get_running_loop().create_task(_press(hass, "KEY_VOLUP"))
    await asyncio.sleep(0.1)
    assert not press.done()
    assert _keys(session) == []

    release.set()
    async with asyncio.timeout(5):
        await press

    assert _keys(session) == ["KEY_VOLUP"]


async def test_a_turn_on_that_leaves_the_tv_off_fails_the_key(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)
    release = asyncio.Event()

    async def _no_answer() -> None:
        await release.wait()
        await coordinator.async_refresh()  # still reads standby

    coordinator.av._wake_task = asyncio.get_running_loop().create_task(_no_answer())
    press = asyncio.get_running_loop().create_task(_press(hass, "KEY_VOLUP"))
    await asyncio.sleep(0.1)
    assert not press.done()
    release.set()

    with pytest.raises(HomeAssistantError) as err:
        async with asyncio.timeout(5):
            await press

    assert err.value.translation_key == "tv_off"
    assert _keys(session) == []


async def test_a_key_waits_for_a_turn_on_no_longer_than_its_bound(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)
    monkeypatch.setattr(coordinator.av, "_KEY_WAKE_WAIT_S", 0.2)
    hang = asyncio.Event()
    coordinator.av._wake_task = asyncio.get_running_loop().create_task(hang.wait())

    try:
        with pytest.raises(HomeAssistantError) as err:
            async with asyncio.timeout(2):
                await _press(hass, "KEY_VOLUP")
    finally:
        hang.set()
        await coordinator.av._wake_task

    assert err.value.translation_key == "tv_off"
    assert _keys(session) == []


async def test_only_the_tv_family_refuses_keys_when_dark(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)
    monkeypatch.setattr(coordinator, "is_tv", lambda: False)

    await coordinator.av.async_check_keys()


async def test_a_key_during_the_poll_after_a_standby_read_is_refused(hass: HomeAssistant) -> None:
    """The last poll's standby read holds until the running poll ends."""
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)
    entered, release = threading.Event(), threading.Event()
    read = session.read

    def _held_read(path, timeout=None):
        if "/" + "/".join(path) == SWITCH:
            entered.set()
            release.wait(5)
        return read(path, timeout)

    session.read = _held_read
    poll = asyncio.get_running_loop().create_task(coordinator.async_refresh())
    try:
        assert await hass.async_add_executor_job(entered.wait, 5)
        with pytest.raises(HomeAssistantError) as err:
            async with asyncio.timeout(1):
                await _press(hass, "KEY_VOLUP")
    finally:
        release.set()
        await poll

    assert err.value.translation_key == "tv_off"
    assert _keys(session) == []


async def test_a_refused_session_ends_the_standby_read(hass: HomeAssistant) -> None:
    """A poll the TV refuses (auth) is that cycle's outcome: the standby read
    of the cycle before no longer holds (the turn-on path reads it too)."""
    from custom_components.localthings.transport import AuthRejected

    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)
    assert coordinator._standby_cycle

    def _refused():
        raise AuthRejected("401")

    with (
        patch.object(coordinator, "_poll_once", _refused),
        patch.object(probing, "read_credential_hint", return_value=probing.CredentialHint()),
    ):
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert isinstance(coordinator.last_exception, ConfigEntryAuthFailed)

    assert not coordinator._standby_cycle


async def test_a_key_behind_the_poll_that_finds_the_tv_off_fails_at_once(
    hass: HomeAssistant,
) -> None:
    """A key sent while the TV still answers waits for the running poll; when
    that poll finds the TV off, the key fails with tv_off, not after a reconnect."""
    coordinator, session = await _setup(hass)
    entered, release = threading.Event(), threading.Event()

    def _dark_poll():
        entered.set()
        release.wait(5)
        coordinator._session = None
        coordinator._handshake_failed = True
        raise OSError("liveness read got no answer")

    def _no_handshake():
        coordinator._handshake_failed = True
        raise TimeoutError("handshake timed out")

    with (
        patch.object(coordinator, "_poll_once", _dark_poll),
        patch.object(coordinator, "_connect_session", _no_handshake),
    ):
        poll = asyncio.get_running_loop().create_task(coordinator.async_refresh())
        assert await hass.async_add_executor_job(entered.wait, 5)
        assert not coordinator.is_known_off()
        press = asyncio.get_running_loop().create_task(_press(hass, "KEY_VOLUP"))
        await asyncio.sleep(0.05)
        release.set()
        await poll
        with pytest.raises(HomeAssistantError) as err:
            async with asyncio.timeout(1):
                await press

    assert err.value.translation_key == "tv_off"
    assert _keys(session) == []


def test_a_key_waits_for_a_turn_on_longer_than_the_tv_takes_to_answer() -> None:
    """The bound sits above the slowest measured answer after a turn-on (18 s)."""
    from custom_components.localthings.av import AVControl

    assert AVControl._KEY_WAKE_WAIT_S > 18


async def test_a_key_during_another_lock_hold_queues_once(hass: HomeAssistant) -> None:
    """Only a poll is waited out before the check: a key that arrives while a
    read holds the lock goes out before a lock user that queued after it."""
    coordinator, session = await _setup(hass)
    order: list[str] = []

    async def _later_user() -> None:
        async with coordinator._session_lock:
            order.append("later")

    await coordinator._session_lock.acquire()
    press = asyncio.get_running_loop().create_task(_press(hass, "KEY_VOLUP"))
    await asyncio.sleep(0.05)
    later = asyncio.get_running_loop().create_task(_later_user())
    await asyncio.sleep(0.05)
    write = session.write

    def _logged(path, body, timeout=None):
        order.append("key")
        return write(path, body, timeout)

    session.write = _logged
    coordinator._session_lock.release()
    async with asyncio.timeout(5):
        await asyncio.gather(press, later)

    assert order == ["key", "later"]


@pytest.mark.parametrize("key", ["KEY_POWER", "KEY_POWERON", "power"])
async def test_a_power_key_to_a_tv_that_is_off_turns_it_on(hass: HomeAssistant, key: str) -> None:
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)

    with patch.object(coordinator.av, "async_turn_on") as turn_on:
        async with asyncio.timeout(1):
            await _press(hass, key)

    turn_on.assert_awaited_once()
    assert _keys(session) == []


async def test_the_keys_after_a_power_key_wait_for_the_turn_on(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)
    release = asyncio.Event()

    async def _turn_on(_bound) -> None:
        async def _answers() -> None:
            await release.wait()
            session.resources[SWITCH] = {"value": True}
            await coordinator.async_refresh()

        coordinator.av._wake_task = asyncio.get_running_loop().create_task(_answers())

    with patch.object(coordinator.av, "async_turn_on", _turn_on):
        press = asyncio.get_running_loop().create_task(_press(hass, "KEY_POWER", "KEY_HDMI1"))
        await asyncio.sleep(0.1)
        assert not press.done()
        assert _keys(session) == []
        release.set()
        async with asyncio.timeout(5):
            await press

    assert _keys(session) == ["KEY_HDMI1"]


async def test_a_power_key_during_a_turn_on_does_not_toggle_it_back(hass: HomeAssistant) -> None:
    """The TV is still off while it comes on, so the key is one more turn-on,
    not a KEY_POWER sent once it answers."""
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)
    release = asyncio.Event()

    async def _comes_on() -> None:
        await release.wait()
        session.resources[SWITCH] = {"value": True}
        await coordinator.async_refresh()

    coordinator.av._wake_task = asyncio.get_running_loop().create_task(_comes_on())
    with patch.object(coordinator.av, "async_turn_on") as turn_on:
        async with asyncio.timeout(1):
            await _press(hass, "KEY_POWER")
    release.set()
    await coordinator.av._wake_task

    turn_on.assert_awaited_once()
    assert _keys(session) == []


@pytest.mark.parametrize("key", ["KEY_POWER", "KEY_POWEROFF", "power"])
async def test_a_power_key_to_a_tv_that_is_on_turns_it_off(hass: HomeAssistant, key: str) -> None:
    coordinator, session = await _setup(hass)

    with patch.object(coordinator.av, "async_turn_on") as turn_on:
        await _press(hass, key, "KEY_VOLUP")

    turn_on.assert_not_awaited()
    assert (["sec", "tv", "switch", "binary"], {"value": False}) in session.writes
    assert _keys(session) == []


async def test_a_power_key_to_a_tv_turned_off_a_moment_ago_turns_it_on(
    hass: HomeAssistant,
) -> None:
    """One failed poll shows the TV off, but two make it known off. Measured on
    a QN50LS03A: 20 s after a turn-off, KEY_POWER as a key, then as a
    turn-off, timed out and the TV stayed off."""
    coordinator, session = await _setup(hass)
    coordinator._device_unreachable("poll failed", TimeoutError("timed out"))
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert hass.states.async_all("remote")[0].state == "off"
    assert not coordinator.is_known_off()
    writes = len(session.writes)

    with patch.object(coordinator.av, "async_turn_on") as turn_on:
        async with asyncio.timeout(1):
            await _press(hass, "KEY_POWER")

    turn_on.assert_awaited_once()
    assert session.writes[writes:] == []


async def test_a_power_key_with_other_keys_to_a_tv_turned_off_a_moment_ago_is_a_turn_off(
    hass: HomeAssistant,
) -> None:
    """Only a lone KEY_POWER: the keys after a turn-on wait for a TV known off."""
    coordinator, _session = await _setup(hass)
    coordinator._device_unreachable("poll failed", TimeoutError("timed out"))

    with (
        patch.object(coordinator.av, "async_turn_on") as turn_on,
        patch.object(coordinator.av, "async_turn_off") as turn_off,
    ):
        await _press(hass, "KEY_POWER", "KEY_HDMI1")

    turn_on.assert_not_awaited()
    turn_off.assert_awaited_once()


async def test_a_power_off_key_to_a_tv_that_is_off_writes_nothing(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)
    writes = len(session.writes)

    async with asyncio.timeout(1):
        await _press(hass, "KEY_POWEROFF")

    assert session.writes[writes:] == []


async def test_a_power_on_key_to_a_tv_that_is_on_goes_out(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)

    with patch.object(coordinator.av, "async_turn_on") as turn_on:
        await _press(hass, "KEY_POWERON")

    turn_on.assert_not_awaited()
    assert _keys(session) == ["KEY_POWERON"]


async def test_a_power_key_after_another_key_is_not_a_turn_on(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await _standby(coordinator, session)

    with (
        patch.object(coordinator.av, "async_turn_on") as turn_on,
        pytest.raises(HomeAssistantError) as err,
    ):
        async with asyncio.timeout(1):
            await _press(hass, "KEY_HDMI1", "KEY_POWER")

    assert err.value.translation_key == "tv_off"
    turn_on.assert_not_awaited()
    assert _keys(session) == []
