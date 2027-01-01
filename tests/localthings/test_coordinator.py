"""Tests for the LocalThingsCoordinator."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import cbor2
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from smartthings_local.errors import SessionClosedError, SessionError, SessionTimeoutError

from custom_components.localthings.const import (
    CONF_BYPASS_REMOTE_CONTROL,
    CONF_DEVICE_TOKEN,
    CONF_DEVICE_TYPE,
    CONF_HOST,
    CONF_LEGACY_FAMILY,
    CONF_TRANSPORT,
    DOMAIN,
    DTLS_LOCAL_PORT_BASE,
    SUMMARY_INTERVAL_S,
    TRANSPORT_LEGACY_HTTP,
)
from custom_components.localthings.coordinator import (
    _RECOVERY_RETRY_S,
    LocalThingsCoordinator,
    _local_source_port,
)
from custom_components.localthings.devices import device_info_get
from custom_components.localthings.observe import MODE_OBSERVE, MODE_POLL
from custom_components.localthings.registry.capabilities.common import (
    remote_control_enabled,
    remote_control_required_for_write,
)
from custom_components.localthings.registry.subdevices import MAIN, Subdevice

from .conftest import (
    ENTRY_DATA,
    MOCK_DEVICE_KEY,
    MOCK_MODEL,
    MOCK_SERIAL,
    FakeObserveSession,
)
from .conftest import _load_fridge_resources as _load_fridge


async def test_first_refresh_runs_discovery(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """After first refresh, coordinator.bound is populated."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.bound
    assert coordinator.data


async def test_device_info_populated(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """device_info is set from discovered resources after first refresh."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.device_info is not None
    assert any(
        DOMAIN in str(i) for i in device_info_get(coordinator.device_info, "identifiers", set())
    )


async def test_summary_interval(hass: HomeAssistant, mock_entry, mock_coordinator_session) -> None:
    """Summary poll interval is always SUMMARY_INTERVAL_S."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.update_interval == timedelta(seconds=SUMMARY_INTERVAL_S)


async def test_update_failed_on_persistent_poll_error(hass: HomeAssistant, mock_entry) -> None:
    """ConfigEntryNotReady raised when poll fails even after reconnect.

    An entry with no stored discovery snapshot has never reached this device,
    so there is nothing to load offline from (issue #295) -- it stays on HA's
    backoff rather than loading empty.
    """

    with (
        patch("custom_components.localthings.coordinator.LocalThingsCoordinator._connect_session"),
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            side_effect=RuntimeError("connection lost"),
        ),
        patch("custom_components.localthings.coordinator.LocalThingsCoordinator._close_session"),
    ):
        result = await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    # Setup fails — entry should not be in hass.data
    assert not result or mock_entry.entry_id not in hass.data.get(DOMAIN, {})


# ---------------------------------------------------------------------------
# Coverage-gap detection and the Repairs issue it raises
# ---------------------------------------------------------------------------


async def test_discovery_populates_device_type_with_no_unbound_hrefs(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """The real refrigerator fixture is a recognized type, fully covered.

    Every href in this fixture is either mapped to a capability or listed
    in capabilities.ignored — see tests/test_registry_ignored.py for the
    noise-suppression checks. If this starts failing because a genuinely
    new gap appeared, map it or ignore it rather than deleting the assertion.
    """
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.device_type_name == "refrigerator"
    assert coordinator.one_ui_version == "7.0 Refrigerator"
    assert coordinator._unbound_hrefs == []


async def test_coverage_gap_issue_absent_for_fully_covered_real_fixture(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """A recognized device with no unbound hrefs does not raise the issue."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    issue_id = f"device_gap_{mock_entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


def test_run_discovery_detects_washer_via_model_fallback(hass: HomeAssistant, mock_entry) -> None:
    """Washer hardware reports no oneUiVersion; device type must resolve
    via for_device_by_model instead of falling back to generic CAPABILITIES."""
    resources = {
        "/information/vs/0": {
            "x.com.samsung.da.modelNum": "DA_WM_TP1_21_COMMON|20375141|20010002001811424AA30217008A0000",  # noqa: E501
            "x.com.samsung.da.description": "DA_WM_TP1_21_COMMON_WW5000C/DC92-03495A_B048",
            "x.com.samsung.da.serialNum": "TEST-SERIAL",
        },
        "/otninformation/vs/0": {"otnStatus": "None"},
        "/power/vs/0": {"x.com.samsung.da.power": "On"},
    }
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._run_discovery(resources)
    assert coordinator.device_type_name == "washer"


@pytest.mark.parametrize(("known_type", "level"), [("refrigerator", "DEBUG"), (None, "WARNING")])
def test_an_unresolved_read_warns_only_for_an_untyped_entry(
    hass: HomeAssistant, caplog, known_type, level
) -> None:
    """#882: a DONGLE_0260 fridge typed at setup logged "unknown device type"
    on every start, from a read that named nothing. Only an entry never typed
    is worth the warning that asks for a report."""
    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, CONF_DEVICE_TYPE: known_type},
        unique_id="localthings_untyped_read",
        version=4,
    )
    entry.add_to_hass(hass)
    coordinator = LocalThingsCoordinator(hass, entry)
    with caplog.at_level("DEBUG"):
        coordinator._run_discovery({"/power/vs/0": {"x.com.samsung.da.power": "On"}})

    assert coordinator.device_type_name is None
    (record,) = [r for r in caplog.records if "unknown device type" in r.getMessage()]
    assert record.levelname == level


def test_run_discovery_routes_an_unmapped_legacy_family_like_any_device(
    hass: HomeAssistant,
) -> None:
    """The bridge reads every 8888 appliance through one shared table, so a
    family nobody has mapped routes on what it reports, as a DTLS board does."""
    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **ENTRY_DATA,
            CONF_TRANSPORT: TRANSPORT_LEGACY_HTTP,
            CONF_LEGACY_FAMILY: "TP6X_WASHER_NEXT",
            CONF_DEVICE_TOKEN: "tok",
        },
        unique_id="localthings_unmapped",
        version=4,
    )
    entry.add_to_hass(hass)
    resources = {
        "/information/vs/0": {
            "x.com.samsung.da.modelNum": "TP6X_WW9000|FF18E000|2001",
            "x.com.samsung.da.description": "TP6X_WASHER_NEXT",
            "x.com.samsung.da.deviceSubType": "Washer",
            "x.com.samsung.da.serialNum": "TEST-SERIAL",
        },
    }
    coordinator = LocalThingsCoordinator(hass, entry)
    coordinator._run_discovery(resources)
    assert coordinator.device_type_name == "washer"


def test_run_discovery_falls_back_to_host_for_placeholder_serial(
    hass: HomeAssistant, legacy_entry
) -> None:
    """Issue #83: the ARTIK051_DONGLE_REF firmware family reports the
    literal string 'Nothing(SVC)' as serialNum on every unit. Left as-is,
    two such units get the same device_key (which feeds both the HA
    device-registry identifier and every entity's unique_id), so the
    second one's entities silently collide and get dropped. It must be
    treated the same as an empty serial and fall back to the host."""
    resources = {
        "/information/vs/0": {
            "x.com.samsung.da.modelNum": "ARTIK051_DONGLE_REF|00127641|00080020001430300100000000000000",  # noqa: E501
            "x.com.samsung.da.description": "ARTIK_REF_17K",
            "x.com.samsung.da.serialNum": "Nothing(SVC)",
        },
        "/otninformation/vs/0": {},
    }
    coordinator = LocalThingsCoordinator(hass, legacy_entry)
    coordinator._run_discovery(resources)
    assert coordinator.device_key == legacy_entry.data[CONF_HOST]


def test_run_discovery_falls_back_to_host_for_all_f_placeholder_serial(
    hass: HomeAssistant, legacy_entry
) -> None:
    """Issue #189: the DA_WM_A51_20_COMMON (ARTIK051) laundry board family
    reports a flash-unset sentinel instead of 'Nothing(SVC)' -- every
    character the same repeated hex digit. A washer and a dryer, two
    different physical units, both reported the literal serialNum
    'FFFFFFFFFFFFFFF', so without this fallback they'd collide on
    device_key exactly like the #83 case above."""
    resources = {
        "/information/vs/0": {
            "x.com.samsung.da.modelNum": "DA_WM_A51_20_COMMON|20221341|30010102001211000103000000000000",  # noqa: E501
            "x.com.samsung.da.description": "DA_WM_A51_20_COMMON_DVE50A8800/DC92-02835A_0080",
            "x.com.samsung.da.serialNum": "FFFFFFFFFFFFFFF",
        },
        "/otninformation/vs/0": {},
    }
    coordinator = LocalThingsCoordinator(hass, legacy_entry)
    coordinator._run_discovery(resources)
    assert coordinator.device_key == legacy_entry.data[CONF_HOST]


# ---------------------------------------------------------------------------
# Identity is known before the first poll (issue #236)
# ---------------------------------------------------------------------------


def test_identity_is_resolved_before_any_poll(hass: HomeAssistant, mock_entry) -> None:
    """The coordinator mints registry keys from the entry's stored identity at
    construction time.

    `device_key` is what entity unique_ids and device identifiers are built
    from, and those are permanent. Seeding it with the host meant anything that
    registered before the first poll returned -- the connection-mode sensor
    especially, added unconditionally rather than from `bound` -- was written
    into the registry keyed on the IP address forever, then orphaned when the
    real identity showed up moments later.
    """
    coordinator = LocalThingsCoordinator(hass, mock_entry)

    assert coordinator.device_key == MOCK_DEVICE_KEY
    assert device_info_get(coordinator.device_info, "identifiers") == {(DOMAIN, MOCK_DEVICE_KEY)}
    assert device_info_get(coordinator.device_info, "model") == MOCK_MODEL
    assert (
        device_info_get(coordinator.device_info, "name") == f"Samsung Refrigerator ({MOCK_MODEL})"
    )
    assert mock_entry.data[CONF_HOST] not in str(
        device_info_get(coordinator.device_info, "identifiers")
    )


def test_identity_survives_a_first_poll_that_never_happens(hass: HomeAssistant, mock_entry) -> None:
    """A device that is slow or unreachable at startup no longer changes what
    its entities are called -- there is no placeholder left to correct."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    before = device_info_get(coordinator.device_info, "identifiers")

    coordinator._run_discovery(_load_fridge())

    assert device_info_get(coordinator.device_info, "identifiers") == before


def test_discovery_keeps_the_registered_identity(hass: HomeAssistant, mock_entry) -> None:
    """A different appliance answering on the same IP does not silently re-key
    the entry's existing devices and entities out from under the registry."""
    resources = {
        "/information/vs/0": {
            "x.com.samsung.da.modelNum": "DA_WM_TP1_21_COMMON|20375141|20010002001811424AA30217008A0000",  # noqa: E501
            "x.com.samsung.da.description": "DA_WM_TP1_21_COMMON_WW5000C/DC92-03495A_B048",
            "x.com.samsung.da.serialNum": "SOME-OTHER-APPLIANCE",
        },
        "/otninformation/vs/0": {},
    }
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._run_discovery(resources)

    assert coordinator.device_key == MOCK_DEVICE_KEY


def test_discovery_backfills_a_legacy_entry_identity(hass: HomeAssistant, legacy_entry) -> None:
    """An entry migrated from before identity was stored learns it on its
    first poll and keeps it, so the *next* restart registers the device fully
    named before any entity exists instead of renaming it a second time."""
    from custom_components.localthings.const import CONF_MODEL, CONF_SERIAL

    coordinator = LocalThingsCoordinator(hass, legacy_entry)
    coordinator._run_discovery(_load_fridge())

    assert legacy_entry.data[CONF_SERIAL] == MOCK_SERIAL
    assert legacy_entry.data[CONF_MODEL] == MOCK_MODEL
    assert legacy_entry.data[CONF_DEVICE_TYPE] == "refrigerator"


def test_run_discovery_detects_cooktop_via_resource_signature(
    hass: HomeAssistant, mock_entry
) -> None:
    """NA9300K omits oneUiVersion and information but has burner options."""
    from tests.conftest import _load_device

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._run_discovery(_load_device("cooktop"))

    assert coordinator.device_type_name == "cooktop"
    assert coordinator._unbound_hrefs == []


def test_run_discovery_detects_range_hood_via_model(hass: HomeAssistant, mock_entry) -> None:
    from tests.conftest import _load_device

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._run_discovery(_load_device("range_hood"))

    assert coordinator.device_type_name == "range_hood"
    assert coordinator._unbound_hrefs == []


def test_update_coverage_gap_issue_creates_issue_for_unknown_type(
    hass: HomeAssistant, mock_entry
) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)

    coordinator._update_coverage_gap_issue(True, [], "Test Appliance")

    issue_id = f"device_gap_{mock_entry.entry_id}"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.translation_key == "device_gap"
    assert issue.translation_placeholders == {"device_name": "Test Appliance"}
    assert issue.is_fixable is False


def test_update_coverage_gap_issue_creates_issue_for_unbound_hrefs(
    hass: HomeAssistant, mock_entry
) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)

    coordinator._update_coverage_gap_issue(False, ["/mystery/vs/0"], "Test Appliance")

    issue_id = f"device_gap_{mock_entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


def test_update_coverage_gap_issue_absent_when_fully_covered(
    hass: HomeAssistant, mock_entry
) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)

    coordinator._update_coverage_gap_issue(False, [], "Test Appliance")

    issue_id = f"device_gap_{mock_entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


