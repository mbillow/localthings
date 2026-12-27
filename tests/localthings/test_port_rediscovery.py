"""Following a secure port that moved while the appliance was off (#435).

The port is kernel-assigned, so a power cycle can leave the stored one
pointing at nothing while the appliance is fine on another. A failed
handshake asks the device which port it now advertises, backed off so an
appliance that is simply off isn't asked every poll.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry
from smartthings_local.errors import PeerInitiatedHandshakeError, SessionError

from custom_components.localthings import coordinator as coordinator_module
from custom_components.localthings import probing
from custom_components.localthings.const import (
    AUTH_CERTIFICATE,
    AUTH_PSK,
    CONF_AUTH_CARRIER,
    CONF_DEVICE_TOKEN,
    CONF_DEVICE_TYPE,
    CONF_HOST,
    CONF_OCF_DEVICE_ID,
    CONF_PORT,
    CONF_PSK_IDENTITY,
    CONF_PSK_KEY,
    CONF_PSK_PROFILE,
    CONF_READ_MODE,
    CONF_TRANSPORT,
    DOMAIN,
    MULTICAST_SECURE_PORT,
    PSK_PROFILE_OWNER,
    READ_MODE_PER_HREF,
    TRANSPORT_LEGACY_HTTP,
)
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.credentials import DeviceIdentityMismatch
from custom_components.localthings.registry.identity import DeviceIdentity

HOST = "192.0.2.10"
DEVICE_ID = "6f0b6c1e-5a41-4f7e-9c2d-3b8a1d4e7f10"
OLD_PORT = 58227
NEW_PORT = 41820


def _entry_data(**extra) -> dict[str, Any]:
    return {
        CONF_HOST: HOST,
        CONF_PORT: OLD_PORT,
        CONF_AUTH_CARRIER: AUTH_PSK,
        CONF_PSK_PROFILE: PSK_PROFILE_OWNER,
        CONF_PSK_IDENTITY: "1a2b3c4d-5e6f-4a1b-8c9d-aebfc1d2e3f4",
        CONF_PSK_KEY: "00112233445566778899aabbccddeeff",
        CONF_OCF_DEVICE_ID: DEVICE_ID,
        **extra,
    }


class _Appliance:
    """Answers a handshake only on `live_port`, reporting `device_id`."""

    def __init__(self, live_port: int | None, device_id: str = DEVICE_ID) -> None:
        self.live_port = live_port
        self.device_id = device_id
        self.dialled: list[int] = []
        self.lookups = 0
        self.include_current: list[bool] = []

    def transport(self, data, **kwargs):
        appliance = self
        port = data[CONF_PORT]

        class _Transport:
            def connect(self) -> None:
                appliance.dialled.append(port)
                if port != appliance.live_port:
                    raise TimeoutError("handshake timed out")

            def close(self) -> None:
                pass

        return _Transport()

    def advertised(
        self,
        host: str,
        current: int,
        device_id: str | None = None,
        *,
        probe_scan: bool = False,
        include_current: bool = False,
    ) -> tuple[int | None, bool]:
        self.lookups += 1
        self.include_current.append(include_current)
        awake = self.live_port is not None
        if self.live_port is None or (self.live_port == current and not include_current):
            return None, awake
        return self.live_port, awake


@pytest.fixture
def appliance(monkeypatch):
    device = _Appliance(NEW_PORT)
    monkeypatch.setattr(coordinator_module, "create_transport", device.transport)
    monkeypatch.setattr(probing, "moved_secure_port", device.advertised)
    monkeypatch.setattr(
        coordinator_module,
        "read_identity",
        lambda sess, serial: DeviceIdentity(
            manufacturer="Samsung Electronics",
            model="AWM-KR-M64-24-WD86",
            name="Samsung Washer",
            serial=None,
            device_id=device.device_id,
        ),
    )
    return device


def _coordinator(hass: HomeAssistant, **extra) -> LocalThingsCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(**extra), version=4)
    entry.add_to_hass(hass)
    return LocalThingsCoordinator(hass, entry)


async def test_a_moved_port_is_followed_and_recorded_once_a_poll_lands(
    hass: HomeAssistant, appliance
) -> None:
    coordinator = _coordinator(hass)

    await hass.async_add_executor_job(coordinator._connect_session)

    assert appliance.dialled == [OLD_PORT, NEW_PORT]
    assert coordinator._session is not None
    # Not written until a poll has come through on the new port.
    assert coordinator._entry.data[CONF_PORT] == OLD_PORT
    coordinator._mark_device_answered()
    assert coordinator._entry.data[CONF_PORT] == NEW_PORT


async def test_an_unreachable_appliance_is_looked_up_with_backoff(
    hass: HomeAssistant, appliance, monkeypatch
) -> None:
    """Off or asleep: one lookup, then none until the backoff step passes."""
    appliance.live_port = None
    coordinator = _coordinator(hass)
    clock = [1000.0]
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock[0])

    for _ in range(3):
        with pytest.raises(TimeoutError):
            coordinator._connect_session()
    assert appliance.lookups == 1

    clock[0] += coordinator._REDISCOVERY_BACKOFF_MIN_S
    with pytest.raises(TimeoutError):
        coordinator._connect_session()
    assert appliance.lookups == 2

    # The step doubled, so the same wait again isn't enough.
    clock[0] += coordinator._REDISCOVERY_BACKOFF_MIN_S
    with pytest.raises(TimeoutError):
        coordinator._connect_session()
    assert appliance.lookups == 2


DEAD_PORT = 52278


@pytest.fixture
def dead_advertisement(appliance, monkeypatch):
    """The appliance advertises DEAD_PORT; `scan` is what a ClientHello finds."""
    scan: list[int] = []
    scans: list[tuple[int, ...]] = []

    def _lookup(*args, **kwargs) -> tuple[int, bool]:
        appliance.lookups += 1
        return DEAD_PORT, True

    def _scan(host: str, skip: tuple[int, ...]) -> list[int]:
        scans.append(skip)
        return scan

    monkeypatch.setattr(probing, "moved_secure_port", _lookup)
    monkeypatch.setattr(probing, "answering_secure_ports", _scan)
    return scan, scans


async def test_a_dead_advertised_port_is_scanned_past(
    hass: HomeAssistant, appliance, dead_advertisement
) -> None:
    """#1218: the washer kept advertising a port that no longer answered."""
    scan, scans = dead_advertisement
    scan.append(NEW_PORT)
    coordinator = _coordinator(hass)

    await hass.async_add_executor_job(coordinator._connect_session)

    assert appliance.dialled == [OLD_PORT, DEAD_PORT, NEW_PORT]
    assert scans == [(OLD_PORT, DEAD_PORT)]
    coordinator._mark_device_answered()
    assert coordinator._entry.data[CONF_PORT] == NEW_PORT


