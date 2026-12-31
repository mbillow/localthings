"""A TV's flat reads take the session lock per href, so a key waits for one read.

The TV opts in through `DeviceRegistry.read_per_href_lock`."""

from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant

from custom_components.localthings.const import DOMAIN
from tests.localthings.test_tv_media_player_tu7172 import FakeTvSession, _entry, _setup_tv

REMOTE = "/sec/tv/remotecontrol"
AWAKE = "/sec/tv/switch/binary"
AFTER_AWAKE = "after the awake read"


class _LoggedSession(FakeTvSession):
    """Logs reads and writes in one list; the read of `held` waits for `release`."""

    def __init__(self) -> None:
        super().__init__()
        self.log: list[str] = []
        self.held: str | None = None
        self.entered = threading.Event()
        self.release = threading.Event()
        self.delay = 0.0

    def read(self, path, timeout=None):
        href = "/" + "/".join(path)
        self.log.append(href)
        if self.delay:
            time.sleep(self.delay)
        if self.held == AFTER_AWAKE and len(self.log) > 1 and self.log[-2] == AWAKE:
            self.held = href
        if href == self.held:
            self.entered.set()
            self.release.wait(5)
        return super().read(path, timeout)

    def write(self, path, body, timeout=None):
        self.log.append("PUT /" + "/".join(path))
        return super().write(path, body, timeout)


async def _setup(hass: HomeAssistant):
    entry = _entry(hass)
    with patch("tests.localthings.test_tv_media_player_tu7172.FakeTvSession", _LoggedSession):
        session = await _setup_tv(hass, entry)
    assert isinstance(session, _LoggedSession)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    # The tests drive passes themselves.
    task, coordinator._subpoll_task = coordinator._subpoll_task, None
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return coordinator, session


async def test_a_key_waits_for_one_sub_polled_href_not_the_whole_pass(
    hass: HomeAssistant,
) -> None:
    coordinator, session = await _setup(hass)
    hrefs = ["/sec/tv/audio", "/sec/tv/inputsource", "/sec/tv/mode/picture"]
    session.held = hrefs[0]
    session.log.clear()
    coordinator._SUBPOLL_STEP_S = 0
    coordinator._hot_hrefs = hrefs
    coordinator._warm_hrefs = []
    coordinator._subpoll_turn = 0
    remote = hass.states.async_all("remote")[0].entity_id

    sub_poll = asyncio.get_running_loop().create_task(coordinator._run_subpolls(force=True))
    assert await hass.async_add_executor_job(session.entered.wait, 5)
    key = hass.async_create_task(
        hass.services.async_call(
            "remote", "send_command", {"entity_id": remote, "command": ["KEY_VOLUP"]}, blocking=True
        )
    )
    await asyncio.sleep(0.05)
    session.release.set()
    async with asyncio.timeout(5):
        await asyncio.gather(sub_poll, key)

    assert session.log[:2] == [hrefs[0], f"PUT {REMOTE}"]
    # The key holds the rest of the pass off (note_key).
    assert not set(hrefs[1:]) & set(session.log)


async def test_the_pass_budget_counts_the_reads_not_the_waits(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass)
    batch = AsyncMock(return_value=({}, 0.4))

    with patch.object(coordinator, "_async_subpoll_batch", batch):
        await coordinator._async_read_per_href(["/a", "/b", "/c"], {"timeout": 2.5, "budget": 0.8})

    assert [call.args[0] for call in batch.await_args_list] == [["/a"], ["/b"]]
    assert [call.args[1]["budget"] for call in batch.await_args_list] == [0.8, 0.8 - 0.4]