def test_update_coverage_gap_issue_clears_previous_issue(hass: HomeAssistant, mock_entry) -> None:
    """A later discovery run with no gap deletes an issue raised earlier."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    issue_id = f"device_gap_{mock_entry.entry_id}"

    coordinator._update_coverage_gap_issue(True, [], "Test Appliance")
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None

    coordinator._update_coverage_gap_issue(False, [], "Test Appliance")
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


# ---------------------------------------------------------------------------
# StateCache / ObserveManager wiring
# ---------------------------------------------------------------------------


async def test_last_resources_backed_by_state_cache(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """coordinator.last_resources still returns a plain href->rep dict."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    resources = coordinator.last_resources
    assert isinstance(resources, dict)
    assert all(isinstance(v, dict) for v in resources.values())
    assert resources  # fridge fixture is non-empty


def test_logger_is_scoped_to_device_host(hass: HomeAssistant, mock_entry) -> None:
    """Every log line (coordinator's own, DataUpdateCoordinator's internal
    messages, and ObserveManager's) must identify which device it's about —
    a bare module-level logger is shared across every configured device and
    makes multi-device logs ambiguous."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)

    host = ENTRY_DATA[CONF_HOST]
    assert isinstance(host, str)
    assert coordinator._log.name.endswith(host)
    assert coordinator.logger is coordinator._log
    assert coordinator._observe.log is coordinator._log


def test_cache_changes_coalesce_into_a_single_push(hass: HomeAssistant, mock_entry) -> None:
    """A poll/sweep cycle applying many hrefs in a tight loop must not
    schedule one hass.add_job push per href — only one push per burst."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)

    with patch.object(hass, "add_job") as mock_add_job:
        coordinator._on_cache_changed(True, "poll")
        coordinator._on_cache_changed(True, "poll")
        coordinator._on_cache_changed(True, "poll")

        assert mock_add_job.call_count == 1

        coordinator._push_cache_snapshot()

        coordinator._on_cache_changed(True, "poll")

        assert mock_add_job.call_count == 2


async def test_push_does_not_postpone_the_summary_poll(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """async_set_updated_data reschedules the next poll a full interval out,
    so pushes arriving faster than that would starve the summary poll. A
    push must reach listeners and leave the poll schedule alone."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    scheduled = coordinator._unsub_refresh
    assert scheduled is not None
    coordinator.last_update_success = False

    updates: list[None] = []
    unsub = coordinator.async_add_listener(lambda: updates.append(None))
    try:
        coordinator.data = {}
        coordinator._push_cache_snapshot()
    finally:
        unsub()

    assert updates
    assert coordinator.data
    assert coordinator._unsub_refresh is scheduled
    assert coordinator.last_update_success is False


async def test_enters_poll_mode_when_no_notifies_arrive(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """No fake notifies are sent, so the grace period should time out
    and the coordinator should stay in poll mode (unchanged behavior)."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.observe_mode == MODE_POLL


async def test_enters_observe_mode_when_hot_warm_hrefs_notify(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs

    # try_enter_observe_mode clears prior notifications before it
    # subscribes, then checks the notified fraction after the grace-period
    # sleep — a notify counts as long as it arrives in that window, not
    # specifically during the sleep itself. The fake session delivers one
    # synchronously from subscribe() for every href it subscribes to (see
    # FakeObserveSession.notify_on_subscribe in conftest.py), which lands
    # it in that window by construction rather than by timing.
    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )

    assert entered is True
    assert coordinator._observe.mode == MODE_OBSERVE


async def test_reconnect_while_observe_mode_downgrades_to_poll(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session, fridge_resources
) -> None:
    """A poll-failure-triggered reconnect while in observe mode must tear
    down the (now stale) observe state rather than leave it dangling on a
    dead session — see _async_update_data's reconnect branch.

    After the reconnect the coordinator should be back in poll mode, which
    hands recovery to the existing _maybe_retry_observe_mode path so it
    re-subscribes on the live session on its next eligible cycle.
    """
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs

    # Get the coordinator into observe mode the same way
    # test_enters_observe_mode_when_hot_warm_hrefs_notify does.
    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )
    assert entered is True
    assert coordinator.observe_mode == MODE_OBSERVE

    # Simulate the existing "poll failed, reconnecting" branch: _poll_once
    # fails once (triggering the reconnect/backoff path), then succeeds.
    # The device stops notifying on subscribe, so the immediate resubscribe
    # attempt this now triggers gets nothing back and mode stays 'poll' —
    # this test only asserts the tear-down half of the fix;
    # test_reconnect_from_observe_mode_resubscribes_immediately covers the
    # successful-immediate-resubscribe half.
    fake.notify_on_subscribe = None
    with (
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            side_effect=[RuntimeError("connection lost"), fridge_resources],
        ),
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new=AsyncMock(),
        ),
    ):
        await coordinator.async_request_refresh()
        await hass.async_block_till_done()

    assert coordinator._observe.mode == MODE_POLL


async def test_total_poll_failure_downgrades_observe_mode_to_poll(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session, fridge_resources
) -> None:
    """A device that drops off the network entirely -- both the poll and its
    reconnect retry fail -- must not leave the connection-mode sensor
    reporting 'Push' forever (issue #287). Only the *successful* reconnect
    branch used to touch observe mode (see
    test_reconnect_while_observe_mode_downgrades_to_poll); this covers the
    branch where the device stays unreachable."""
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs

    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )
    assert entered is True
    assert coordinator.observe_mode == MODE_OBSERVE

    with (
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            side_effect=[RuntimeError("connection lost"), RuntimeError("still lost")],
        ),
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new=AsyncMock(),
        ),
    ):
        await coordinator.async_request_refresh()
        await hass.async_block_till_done()

    # The update still "succeeds" with the last-known snapshot (issue #254's
    # degraded-data path) -- but the connection mode must reflect reality
    # now, not the stale OBSERVE state from before the outage.
    assert coordinator.observe_mode == MODE_POLL
    assert coordinator.last_update_success is True


def test_defer_reconnect_for_reconnects_immediately_on_a_confirmed_dead_session(
    hass: HomeAssistant, mock_entry
) -> None:
    """smartthings-local >= 0.1.6 raises SessionClosedError -- a
    ConnectionError, not a TimeoutError -- the moment a dead reader thread
    is confirmed, instead of the old behavior of letting the request hang
    out to its own timeout and surface as an ambiguous TimeoutError.
    _defer_reconnect_for must never extend the block-ACK tolerance to a
    failure this unambiguous; see its docstring for the full reasoning."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._discovered = True

    assert coordinator._defer_reconnect_for(SessionClosedError()) is False


def test_defer_reconnect_for_still_tolerates_an_ambiguous_timeout(
    hass: HomeAssistant, mock_entry
) -> None:
    """The other half of the same distinction: a plain block-ACK timeout --
    still a TimeoutError, including smartthings-local's own
    SessionTimeoutError subclass -- keeps its multi-cycle tolerance rather
    than being swept into the immediate-reconnect path above."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._discovered = True

    for _ in range(coordinator._POLL_TIMEOUT_LIMIT - 1):
        assert coordinator._defer_reconnect_for(SessionTimeoutError()) is True
    assert coordinator._defer_reconnect_for(SessionTimeoutError()) is False