async def test_a_dead_advertised_port_does_not_grow_the_backoff(
    hass: HomeAssistant, appliance, dead_advertisement, monkeypatch
) -> None:
    coordinator = _coordinator(hass)
    clock = [1000.0]
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock[0])

    for expected in range(1, 6):
        for _ in range(2):  # the second falls within the step
            with pytest.raises(TimeoutError):
                coordinator._connect_session()
        assert appliance.lookups == expected
        clock[0] += coordinator._REDISCOVERY_BACKOFF_MIN_S


async def test_a_flat_board_is_not_scanned_twice(
    hass: HomeAssistant, appliance, dead_advertisement
) -> None:
    coordinator = _coordinator(hass, **{CONF_READ_MODE: READ_MODE_PER_HREF})
    with pytest.raises(TimeoutError):
        coordinator._connect_session()
    assert dead_advertisement[1] == []


async def test_every_port_that_answers_the_scan_is_tried(
    hass: HomeAssistant, appliance, dead_advertisement
) -> None:
    other = 49154
    dead_advertisement[0].extend([other, NEW_PORT])
    coordinator = _coordinator(hass)

    await hass.async_add_executor_job(coordinator._connect_session)

    assert appliance.dialled == [OLD_PORT, DEAD_PORT, other, NEW_PORT]
    assert coordinator._moved_port == NEW_PORT


