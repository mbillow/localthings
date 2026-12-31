"""An appliance that keeps refusing the handshake (issue #1358)."""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from smartthings_local.errors import (
    HandshakeRefusedError,
    PeerInitiatedHandshakeError,
    SessionError,
    SessionTimeoutError,
)

from custom_components.localthings import coordinator as coordinator_module
from custom_components.localthings import probing, refusals
from custom_components.localthings.const import DOMAIN, STUCK_ISSUE
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.refusals import RefusalTracker

from .test_offline_setup import (
    _COORD,
    _power_switch_state,
    _reachable,
    _tick,
    _washer_powered,
)

POLL_S = 30.0


@pytest.fixture(autouse=True)
def _no_jitter(monkeypatch):
    monkeypatch.setattr(refusals.random, "uniform", lambda _low, _high: 1.0)


def _refuse_until_stuck(tracker: RefusalTracker) -> float:
    now = 0.0
    while not tracker.refused(now):
        now += POLL_S
        assert now <= 2 * tracker.STUCK_AFTER_S
    return now


def test_stuck_after_ten_minutes_of_refusals() -> None:
    assert _refuse_until_stuck(RefusalTracker()) == RefusalTracker.STUCK_AFTER_S


def test_a_few_refusals_far_apart_are_not_stuck() -> None:
    tracker = RefusalTracker()
    assert not any(tracker.refused(i * 600.0) for i in range(tracker.STUCK_MIN_REFUSALS - 1))
    assert not tracker.stuck


def test_a_lone_timeout_does_not_restart_the_count() -> None:
    tracker = RefusalTracker()
    tracker.refused(0.0)
    tracker.failed_otherwise()
    tracker.failed_otherwise()
    for i in range(1, 20):
        assert not tracker.refused(i * POLL_S)
    assert tracker.refused(600.0)


def test_a_run_of_timeouts_ends_the_outage() -> None:
    tracker = RefusalTracker()
    _refuse_until_stuck(tracker)
    for _ in range(tracker.OTHER_FAILURES_END):
        tracker.failed_otherwise()
    assert not tracker.stuck
    assert not tracker.refused(10_000.0)


def test_attempts_double_up_to_the_cap() -> None:
    tracker = RefusalTracker()
    now = _refuse_until_stuck(tracker)
    holds = []
    for _ in range(6):
        start = now
        while tracker.holding(now):
            now += 1.0
        holds.append(now - start)
        assert not tracker.refused(now)
    assert holds == [60.0, 120.0, 240.0, 480.0, 600.0, 600.0]


def test_a_silence_of_two_lookups_reads_as_a_restart() -> None:
    tracker = RefusalTracker()
    answers = [True, False, True, False, False, True, True]
    assert [tracker.restarted(a, None) for a in answers] == [False] * 5 + [True, False]