class _HalfDeadSession:
    """A session whose /device/0 transfer times out, and whose /oic/d
    either answers (`answers=True`, a slow transfer) or times out too (the
    half-dead session of issue #507)."""

    def __init__(self, answers: bool) -> None:
        self.answers = answers
        self.reads: list[list[str]] = []

    def pace(self) -> None:
        pass

    def read(self, path_segs, timeout=None):
        self.reads.append(list(path_segs))
        if list(path_segs) == ["oic", "d"] and self.answers:
            return 0x45, {"n": "Range"}
        raise SessionTimeoutError()


def test_poll_timeout_on_a_half_dead_session_closes_it_at_once(
    hass: HomeAssistant, mock_entry
) -> None:
    """Issue #507: when the probe gets no answer either, the timeout must
    not count toward the slow-transfer tolerance. It surfaces as a
    non-TimeoutError so _defer_reconnect_for reconnects this cycle."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._discovered = True
    sess = _HalfDeadSession(answers=False)
    coordinator._session = cast(Any, sess)

    with (
        patch.object(coordinator, "_close_session") as mock_close,
        pytest.raises(RuntimeError) as err,
    ):
        coordinator._poll_once()

    assert sess.reads == [["device", "0"], ["oic", "d"]]
    mock_close.assert_called_once()
    assert coordinator._defer_reconnect_for(err.value) is False


def test_poll_timeout_on_a_slow_session_keeps_the_tolerance(
    hass: HomeAssistant, mock_entry
) -> None:
    """When the probe answers, the transfer was merely slow: the
    TimeoutError goes through untouched and the session stays open, which
    keeps the dishwasher fix from 569029c."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._discovered = True
    sess = _HalfDeadSession(answers=True)
    coordinator._session = cast(Any, sess)

    with (
        patch.object(coordinator, "_close_session") as mock_close,
        pytest.raises(TimeoutError),
    ):
        coordinator._poll_once()

    assert sess.reads == [["device", "0"], ["oic", "d"]]
    mock_close.assert_not_called()


@pytest.mark.parametrize(
    ("error", "expected"),
    [(None, "session closed in"), (OSError("gone"), "closing the session failed: OSError('gone')")],
)
async def test_closing_the_session_is_logged(
    hass: HomeAssistant, mock_entry, caplog, error, expected
) -> None:
    """A log of a Core shutdown shows how far the close got (#1395)."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._session = MagicMock(close=MagicMock(side_effect=error))
    with caplog.at_level(logging.DEBUG, logger="custom_components.localthings"):
        await coordinator.async_close()
    assert coordinator._session is None
    assert caplog.text.index(" closing\n") < caplog.text.index(expected)


def test_poll_timeout_before_discovery_skips_the_probe(hass: HomeAssistant, mock_entry) -> None:
    """Before discovery a timeout reconnects regardless, so the probe would
    only add its wait to entry setup."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    sess = _HalfDeadSession(answers=False)
    coordinator._session = cast(Any, sess)

    with pytest.raises(TimeoutError):
        coordinator._poll_once()

    assert sess.reads == [["device", "0"]]


async def test_lone_poll_timeout_keeps_observe_mode(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """A poll TimeoutError that reaches _defer_reconnect_for has already
    passed the liveness probe in _poll_once, so it is a slow transfer: one
    of them must not reconnect or downgrade. This is what keeps a slow
    dishwasher from tearing down a healthy observe session every cycle."""
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs

    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )
    assert entered is True
    assert coordinator.observe_mode == MODE_OBSERVE

    with (
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            side_effect=TimeoutError("GET /device/0 block 11 timeout"),
        ),
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._close_session",
        ) as mock_close,
    ):
        await coordinator.async_request_refresh()
        await hass.async_block_till_done()

    assert coordinator.observe_mode == MODE_OBSERVE
    mock_close.assert_not_called()


async def test_poll_timeout_reconnects_after_consecutive_limit(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session, fridge_resources
) -> None:
    """A run of consecutive slow-transfer timeouts in observe mode still
    escalates to a reconnect once it reaches the limit."""
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs

    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )
    assert entered is True
    assert coordinator.observe_mode == MODE_OBSERVE

    # Call _async_update_data directly rather than via
    # async_request_refresh() — the coordinator's built-in debouncer
    # (REQUEST_REFRESH_DEFAULT_COOLDOWN, real wall-clock seconds) would
    # otherwise coalesce these rapid-fire calls into far fewer than the
    # consecutive-timeout count this test needs to exercise.
    with patch(
        "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
        side_effect=TimeoutError("GET /device/0 block 11 timeout"),
    ):
        for _ in range(coordinator._POLL_TIMEOUT_LIMIT - 1):
            await coordinator._async_update_data()
            assert coordinator.observe_mode == MODE_OBSERVE

    # The final consecutive timeout crosses the limit and triggers the
    # existing reconnect path, which then succeeds and downgrades. The
    # device stops notifying on subscribe, so the resubscribe attempt that
    # follows the reconnect finds nothing and mode stays 'poll'.
    fake.notify_on_subscribe = None
    with (
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            side_effect=[TimeoutError("GET /device/0 block 11 timeout"), fridge_resources],
        ),
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new=AsyncMock(),
        ),
    ):
        await coordinator._async_update_data()

    assert coordinator.observe_mode == MODE_POLL


async def test_notify_does_not_reset_poll_timeout_count(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session, fridge_resources
) -> None:
    """A notify proves the appliance still pushes, not that it still answers
    requests (issue #507): a range kept notifying on a session no GET got
    through on, and resetting the count on each notify kept that session
    from ever being reconnected."""
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs

    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )
    assert entered is True

    with patch(
        "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
        side_effect=TimeoutError("GET /device/0 block 11 timeout"),
    ):
        for _ in range(coordinator._POLL_TIMEOUT_LIMIT - 1):
            fake.on_notification(hrefs[0], cbor2.dumps({"notified": True}))
            await coordinator._async_update_data()
    assert coordinator._consecutive_poll_timeouts == coordinator._POLL_TIMEOUT_LIMIT - 1

    fake.on_notification(hrefs[0], cbor2.dumps({"notified": True}))
    fake.notify_on_subscribe = None
    with (
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            side_effect=[TimeoutError("GET /device/0 block 11 timeout"), fridge_resources],
        ) as mock_poll,
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new=AsyncMock(),
        ),
    ):
        await coordinator._async_update_data()

    assert mock_poll.call_count == 2, "the limit-reaching timeout must reconnect"
    assert coordinator._consecutive_poll_timeouts == 0


async def test_reconnect_from_observe_mode_resubscribes_immediately(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session, fridge_resources
) -> None:
    """A reconnect just proved the session is healthy, so the coordinator
    must attempt resubscribe in the same update cycle rather than waiting
    for the 600s poll-mode retry timer (_RECOVERY_RETRY_S) — that timer
    exists to throttle devices that never had observe working at all, not
    ones that just proved their session works."""
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs

    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )
    assert entered is True
    assert coordinator.observe_mode == MODE_OBSERVE

    # If a stale retry timer (rather than an immediate resubscribe) were
    # driving recovery, mode would still be 'poll' right after this single
    # refresh call — the 600s gate wouldn't have elapsed yet.
    with (
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            side_effect=[RuntimeError("connection lost"), fridge_resources],
        ),
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new=AsyncMock(),
        ),
    ):
        await coordinator.async_request_refresh()
        await hass.async_block_till_done()

    assert coordinator.observe_mode == MODE_OBSERVE