@pytest.mark.parametrize("reported", ["0d9c8b7a-6f5e-4d3c-8b2a-19f8e7d6c5b4", None])
async def test_a_scanned_port_must_prove_the_device_on_a_certificate_entry(
    hass: HomeAssistant, appliance, dead_advertisement, reported
) -> None:
    """An advertised port isn't checked there; one found by scanning is."""
    dead_advertisement[0].append(NEW_PORT)
    appliance.device_id = reported
    coordinator = _coordinator(hass, **{CONF_AUTH_CARRIER: AUTH_CERTIFICATE})

    with pytest.raises(TimeoutError):
        coordinator._connect_session()
    assert appliance.dialled[-1] == NEW_PORT
    assert coordinator._session is None
    assert coordinator._moved_port is None


async def test_a_scanned_port_of_another_device_is_not_this_ones_failure(
    hass: HomeAssistant, appliance, dead_advertisement
) -> None:
    dead_advertisement[0].append(NEW_PORT)
    appliance.device_id = "0d9c8b7a-6f5e-4d3c-8b2a-19f8e7d6c5b4"
    coordinator = _coordinator(hass)

    with pytest.raises(TimeoutError):
        coordinator._connect_session()
    assert coordinator._session is None
    assert coordinator._moved_port is None


def test_the_answering_port_skips_dead_ports_and_5684(monkeypatch) -> None:
    live = [MULTICAST_SECURE_PORT, OLD_PORT, NEW_PORT]
    monkeypatch.setattr(probing, "_clienthello_scan", lambda host, ports: live)
    assert probing.answering_secure_ports(HOST, (OLD_PORT, DEAD_PORT)) == [NEW_PORT]
    assert probing.answering_secure_ports(HOST, (OLD_PORT, NEW_PORT)) == []


async def test_the_backoff_is_capped(hass: HomeAssistant, appliance, monkeypatch) -> None:
    appliance.live_port = None
    coordinator = _coordinator(hass)
    clock = [0.0]
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock[0])

    for _ in range(12):
        clock[0] += coordinator._REDISCOVERY_BACKOFF_MAX_S
        with pytest.raises(TimeoutError):
            coordinator._connect_session()
    assert coordinator._rediscovery_backoff_s == coordinator._REDISCOVERY_BACKOFF_MAX_S


async def test_a_flat_board_off_for_hours_is_looked_up_every_minute(
    hass: HomeAssistant, appliance, monkeypatch
) -> None:
    """A flat board's port moves on every power-on, so after a night off the
    next lookup must not sit 30 minutes out: it would stay unavailable that
    long after being switched on."""
    appliance.live_port = None
    coordinator = _coordinator(hass, **{CONF_READ_MODE: READ_MODE_PER_HREF})
    clock = [0.0]
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock[0])

    for _ in range(12):
        clock[0] += coordinator._REDISCOVERY_BACKOFF_MAX_S
        with pytest.raises(TimeoutError):
            coordinator._connect_session()
    assert coordinator._rediscovery_backoff_s == coordinator._REDISCOVERY_BACKOFF_FLAT_MAX_S

    # Switched on: the port moved, and the next lookup is at most a minute out.
    lookups = appliance.lookups
    appliance.live_port = NEW_PORT
    clock[0] += coordinator._REDISCOVERY_BACKOFF_FLAT_MAX_S
    coordinator._connect_session()
    assert appliance.lookups == lookups + 1
    assert coordinator._moved_port == NEW_PORT


async def test_a_successful_connect_resets_the_backoff(
    hass: HomeAssistant, appliance, monkeypatch
) -> None:
    appliance.live_port = None
    coordinator = _coordinator(hass)
    clock = [1000.0]
    monkeypatch.setattr(coordinator_module.time, "monotonic", lambda: clock[0])
    with pytest.raises(TimeoutError):
        coordinator._connect_session()

    appliance.live_port = OLD_PORT
    coordinator._connect_session()
    coordinator._close_session()

    # Down again straight away: looked up at once, not after the old step.
    appliance.live_port = NEW_PORT
    coordinator._connect_session()
    assert appliance.dialled[-2:] == [OLD_PORT, NEW_PORT]