async def test_a_held_lock_between_reads_does_not_spend_the_budget(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    hrefs = ["/sec/tv/audio", "/sec/tv/inputsource"]
    session.log.clear()
    limits = {"timeout": coordinator._FLAT_TIMEOUT_S, "budget": 0.2}

    await coordinator._session_lock.acquire()
    sub_poll = asyncio.get_running_loop().create_task(
        coordinator._async_read_per_href(hrefs, limits)
    )
    await asyncio.sleep(0.3)
    coordinator._session_lock.release()
    async with asyncio.timeout(5):
        await sub_poll

    assert session.log == hrefs


def _passes(batch: AsyncMock) -> list[list[str]]:
    return [call.args[0] for call in batch.await_args_list]


async def test_other_flat_boards_keep_one_hold_per_pass(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass)
    coordinator._SUBPOLL_STEP_S = 0
    coordinator._hot_hrefs = ["/a", "/b"]
    coordinator._warm_hrefs = []
    batch = AsyncMock(return_value=({}, 0.0))

    with (
        patch.object(coordinator, "_read_per_href_lock", False),
        patch.object(coordinator, "_async_subpoll_batch", batch),
    ):
        await coordinator._run_subpolls(force=True)

    assert {frozenset(hrefs) for hrefs in _passes(batch)} == {frozenset({"/a", "/b"})}


async def test_a_key_holds_off_the_sub_polls(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass)
    coordinator._SUBPOLL_STEP_S = 0
    coordinator._hot_hrefs = ["/a", "/b"]
    coordinator._warm_hrefs = []
    batch = AsyncMock(return_value=({}, 0.0))

    coordinator.note_key()
    with patch.object(coordinator, "_async_subpoll_batch", batch):
        await coordinator._run_subpolls(force=True)

    batch.assert_not_awaited()


async def test_the_sub_polls_resume_once_the_keys_are_quiet(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass)
    coordinator._SUBPOLL_STEP_S = 0
    coordinator._hot_hrefs = ["/a"]
    coordinator._warm_hrefs = []
    batch = AsyncMock(return_value=({}, 0.0))

    with patch.object(coordinator, "_KEY_QUIET_S", 0.0):
        coordinator.note_key()
    with patch.object(coordinator, "_async_subpoll_batch", batch):
        await coordinator._run_subpolls(force=True)

    assert _passes(batch) == [["/a"]] * 9


async def test_a_key_stops_a_sub_poll_before_its_next_href(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass)

    async def _read_then_key(hrefs, limits, **kwargs):
        coordinator.note_key()
        return {}, 0.0

    batch = AsyncMock(side_effect=_read_then_key)
    with patch.object(coordinator, "_async_subpoll_batch", batch):
        await coordinator._async_read_per_href(
            ["/a", "/b", "/c"], {"timeout": 2.5, "budget": 9.0}, yield_to_keys=True
        )

    assert _passes(batch) == [["/a"]]


async def test_the_full_read_does_not_yield_to_keys(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass)
    batch = AsyncMock(return_value=({}, 0.0))

    coordinator.note_key()
    with patch.object(coordinator, "_async_subpoll_batch", batch):
        await coordinator._async_read_per_href(["/a", "/b"], {"timeout": 2.5, "budget": 9.0})

    assert _passes(batch) == [["/a"], ["/b"]]


async def test_a_remote_key_holds_off_the_sub_polls(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    remote = hass.states.async_all("remote")[0].entity_id
    assert not coordinator._keys_quiet()

    await hass.services.async_call(
        "remote", "send_command", {"entity_id": remote, "command": ["KEY_VOLUP"]}, blocking=True
    )

    assert coordinator._keys_quiet()
    assert f"PUT {REMOTE}" in session.log


async def test_a_tv_sub_poll_takes_the_lock_per_href(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass)
    coordinator._SUBPOLL_STEP_S = 0
    coordinator._hot_hrefs = ["/a", "/b"]
    coordinator._warm_hrefs = []
    coordinator._subpoll_turn = 0
    batch = AsyncMock(return_value=({}, 0.0))

    with patch.object(coordinator, "_async_subpoll_batch", batch):
        await coordinator._run_subpolls(force=True)

    assert _passes(batch)[:2] == [["/a"], ["/b"]]
    assert {len(hrefs) for hrefs in _passes(batch)} == {1}


async def _full_poll(coordinator) -> None:
    """The next refresh reads the TV in full."""
    coordinator._flat_poll = coordinator._FLAT_FULL_EVERY_N_POLLS - 1
    await coordinator.async_refresh()


async def test_a_key_waits_for_one_href_of_the_full_read_not_all_of_it(
    hass: HomeAssistant,
) -> None:
    coordinator, session = await _setup(hass)
    await _full_poll(coordinator)
    full = session.log[session.log.index(AWAKE) + 1 :]
    assert len(full) > 2
    session.log.clear()
    session.held = AFTER_AWAKE
    remote = hass.states.async_all("remote")[0].entity_id

    coordinator._flat_poll = coordinator._FLAT_FULL_EVERY_N_POLLS - 1
    poll = asyncio.get_running_loop().create_task(coordinator.async_refresh())
    assert await hass.async_add_executor_job(session.entered.wait, 5)
    key = hass.async_create_task(
        hass.services.async_call(
            "remote", "send_command", {"entity_id": remote, "command": ["KEY_VOLUP"]}, blocking=True
        )
    )
    await asyncio.sleep(0.05)
    session.release.set()
    async with asyncio.timeout(5):
        await asyncio.gather(poll, key)

    assert session.log[0] == AWAKE
    assert session.log[1] in full
    assert session.log[2] == f"PUT {REMOTE}"
    assert len(session.log) > 3
    assert set(session.log[3:]) <= set(full)


async def test_the_full_read_per_href_reaches_the_entities(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await _full_poll(coordinator)
    session.log.clear()
    await _full_poll(coordinator)
    full = session.log[session.log.index(AWAKE) + 1 :]
    href = next(href for href in full if href in coordinator.entity_resources())
    session.resources[href] = {**session.resources[href], "x.test": 1}

    await _full_poll(coordinator)

    assert coordinator.last_update_success
    assert coordinator.entity_resources()[href]["x.test"] == 1


async def test_other_flat_boards_read_in_full_under_one_hold(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    batch = AsyncMock(return_value=({}, 0.0))

    with (
        patch.object(coordinator, "_read_per_href_lock", False),
        patch.object(coordinator, "_async_subpoll_batch", batch),
    ):
        await _full_poll(coordinator)

    batch.assert_not_awaited()
    assert len(session.log) > 2


async def test_the_poll_after_a_full_read_reads_only_the_awake_href(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await _full_poll(coordinator)
    session.log.clear()

    await coordinator.async_refresh()

    assert coordinator._flat_poll != 0
    assert session.log == [AWAKE]


async def test_slow_reads_spend_the_budget(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    hrefs = ["/sec/tv/audio", "/sec/tv/inputsource", "/sec/tv/channel"]
    session.log.clear()
    session.delay = 0.3

    await coordinator._async_read_per_href(hrefs, {"timeout": 2.5, "budget": 0.5})

    assert session.log == hrefs[:2]


async def test_the_full_read_keeps_the_flat_timeout_and_budget(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass)
    read = coordinator._async_read_per_href
    seen = []

    async def _spy(hrefs, limits, **kwargs):
        seen.append(limits)
        return await read(hrefs, limits, **kwargs)

    with patch.object(coordinator, "_async_read_per_href", _spy):
        await _full_poll(coordinator)

    assert seen == [{"timeout": coordinator._FLAT_TIMEOUT_S, "budget": coordinator._FLAT_BUDGET_S}]


async def test_the_full_read_lands_as_the_sweep(hass: HomeAssistant) -> None:
    """The deferred reps reach the cache as the poll's sweep (after its
    discrepancy check), not from the read itself."""
    coordinator, session = await _setup(hass)
    await _full_poll(coordinator)
    full = set(session.log[session.log.index(AWAKE) + 1 :])
    applied = []
    apply = coordinator._observe.apply

    def _spy(href, rep, source, **kwargs):
        applied.append((href, source))
        return apply(href, rep, source, **kwargs)

    with patch.object(coordinator._observe, "apply", _spy):
        await _full_poll(coordinator)

    sources = {source for href, source in applied if href in full}
    assert sources == {"sweep"}


def test_only_the_tv_and_soundbar_families_read_per_href() -> None:
    from custom_components.localthings.registry.by_type import _REGISTRY_BY_KEY

    opted_in = {name for name, family in _REGISTRY_BY_KEY.items() if family.read_per_href_lock}
    assert opted_in == {"tv", "soundbar"}


async def test_a_failed_poll_leaves_no_full_read_for_the_next_one(hass: HomeAssistant) -> None:
    """The deferred hrefs travel with the poll's result: a later cycle reads
    only what its own poll left."""
    coordinator, session = await _setup(hass)
    await _full_poll(coordinator)
    session.log.clear()
    real = coordinator._poll_flat_blocking

    def _fails_after_deferring(sess):
        real(sess)
        raise TimeoutError("lost after the awake read")

    # A cycle skipped without counting as a failure: the next poll is a plain one.
    with (
        patch.object(coordinator, "_poll_flat_blocking", _fails_after_deferring),
        patch.object(coordinator, "_defer_reconnect_for", return_value=True),
    ):
        await _full_poll(coordinator)
    assert not coordinator._failed_cycles
    session.log.clear()

    await coordinator.async_refresh()

    assert coordinator._flat_poll != 0
    assert session.log == [AWAKE]


async def test_the_full_read_after_a_return_is_done_once(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    coordinator.av.coming_on.full_read_due = True
    await coordinator.async_refresh()
    session.log.clear()

    await coordinator.async_refresh()

    assert session.log == [AWAKE]