async def test_attempt_observe_mode_skips_a_transport_with_no_observe(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """The 8888 bridge is request/response and says so with
    `supports_observe = False`. Before this, the subscribe burst still ran
    every cycle and every href logged a warning for a capability the
    transport had never claimed -- four of them every ten minutes, forever,
    against a real appliance."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator._session.supports_observe = False  # ty: ignore[invalid-assignment]

    with patch.object(coordinator._observe, "subscribe_hrefs") as subscribe:
        await coordinator._attempt_observe_mode()

    assert subscribe.called is False
    assert coordinator.observe_mode == MODE_POLL


async def test_attempt_observe_mode_discards_stale_commit_after_session_swap(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """A reconnect (the poll path's own, or a command's retry) can swap
    self._session while this attempt's grace wait is in flight -- it runs
    without holding _session_lock precisely so a write isn't blocked behind
    it (issue #294). Committing observe mode against the now-stale local
    `sess` reference would claim "Push" on a session that's already gone,
    with nothing left to notice -- the identity re-check under the lock
    right before committing must catch this and abandon instead.

    The new session is never-tried, though, not just abandoned: it must
    flag an immediate resubscribe rather than let _last_observe_attempt_ts
    (stamped for the now-abandoned attempt) throttle it for up to
    _RECOVERY_RETRY_S.

    Simulates the swap from inside await_observe_notifies itself rather
    than via real concurrency: subscribe_hrefs (and its lock) has already
    returned by the time that call runs, so this lands exactly in the
    window the identity check exists to cover, deterministically."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator._resubscribe_due is False

    other = FakeObserveSession()

    def _swap_session_mid_wait(subscribed, grace_period_s, success_fraction=None):
        coordinator._session = other  # ty: ignore[invalid-assignment]
        return True

    with patch.object(
        coordinator._observe, "await_observe_notifies", side_effect=_swap_session_mid_wait
    ):
        await coordinator._attempt_observe_mode()

    assert coordinator.observe_mode == MODE_POLL
    assert coordinator._observe.subscribed_hrefs == set()
    assert coordinator._observe._refresh_thread is None
    assert coordinator._resubscribe_due is True


async def test_attempt_observe_mode_survives_a_failed_reconnect(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """The session was closed out from under this attempt concurrently
    (rare, but real -- see the docstring above), and the reconnect it tries
    on the way back in fails too (smartthings-local >= 0.1.3's redacted
    SessionError, or any other exception). That must not escape
    _async_update_data uncaught: it should land in the same "give up on
    push this cycle" state the subscribe-failed and stale-session branches
    already produce, not skip this integration's own logging/state handling
    entirely."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator._session = None
    coordinator._reconnect_times = []

    with patch.object(
        coordinator,
        "_connect_session",
        side_effect=SessionError(),
    ):
        await coordinator._attempt_observe_mode()  # must not raise

    assert coordinator.observe_mode == MODE_POLL
    assert coordinator._observe.subscribed_hrefs == set()
    assert coordinator._resubscribe_due is False
    # Not the poll path's own reconnect-frequency window (see the fix's
    # comment) -- this failure must not count toward it.
    assert coordinator._reconnect_times == []


async def test_maybe_retry_observe_mode_uses_most_recent_attempt_not_just_mode_change(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """_set_mode only stamps last_mode_change_ts on an actual transition,
    so a device that never successfully enters observe mode leaves that
    timestamp stuck at construction time forever -- a failed attempt keeps
    calling _set_mode(MODE_POLL) while already in MODE_POLL, a no-op.
    Gating solely on that timestamp would make the 600s throttle open once
    and then never close again, re-attempting (and paying the subscribe
    burst) on every single poll cycle instead of every _RECOVERY_RETRY_S."""
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.observe_mode == MODE_POLL  # never notified during setup

    # Simulate exactly the scenario above: mode_change_ts is old (as it
    # would be forever, for a device that never gets push), but an attempt
    # really did just run.
    coordinator._observe.last_mode_change_ts = time.monotonic() - _RECOVERY_RETRY_S - 1
    coordinator._last_observe_attempt_ts = time.monotonic()

    with patch.object(fake, "subscribe") as mock_subscribe:
        await coordinator._maybe_retry_observe_mode()

    mock_subscribe.assert_not_called()


async def test_maybe_retry_observe_mode_also_respects_a_mode_change_outside_an_attempt(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """The mirror of the case above: last_mode_change_ts can be the more
    recent of the two as well, e.g. right after the poll or command path's
    own downgrade (neither goes through _attempt_observe_mode, so neither
    stamps _last_observe_attempt_ts). Dropping last_mode_change_ts from the
    max() would let a device that was *just* downgraded get re-attempted
    immediately instead of respecting _RECOVERY_RETRY_S."""
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.observe_mode == MODE_POLL

    coordinator._last_observe_attempt_ts = time.monotonic() - _RECOVERY_RETRY_S - 1
    coordinator._observe.last_mode_change_ts = time.monotonic()

    with patch.object(fake, "subscribe") as mock_subscribe:
        await coordinator._maybe_retry_observe_mode()

    mock_subscribe.assert_not_called()


async def test_attempt_observe_mode_releases_lock_before_the_grace_wait(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """The subscribe burst holds _session_lock (it touches the session);
    the grace wait after it must not, or a command write could stall
    behind up to _OBSERVE_GRACE_PERIOD_S of an unrelated observe-mode-entry
    attempt (issue #294). By construction, subscribe_hrefs's own
    `async with self._session_lock:` has already exited by the time
    await_observe_notifies is even called -- checked here rather than
    inferred from timing."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    locked_during_wait = {"value": None}

    def _check_lock(subscribed, grace_period_s, success_fraction=None):
        locked_during_wait["value"] = coordinator._session_lock.locked()
        return True

    with patch.object(coordinator._observe, "await_observe_notifies", side_effect=_check_lock):
        await coordinator._attempt_observe_mode()

    assert locked_during_wait["value"] is False


async def test_attempt_observe_mode_holds_lock_during_the_subscribe_burst(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """The other half of the split above: the subscribe burst does touch
    the session, so it must hold _session_lock -- that's what actually
    stops a concurrent close from landing mid-subscribe (issue #294)."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    locked_during_subscribe = {"value": None}
    real_subscribe_hrefs = coordinator._observe.subscribe_hrefs

    def _check_lock(session, hrefs):
        locked_during_subscribe["value"] = coordinator._session_lock.locked()
        return real_subscribe_hrefs(session, hrefs)

    with patch.object(coordinator._observe, "subscribe_hrefs", side_effect=_check_lock):
        await coordinator._attempt_observe_mode()

    assert locked_during_subscribe["value"] is True


async def test_sweep_mismatch_never_downgrades_a_live_observe_session(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """A sweep/cache mismatch is diagnostic-only (see test_observe.py) —
    it must never tear down a still-live OBSERVE session. The sweep
    already re-applies the authoritative state to the cache regardless of
    mode, so a downgrade would only throw away working push coverage on
    every other subscribed href without fixing anything."""
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs
    assert len(hrefs) >= 2

    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )
    assert entered is True
    assert coordinator.observe_mode == MODE_OBSERVE

    # A sweep result disagreeing with the cache on every subscribed href —
    # previously treated as a device-wide miss and downgraded.
    stale_sweep = {href: {"notified": False} for href in hrefs}

    with patch(
        "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
        return_value=stale_sweep,
    ):
        await coordinator.async_request_refresh()
        await hass.async_block_till_done()

    assert coordinator.observe_mode == MODE_OBSERVE
    # The mismatch is diagnostic-only, but the sweep result still won —
    # the cache reflects the latest authoritative state either way.
    assert coordinator.last_resources[hrefs[0]]["notified"] is False


async def test_sweep_mismatch_forces_subpolls_on_a_live_observe_session(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """A sweep/cache mismatch on a live observe session must not tear
    anything down, but it should trigger extra hot/warm subpolls this
    cycle — the bounded fallback for a channel gone silent without a
    reconnect (e.g. lost internet on an otherwise-live local session)."""
    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs
    assert len(hrefs) >= 2

    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )
    assert entered is True
    assert coordinator.observe_mode == MODE_OBSERVE

    stale_sweep = {href: {"notified": False} for href in hrefs}

    with (
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            return_value=stale_sweep,
        ),
        patch.object(
            LocalThingsCoordinator,
            "_run_subpolls",
            new_callable=AsyncMock,
        ) as mock_subpolls,
    ):
        await coordinator.async_request_refresh()
        await hass.async_block_till_done()

    mock_subpolls.assert_called_once_with(force=True)


async def _cancel_background_subpolls(coordinator: LocalThingsCoordinator) -> None:
    """Setup starts `_run_subpolls` as a background task. Tests that drive
    it directly have to cancel that one first, or a patched
    `_poll_hrefs_blocking` also captures its batches."""
    task = coordinator._subpoll_task
    if task is None:
        return
    task.cancel()
    coordinator._subpoll_task = None
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_cancelled_subpoll_keeps_the_session_lock_until_its_read_returns(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """Cancelling an executor job doesn't stop its thread. The summary poll
    cancels the sub-poll and then takes the lock, so the lock must stay held
    until the in-flight read returns, or two threads share one session."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    await _cancel_background_subpolls(coordinator)
    assert coordinator._hot_hrefs

    reading = threading.Event()
    release = threading.Event()
    stops: list[threading.Event] = []

    def _slow_read(hrefs, *, stop, **_options):
        stops.append(stop)
        reading.set()
        release.wait(5)
        return {}

    def _in_a_thread(target, *args):
        # The test hass runs executor jobs inline; this needs a real thread.
        return hass.loop.run_in_executor(None, target, *args)

    with (
        patch.object(coordinator, "_poll_hrefs_blocking", side_effect=_slow_read),
        patch.object(hass, "async_add_executor_job", side_effect=_in_a_thread),
        patch.object(coordinator, "_SUBPOLL_STEP_S", 0.01),
    ):
        task = hass.async_create_task(coordinator._run_subpolls())
        assert await hass.loop.run_in_executor(None, reading.wait, 5)
        task.cancel()
        await asyncio.wait({task}, timeout=0.2)

        assert coordinator._session_lock.locked()
        assert stops[0].is_set()

        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert task.cancelled()
    assert not coordinator._session_lock.locked()


def test_poll_hrefs_blocking_stops_between_hrefs(hass: HomeAssistant, mock_entry) -> None:
    """A cancelled sub-poll's thread finishes the read in flight and skips
    the rest of its batch, so the summary poll it holds up waits for one
    read, not the whole batch."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    stop = threading.Event()
    reads: list[list[str]] = []

    class _Session:
        def pace(self) -> None:
            pass

        def read(self, path, timeout):
            reads.append(path)
            stop.set()
            return 0x45, {}

    coordinator._session = cast(Any, _Session())
    coordinator._poll_hrefs_blocking(["/a/vs/0", "/b/vs/0", "/c/vs/0"], apply=False, stop=stop)

    assert reads == [["a", "vs", "0"]]


def test_poll_hrefs_blocking_stops_when_the_session_is_dropped(
    hass: HomeAssistant, mock_entry
) -> None:
    """async_close cancels a sub-poll without waiting for its thread, then
    drops the session. The thread used to read on and hit None."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    reads: list[list[str]] = []

    class _Session:
        def pace(self) -> None:
            pass

        def read(self, path, timeout):
            reads.append(path)
            coordinator._session = None
            return 0x45, {}

    coordinator._session = cast(Any, _Session())
    coordinator._poll_hrefs_blocking(["/a/vs/0", "/b/vs/0"], apply=False)

    assert reads == [["a", "vs", "0"]]


async def test_observe_mode_subpolls_only_silent_hrefs(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """Issue #92: subscribed-but-silent hrefs keep the hot/warm cadence
    instead of waiting for the 30s sweep."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    await _cancel_background_subpolls(coordinator)
    assert coordinator._hot_hrefs
    silent = coordinator._hot_hrefs[0]
    coordinator._observe.mode = MODE_OBSERVE
    coordinator._observe.fallback_hrefs = {silent}

    polled: list[list[str]] = []

    def _capture(hrefs, **_):
        polled.append(list(hrefs))

    with (
        patch.object(coordinator, "_poll_hrefs_blocking", side_effect=_capture),
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new_callable=AsyncMock,
        ),
    ):
        await coordinator._run_subpolls()

    assert polled
    for batch in polled:
        assert set(batch) == {silent}


async def test_observe_mode_skips_subpolls_when_nothing_is_silent(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """The observe-mode no-op stays in place when every subscribed href
    actually notified -- issue #92 only keeps the silent ones on poll."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    await _cancel_background_subpolls(coordinator)
    coordinator._observe.mode = MODE_OBSERVE
    coordinator._observe.fallback_hrefs = set()

    with (
        patch.object(coordinator, "_poll_hrefs_blocking") as mock_poll,
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new_callable=AsyncMock,
        ) as mock_sleep,
    ):
        await coordinator._run_subpolls()

    mock_poll.assert_not_called()
    mock_sleep.assert_not_called()


async def test_observe_mode_skips_empty_subpoll_slots(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """Once hot is empty, odd slots would otherwise take the session lock
    and dispatch a no-op executor job. Skip those."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    await _cancel_background_subpolls(coordinator)
    coordinator._observe.mode = MODE_OBSERVE
    coordinator._hot_hrefs = []
    coordinator._warm_hrefs = ["/warm/vs/0"]
    coordinator._observe.fallback_hrefs = {"/warm/vs/0"}

    polled: list[list[str]] = []

    def _capture(hrefs, **_):
        polled.append(list(hrefs))

    with (
        patch.object(coordinator, "_poll_hrefs_blocking", side_effect=_capture),
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new_callable=AsyncMock,
        ),
    ):
        await coordinator._run_subpolls()

    assert polled
    for batch in polled:
        assert batch == ["/warm/vs/0"]


@pytest.mark.parametrize(
    ("hot_s", "warm_s", "flat", "starts"),
    [
        # A range: the warm pass overruns its slot a little, and the next
        # pass follows at once instead of 3 s later.
        (1.0, 2.25, False, [3, 6, 9.25, 12, 15.25, 18, 21.25, 24, 27.25]),
        # A pass a whole slot late rests a step, as a flat board always does.
        (14.0, 0.0, False, [3, 20, 37, 54, 71, 88, 105, 122, 139]),
        (1.0, 0.0, True, [3, 7, 11, 15, 19, 23, 27, 31, 35]),
    ],
)
async def test_subpoll_passes_keep_to_their_slots(
    hass: HomeAssistant, mock_entry, hot_s, warm_s, flat, starts
) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = flat
    coordinator._hot_hrefs = ["/hot/vs/0"]
    coordinator._warm_hrefs = ["/warm/vs/0"]
    now = 100.0
    passes: list[float] = []

    async def _sleep(delay: float) -> None:
        nonlocal now
        now += delay

    async def _read(hrefs, limits, **_):
        nonlocal now
        if "/hot/vs/0" in hrefs:
            passes.append(now - 100.0)
            now += hot_s
        if "/warm/vs/0" in hrefs:
            now += warm_s
        return {}, 0.0

    with (
        patch.object(coordinator, "_SUBPOLL_STEP_S", 3.0),
        patch.object(coordinator, "_async_subpoll_batch", side_effect=_read),
        patch(
            "custom_components.localthings.coordinator.time",
            SimpleNamespace(monotonic=lambda: now),
        ),
        patch("custom_components.localthings.coordinator.asyncio.sleep", side_effect=_sleep),
    ):
        await coordinator._run_subpolls()

    assert passes == starts


async def test_write_marks_href_pending_before_post(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """async_send_command must call mark_write_pending before POSTing so a
    slow-to-settle device can't immediately revert the optimistic write --
    and it must guard the write's actual target href (write_fn's own
    path_segs), not bound_entity.href. Those differ for a composite entity
    like the AC's ClimateDesc (bound to /mode/vs/0, but writing power/temp/
    fan/swing/preset to their own sibling hrefs) -- guarding the bound href
    protected the wrong resource and left the one the entity actually
    displays from unprotected (issues #17/#53)."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    def _write_fn(payload, rep, href=None):
        return (["some", "path"], {"value": payload})

    desc = NumberDesc(key="test", field="value", write_fn=_write_fn)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)

    with patch.object(fake, "subscribe"):
        fake.write = lambda *a, **k: (0x44, None)
        await coordinator.async_send_command(bound, 5)

    assert coordinator._observe._settle_until.get("/some/path") is not None
    assert coordinator._observe._settle_until.get("/test/vs/0") is None


async def test_send_command_applies_write_optimistically_before_settling(
    hass: HomeAssistant,
    mock_entry,
    mock_coordinator_observe_session,
) -> None:
    """The cache must reflect a write immediately at the write's actual
    target href (write_fn's path_segs) -- not bound_entity.href, which
    differs for a composite entity like the AC's ClimateDesc -- and stay put
    against a stale echo for the rest of the settle window there.

    Applying the optimistic value to bound_entity.href instead is exactly
    how issues #17/#53 survived the original optimistic-apply fix (issue
    #27): the bound href got a harmless (if nonsensical) optimistic merge,
    while the resource the entity actually reads from for its displayed
    state never got one and stayed stale until the next real read of it."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    def _write_fn(payload, rep, href=None):
        return (["some", "path"], {"value": payload})

    desc = NumberDesc(key="test", field="value", write_fn=_write_fn)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)

    with patch.object(fake, "subscribe"):
        fake.write = lambda *a, **k: (0x44, None)
        await coordinator.async_send_command(bound, 5)

    # The optimistic value is visible right away at the write's real
    # target, not the bound href.
    assert coordinator._cache.get("/some/path") == {"value": 5}
    assert coordinator._cache.get("/test/vs/0") != {"value": 5}

    # A stale update racing in behind the write (e.g. a poll/notify that
    # was already in flight before the PUT) must not clobber it while the
    # settle window is open.
    applied = coordinator._observe.apply("/some/path", {"value": 0}, source="observe")
    assert applied is False
    assert coordinator._cache.get("/some/path") == {"value": 5}


async def test_optimistic_fn_shapes_the_cache_but_not_the_wire_body(
    hass: HomeAssistant,
    mock_entry,
    mock_coordinator_observe_session,
) -> None:
    """A write the device reports in fields it doesn't accept (the paired
    hood's timer, #677) shows those fields at once, without sending them."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    options = "x.com.samsung.da.options"
    coordinator._cache.apply_rep(
        "/some/path", {options: ["Set_0", "Current_0", "Other_1"]}, source="test"
    )

    def _write_fn(payload, rep, href=None):
        return (["some", "path"], {options: [f"Set_{payload}"]})

    def _optimistic_fn(body):
        return {**body, options: [*body[options], f"Current_{body[options][0][4:]}"]}

    desc = NumberDesc(
        key="test",
        field=options,
        write_fn=_write_fn,
        optimistic_fn=_optimistic_fn,
    )
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)
    sent = []

    with patch.object(fake, "subscribe"):
        fake.write = lambda path, body, **k: sent.append(body) or (0x44, None)
        await coordinator.async_send_command(bound, 5)

    assert sent == [{options: ["Set_5"]}]
    # The extra token survives the merge with the cached options.
    assert coordinator._cache.get("/some/path") == {options: ["Set_5", "Current_5", "Other_1"]}


async def test_write_only_button_does_not_manufacture_cache_state(
    hass: HomeAssistant,
    mock_entry,
    mock_coordinator_observe_session,
) -> None:
    """A command-only field the appliance never returns must not survive as
    optimistic cache state or gain a settle guard that blocks its empty GET."""
    from custom_components.localthings.registry.capabilities import range as range_caps
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import ButtonDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator._cache.apply_rep(
        "/configuration/vs/0",
        {"rt": ["x.com.samsung.da.configuration"]},
        source="test",
    )
    desc = range_caps.RANGE_CLOCK_SYNC.entities[0]
    assert isinstance(desc, ButtonDesc)
    bound = BoundEntity(
        href="/configuration/vs/0",
        capability=range_caps.RANGE_CLOCK_SYNC,
        desc=desc,
    )

    with (
        patch.object(fake, "subscribe"),
        patch.object(coordinator, "async_request_refresh", new_callable=AsyncMock),
    ):
        fake.write = lambda *a, **k: (0x44, None)
        await coordinator.async_send_command(bound, desc.payload)

    assert coordinator._cache.get("/configuration/vs/0") == {
        "rt": ["x.com.samsung.da.configuration"]
    }
    assert coordinator._observe._settle_until.get("/configuration/vs/0") is None


async def test_climate_power_write_applies_to_its_own_href_not_bound_href(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """Regression for issues #17/#53, using the real AC capability. The
    composite climate entity binds /mode/vs/0 (airconditioner.CLIMATE.href),
    but a power command's write_fn (airconditioner._climate_write) targets
    the sibling /power/vs/0 -- the href climate.py's `_is_on()` actually reads.
    The optimistic value and settle guard must land there, not on the bound
    /mode/vs/0, or the entity never sees the write and shows stale state
    until the next unrelated read of /power/vs/0."""
    from custom_components.localthings.registry.capabilities import airconditioner
    from custom_components.localthings.registry.discovery import BoundEntity

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    climate_href = airconditioner.CLIMATE.href
    assert climate_href is not None
    bound = BoundEntity(
        href=climate_href,
        capability=coordinator.bound[0].capability,
        desc=airconditioner.CLIMATE.entities[0],
    )

    with patch.object(fake, "subscribe"):
        fake.write = lambda *a, **k: (0x44, None)
        await coordinator.async_send_command(bound, ("power", True))

    assert (coordinator._cache.get("/power/vs/0") or {}).get("x.com.samsung.da.power") == "On"
    assert "x.com.samsung.da.power" not in (coordinator._cache.get(climate_href) or {})
    assert coordinator._observe._settle_until.get("/power/vs/0") is not None


async def test_send_command_survives_stale_confirm_poll(
    hass: HomeAssistant,
    mock_entry,
    mock_coordinator_observe_session,
    fridge_resources,
) -> None:
    """The settle window must outlast the confirm poll async_send_command
    triggers via async_request_refresh(), not just DEFAULT_SETTLE_S's fixed
    few seconds (issue #9). Some devices settle a write internally slower
    than that refresh's own round trip -- issue #9's washer packs cycle/
    detergent/softener selection into /course/vs/0's shared options[]
    array, which visibly takes a few seconds of validation/dispenser
    movement to catch up, unlike /washer/vs/0's plain temperature/spin
    fields on the same device, which confirm instantly. A confirm poll that
    lands before the device has caught up is stale, and a settle window
    sized only to the fixed default (rather than the PUT+poll round trip)
    expires before that poll even returns, so the stale read lands
    unprotected and reverts the optimistic value -- self-correcting again
    only once a later poll finally sees the real change. That reads to a
    user as the write reverting, then reapplying itself, a few seconds
    later."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    def _write_fn(payload, rep, href=None):
        return (["test", "vs", "0"], {"value": payload})

    desc = NumberDesc(key="test", field="value", write_fn=_write_fn)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)

    def _stale_confirm_poll():
        # Stand-in for the write's own confirming /device/0 poll racing
        # against a stale read for the same href -- the device's internal
        # state hasn't caught up to the write yet, even though it will a
        # little later.
        coordinator._observe.apply("/test/vs/0", {"value": 0}, source="poll")
        return fridge_resources

    with (
        patch.object(fake, "subscribe"),
        patch.object(LocalThingsCoordinator, "_poll_once", side_effect=_stale_confirm_poll),
    ):
        fake.write = lambda *a, **k: (0x44, None)
        await coordinator.async_send_command(bound, 5)

    # The optimistic value is visible right away and survived the stale
    # confirm-poll race triggered by the refresh above.
    assert coordinator._cache.get("/test/vs/0") == {"value": 5}

    # The settle window is still open afterward -- sized to outlast the
    # whole PUT + confirm-poll round trip, not released the moment that
    # round trip happens to finish.
    applied = coordinator._observe.apply("/test/vs/0", {"value": 0}, source="observe")
    assert applied is False
    assert coordinator._cache.get("/test/vs/0") == {"value": 5}


async def test_send_command_reconnects_and_retries_after_socket_closed(
    hass: HomeAssistant,
    mock_entry,
    mock_coordinator_observe_session,
) -> None:
    """A command lost to a session Samsung's firmware closed between polls
    must not just vanish (issue #294): `_do_put` failing once is now
    followed by a reconnect and a single retry, mirroring the poll path's
    own recovery in `_async_update_data`.

    `mock_coordinator_observe_session` patches `_close_session` to a no-op,
    which would leave `self._session` never actually going `None` -- and
    with it, `_do_put`'s own `if self._session is None: self._connect_session()`
    guard never exercised, so a broken reconnect could still pass. Overridden
    here to actually drop the session, so the retry only succeeds if that
    guard really rebuilds it."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    def _write_fn(payload, rep, href=None):
        return (["test", "vs", "0"], {"value": payload})

    desc = NumberDesc(key="test", field="value", write_fn=_write_fn)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)

    calls = {"n": 0}

    def _post(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("socket closed")
        return 0x44, None

    def _drop_session():
        coordinator._session = None

    reconnects = {"n": 0}

    def _reconnect():
        reconnects["n"] += 1
        coordinator._session = fake

    with (
        patch.object(fake, "subscribe"),
        patch.object(coordinator, "_close_session", side_effect=_drop_session),
        patch.object(coordinator, "_connect_session", side_effect=_reconnect),
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new=AsyncMock(),
        ),
    ):
        fake.write = _post
        await coordinator.async_send_command(bound, 5)

    assert reconnects["n"] == 1

    assert calls["n"] == 2
    assert coordinator._cache.get("/test/vs/0") == {"value": 5}


async def test_send_command_raises_after_reconnect_retry_also_fails(
    hass: HomeAssistant,
    mock_entry,
    mock_coordinator_observe_session,
) -> None:
    """If the command still fails on the reconnected session, the user must
    see it -- previously this was swallowed into a log line with no
    feedback at all (issue #294).

    Also covers a sibling bug the fix for that same issue introduced: the
    session is closed the moment the first attempt fails, so any OBSERVE
    subscriptions on it are already dead regardless of whether the retry
    that follows succeeds -- a failed retry must still downgrade mode, or
    it's left claiming "Push" on a session that no longer exists."""
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs

    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )
    assert entered is True
    assert coordinator.observe_mode == MODE_OBSERVE

    def _write_fn(payload, rep, href=None):
        return (["test", "vs", "0"], {"value": payload})

    desc = NumberDesc(key="test", field="value", write_fn=_write_fn)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)

    def _post(*args, **kwargs):
        raise ConnectionError("socket closed")

    with (
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new=AsyncMock(),
        ),
        pytest.raises(HomeAssistantError),
    ):
        fake.write = _post
        await coordinator.async_send_command(bound, 5)

    assert coordinator.observe_mode == MODE_POLL


async def test_send_command_reconnect_downgrades_observe_mode(
    hass: HomeAssistant,
    mock_entry,
    mock_coordinator_observe_session,
) -> None:
    """A command's own successful reconnect hands back a session with zero
    OBSERVE registrations too, same as the poll path's reconnect -- must
    downgrade the same way and flag a resubscribe, or observe mode stays
    claimed against a session the write just replaced underneath it
    (issue #294)."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    hrefs = coordinator._hot_hrefs + coordinator._warm_hrefs

    fake.notify_on_subscribe = {"notified": True}
    entered = await hass.async_add_executor_job(
        coordinator._observe.try_enter_observe_mode,
        fake,
        hrefs,
        0.02,
        0.8,
    )
    assert entered is True
    assert coordinator.observe_mode == MODE_OBSERVE

    def _write_fn(payload, rep, href=None):
        return (["test", "vs", "0"], {"value": payload})

    desc = NumberDesc(key="test", field="value", write_fn=_write_fn)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)

    calls = {"n": 0}

    def _post(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("socket closed")
        return 0x44, None

    with (
        patch.object(fake, "subscribe") as mock_subscribe,
        patch(
            "custom_components.localthings.coordinator.asyncio.sleep",
            new=AsyncMock(),
        ),
    ):
        fake.write = _post
        await coordinator.async_send_command(bound, 5)

        # _resubscribe_due is consumed by this same call's own trailing
        # refresh (async_request_refresh is awaited, not fire-and-forget),
        # so the visible effect is a resubscribe attempt, not a lingering
        # flag value to assert on afterward.
        assert mock_subscribe.called

    assert coordinator.observe_mode == MODE_POLL


async def test_second_write_to_same_href_lands_during_first_writes_settle_window(
    hass: HomeAssistant,
    mock_entry,
    mock_coordinator_observe_session,
) -> None:
    """Regression for issue #9: /course/vs/0 backs several independent
    washer selects (cycle, detergent quantity, softener quantity, ...)
    sharing one href. The settle window is now sized to tens of seconds
    (see test_send_command_survives_stale_confirm_poll), which makes a
    second, different write to that href landing while the first write's
    window is still open a routine occurrence -- e.g. a user picking a
    cycle and then adjusting detergent quantity within the same minute --
    not a rare edge case. The second write's own optimistic value must
    still show up immediately; a guard meant to protect optimistic writes
    from stale device echoes must not itself suppress a later one."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    desc_a = NumberDesc(
        key="cycle",
        field="cycle",
        write_fn=lambda p, rep, href=None: (["test", "vs", "0"], {"cycle": p}),
    )
    desc_b = NumberDesc(
        key="detergent",
        field="detergent",
        write_fn=lambda p, rep, href=None: (["test", "vs", "0"], {"detergent": p}),
    )
    bound_a = BoundEntity(
        href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc_a
    )
    bound_b = BoundEntity(
        href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc_b
    )

    with patch.object(fake, "subscribe"):
        fake.write = lambda *a, **k: (0x44, None)
        await coordinator.async_send_command(bound_a, "Eco")
        assert coordinator._cache.get("/test/vs/0") == {"cycle": "Eco"}

        # Still well within the first write's settle window.
        await coordinator.async_send_command(bound_b, "High")

    assert coordinator._cache.get("/test/vs/0") == {"cycle": "Eco", "detergent": "High"}