async def test_a_followed_port_is_dropped_if_the_stored_one_answers_again(
    hass: HomeAssistant, appliance
) -> None:
    """Followed to the new port, but the next connect lands on the stored
    one: the unproven port must not be written on the next good poll."""
    coordinator = _coordinator(hass)
    coordinator._connect_session()
    coordinator._close_session()

    appliance.live_port = OLD_PORT
    coordinator._connect_session()
    coordinator._mark_device_answered()
    assert coordinator._entry.data[CONF_PORT] == OLD_PORT


async def test_the_new_port_still_has_to_pass_the_binding_check(
    hass: HomeAssistant, appliance
) -> None:
    appliance.device_id = "0d9c8b7a-6f5e-4d3c-8b2a-19f8e7d6c5b4"
    coordinator = _coordinator(hass)

    with pytest.raises(DeviceIdentityMismatch):
        coordinator._connect_session()
    assert coordinator._session is None
    coordinator._mark_device_answered()
    assert coordinator._entry.data[CONF_PORT] == OLD_PORT


async def test_a_legacy_bridge_entry_is_never_looked_up(hass: HomeAssistant, appliance) -> None:
    """The 8888 bridge has a fixed port and no CoAP to ask."""
    appliance.live_port = None
    coordinator = _coordinator(
        hass, **{CONF_TRANSPORT: TRANSPORT_LEGACY_HTTP, CONF_DEVICE_TOKEN: "t"}
    )
    with pytest.raises(TimeoutError):
        coordinator._connect_session()
    assert appliance.lookups == 0


def test_moved_secure_port_skips_the_current_port_and_5684(monkeypatch) -> None:
    advertised = (MULTICAST_SECURE_PORT, OLD_PORT, NEW_PORT)
    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: (advertised, 5683))
    # The conftest stub replaces the function itself; call the real one.
    assert _moved_port(HOST, OLD_PORT) == NEW_PORT

    advertised = (MULTICAST_SECURE_PORT, OLD_PORT)
    assert _moved_port(HOST, OLD_PORT) is None


def test_an_advertisement_says_the_appliance_is_on_the_network(monkeypatch) -> None:
    """Issue #1298: the lookup's other answer. An appliance that advertises
    its ports is up, even when the port it names is the dead one; silence is
    the switched-off one."""
    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: ((OLD_PORT,), 5683))
    assert _real_moved_secure_port(HOST, OLD_PORT) == (None, True)

    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: ((), None))
    assert _real_moved_secure_port(HOST, OLD_PORT) == (None, False)


def test_moved_secure_port_reports_a_live_current_port_when_asked(monkeypatch) -> None:
    """A moved port still wins; the current one only when nothing else answers."""
    advertised: tuple[int, ...] = (OLD_PORT, NEW_PORT)
    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: (advertised, 5683))
    assert _moved_port(HOST, OLD_PORT, include_current=True) == NEW_PORT

    advertised = (OLD_PORT,)
    assert _moved_port(HOST, OLD_PORT, include_current=True) == OLD_PORT
    assert _moved_port(HOST, OLD_PORT) is None


@pytest.mark.parametrize(
    ("live", "expected"), [([OLD_PORT], OLD_PORT), ([NEW_PORT], NEW_PORT), ([], None)]
)
def test_the_probe_scan_reports_a_live_current_port_when_asked(
    monkeypatch, live: list[int], expected: int | None
) -> None:
    """A flat board advertises nothing; the ClientHello scan finding the
    stored port is a board that came up during the failed handshake."""
    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: ((), None))
    monkeypatch.setattr(probing, "_clienthello_scan", lambda host, ports, preferred: live)
    assert _moved_port(HOST, OLD_PORT, probe_scan=True, include_current=True) == expected
    if expected == OLD_PORT:
        assert _moved_port(HOST, OLD_PORT, probe_scan=True) is None