class _Appliance:
    """Refuses, or fails some other way, on a clock the test moves."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.error: Exception = HandshakeRefusedError()
        self.lookup: tuple[int | None, bool] = (None, True)
        self.ports: list[int] = []

    @property
    def handshakes(self) -> int:
        return len(self.ports)

    def open_session(self, port: int, **_kwargs) -> None:
        self.ports.append(port)
        raise self.error

    async def poll(self, hass: HomeAssistant, cycles: int = 1) -> None:
        for _ in range(cycles):
            self.now += POLL_S
            await _tick(hass)


class _Clock:
    """The coordinator's `time`, with the test's clock. Patching the module
    itself would freeze the event loop."""

    def __init__(self, device: _Appliance) -> None:
        self._device = device

    def __getattr__(self, name: str):
        return getattr(time, name)

    def monotonic(self) -> float:
        return self._device.now


@pytest.fixture
async def appliance(hass: HomeAssistant, mock_entry):
    """A washer set up while it answered, that refuses from then on."""
    with _reachable(_washer_powered("Off")):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
    device = _Appliance()
    with (
        patch.object(coordinator_module, "time", _Clock(device)),
        patch.object(probing, "moved_secure_port", lambda *_a, **_k: device.lookup),
        patch.object(probing, "answering_secure_ports", lambda *_a, **_k: ()),
        patch(f"{_COORD}._open_session", side_effect=device.open_session),
        patch(f"{_COORD}._close_session"),
    ):
        yield device


def _issue(hass: HomeAssistant, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{STUCK_ISSUE}_{entry.entry_id}")


async def test_a_stuck_appliance_gets_a_repair_and_reads_unavailable(
    hass: HomeAssistant, mock_entry, appliance
) -> None:
    await appliance.poll(hass, 20)
    assert _issue(hass, mock_entry) is None
    assert _power_switch_state(hass, mock_entry) == "off"

    await appliance.poll(hass)
    issue = _issue(hass, mock_entry)
    assert issue is not None
    assert issue.translation_placeholders == {"device_name": mock_entry.title}
    assert _power_switch_state(hass, mock_entry) == "unavailable"


async def test_a_stuck_appliance_is_tried_less_often(
    hass: HomeAssistant, mock_entry, appliance
) -> None:
    await appliance.poll(hass, 21)
    before = appliance.handshakes
    # One hour at a handshake every 30 s would be 120 of them.
    await appliance.poll(hass, 120)
    assert appliance.handshakes - before == 8
    assert _power_switch_state(hass, mock_entry) == "unavailable"


async def test_a_session_clears_the_repair(hass: HomeAssistant, mock_entry, appliance) -> None:
    await appliance.poll(hass, 21)
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    with _reachable(_washer_powered("Off")):
        await appliance.poll(hass)
    assert _issue(hass, mock_entry) is None
    assert not coordinator._refusals.stuck
    assert _power_switch_state(hass, mock_entry) == "off"


async def test_a_power_cycle_is_tried_at_once(hass: HomeAssistant, mock_entry, appliance) -> None:
    await appliance.poll(hass, 21 + 2 + 4)  # past the 60 s and 120 s waits
    before = appliance.handshakes
    appliance.lookup = (None, False)
    await appliance.poll(hass, 2)
    assert appliance.handshakes == before
    appliance.lookup = (None, True)
    await appliance.poll(hass)
    assert appliance.handshakes == before + 1


async def test_a_moved_port_is_tried_at_once(hass: HomeAssistant, mock_entry, appliance) -> None:
    await appliance.poll(hass, 21 + 2 + 4)
    before = appliance.handshakes
    appliance.lookup = (50123, True)
    await appliance.poll(hass)
    assert appliance.handshakes == before + 1


async def test_a_timeout_while_stuck_stays_unavailable(
    hass: HomeAssistant, mock_entry, appliance
) -> None:
    await appliance.poll(hass, 21)
    appliance.error = SessionTimeoutError()
    await appliance.poll(hass, 2)
    assert _power_switch_state(hass, mock_entry) == "unavailable"


@pytest.mark.parametrize(
    "error",
    [
        SessionTimeoutError(),
        SessionError(),
        PeerInitiatedHandshakeError(),
    ],
)
async def test_other_failures_raise_no_repair(
    hass: HomeAssistant, mock_entry, appliance, error
) -> None:
    """Switched off, a rejected certificate, and a collision."""
    appliance.error = error
    await appliance.poll(hass, 25)
    assert _issue(hass, mock_entry) is None


async def test_unloading_withdraws_the_repair(hass: HomeAssistant, mock_entry, appliance) -> None:
    await appliance.poll(hass, 21)
    assert _issue(hass, mock_entry) is not None
    await hass.config_entries.async_unload(mock_entry.entry_id)
    assert _issue(hass, mock_entry) is None


@pytest.mark.parametrize(
    ("attribute", "value"),
    [("_flat", True), ("_discovered", False)],
    ids=["a TV", "no session yet"],
)
async def test_refusals_that_say_nothing_about_a_stuck_appliance(
    hass: HomeAssistant, mock_entry, appliance, attribute, value
) -> None:
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    with patch.object(coordinator, attribute, value):
        for _ in range(25):
            appliance.now += POLL_S
            coordinator._note_refusal(HandshakeRefusedError())
    assert not coordinator._refusals.stuck
    assert _issue(hass, mock_entry) is None


async def test_a_reload_while_stuck_raises_the_repair_again(
    hass: HomeAssistant, mock_entry, appliance
) -> None:
    """The entry then loads from its snapshot, with no live session; the dryer
    of #1358 was refused from the first handshake after such a load."""
    await appliance.poll(hass, 21)
    await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _issue(hass, mock_entry) is None
    await appliance.poll(hass, 21)
    assert _issue(hass, mock_entry) is not None
    assert _power_switch_state(hass, mock_entry) == "unavailable"


async def test_a_port_that_stays_moved_is_tried_once(
    hass: HomeAssistant, mock_entry, appliance
) -> None:
    """An entry can store a port its appliance doesn't advertise (#1218)."""
    await appliance.poll(hass, 21)
    appliance.lookup = (50123, True)
    before = appliance.handshakes
    await appliance.poll(hass, 120)
    assert appliance.handshakes - before <= 10


async def test_a_run_of_handshake_timeouts_ends_the_count(
    hass: HomeAssistant, mock_entry, appliance
) -> None:
    """Deferred timeouts (_defer_reconnect_for) count too."""
    await appliance.poll(hass, 15)
    appliance.error = SessionTimeoutError()
    await appliance.poll(hass, RefusalTracker.OTHER_FAILURES_END)
    appliance.error = HandshakeRefusedError()
    await appliance.poll(hass, 15)
    assert _issue(hass, mock_entry) is None


async def test_a_slow_first_read_after_recovery_keeps_the_session(
    hass: HomeAssistant, mock_entry, appliance
) -> None:
    await appliance.poll(hass, 21)
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    def _slow_read(self) -> dict:
        self._handshake_failed = False
        raise SessionTimeoutError

    with (
        patch(f"{_COORD}._poll_once", _slow_read),
        patch.object(coordinator, "_close_session") as close,
    ):
        await appliance.poll(hass, coordinator._POLL_TIMEOUT_LIMIT - 1)
        close.assert_not_called()
        assert _power_switch_state(hass, mock_entry) == "unavailable"
        await appliance.poll(hass)
        close.assert_called_once()


async def test_a_stuck_appliance_that_goes_silent_loses_the_repair(
    hass: HomeAssistant, mock_entry, appliance
) -> None:
    """Switched off and left off: it no longer refuses, and is polled as usual."""
    await appliance.poll(hass, 21)
    appliance.error = SessionTimeoutError()
    appliance.lookup = (None, False)
    await appliance.poll(hass, 20)
    assert _issue(hass, mock_entry) is None
    assert _power_switch_state(hass, mock_entry) == "unavailable"


async def test_a_restart_that_isnt_ready_yet_is_tried_again_soon(
    hass: HomeAssistant, mock_entry, appliance
) -> None:
    """The new port may not take a handshake yet when it is first advertised.
    The next lookup of a moved port is due a minute later."""
    await appliance.poll(hass, 21 + 2 + 4)
    appliance.error = SessionTimeoutError()
    appliance.lookup = (50123, True)
    await appliance.poll(hass)
    assert appliance.ports.count(50123) == 1
    await appliance.poll(hass, 2)
    assert appliance.ports.count(50123) == 2