class TestRemoteControlEnabled:
    """remote_control_enabled (registry/capabilities/common.py) is the
    single source of truth for the /remotectrl on/off signal, shared by
    the Smart Control binary_sensor descriptors and the coordinator's
    write guard alike."""

    def test_vs_fallback_href_true_is_enabled(self):
        resources = {"/remotectrl/vs/0": {"x.com.samsung.da.remoteControlEnabled": "true"}}
        assert remote_control_enabled(resources) is True

    def test_vs_fallback_href_false_is_disabled(self):
        resources = {"/remotectrl/vs/0": {"x.com.samsung.da.remoteControlEnabled": "false"}}
        assert remote_control_enabled(resources) is False

    def test_generic_href_true_is_enabled(self):
        resources = {"/remotectrl/0": {"value": True}}
        assert remote_control_enabled(resources) is True

    def test_generic_href_false_is_disabled(self):
        resources = {"/remotectrl/0": {"value": False}}
        assert remote_control_enabled(resources) is False

    def test_generic_href_wins_when_both_present(self):
        resources = {
            "/remotectrl/0": {"value": True},
            "/remotectrl/vs/0": {"x.com.samsung.da.remoteControlEnabled": "false"},
        }
        assert remote_control_enabled(resources) is True

    def test_assumes_enabled_when_capability_absent(self):
        assert remote_control_enabled({}) is True