async def test_a_tv_that_came_up_during_the_handshake_is_handshaken_again(
    hass: HomeAssistant, monkeypatch
) -> None:
    """The lookup finds a TV's stored port answering: one more handshake
    there, in the same cycle, instead of a failed cycle and a wait for the next."""
    device = _scripted(monkeypatch, [TimeoutError("handshake timed out")])
    device.live_port = OLD_PORT
    coordinator = _coordinator(hass, **{CONF_DEVICE_TYPE: "tv"})

    await hass.async_add_executor_job(coordinator._connect_session)

    assert device.dialled == [OLD_PORT, OLD_PORT]
    assert coordinator._session is not None
    assert coordinator._moved_port is None


async def test_an_appliance_whose_port_still_answers_waits_for_the_next_cycle(
    hass: HomeAssistant, monkeypatch
) -> None:
    """Outside the TV family the lookup doesn't report the stored port."""
    device = _scripted(monkeypatch, [TimeoutError("handshake timed out")])
    device.live_port = OLD_PORT
    coordinator = _coordinator(hass)

    with pytest.raises(TimeoutError):
        await hass.async_add_executor_job(coordinator._connect_session)

    assert device.dialled == [OLD_PORT]
    assert device.include_current == [False]


async def test_the_handshake_in_flight_can_be_cancelled(hass: HomeAssistant, monkeypatch) -> None:
    """cancel_connect reaches the transport while its handshake runs, and
    nothing once it is over."""
    coordinator = _coordinator(hass)
    seen: list[object] = []

    class _Transport:
        def __init__(self) -> None:
            self.cancelled = 0

        def connect(self) -> None:
            seen.append(coordinator._connecting)
            coordinator.cancel_connect()

        def cancel_connect(self) -> None:
            self.cancelled += 1

        def close(self) -> None:
            pass

    transport = _Transport()
    monkeypatch.setattr(coordinator_module, "create_transport", lambda data, **kw: transport)
    monkeypatch.setattr(coordinator_module, "read_identity", lambda sess, serial: None)

    await hass.async_add_executor_job(coordinator._open_session, OLD_PORT)

    assert seen == [transport]
    assert transport.cancelled == 1
    assert coordinator._connecting is None
    coordinator.cancel_connect()
    assert transport.cancelled == 1


_real_moved_secure_port = probing.moved_secure_port


def _moved_port(*args, **kwargs) -> int | None:
    """The port half of a lookup, for the tests that are about the port."""
    return _real_moved_secure_port(*args, **kwargs)[0]


class _ScriptedAppliance(_Appliance):
    """Raises each of `failures` on successive handshakes, then connects."""

    def __init__(self, failures: list[Exception]) -> None:
        super().__init__(NEW_PORT)
        self.failures = failures

    def transport(self, data, **kwargs):
        appliance = self
        port = data[CONF_PORT]

        class _Transport:
            def connect(self) -> None:
                appliance.dialled.append(port)
                if appliance.failures:
                    raise appliance.failures.pop(0)

            def close(self) -> None:
                pass

        return _Transport()


def _scripted(monkeypatch, failures: list[Exception]) -> _ScriptedAppliance:
    device = _ScriptedAppliance(failures)
    monkeypatch.setattr(coordinator_module, "create_transport", device.transport)
    monkeypatch.setattr(probing, "moved_secure_port", device.advertised)
    monkeypatch.setattr(
        coordinator_module,
        "read_identity",
        lambda sess, serial: DeviceIdentity(
            manufacturer="Samsung Electronics",
            model="AWM-KR-M64-24-WD86",
            name="Samsung Washer",
            serial=None,
            device_id=DEVICE_ID,
        ),
    )
    return device


async def test_a_handshake_collision_is_retried_on_the_same_port(
    hass: HomeAssistant, monkeypatch
) -> None:
    """Issue #567: the appliance's own concurrent handshake clears on an
    immediate retry, so it costs neither a cycle nor a port lookup."""
    device = _scripted(monkeypatch, [PeerInitiatedHandshakeError()])
    coordinator = _coordinator(hass)

    await hass.async_add_executor_job(coordinator._connect_session)

    assert device.dialled == [OLD_PORT, OLD_PORT]
    assert device.lookups == 0
    assert coordinator._session is not None