class TestRemoteControlRequiredForWrite:
    """isModelSettingWithoutSC auto-exempts settings writes, not cycle control."""

    def test_without_flag_always_requires(self):
        resources = {}
        assert remote_control_required_for_write(resources, "/washer/vs/0") is True
        assert remote_control_required_for_write(resources, "/operational/state/vs/0") is True

    def test_without_sc_exempts_settings_keeps_operational(self):
        resources = {
            "/wm/setinfo/vs/0": {
                "x.com.samsung.da.isModelSettingWithoutSC": "true",
            },
        }
        assert remote_control_required_for_write(resources, "/washer/vs/0") is False
        assert remote_control_required_for_write(resources, "/course/vs/0") is False
        assert remote_control_required_for_write(resources, "/buzzersound/vs/0") is False
        assert remote_control_required_for_write(resources, "/operational/state/vs/0") is True
        assert remote_control_required_for_write(resources, "/operational/state/0") is True

    def test_without_sc_false_still_requires(self):
        resources = {
            "/wm/setinfo/vs/0": {
                "x.com.samsung.da.isModelSettingWithoutSC": "false",
            },
        }
        assert remote_control_required_for_write(resources, "/washer/vs/0") is True


async def test_send_command_blocked_when_remote_control_disabled(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """A device reporting remote control off must reject every write with
    a user-facing message, ahead of write_fn's silent-no-op path and any
    description-level validate_fn."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator._cache.apply_rep(
        "/remotectrl/vs/0",
        {"x.com.samsung.da.remoteControlEnabled": "false"},
        source="test",
    )

    def _write_fn(payload, rep, href=None):
        return (["some", "path"], {"value": payload})

    desc = NumberDesc(key="test", field="value", write_fn=_write_fn)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)

    posted = False

    def _post(*a, **k):
        nonlocal posted
        posted = True
        return 0x44, None

    with patch.object(fake, "subscribe"):
        fake.write = _post
        with pytest.raises(ServiceValidationError) as exc_info:
            await coordinator.async_send_command(bound, 5)

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "remote_control_disabled"

    assert posted is False


async def test_send_command_allowed_when_remote_control_enabled(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """The same write goes through once remote control reports enabled."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator._cache.apply_rep(
        "/remotectrl/vs/0",
        {"x.com.samsung.da.remoteControlEnabled": "true"},
        source="test",
    )

    def _write_fn(payload, rep, href=None):
        return (["some", "path"], {"value": payload})

    desc = NumberDesc(key="test", field="value", write_fn=_write_fn)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)

    with patch.object(fake, "subscribe"):
        fake.write = lambda *a, **k: (0x44, None)
        await coordinator.async_send_command(bound, 5)

    assert coordinator._cache.get("/some/path") == {"value": 5}