async def test_an_alert_from_the_stored_port_does_not_look_for_a_moved_one(
    hass: HomeAssistant, monkeypatch
) -> None:
    """An appliance that answered with an alert is still on this port; only
    silence or an unreachable endpoint suggests the port moved."""
    device = _scripted(monkeypatch, [SessionError()])
    coordinator = _coordinator(hass)

    with pytest.raises(SessionError):
        await hass.async_add_executor_job(coordinator._connect_session)

    assert device.dialled == [OLD_PORT]
    assert device.lookups == 0


def test_startup_rediscovery_uses_the_stored_read_mode(hass: HomeAssistant) -> None:
    """Before the first poll, the entry's read mode decides on the probe: a
    per-href board advertises nothing in plaintext."""
    calls = []

    def _recorder(host, current, device_id=None, *, probe_scan=False, include_current=False):
        calls.append(probe_scan)
        return None, False

    with patch.object(probing, "moved_secure_port", _recorder):
        _coordinator(hass, **{CONF_DEVICE_TYPE: "washer"})._rediscover_port(40294)
        _coordinator(hass, **{CONF_READ_MODE: READ_MODE_PER_HREF})._rediscover_port(40294)
        _coordinator(hass)._rediscover_port(40294)

    assert calls == [False, True, False]


def test_a_board_proven_to_have_device0_is_not_probe_scanned(hass: HomeAssistant) -> None:
    calls = []
    coordinator = _coordinator(hass, **{CONF_READ_MODE: READ_MODE_PER_HREF})
    coordinator._flat = False  # its /device/0 answered 2.05 (_device0_answers)

    def _recorder(host, current, device_id=None, *, probe_scan=False, include_current=False):
        calls.append(probe_scan)
        return None, False

    with patch.object(probing, "moved_secure_port", _recorder):
        coordinator._rediscover_port(40294)

    assert calls == [False]


def test_ephemeral_source_port_entry_opens_session_with_no_local_port(hass: HomeAssistant) -> None:
    from custom_components.localthings.const import CONF_EPHEMERAL_SOURCE_PORT

    coordinator = _coordinator(hass, **{CONF_EPHEMERAL_SOURCE_PORT: True})
    seen_kwargs: list[dict] = []

    class _Transport:
        def connect(self):
            pass

    def _fake_create_transport(*args, **kwargs):
        seen_kwargs.append(kwargs)
        return _Transport()

    with patch(
        "custom_components.localthings.coordinator.create_transport",
        side_effect=_fake_create_transport,
    ):
        coordinator._open_session(OLD_PORT)

    assert len(seen_kwargs) == 1
    assert seen_kwargs[0].get("local_port") is None
    assert seen_kwargs[0].get("href_backoff") is coordinator._href_backoff


def test_normal_entry_opens_fixed_source_port_and_does_not_retry_ephemeral(
    hass: HomeAssistant,
) -> None:
    from custom_components.localthings.const import CONF_EPHEMERAL_SOURCE_PORT
    from custom_components.localthings.coordinator import _local_source_port

    coordinator = _coordinator(hass)
    seen_local_ports: list[int | None] = []

    class _TimeoutTransport:
        closed = False

        def connect(self):
            raise TimeoutError("appliance is off")

        def close(self):
            self.closed = True

    def _fake_create_transport(*args, **kwargs):
        seen_local_ports.append(kwargs.get("local_port"))
        return _TimeoutTransport()

    with (
        patch(
            "custom_components.localthings.coordinator.create_transport",
            side_effect=_fake_create_transport,
        ),
        pytest.raises(TimeoutError),
    ):
        coordinator._open_session(OLD_PORT)

    assert seen_local_ports == [_local_source_port(HOST, set())]
    assert CONF_EPHEMERAL_SOURCE_PORT not in coordinator._entry.data