async def test_send_command_waived_write_only_is_not_read_back(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """A write-only resource that waives Remote Control (the clock) reads back
    empty, so confirming it would always report the write as not taken."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import ButtonDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator._cache.apply_rep(
        "/remotectrl/vs/0",
        {"x.com.samsung.da.remoteControlEnabled": "false"},
        source="test",
    )

    def _write_fn(payload, rep, href=None):
        return (["some", "path"], {"value": payload})

    desc = ButtonDesc(key="test", write_fn=_write_fn, write_only=True, needs_remote_control=False)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)
    written = []

    with (
        patch.object(fake, "subscribe"),
        patch.object(fake, "read", create=True, return_value=(0x45, {})) as read,
        patch.object(LocalThingsCoordinator, "_CONFIRM_DELAY_S", 0.0),
    ):
        fake.write = lambda *a, **k: written.append(a) or (0x44, None)
        await coordinator.async_send_command(bound, "2026-10-10T12:00:00")

    assert written
    # Sub-polls can read meanwhile; a read-back is the read made with the
    # write timeout.
    assert not [
        c
        for c in read.call_args_list
        if c.kwargs.get("timeout") == LocalThingsCoordinator._POST_TIMEOUT_S
    ]


def test_clock_sync_button_waives_remote_control() -> None:
    from custom_components.localthings.registry.capabilities import range as range_caps

    assert range_caps.RANGE_CLOCK_SYNC.entities[0].needs_remote_control is False


async def test_send_command_remote_control_check_precedes_validate_fn(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """When both a disabled remote-control state and a failing validate_fn
    apply to the same write, the remote-control message wins -- it's the
    more actionable of the two and is checked first."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import SwitchDesc

    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator._cache.apply_rep(
        "/remotectrl/vs/0",
        {"x.com.samsung.da.remoteControlEnabled": "false"},
        source="test",
    )

    def _write_fn(payload, rep, href=None):
        return (["some", "path"], {"value": payload})

    def _validate_fn(payload, rep, resources):
        return "always rejected"

    desc = SwitchDesc(key="test", field="value", write_fn=_write_fn, validate_fn=_validate_fn)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)

    with pytest.raises(ServiceValidationError) as exc_info:
        await coordinator.async_send_command(bound, "On")
    assert exc_info.value.translation_key == "remote_control_disabled"


_LOWER_CAVITY = Subdevice(kind="indexed", key="2", seed_path=("device", "2"))


def _smart_control(coordinator, href, enabled):
    coordinator._cache.apply_rep(
        href, {"x.com.samsung.da.remoteControlEnabled": enabled}, source="test"
    )


async def test_lower_cavity_write_follows_its_own_smart_control(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """Each cavity of a dual-cavity oven has its own Smart Control (#300's
    NW9000KD reports /remotectrl/vs/2), so the upper cavity's being off
    must not block a write to the lower one."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    _smart_control(coordinator, "/remotectrl/vs/0", "false")
    _smart_control(coordinator, "/remotectrl/vs/2", "true")

    def _write_fn(payload, rep, href=None):
        return (["some", "path"], {"value": payload})

    desc = NumberDesc(key="test", field="value", write_fn=_write_fn)
    bound = BoundEntity(
        href="/test/vs/2",
        capability=coordinator.bound[0].capability,
        desc=desc,
        subdevice=_LOWER_CAVITY,
    )

    with patch.object(fake, "subscribe"):
        fake.write = lambda *a, **k: (0x44, None)
        await coordinator.async_send_command(bound, 5)


async def test_smart_control_is_read_per_cavity(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    _smart_control(coordinator, "/remotectrl/vs/0", "true")
    _smart_control(coordinator, "/remotectrl/vs/2", "false")
    assert coordinator._remote_control_enabled(MAIN) is True
    assert coordinator._remote_control_enabled(_LOWER_CAVITY) is False

    _smart_control(coordinator, "/remotectrl/vs/0", "false")
    _smart_control(coordinator, "/remotectrl/vs/2", "true")
    assert coordinator._remote_control_enabled(MAIN) is False
    assert coordinator._remote_control_enabled(_LOWER_CAVITY) is True


async def test_subdevice_without_its_own_smart_control_follows_main(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    _smart_control(coordinator, "/remotectrl/vs/0", "false")

    assert coordinator._remote_control_enabled(_LOWER_CAVITY) is False


async def test_send_command_select_validate_fn_rejects_idle_oven_mode(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """The oven mode select lists NoOperation so the idle state displays
    (#445). Selecting it must raise a ServiceValidationError with the
    catalog key, and nothing may reach the device -- the same shape as the
    remote-control gate, replacing write_fn's warning-and-return."""
    from custom_components.localthings.registry.capabilities.oven import OVEN_MODE
    from custom_components.localthings.registry.discovery import BoundEntity
    from tests.conftest import _load_device

    fake = mock_coordinator_observe_session
    resources = _load_device("oven")
    resources["/mode/vs/0"] = {
        "x.com.samsung.da.supportedModes": ["Bake", "Broil"],
        "x.com.samsung.da.modes": ["NoOperation"],
    }
    with patch.object(LocalThingsCoordinator, "_poll_once", return_value=resources):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator._cache.apply_rep(
        "/remotectrl/vs/0",
        {"x.com.samsung.da.remoteControlEnabled": "true"},
        source="test",
    )
    coordinator._cache.apply_rep(
        "/mode/vs/0",
        {
            "x.com.samsung.da.supportedModes": ["Bake", "Broil"],
            "x.com.samsung.da.modes": ["NoOperation"],
        },
        source="test",
    )
    desc = OVEN_MODE.entities[0]
    bound = BoundEntity(href="/mode/vs/0", capability=OVEN_MODE, desc=desc)

    posted = []

    def _post(path_segs, body, *a, **k):
        posted.append((path_segs, body))
        return 0x44, None

    with patch.object(fake, "subscribe"):
        fake.write = _post
        with pytest.raises(ServiceValidationError) as exc_info:
            await coordinator.async_send_command(bound, "NoOperation")
        assert exc_info.value.translation_domain == DOMAIN
        assert exc_info.value.translation_key == "oven_mode_idle_not_selectable"
        assert posted == []

        await coordinator.async_send_command(bound, "Bake")
    assert not posted
    assert coordinator._held_cooks[bound.subdevice].values["mode"] == "Bake"


async def test_send_command_button_validate_fn_rejects_write(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """A rejected button command must not reach the appliance."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import ButtonDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]

    def _write_fn(payload, rep, href=None):
        return (["test", "vs", "0"], {"value": payload})

    desc = ButtonDesc(
        key="test",
        payload="On",
        write_fn=_write_fn,
        validate_fn=lambda payload, rep, resources: "cleaning_requires_off",
        needs_remote_control=False,
    )
    bound = BoundEntity(
        href="/test/vs/0",
        capability=coordinator.bound[0].capability,
        desc=desc,
    )

    with (
        patch.object(fake, "write") as write,
        pytest.raises(ServiceValidationError) as exc_info,
    ):
        await coordinator.async_send_command(bound, desc.payload)

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "cleaning_requires_off"
    write.assert_not_called()


async def test_send_command_bypasses_remote_control_when_option_enabled(
    hass: HomeAssistant, mock_coordinator_observe_session
) -> None:
    """Issue #54: some devices accept certain writes even while reporting
    remote control off, so a user who's confirmed that for their device can
    opt it out of the block entirely via the options flow
    (CONF_BYPASS_REMOTE_CONTROL, entry.options -- not entry.data)."""
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import NumberDesc

    entry = MockConfigEntry(
        domain=DOMAIN,
        data=ENTRY_DATA,
        unique_id=f"localthings_{MOCK_SERIAL}",
        options={CONF_BYPASS_REMOTE_CONTROL: True},
    )
    entry.add_to_hass(hass)

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator._cache.apply_rep(
        "/remotectrl/vs/0",
        {"x.com.samsung.da.remoteControlEnabled": "false"},
        source="test",
    )

    def _write_fn(payload, rep, href=None):
        return (["some", "path"], {"value": payload})

    desc = NumberDesc(key="test", field="value", write_fn=_write_fn)
    bound = BoundEntity(href="/test/vs/0", capability=coordinator.bound[0].capability, desc=desc)

    with patch.object(fake, "subscribe"):
        fake.write = lambda *a, **k: (0x44, None)
        await coordinator.async_send_command(bound, 5)

    assert coordinator._cache.get("/some/path") == {"value": 5}


async def test_send_command_settings_allowed_when_without_sc(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """Laundry boards with isModelSettingWithoutSC=true accept settings
    writes while remote control is off -- no options-flow bypass needed."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import SelectDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator._cache.apply_rep(
        "/remotectrl/vs/0",
        {"x.com.samsung.da.remoteControlEnabled": "false"},
        source="test",
    )
    coordinator._cache.apply_rep(
        "/wm/setinfo/vs/0",
        {"x.com.samsung.da.isModelSettingWithoutSC": "true"},
        source="test",
    )

    def _write_fn(payload, rep, href=None):
        return (["washer", "vs", "0"], {"x.com.samsung.da.spinLevel": payload})

    desc = SelectDesc(key="spin_speed", field="x.com.samsung.da.spinLevel", write_fn=_write_fn)
    bound = BoundEntity(
        href="/washer/vs/0",
        capability=coordinator.bound[0].capability,
        desc=desc,
    )

    with patch.object(fake, "subscribe"):
        fake.write = lambda *a, **k: (0x44, None)
        await coordinator.async_send_command(bound, "1000")

    assert coordinator._cache.get("/washer/vs/0") == {
        "x.com.samsung.da.spinLevel": "1000",
    }


async def test_send_command_operational_still_blocked_when_without_sc(
    hass: HomeAssistant, mock_entry, mock_coordinator_observe_session
) -> None:
    """Start/Pause/Stop stay gated on Smart Control even when settings
    are allowed without it -- isModelSettingWithoutSC is settings-only."""
    from custom_components.localthings.registry.discovery import BoundEntity
    from custom_components.localthings.registry.entities import ButtonDesc

    fake = mock_coordinator_observe_session
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    coordinator._cache.apply_rep(
        "/remotectrl/vs/0",
        {"x.com.samsung.da.remoteControlEnabled": "false"},
        source="test",
    )
    coordinator._cache.apply_rep(
        "/wm/setinfo/vs/0",
        {"x.com.samsung.da.isModelSettingWithoutSC": "true"},
        source="test",
    )

    def _write_fn(payload, rep, href=None):
        return (["operational", "state", "vs", "0"], {"x.com.samsung.da.state": payload})

    desc = ButtonDesc(key="start", payload="Run", write_fn=_write_fn)
    bound = BoundEntity(
        href="/operational/state/vs/0",
        capability=coordinator.bound[0].capability,
        desc=desc,
    )

    posted = False

    def _post(*a, **k):
        nonlocal posted
        posted = True
        return 0x44, None

    with patch.object(fake, "subscribe"):
        fake.write = _post
        with pytest.raises(ServiceValidationError) as exc_info:
            await coordinator.async_send_command(bound, "Run")

    assert exc_info.value.translation_domain == DOMAIN
    assert exc_info.value.translation_key == "remote_control_disabled"
    assert posted is False


def test_local_source_port_stable_and_in_range() -> None:
    """Same host always maps to the same port (stability is the whole point:
    a reconnect must reuse the 5-tuple), and it stays in the documented window."""
    for host in ("192.168.1.217", "10.0.0.42", "fridge.local"):
        port = _local_source_port(host)
        assert port == _local_source_port(host)
        assert DTLS_LOCAL_PORT_BASE <= port <= DTLS_LOCAL_PORT_BASE + 0xFF


def test_local_source_port_unique_per_host_on_a_24() -> None:
    """Distinct last octets -> distinct ports, so two devices on the same HA
    host never share a source port (the lib's socket is unconnected, so a
    shared port would cross-deliver datagrams)."""
    ports = {_local_source_port(f"192.168.1.{n}") for n in range(1, 255)}
    assert len(ports) == 254


def test_local_source_port_ipv4_uses_last_octet() -> None:
    """The IPv4 fast path is the last octet, not a hash."""
    assert _local_source_port("192.168.1.217") == DTLS_LOCAL_PORT_BASE + 217


def test_local_source_port_non_ipv4_falls_back_to_hash() -> None:
    """A non-IPv4 host still yields a deterministic in-range port."""
    port = _local_source_port("some-hostname")
    assert port == _local_source_port("some-hostname")
    assert DTLS_LOCAL_PORT_BASE <= port <= DTLS_LOCAL_PORT_BASE + 0xFF


def test_local_source_port_moves_only_the_newer_of_a_colliding_pair() -> None:
    """#918: 10.0.0.99 and 10.0.1.99 shared a port and broke each other's
    sessions. The newer device takes a port above the last-octet range; the
    earlier one, and a host with a unique octet, keep theirs."""
    older, newer = "10.0.0.99", "10.0.1.99"
    moved = _local_source_port(newer, [older, "10.0.0.97"])

    assert _local_source_port(older, ["10.0.0.97"]) == DTLS_LOCAL_PORT_BASE + 99
    assert DTLS_LOCAL_PORT_BASE + 0xFF < moved <= 65535
    assert moved == _local_source_port(newer, [older])
    assert _local_source_port("10.0.0.97", [older, newer]) == DTLS_LOCAL_PORT_BASE + 97
    assert _local_source_port(older, [older]) == DTLS_LOCAL_PORT_BASE + 99


def test_earlier_hosts_orders_entries_by_creation() -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from custom_components.localthings.transport import earlier_hosts

    start = datetime(2026, 1, 1, tzinfo=UTC)
    a, b, c = (
        SimpleNamespace(entry_id=n, created_at=start + timedelta(days=i), data={"host": h})
        for i, (n, h) in enumerate((("a", "10.0.0.99"), ("b", "10.0.1.99"), ("c", "10.0.2.99")))
    )

    assert earlier_hosts([a, b, c]) == ["10.0.0.99", "10.0.1.99", "10.0.2.99"]
    assert earlier_hosts([a, b, c], b) == ["10.0.0.99"]
    assert earlier_hosts([a, b, c], a) == []


@pytest.mark.parametrize("twin_is_older", [True, False])
async def test_the_newer_of_two_entries_dials_from_its_own_port(
    hass: HomeAssistant, mock_entry, twin_is_older: bool
) -> None:
    """The coordinator reads the earlier entries on the event loop for the
    port its connect picks in the executor (#918)."""
    from datetime import timedelta

    from homeassistant.const import CONF_HOST
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.localthings.const import DOMAIN

    host, twin = mock_entry.data[CONF_HOST], "10.0.1.254"
    assert host == "10.0.0.254"
    shift = timedelta(days=-1 if twin_is_older else 1)
    twin_entry = MockConfigEntry(domain=DOMAIN, data={**mock_entry.data, CONF_HOST: twin})
    # ConfigEntry guards its attributes; MockConfigEntry takes no created_at.
    object.__setattr__(twin_entry, "created_at", mock_entry.created_at + shift)
    twin_entry.add_to_hass(hass)
    coordinator = LocalThingsCoordinator(hass, mock_entry)

    with patch("custom_components.localthings.coordinator.create_transport") as create:
        create.return_value.connect.side_effect = OSError("stop here")
        with pytest.raises(OSError):
            coordinator._open_session(49154)

    port = create.call_args.kwargs["local_port"]
    assert (port != _local_source_port(host)) is twin_is_older


# ----------------------------------------------------------------------
# Issue #254: a pre-discovery poll failure must never look like a
# successful first refresh. See `_defer_reconnect_for` for the mechanism.
# ----------------------------------------------------------------------

_HANDSHAKE_TIMEOUT = TimeoutError("DTLS handshake timed out")


async def test_first_refresh_timeout_recovers_via_reconnect(
    hass: HomeAssistant, mock_entry, fridge_resources
) -> None:
    """A pre-discovery handshake timeout reconnects instead of deferring."""
    with (
        patch("custom_components.localthings.coordinator.LocalThingsCoordinator._connect_session"),
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            side_effect=[_HANDSHAKE_TIMEOUT, fridge_resources],
        ) as mock_poll,
        patch("custom_components.localthings.coordinator.LocalThingsCoordinator._close_session"),
    ):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    # The reconnect inside the first refresh is what makes this recoverable
    # without HA having to fail and re-run setup at all.
    assert mock_poll.call_count == 2
    assert mock_entry.state is ConfigEntryState.LOADED
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.bound, "discovery must have run before platforms are forwarded"
    # The regression is entity-visible, not just coordinator state: platforms
    # enumerate `bound` once, so an empty `bound` at forward time leaves the
    # device with no entities until a manual reload.
    assert hass.states.async_all(), "device came up with zero entities"
    # The reconnect handled this failure, so it must not also be charged
    # against the mid-session timeout budget.
    assert coordinator._consecutive_poll_timeouts == 0


async def test_first_refresh_persistent_timeout_fails_setup(
    hass: HomeAssistant, mock_entry
) -> None:
    """With no snapshot to load from, a reconnect that times out too must
    fail the first refresh so HA retries on its backoff -- not load an
    entity-less entry. The session it left open is closed on the way out
    (`_poll_once` keeps it up on a `TimeoutError`, and the source port is
    fixed per device)."""
    with (
        patch("custom_components.localthings.coordinator.LocalThingsCoordinator._connect_session"),
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            side_effect=_HANDSHAKE_TIMEOUT,
        ),
        patch("custom_components.localthings.coordinator.LocalThingsCoordinator._close_session"),
        # Asserted on `async_close` rather than `_close_session`: the
        # reconnect path calls the latter on its own, so it is already true
        # whether or not setup cleans up after itself.
        patch.object(
            LocalThingsCoordinator,
            "async_close",
            autospec=True,
        ) as mock_async_close,
    ):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.states.async_all()
    mock_async_close.assert_awaited_once()


async def test_post_discovery_timeout_is_still_deferred(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """The gate is scoped to the pre-discovery case only: once discovery has
    run, a lone poll timeout must still be absorbed without a reconnect (the
    slow-blockwise-transfer behavior `_POLL_TIMEOUT_LIMIT` exists for)."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator._discovered

    with (
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._poll_once",
            side_effect=TimeoutError("GET /device/0 block 11 timeout"),
        ),
        patch(
            "custom_components.localthings.coordinator.LocalThingsCoordinator._close_session",
        ) as mock_close,
    ):
        await coordinator.async_request_refresh()
        await hass.async_block_till_done()

    mock_close.assert_not_called()
    assert coordinator._consecutive_poll_timeouts == 1
    assert coordinator.last_update_success


async def test_close_notify_sent_on_homeassistant_stop(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """A plain Core restart must close the DTLS session: HA does not unload
    entries on restart, so `async_unload_entry` never runs and the
    association would be left orphaned on the appliance."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    with patch.object(coordinator, "async_close", new=AsyncMock()) as mock_close:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()

    mock_close.assert_awaited_once()


def test_local_source_port_sits_above_the_ephemeral_range() -> None:
    """49700-49955 sat inside Linux's default ip_local_port_range of
    32768-60999, so an unrelated process could hold the port and the bind
    failed EADDRINUSE on a host-networked install (issue #486)."""
    from custom_components.localthings.coordinator import _local_source_port

    # The offset is the last IPv4 octet, so these two are the span's ends.
    assert _local_source_port("10.0.0.0") > 60999
    assert _local_source_port("10.0.0.255") <= 65535


async def test_a_rejected_token_asks_for_reauth(hass: HomeAssistant, mock_entry) -> None:
    """Retrying can't fix a token the appliance refuses; a new one can."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    from custom_components.localthings.transport import AuthRejected

    class _Refusing:
        supports_observe = False

        def read(self, path_segs, timeout=None):
            raise AuthRejected("401")

        def close(self):
            pass

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._session = cast(Any, _Refusing())

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()
