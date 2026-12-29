"""Loading a config entry while the appliance is unreachable (issue #295).

The device's entity set only exists as the output of a live poll, so coming
up offline means replaying the last successful discovery from a stored
snapshot. These tests pin the five things that makes load-bearing: the
snapshot gets written, it produces the same entity set offline, the
coordinator keeps polling until the device answers, a live discovery that
disagrees with the snapshot changes registration in place rather than
reloading (issue #807), and each of those retries costs one handshake and one
log line rather than repeating both every cycle (issue #269).
"""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import async_fire_time_changed
from smartthings_local.errors import SessionTimeoutError

from custom_components.localthings import probing
from custom_components.localthings.const import DOMAIN, SUMMARY_INTERVAL_S
from custom_components.localthings.coordinator import (
    LocalThingsCoordinator,
    _powered_off,
    bound_id,
)
from custom_components.localthings.registration import is_included
from custom_components.localthings.registry.adapter import _key
from custom_components.localthings.registry.batch import parse_device0_batch
from custom_components.localthings.registry.encode import from_json_safe
from custom_components.localthings.registry.identity import DeviceIdentity

from .conftest import FIXTURES
from .conftest import _load_fridge_resources as _load_fridge

_COORD = "custom_components.localthings.coordinator.LocalThingsCoordinator"
_COORD_LOGGER = "custom_components.localthings.coordinator"


@contextmanager
def _reachable(resources: dict, identity: DeviceIdentity | None = None):
    """A device that answers, optionally with an /oic/* identity -- which
    `_connect_session` is what normally reads, so a test that patches it out
    otherwise leaves `_identity` None."""

    def _connect(self) -> None:
        self._identity = identity

    with (
        patch(f"{_COORD}._connect_session", _connect),
        patch(f"{_COORD}._poll_once", return_value=resources),
        patch(f"{_COORD}._close_session"),
    ):
        yield


@contextmanager
def _unreachable():
    with (
        patch(f"{_COORD}._connect_session"),
        patch(f"{_COORD}._poll_once", side_effect=OSError("device offline")),
        patch(f"{_COORD}._close_session"),
    ):
        yield


@contextmanager
def _dark(handshakes: list[float]):
    """A switched-off appliance: the DTLS handshake itself times out, which
    is what `_poll_once` really hits -- `_unreachable` above stands in one
    step later, after a session it never gets. Records every attempt."""

    def _connect(self) -> None:
        handshakes.append(time.monotonic())
        raise SessionTimeoutError()

    with patch(f"{_COORD}._connect_session", _connect), patch(f"{_COORD}._close_session"):
        yield


def _store_key(entry) -> str:
    return f"{DOMAIN}.{entry.entry_id}.discovery"


async def _tick(hass: HomeAssistant) -> None:
    """Advance past one summary interval so the coordinator polls again.

    `wait_background_tasks` is load-bearing: DataUpdateCoordinator runs its
    interval refresh as a background task, which a plain block_till_done
    doesn't await -- the poll would still be in flight at the assertion.
    """
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SUMMARY_INTERVAL_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)


async def _setup_online_then_unload(hass: HomeAssistant, entry, resources: dict) -> set[str]:
    """Bring the entry up against a live device, bank the snapshot, and take
    it back down. Returns the entity_ids that run produced."""
    with _reachable(resources):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entity_ids = {s.entity_id for s in hass.states.async_all()}
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    return entity_ids


# ---------------------------------------------------------------------------
# Writing the snapshot
# ---------------------------------------------------------------------------


async def test_snapshot_written_after_first_discovery(
    hass: HomeAssistant, mock_entry, mock_coordinator_session, hass_storage
) -> None:
    """A successful first cycle banks what it handed _run_discovery."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    stored = hass_storage[_store_key(mock_entry)]["data"]
    assert stored["resources"]
    assert "/information/vs/0" in stored["resources"]
    assert "subdevice_candidates" in stored


async def test_snapshot_survives_a_binary_rep(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """A rep carrying bytes used to fail the whole snapshot write -- the
    JSON store can't encode one -- and the only symptom was this entry
    silently losing its offline load. registry/encode.py stores a marker
    and rebuilds the bytes on replay."""
    resources = _load_fridge()
    resources["/file/transfer/vs/0"] = {
        "x.com.samsung.name": "/mnt/usage.db",
        "x.com.samsung.blob": b"\x00\x01\x02usage",
    }

    online_ids = await _setup_online_then_unload(hass, mock_entry, resources)
    assert online_ids

    stored = hass_storage[_store_key(mock_entry)]["data"]
    assert stored["resources"]["/file/transfer/vs/0"]["x.com.samsung.blob"]["len"] == 8

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_entry.state is ConfigEntryState.LOADED
    assert {s.entity_id for s in hass.states.async_all()} == online_ids
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    replayed = coordinator.discovery_resources["/file/transfer/vs/0"]
    assert replayed["x.com.samsung.blob"] == b"\x00\x01\x02usage"


async def test_snapshot_not_written_when_device_never_answers(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Nothing to bank, so nothing is -- this is what keeps the no-snapshot
    gate meaningful on a brand-new entry."""
    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        assert mock_entry.state is ConfigEntryState.SETUP_RETRY

    assert _store_key(mock_entry) not in hass_storage


async def test_snapshot_removed_when_entry_removed(
    hass: HomeAssistant, mock_entry, mock_coordinator_session, hass_storage
) -> None:
    """The store is keyed on entry_id, so re-adding the appliance mints a new
    one -- the old file has to go with the entry that wrote it.

    The clock is run on afterwards because a deferred write would land here:
    with `async_delay_save` the removal was undone a few seconds later by the
    save the last poll had queued, leaving the file orphaned for good.
    """
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert _store_key(mock_entry) in hass_storage

    await hass.config_entries.async_remove(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage.get(_store_key(mock_entry), {}).get("data") is None

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=60))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass_storage.get(_store_key(mock_entry), {}).get("data") is None


async def test_repairs_removed_when_entry_removed(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """A re-added appliance gets a new entry id, so nothing else would clear
    the old entry's Repairs (#1194); another entry's stay."""
    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()
    own = [f"device_gap_{mock_entry.entry_id}", f"cloud_courses_{mock_entry.entry_id}"]
    for issue_id in (*own, "device_gap_another_entry"):
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="device_gap",
            translation_placeholders={"device_name": "Test"},
        )

    await hass.config_entries.async_remove(mock_entry.entry_id)
    await hass.async_block_till_done()

    registry = ir.async_get(hass)
    assert all(registry.async_get_issue(DOMAIN, issue_id) is None for issue_id in own)
    assert registry.async_get_issue(DOMAIN, "device_gap_another_entry") is not None


# ---------------------------------------------------------------------------
# Loading from it
# ---------------------------------------------------------------------------


async def test_offline_load_restores_the_same_entity_set(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """The whole point: a restart with the appliance powered off comes up on
    the entity set the device last actually reported."""
    resources = _load_fridge()
    online_ids = await _setup_online_then_unload(hass, mock_entry, resources)
    assert online_ids  # guard: the online run must actually produce entities

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_entry.state is ConfigEntryState.LOADED
    assert {s.entity_id for s in hass.states.async_all()} == online_ids


async def test_offline_entities_are_unavailable_not_stale(hass: HomeAssistant, mock_entry) -> None:
    """Restored entities must not render the snapshot's values -- the
    appliance is unreachable, so `unavailable` is the honest state and the
    live cache stays empty to enforce it."""
    resources = _load_fridge()
    await _setup_online_then_unload(hass, mock_entry, resources)

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    states = hass.states.async_all()
    assert states
    assert all(s.state == "unavailable" for s in states)

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.rehydrated
    assert not coordinator.last_resources


async def test_offline_load_without_snapshot_still_fails(hass: HomeAssistant, mock_entry) -> None:
    """No snapshot means no device metadata to build anything from, so the
    entry stays on HA's backoff rather than loading empty."""
    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_entry.state is ConfigEntryState.SETUP_RETRY
    assert not hass.states.async_all()


async def test_malformed_snapshot_falls_back_to_setup_retry(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """A stored row missing a field the current dataclass declares must fail
    the same way an unreachable device does.

    Anything escaping async_rehydrate reaches async_setup_entry, which only
    handles ConfigEntryNotReady -- so the entry would land in SETUP_ERROR,
    which HA never retries, with its DTLS session left open on the fixed
    source port the next attempt binds.
    """
    key = _store_key(mock_entry)
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {
            "resources": _load_fridge(),
            "subdevice_candidates": [{"key": "1"}],  # no "kind"
        },
    }

    with (
        _unreachable(),
        patch.object(LocalThingsCoordinator, "async_close", autospec=True) as close,
    ):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_entry.state is ConfigEntryState.SETUP_RETRY
    close.assert_awaited_once()


async def test_corrupt_snapshot_falls_back_to_setup_retry(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """A snapshot whose resources no longer replay cleanly must not take the
    entry down with it."""
    key = _store_key(mock_entry)
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {"resources": {"/information/vs/0": "not-a-rep"}, "subdevice_candidates": []},
    }

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    assert mock_entry.state is ConfigEntryState.SETUP_RETRY


async def test_snapshot_restores_identity(hass: HomeAssistant, mock_entry) -> None:
    """`/oic/d`'s device types route the registry, so an offline load that
    lost them could resolve a different one than the live poll did -- which
    would show up as a spurious reconcile reload every restart."""
    resources = _load_fridge()
    identity = DeviceIdentity(
        manufacturer="Samsung",
        model="TEST-MODEL",
        name="Fridge",
        serial=None,
        device_types=("oic.d.refrigerator",),
        raw={"/oic/p": {}, "/oic/d": {}, "/oic/res": []},
    )
    with _reachable(resources, identity):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        await hass.config_entries.async_unload(mock_entry.entry_id)
        await hass.async_block_till_done()

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator._identity is not None
    assert coordinator._identity.device_types == ("oic.d.refrigerator",)


# ---------------------------------------------------------------------------
# Recovery and reconciliation
# ---------------------------------------------------------------------------


async def test_offline_load_keeps_polling_and_recovers(hass: HomeAssistant, mock_entry) -> None:
    """The failure the PR this replaces actually shipped: with zero live
    listeners the base coordinator stops rescheduling, and the entry never
    polls again. Entities must go available on the next interval once the
    appliance answers."""
    resources = _load_fridge()
    await _setup_online_then_unload(hass, mock_entry, resources)

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        # The first poll of a load from the snapshot runs in the background.
        await hass.async_block_till_done(wait_background_tasks=True)

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator._unsub_refresh is not None  # a poll is actually queued
    assert not coordinator.last_update_success

    with _reachable(resources):
        await _tick(hass)

    assert coordinator.last_update_success
    assert any(s.state != "unavailable" for s in hass.states.async_all())


async def test_live_discovery_missing_an_href_keeps_its_entities(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """A first live read that misses an href says nothing about whether the
    appliance lost it (issue #807). Its entities stay registered and
    unavailable, nothing reloads, and the snapshot keeps the href."""
    resources = _load_fridge()

    with _reachable(resources):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
        victim = coordinator.bound[0].href
        await hass.config_entries.async_unload(mock_entry.entry_id)
        await hass.async_block_till_done()

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    registered = {s.entity_id for s in hass.states.async_all()}

    reduced = {href: rep for href, rep in resources.items() if href != victim}
    with (
        _reachable(reduced),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        await _tick(hass)

    reload.assert_not_called()
    assert {s.entity_id for s in hass.states.async_all()} == registered
    registry = er.async_get(hass)
    retained = [b for b in coordinator.bound if b.href == victim]
    assert retained
    for bound in retained:
        entity_id = registry.async_get_entity_id(
            bound_id(bound)[0], DOMAIN, f"{DOMAIN}_{coordinator.device_key}_{_key(bound)}"
        )
        assert entity_id is not None
        state = hass.states.get(entity_id)
        assert state is not None and state.state == "unavailable"
    assert victim in hass_storage[_store_key(mock_entry)]["data"]["resources"]


async def test_reconcile_is_quiet_when_live_discovery_agrees(
    hass: HomeAssistant, mock_entry
) -> None:
    """The common case -- same appliance, same firmware -- must not reload,
    or every offline restart would cost a second setup cycle."""
    resources = _load_fridge()
    await _setup_online_then_unload(hass, mock_entry, resources)

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    with (
        _reachable(resources),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        await _tick(hass)

    reload.assert_not_called()


async def test_entity_live_discovery_includes_is_added_in_place(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """An entity can stay bound while its exists_fn result changes -- an
    options token appearing after a firmware update, say. The snapshot left
    it out at setup; the live discovery that includes it adds it in place.
    Once the first live poll lands, nothing is judged against the snapshot
    any more."""
    resources = _load_fridge()

    with _reachable(resources):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
        # A bound entity whose exists_fn turns False once its field is gone
        # from an otherwise unchanged rep.
        gated = next(
            b
            for b in coordinator.bound
            if b.desc.exists_fn is not None
            and b.desc.field
            and b.desc.field in resources.get(b.href, {})
            and len(resources[b.href]) > 1
            and not b.desc.exists_fn(
                {k: v for k, v in resources[b.href].items() if k != b.desc.field}, resources
            )
        )
        await hass.config_entries.async_unload(mock_entry.entry_id)
        await hass.async_block_till_done()

    # The snapshot predates the field: same hrefs, so the same bound set.
    snapshot = hass_storage[_store_key(mock_entry)]["data"]["resources"]
    del snapshot[gated.href][gated.desc.field]

    with (
        _reachable(resources),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    reload.assert_not_called()
    unique_id = f"{DOMAIN}_{coordinator.device_key}_{_key(gated)}"
    entity_id = er.async_get(hass).async_get_entity_id(bound_id(gated)[0], DOMAIN, unique_id)
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None and state.state != "unavailable"
    assert not coordinator.rehydrated
    assert coordinator.discovery_resources == coordinator.last_resources


def _load_washer() -> dict:
    data = json.loads((FIXTURES / "washer_device.json").read_text())
    return parse_device0_batch(data["device0"])


def _cycle_entry(hass: HomeAssistant, entry) -> er.RegistryEntry:
    ent_reg = er.async_get(hass)
    (cycle,) = (
        e
        for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        if e.domain == "select" and e.unique_id.endswith("_cycle")
    )
    return cycle


async def test_offline_load_registers_the_course_table_translation_key(
    hass: HomeAssistant, mock_entry
) -> None:
    """HA writes an entity's translation_key to the registry only when it is
    added, and the frontend translates state from that copy. An offline load
    that resolved the cycle's key against the still-empty live cache stored
    the generic 'cycle', so courses showed as raw codes like '1d' once the
    washer came back (issue #531)."""
    resources = _load_washer()
    await _setup_online_then_unload(hass, mock_entry, resources)
    assert _cycle_entry(hass, mock_entry).translation_key == "washer_cycle_table_02"

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    assert _cycle_entry(hass, mock_entry).translation_key == "washer_cycle_table_02"


async def test_stale_registry_translation_key_is_corrected_live(
    hass: HomeAssistant, mock_entry
) -> None:
    """A registry key that disagrees with what live data resolves to --
    whatever wrote it -- is repaired on the next update rather than lasting
    until the entry reloads (issue #531)."""
    resources = _load_washer()
    with _reachable(resources):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        er.async_get(hass).async_update_entity(
            _cycle_entry(hass, mock_entry).entity_id, translation_key="cycle"
        )
        await _tick(hass)

    assert _cycle_entry(hass, mock_entry).translation_key == "washer_cycle_table_02"


def test_coverage_gap_repair_is_live_only(hass: HomeAssistant, mock_entry) -> None:
    """A coverage gap is a claim about what the device reports, so replaying
    a snapshot must not raise the Repair -- it would restate last run's
    conclusion while the diagnostics download it points at is still empty."""
    gappy = {
        "/information/vs/0": {
            "x.com.samsung.da.modelNum": "TOTALLY_UNKNOWN_BOARD",
            "x.com.samsung.da.serialNum": "TEST-SERIAL-0000",
        },
        "/nothing/maps/this/vs/0": {"someField": 1},
    }
    issue_id = f"device_gap_{mock_entry.entry_id}"
    coordinator = LocalThingsCoordinator(hass, mock_entry)

    coordinator._run_discovery(gappy, from_snapshot=True)
    assert coordinator._unbound_hrefs  # the gap is real, it just stays quiet
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None

    coordinator._run_discovery(gappy)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


async def test_live_load_never_reconciles(
    hass: HomeAssistant, mock_entry, mock_coordinator_session
) -> None:
    """An entry that came up against a live device has nothing to reconcile
    against; the reload path must stay out of the normal startup entirely."""
    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert not coordinator.rehydrated
    reload.assert_not_called()


@pytest.mark.parametrize("failures", [1, 3])
async def test_offline_load_survives_repeated_poll_failures(
    hass: HomeAssistant, mock_entry, failures: int
) -> None:
    """Recovery isn't one-shot: the entry keeps its entities and keeps
    retrying across however many intervals the appliance stays dark."""
    resources = _load_fridge()
    online_ids = await _setup_online_then_unload(hass, mock_entry, resources)

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        for _ in range(failures):
            await _tick(hass)

    assert mock_entry.state is ConfigEntryState.LOADED
    assert {s.entity_id for s in hass.states.async_all()} == online_ids

    with _reachable(resources):
        await _tick(hass)

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.last_update_success


# ---------------------------------------------------------------------------
# Carrying a powered-off appliance through a restart
# ---------------------------------------------------------------------------


def _washer_powered(power: str) -> dict:
    resources = _load_washer()
    resources["/power/vs/0"] = {**resources["/power/vs/0"], "x.com.samsung.da.power": power}
    resources["/power/0"] = {**resources["/power/0"], "value": power == "On"}
    return resources


def _power_switch_state(hass: HomeAssistant, entry) -> str:
    ent_reg = er.async_get(hass)
    (power,) = (
        e
        for e in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        if e.unique_id.endswith("_power_switch")
    )
    state = hass.states.get(power.entity_id)
    assert state is not None
    return state.state


async def test_powered_off_appliance_restarts_as_off(hass: HomeAssistant, mock_entry) -> None:
    """A washer that powered itself off stops answering locally minutes
    later, so a restart after that showed it unavailable until it was woken
    by hand. Off at the last close comes back off."""
    await _setup_online_then_unload(hass, mock_entry, _washer_powered("Off"))

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert _power_switch_state(hass, mock_entry) == "off"
        await _tick(hass)

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.last_update_success
    assert _power_switch_state(hass, mock_entry) == "off"

    with _reachable(_washer_powered("On")):
        await _tick(hass)

    assert _power_switch_state(hass, mock_entry) == "on"


async def test_restored_off_state_drops_ocf_identity(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Issue #1004: a saved /oic/p never answers again from /device/0, so
    restoring it kept it in the cache and re-saved it at every close."""
    await _setup_online_then_unload(hass, mock_entry, _washer_powered("Off"))
    key = f"{DOMAIN}.{mock_entry.entry_id}.last_state"
    hass_storage[key]["data"]["resources"]["/oic/p"] = {"mnmn": "Samsung Electronics"}

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert _power_switch_state(hass, mock_entry) == "off"
    assert "/oic/p" not in coordinator.last_resources


async def test_saved_refused_write_goes_once_the_appliance_answers(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Issue #1268: an older release saved a refused write's value in both
    stores, on an href the appliance doesn't have. The first live read ends
    it, and later polls don't bring it back."""
    resources = _washer_powered("Off")
    await _setup_online_then_unload(hass, mock_entry, resources)
    href = "/temperature/desired/0"
    for key in (f"{DOMAIN}.{mock_entry.entry_id}.last_state", _store_key(mock_entry)):
        hass_storage[key]["data"]["resources"][href] = {"temperature": 24}

    with _reachable(resources):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
        assert href not in coordinator.last_resources
        await _tick(hass)

    assert href not in coordinator.last_resources
    assert href in coordinator._unconfirmed  # ages out of the snapshot
    assert _power_switch_state(hass, mock_entry) == "off"


async def test_powered_on_appliance_still_restarts_unavailable(
    hass: HomeAssistant, mock_entry
) -> None:
    """Only a saved power-off is carried: an appliance last seen on may be
    mid-cycle or may since have switched off, and its last values would be
    a guess."""
    await _setup_online_then_unload(hass, mock_entry, _washer_powered("On"))

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert all(s.state == "unavailable" for s in hass.states.async_all())


async def test_last_state_removed_when_entry_removed(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    await _setup_online_then_unload(hass, mock_entry, _washer_powered("Off"))
    key = f"{DOMAIN}.{mock_entry.entry_id}.last_state"
    assert hass_storage[key]["data"]["resources"]

    await hass.config_entries.async_remove(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage.get(key, {}).get("data") is None


async def test_last_state_saved_through_homeassistant_stop(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """A real restart saves from the EVENT_HOMEASSISTANT_STOP handler while
    HA is stopping, when Store holds the write until the final-write stage,
    not from an explicit unload. Go through the whole hass.async_stop()."""
    key = f"{DOMAIN}.{mock_entry.entry_id}.last_state"
    with _reachable(_washer_powered("Off")):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        assert hass_storage.get(key, {}).get("data") is None
        await hass.async_stop()

    assert _powered_off(from_json_safe(hass_storage[key]["data"]["resources"]))


async def test_last_state_discarded_once_the_appliance_answers(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Only the most recent close may be restored. Saved off, then seen
    running, then stopped without a close (a crash or power loss) while the
    appliance is dark: the earlier off must not come back."""
    key = f"{DOMAIN}.{mock_entry.entry_id}.last_state"
    await _setup_online_then_unload(hass, mock_entry, _washer_powered("Off"))
    assert hass_storage[key]["data"]["resources"]

    with _reachable(_washer_powered("On")):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        assert hass_storage.get(key, {}).get("data") is None
        # Stands in for the unclean stop: async_close never gets to save.
        with patch(f"{_COORD}._async_save_last_state", AsyncMock()):
            await hass.config_entries.async_unload(mock_entry.entry_id)
            await hass.async_block_till_done()

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert all(s.state == "unavailable" for s in hass.states.async_all())


# ---------------------------------------------------------------------------
# An appliance that answers in plaintext but opens no session (issue #1298)
# ---------------------------------------------------------------------------


@contextmanager
def _wedged(*, answers_plaintext: bool):
    """The secure port stops answering while the plaintext stack does or
    doesn't -- the DA_WM_TP1_21_COMMON washer and dryer of issue #1298 after
    a router reboot. `_connect_session` runs for real, so the port lookup it
    makes on a failed handshake is the one under test. Each cycle counts as
    a failed one here: a handshake timeout is otherwise deferred
    `_POLL_TIMEOUT_LIMIT` times first (see _defer_reconnect_for)."""

    def _lookup(host, current, device_id=None, *, probe_scan=False, include_current=False):
        return None, answers_plaintext

    with (
        patch.object(probing, "moved_secure_port", _lookup),
        patch.object(LocalThingsCoordinator, "_POLL_TIMEOUT_LIMIT", 1),
        patch(f"{_COORD}._open_session", side_effect=SessionTimeoutError()),
        patch(f"{_COORD}._close_session"),
    ):
        yield


async def test_an_appliance_that_answers_in_plaintext_stops_carrying_its_state(
    hass: HomeAssistant, mock_entry
) -> None:
    """Issue #1298: a dryer whose secure port wedged kept reporting the last
    values it had, off, for two hours while it ran a full load. An appliance
    whose own stack answers the port lookup isn't the switched-off one that
    carrying is for, so its entities go unavailable once a brief outage
    (README, "Brief disconnects are normal") is ruled out."""
    with _reachable(_washer_powered("Off")):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
    assert _power_switch_state(hass, mock_entry) == "off"

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    with _wedged(answers_plaintext=True):
        await _tick(hass)
        assert _power_switch_state(hass, mock_entry) == "off"
        for _ in range(coordinator._AWAKE_CARRY_CYCLES):
            await _tick(hass)

    assert not coordinator.last_update_success
    assert _power_switch_state(hass, mock_entry) == "unavailable"


async def test_values_dropped_while_awake_stay_dropped_once_it_goes_silent(
    hass: HomeAssistant, mock_entry
) -> None:
    """Cutting a wedged appliance at the breaker must not bring back the values
    it was wedged with; only an answer ends the outage."""
    with _reachable(_washer_powered("Off")):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    with _wedged(answers_plaintext=True):
        for _ in range(coordinator._AWAKE_CARRY_CYCLES + 1):
            await _tick(hass)
    assert _power_switch_state(hass, mock_entry) == "unavailable"

    # The next lookup is due a minute after the last one.
    coordinator._next_rediscovery_ts = 0.0
    with _wedged(answers_plaintext=False):
        await _tick(hass)
    assert not coordinator._answered_lookup
    assert _power_switch_state(hass, mock_entry) == "unavailable"

    with _reachable(_washer_powered("Off")):
        await _tick(hass)
    assert _power_switch_state(hass, mock_entry) == "off"


async def test_one_answered_lookup_while_switching_off_keeps_the_values(
    hass: HomeAssistant, mock_entry
) -> None:
    """An appliance can answer one lookup on its way off, which must not count
    against it once it is dark."""
    with _reachable(_washer_powered("Off")):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    with _wedged(answers_plaintext=True):
        await _tick(hass)
    assert coordinator._answered_lookup
    coordinator._next_rediscovery_ts = 0.0
    with _wedged(answers_plaintext=False):
        for _ in range(coordinator._AWAKE_CARRY_CYCLES + 1):
            await _tick(hass)
    assert _power_switch_state(hass, mock_entry) == "off"


async def test_a_silent_appliance_still_carries_its_powered_off_state(
    hass: HomeAssistant, mock_entry
) -> None:
    """The counterpart: an appliance that answers nothing at all is the one
    that powered itself off, and keeps showing off for as long as it stays
    dark (README, "Restarting while an appliance is powered off")."""
    with _reachable(_washer_powered("Off")):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    with _wedged(answers_plaintext=False):
        for _ in range(coordinator._AWAKE_CARRY_CYCLES + 2):
            await _tick(hass)

    assert coordinator.last_update_success
    assert _power_switch_state(hass, mock_entry) == "off"


# ---------------------------------------------------------------------------
# What a cycle against a dark appliance costs (issue #269)
# ---------------------------------------------------------------------------


async def test_dark_appliance_costs_one_handshake_per_cycle(
    hass: HomeAssistant, mock_entry
) -> None:
    """A washer or dryer is switched off most of the day, so every one of
    these cycles is paid for real: a handshake against a device that isn't
    there runs to its full 12s timeout, and the reconnect retry used to add a
    second one plus its pause to every cycle -- and to every setup attempt
    while the appliance stayed dark. There is no session to reconnect when
    the handshake is what failed, so the retry only repeated it."""
    resources = _load_fridge()
    await _setup_online_then_unload(hass, mock_entry, resources)

    handshakes: list[float] = []
    with _dark(handshakes):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert len(handshakes) == 1

        for expected in (2, 3, 4):
            await _tick(hass)
            assert len(handshakes) == expected


async def test_dark_appliance_reports_its_outage_once(
    hass: HomeAssistant, mock_entry, caplog
) -> None:
    """Sitting through an outage is what this integration is built to do
    (issue #295), so it must not log an error every 30s for as long as the
    appliance is off -- the reporter on issue #269 read exactly that repeated
    line as the integration having failed. One INFO line per outage, and one
    when the device comes back."""
    resources = _load_fridge()
    await _setup_online_then_unload(hass, mock_entry, resources)

    caplog.clear()
    caplog.set_level(logging.INFO)
    with _dark([]):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        for _ in range(3):
            await _tick(hass)

    # A switched-off appliance is expected, so the outage is reported at INFO
    # and nothing at all reaches ERROR.
    ours = [r for r in caplog.records if r.name.startswith(f"{_COORD_LOGGER}.")]
    assert [r for r in ours if r.levelno >= logging.WARNING] == []
    outages = [r for r in ours if "device unreachable" in r.getMessage()]
    assert len(outages) == 1
    assert outages[0].levelno == logging.INFO

    with _reachable(resources):
        await _tick(hass)

    recovered = [r for r in caplog.records if "device answered again" in r.getMessage()]
    assert len(recovered) == 1
    assert recovered[0].levelno == logging.INFO


async def test_dark_appliance_without_a_handshake_polls_once_per_cycle(
    hass: HomeAssistant, mock_entry, caplog
) -> None:
    """The 8888 transport opens no session, so a switched-off washer fails in
    the poll itself rather than the handshake. Once the outage is reported,
    each cycle must cost one request and no warning -- the reconnect retry
    used to add a second request and a WARNING to every cycle."""
    resources = _load_fridge()
    await _setup_online_then_unload(hass, mock_entry, resources)

    polls: list[float] = []

    def _poll(self) -> dict:
        polls.append(time.monotonic())
        raise RuntimeError("poll GET failed: [Errno 113] Host is unreachable")

    caplog.clear()
    caplog.set_level(logging.INFO)
    with (
        patch(f"{_COORD}._connect_session"),
        patch(f"{_COORD}._poll_once", _poll),
        patch(f"{_COORD}._close_session"),
        patch.object(LocalThingsCoordinator, "_RECONNECT_PAUSE_S", 0),
    ):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        after_setup = len(polls)

        for expected in (1, 2, 3, 4):
            await _tick(hass)
            assert len(polls) == after_setup + expected

    ours = [r for r in caplog.records if r.name.startswith(f"{_COORD_LOGGER}.")]
    assert [r for r in ours if r.levelno >= logging.WARNING] == []
    assert len([r for r in ours if "poll failed after reconnect" in r.getMessage()]) == 1


async def test_broken_session_still_reconnects_within_the_cycle(
    hass: HomeAssistant, mock_entry
) -> None:
    """The counterpart guard: skipping the reconnect is only right when the
    handshake never completed. A session that opened and then failed mid-poll
    still gets torn down and re-established without waiting a whole cycle."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._discovered = True

    with (
        patch.object(
            LocalThingsCoordinator, "_poll_once", side_effect=RuntimeError("poll GET failed")
        ) as poll,
        patch.object(LocalThingsCoordinator, "_close_session") as close,
        patch("custom_components.localthings.coordinator.asyncio.sleep"),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()

    assert poll.call_count == 2
    close.assert_called_once()


# ---------------------------------------------------------------------------
# A Collection board's href that missed the first live read (issue #833)
# ---------------------------------------------------------------------------

_EHS_TYPES = ("oic.wk.d", "oic.d.airconditioner")
_EHS_CYCLE = "/0a1b2c3d-0000-4000-8000-000001200000/ehscycle/vs/0"


async def test_collection_board_keeps_a_subdevice_href_that_missed_the_first_read(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Issue #833: the MIM-H04EN's heat pump answered its seed without
    /ehscycle/vs/0 on the first live read after a load from the snapshot.
    Discovering from that read alone dropped the cycle log's 11 entities and
    reconciled the entry down to the smaller set, orphaning them until a
    manual reload. The entities registered from the snapshot are kept and
    the snapshot keeps the href; its value stays out of the state cache
    until it answers."""
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    assert _EHS_CYCLE in full

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    cycle_keys = {b.desc.key for b in coordinator.bound if b.href == _EHS_CYCLE}
    assert len(cycle_keys) == 11

    missed = {href: rep for href, rep in full.items() if href != _EHS_CYCLE}
    reload = await _first_live_cycle(hass, coordinator, missed, materialized)

    reload.assert_not_called()
    assert {b.desc.key for b in coordinator.bound if b.href == _EHS_CYCLE} == cycle_keys
    assert _EHS_CYCLE not in coordinator.last_resources
    assert _EHS_CYCLE in hass_storage[_store_key(mock_entry)]["data"]["resources"]


def _ehs_snapshot(hass_storage, entry, resources=None):
    """The MIM-H04EN's full discovery banked as `entry`'s snapshot; returns
    (full resources, materialized subdevices)."""
    from dataclasses import asdict

    from custom_components.localthings.registry.encode import json_safe
    from tests.conftest import _discover_full, _load_device_full

    main, oic_res, seeds = _load_device_full("ehs_mim_h04en")
    _, materialized, _, full, _ = _discover_full(main, oic_res, seeds, _EHS_TYPES)
    identity = DeviceIdentity(
        manufacturer="Samsung Electronics",
        model="MIM-H04EN",
        name="EHS",
        serial=None,
        device_id="7b1f0c9e-2a44-4d6b-9f10-4c8e2b5a0d31",
        device_types=_EHS_TYPES,
        raw={"/oic/res": oic_res},
    )
    hass_storage[_store_key(entry)] = {
        "version": 1,
        "minor_version": 1,
        "key": _store_key(entry),
        "data": {
            "resources": json_safe(full if resources is None else resources),
            "subdevice_candidates": [asdict(s) for s in materialized],
            "identity": asdict(identity),
        },
    }
    return full, materialized, identity


async def _first_live_cycle(hass, coordinator, live, subdevices):
    def _enumerate(resources):
        coordinator.subdevices = list(subdevices)
        return resources

    with (
        patch.object(coordinator, "_poll_once", return_value=live),
        patch.object(coordinator, "_enumerate_subdevices_blocking", side_effect=_enumerate),
        patch.object(coordinator, "_attempt_observe_mode") as subscribe,
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        await coordinator._async_update_data()
    reload.subscribe = subscribe
    return reload


async def _later_cycles(hass, coordinator, live, cycles):
    with (
        patch.object(coordinator, "_poll_once", return_value=live),
        patch.object(coordinator, "_attempt_observe_mode"),
        patch.object(coordinator, "_maybe_retry_observe_mode"),
    ):
        for _ in range(cycles):
            await coordinator._async_update_data()
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_snapshot_lets_go_of_an_href_its_owner_answered_without(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """An href is let go only once its owner has answered
    _PRUNE_AFTER_CYCLES cycles without it, and then only from the
    snapshot: the entity stays registered this run."""
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    missed = {href: rep for href, rep in full.items() if href != _EHS_CYCLE}
    await _first_live_cycle(hass, coordinator, missed, materialized)
    banked = lambda: hass_storage[_store_key(mock_entry)]["data"]["resources"]  # noqa: E731

    with patch.object(LocalThingsCoordinator, "_PRUNE_AFTER_CYCLES", 3):
        await _later_cycles(hass, coordinator, missed, 2)
        assert _EHS_CYCLE in banked()
        await _later_cycles(hass, coordinator, missed, 1)
    assert _EHS_CYCLE not in banked()
    assert any(b.href == _EHS_CYCLE for b in coordinator.bound)


async def test_snapshot_keeps_an_href_that_answers_later(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    missed = {href: rep for href, rep in full.items() if href != _EHS_CYCLE}
    await _first_live_cycle(hass, coordinator, missed, materialized)

    with patch.object(LocalThingsCoordinator, "_PRUNE_AFTER_CYCLES", 3):
        await _later_cycles(hass, coordinator, full, 1)
        await _later_cycles(hass, coordinator, missed, 5)
    assert _EHS_CYCLE in hass_storage[_store_key(mock_entry)]["data"]["resources"]


async def test_silent_sibling_keeps_its_entities_however_long_main_answers(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """A sibling whose seed doesn't answer -- an indoor unit switched off
    for the season -- keeps its entities registered and unavailable, and
    the main unit answering doesn't count against its hrefs."""
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    (heat_pump,) = materialized
    main_only = {href: rep for href, rep in full.items() if not heat_pump.owns(href)}
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    sibling = {bound_id(b) for b in coordinator.bound if b.subdevice == heat_pump}
    assert sibling

    reload = await _first_live_cycle(hass, coordinator, main_only, [])
    with patch.object(LocalThingsCoordinator, "_PRUNE_AFTER_CYCLES", 3):
        await _later_cycles(hass, coordinator, main_only, 10)

    reload.assert_not_called()
    assert sibling <= {bound_id(b) for b in coordinator.bound}
    assert not any(coordinator.provides(b) for b in coordinator.bound if bound_id(b) in sibling)
    banked = hass_storage[_store_key(mock_entry)]
    assert {href for href in full if heat_pump.owns(href)} <= set(banked["data"]["resources"])
    assert heat_pump.key in {su["key"] for su in banked["data"]["subdevice_candidates"]}


async def test_collection_board_keeps_nothing_for_a_sibling_whose_seed_did_not_answer(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """A sibling whose seed timed out isn't enumerated this cycle. Its
    remembered hrefs stay out: kept, they would land in MAIN's view as
    coverage gaps or bind as MAIN's own entities."""
    full, materialized, identity = _ehs_snapshot(hass_storage, mock_entry)
    (heat_pump,) = materialized
    main_only = {href: rep for href, rep in full.items() if not heat_pump.owns(href)}

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._identity = identity
    await _first_live_cycle(hass, coordinator, main_only, [])

    assert coordinator.subdevices == []
    assert not any(heat_pump.owns(b.href) for b in coordinator.bound)
    assert not any(heat_pump.owns(href) for href in coordinator._unbound_hrefs)
    assert not any(heat_pump.owns(href) for href in coordinator._discovery_extra)


def _two_unit_ac_snapshot(hass_storage, entry):
    """Issue #807's shape: a UUID-prefixed indoor sub-unit that /oic/res
    doesn't advertise, with a full resource set. Returns (full, short,
    materialized), where `short` is the sub-unit answering only humidity,
    mode and current temperature."""
    from dataclasses import asdict

    from custom_components.localthings.registry.encode import json_safe
    from tests.conftest import _discover_full, _load_device_full

    main, oic_res, seeds = _load_device_full("airconditioner_fac_bora_2in1")
    _, materialized, _, full, _ = _discover_full(main, oic_res, seeds)
    (sub,) = materialized
    for href, rep in list(full.items()):
        if not sub.owns(href) and not href.startswith(("/oic", "/information", "/device")):
            full.setdefault(sub.to_actual(href), rep)
    short = {
        href: rep
        for href, rep in full.items()
        if not sub.owns(href)
        or any(part in href for part in ("/humidity/", "/mode/", "/temperature/current"))
    }
    identity = DeviceIdentity(
        manufacturer="Samsung Electronics",
        model="AC",
        name="AC",
        serial=None,
        device_id="5d0f3c2e-8a1b-4c6d-9e7f-0a1b2c3d4e5f",
        device_types=(),
        raw={"/oic/res": oic_res},
    )
    hass_storage[_store_key(entry)] = {
        "version": 1,
        "minor_version": 1,
        "key": _store_key(entry),
        "data": {
            "resources": json_safe(full),
            "subdevice_candidates": [asdict(s) for s in materialized],
            "identity": asdict(identity),
        },
    }
    return full, short, materialized


async def test_a_sub_unit_answering_short_never_reloads(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Issue #807: the sub-unit alternated between its full set and three
    resources on consecutive first reads. Each difference from the snapshot
    reloaded the entry, which closed the session mid-subscribe and loaded a
    snapshot the next read disagreed with again, forever."""
    full, short, materialized = _two_unit_ac_snapshot(hass_storage, mock_entry)
    expected = None
    for live in (short, full, short, short, full):
        coordinator = LocalThingsCoordinator(hass, mock_entry)
        assert await coordinator.async_rehydrate()
        registered = {bound_id(b) for b in coordinator.bound}
        expected = expected or registered
        assert registered == expected
        reload = await _first_live_cycle(hass, coordinator, live, materialized)
        reload.assert_not_called()
        # The short read really binds less; what it missed is kept, not lost.
        assert bool(coordinator.registration.retained) is (live is short)
        assert {bound_id(b) for b in coordinator.bound} == expected
        assert set(full) <= set(hass_storage[_store_key(mock_entry)]["data"]["resources"])


async def test_a_short_first_read_catches_up_without_a_reload(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Issue #807, after the loop: the run that started on the short read
    provides, polls and subscribes what a run that started on the full read
    does, once the full set answers."""
    from custom_components.localthings.observe import MODE_OBSERVE

    full, short, materialized = _two_unit_ac_snapshot(hass_storage, mock_entry)
    reference = LocalThingsCoordinator(hass, mock_entry)
    assert await reference.async_rehydrate()
    await _first_live_cycle(hass, reference, full, materialized)

    _two_unit_ac_snapshot(hass_storage, mock_entry)
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    await _first_live_cycle(hass, coordinator, short, materialized)
    tiered = set(coordinator._hot_hrefs) | set(coordinator._warm_hrefs)
    assert tiered < set(reference._hot_hrefs) | set(reference._warm_hrefs)
    coordinator._observe._set_mode(MODE_OBSERVE)
    coordinator._session = cast(Any, object())

    with (
        patch.object(coordinator._observe, "add_hrefs") as add_hrefs,
        patch.object(coordinator, "_run_subpolls"),
        patch.object(coordinator, "_close_session"),
    ):
        await _later_cycles(hass, coordinator, full, 2)
    coordinator._session = None

    def provided(c: LocalThingsCoordinator) -> set:
        return {bound_id(b) for b in c.bound if c.provides(b)}

    assert provided(coordinator) == provided(reference)
    assert coordinator._hot_hrefs == reference._hot_hrefs
    assert coordinator._warm_hrefs == reference._warm_hrefs
    # Subscribed once, with exactly what the short read left out.
    add_hrefs.assert_called_once()
    tiers = {"hot": reference._hot_hrefs, "warm": reference._warm_hrefs}
    wanted = {h for t in coordinator._subscribe_tiers for h in tiers.get(t, ())} - tiered
    assert set(add_hrefs.call_args.args[1]) == wanted


async def test_a_changed_device_type_reloads_once_per_run(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Nothing registered for the old type belongs to the appliance now
    answering, so this is the one difference that still reloads -- once,
    so a type that flips between reads can't loop."""
    _ehs_snapshot(hass_storage, mock_entry)
    fridge = _load_fridge()
    for expected_calls in (1, 0):
        coordinator = LocalThingsCoordinator(hass, mock_entry)
        assert await coordinator.async_rehydrate()
        snapshot_type = coordinator.device_type_name
        # The appliance now answering reports no OCF type, so its modelNum routes it.
        assert coordinator._identity is not None
        coordinator._identity = replace(coordinator._identity, device_types=())
        reload = await _first_live_cycle(hass, coordinator, fridge, [])
        assert coordinator.device_type_name != snapshot_type
        assert reload.call_count == expected_calls
        # The reload closes this session, so nothing subscribes on it.
        assert reload.subscribe.called is not expected_calls
        if not expected_calls:
            # Refused: the old type's entities are kept, unavailable, rather
            # than left registered with nothing to show.
            old = [b for b in coordinator.bound if b.href not in fridge]
            assert old
            assert not any(coordinator.provides(b) for b in old)
        _ehs_snapshot(hass_storage, mock_entry)


async def test_an_unresolved_type_is_a_short_read_not_a_new_appliance(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """A first read whose /information/vs/0 timed out resolves no type. That
    says nothing about the appliance, so it neither reloads nor replaces
    the snapshot with the short read."""
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    assert coordinator._identity is not None
    coordinator._identity = replace(coordinator._identity, device_types=())
    short = {href: rep for href, rep in full.items() if not href.endswith("/information/vs/0")}

    reload = await _first_live_cycle(hass, coordinator, short, materialized)

    assert coordinator.device_type_name is None
    reload.assert_not_called()
    assert set(full) <= set(hass_storage[_store_key(mock_entry)]["data"]["resources"])


async def test_a_type_resolved_later_takes_its_family_read_lock(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """`read_per_href_lock` follows the family a later read resolves, as
    `subscribe_tiers` does."""
    from custom_components.localthings import coordinator as coordinator_module

    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    identity = coordinator._identity
    assert identity is not None
    coordinator._identity = replace(identity, device_types=())
    short = {href: rep for href, rep in full.items() if not href.endswith("/information/vs/0")}
    await _first_live_cycle(hass, coordinator, short, materialized)
    assert coordinator.device_type_name is None
    assert not coordinator._read_per_href_lock
    coordinator._identity = identity
    real = coordinator_module.registry_for

    def _opted_in(name):
        return replace(real(name), read_per_href_lock=True)

    with patch.object(coordinator_module, "registry_for", _opted_in):
        assert await coordinator._grow(full, list(materialized), bank=full)

    assert coordinator.device_type_name is not None
    assert coordinator._read_per_href_lock


async def test_an_owner_that_lost_most_of_its_resources_still_prunes_them(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """The awake bar is what the owner answered on the read discovery ran
    on, not everything bound, or a sub-unit that really lost most of its
    resources (a firmware update, say) would never count as answering."""
    full, short, materialized = _two_unit_ac_snapshot(hass_storage, mock_entry)
    (sub,) = materialized
    gone = {href for href in full if href not in short}
    assert len(gone) > len(short) - len([h for h in short if not sub.owns(h)])
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    await _first_live_cycle(hass, coordinator, short, materialized)

    with patch.object(LocalThingsCoordinator, "_PRUNE_AFTER_CYCLES", 3):
        await _later_cycles(hass, coordinator, short, 3)

    banked = set(hass_storage[_store_key(mock_entry)]["data"]["resources"])
    assert not gone & banked


async def test_an_entity_live_discovery_excludes_is_unavailable(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """The snapshot registered it; the live read keeps its href but drops the
    field its exists_fn needs. It stays registered for the run, but shows as
    unavailable rather than with a stale or empty value."""
    resources = _load_fridge()
    with _reachable(resources):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
        gated = next(
            b
            for b in coordinator.bound
            if b.desc.exists_fn is not None
            and b.desc.field
            and b.desc.field in resources.get(b.href, {})
            and len(resources[b.href]) > 1
            and not b.desc.exists_fn(
                {k: v for k, v in resources[b.href].items() if k != b.desc.field}, resources
            )
        )
        await hass.config_entries.async_unload(mock_entry.entry_id)
        await hass.async_block_till_done()

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
    live = {**resources, gated.href: dict(resources[gated.href])}
    del live[gated.href][gated.desc.field]
    with _reachable(live):
        await _tick(hass)

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    unique_id = f"{DOMAIN}_{coordinator.device_key}_{_key(gated)}"
    entity_id = er.async_get(hass).async_get_entity_id(bound_id(gated)[0], DOMAIN, unique_id)
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None and state.state == "unavailable"


async def test_a_snapshot_load_cleans_the_registry_again_once_live(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Setup cleans stale rows against the snapshot; the first live cycle
    runs the same pass against what it found, as the old reload did."""
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    with patch(
        "custom_components.localthings.coordinator.async_reconcile_entities", return_value=[]
    ) as reconcile:
        await _first_live_cycle(hass, coordinator, full, materialized)
        reconcile.assert_called_once()
        await _later_cycles(hass, coordinator, full, 1)
        reconcile.assert_called_once()


async def test_a_dormant_sub_unit_is_added_once_it_answers(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """A heat pump that was off when HA started keeps its entities from the
    snapshot, unavailable. When its seed answers with live state it joins
    polling and its entities show values again, without a restart."""
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    (heat_pump,) = materialized
    main_only = {href: rep for href, rep in full.items() if not heat_pump.owns(href)}
    seed = {href: rep for href, rep in full.items() if heat_pump.owns(href)}
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    await _first_live_cycle(hass, coordinator, main_only, [])
    sibling = [b for b in coordinator.bound if b.subdevice == heat_pump]
    assert sibling and not any(coordinator.provides(b) for b in sibling)

    with (
        patch.object(LocalThingsCoordinator, "_DORMANT_RETRY_CYCLES", 2),
        patch.object(coordinator, "_read_dormant_seed", return_value=seed),
    ):
        await _later_cycles(hass, coordinator, main_only, 2)

    assert heat_pump in coordinator.subdevices
    # What the seed includes is provided again; what it excludes stays
    # retained, showing whatever live data shows (nothing).
    retained = [b for b in coordinator.bound if bound_id(b) in coordinator.registration.retained]
    assert not any(is_included(b, coordinator, live=True) for b in retained)
    assert any(coordinator.provides(b) for b in sibling)
    banked = hass_storage[_store_key(mock_entry)]["data"]
    assert heat_pump.key in {su["key"] for su in banked["subdevice_candidates"]}


async def test_a_quiet_sub_unit_is_read_with_backoff(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    (heat_pump,) = materialized
    main_only = {href: rep for href, rep in full.items() if not heat_pump.owns(href)}
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    await _first_live_cycle(hass, coordinator, main_only, [])

    with (
        patch.object(LocalThingsCoordinator, "_DORMANT_RETRY_CYCLES", 2),
        patch.object(LocalThingsCoordinator, "_DORMANT_RETRY_MAX_CYCLES", 8),
        patch.object(coordinator, "_read_dormant_seed", return_value={}) as seed,
    ):
        await _later_cycles(hass, coordinator, main_only, 30)

    # Due at cycles 2, 4, 8, 16, 24: doubling to the cap, never every cycle.
    assert seed.call_count == 5
    assert heat_pump not in coordinator.subdevices


async def test_live_registry_cleanup_leaves_a_missed_href_alone(
    hass: HomeAssistant, mock_entry
) -> None:
    """prune_when_excluded removes a row when its exists_fn excludes a rep
    that's there. A first live read that missed the href entirely is no
    evidence, so the live cleanup pass must keep the row (#807)."""
    resources = _load_fridge()
    await _setup_online_then_unload(hass, mock_entry, resources)
    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    rapid = next(b for b in coordinator.bound if b.desc.key == "rapid_fridge")
    unique_id = f"{DOMAIN}_{coordinator.device_key}_{_key(rapid)}"
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("switch", DOMAIN, unique_id) is not None

    missed = {href: rep for href, rep in resources.items() if href != rapid.href}
    with _reachable(missed):
        await _tick(hass)

    assert registry.async_get_entity_id("switch", DOMAIN, unique_id) is not None


async def test_a_type_change_whose_snapshot_cannot_be_saved_does_not_reload(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """The reload must come back up on the new discovery. If that can't be
    banked, reloading would only replay the old type."""
    _ehs_snapshot(hass_storage, mock_entry)
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    assert coordinator._identity is not None
    coordinator._identity = replace(coordinator._identity, device_types=())
    with patch.object(coordinator._snapshot_store, "async_save", side_effect=OSError("disk")):
        reload = await _first_live_cycle(hass, coordinator, _load_fridge(), [])
    reload.assert_not_called()


async def test_an_entity_a_read_excludes_is_retained_unavailable(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """A registered entity this read bound and excluded is retained, not
    dropped: a short read can answer an href without the entity's field.
    It shows whatever live data shows, which is nothing yet."""
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    registered = list(coordinator.bound)
    previous = replace(coordinator.registration)
    await _first_live_cycle(hass, coordinator, full, materialized)
    dropped = next(b for b in registered if bound_id(b) in previous.static)
    # As if this live discovery had excluded it.
    coordinator._judge_registration(full)
    coordinator.registration.static -= {bound_id(dropped)}

    coordinator._retain(registered, previous)
    assert bound_id(dropped) in coordinator.registration.retained
    with patch("custom_components.localthings.coordinator.is_included", return_value=False):
        assert not coordinator.provides(dropped)


async def test_an_owner_with_nothing_to_measure_never_counts_as_awake(
    hass: HomeAssistant, mock_entry
) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._awake_baseline = {"": frozenset(), "unit": frozenset({"/a"})}
    assert coordinator._owners_awake({}) == set()
    assert coordinator._owners_awake({"/a": {}}) == {"unit"}


async def test_a_failed_recovery_leaves_the_sub_unit_dormant(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Nothing changes until everything that can fail has run, so a failed
    attempt is retried rather than leaving the unit half-added."""
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    (heat_pump,) = materialized
    main_only = {href: rep for href, rep in full.items() if not heat_pump.owns(href)}
    seed = {href: rep for href, rep in full.items() if heat_pump.owns(href)}
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    await _first_live_cycle(hass, coordinator, main_only, [])
    bound_before = list(coordinator.bound)

    with (
        patch.object(LocalThingsCoordinator, "_DORMANT_RETRY_CYCLES", 1),
        patch.object(coordinator, "_read_dormant_seed", return_value=seed),
        patch.object(coordinator, "_judged", side_effect=RuntimeError("odd rep")),
    ):
        await _later_cycles(hass, coordinator, main_only, 1)

    assert heat_pump not in coordinator.subdevices
    assert coordinator.bound == bound_before
    assert heat_pump.key in coordinator._dormant_due


async def test_a_recovered_sub_unit_is_subscribed_in_observe_mode(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """Subscriptions are made once, after first discovery; a sub-unit that
    joins later subscribes its own hot and warm hrefs."""
    from custom_components.localthings.observe import MODE_OBSERVE

    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    (heat_pump,) = materialized
    main_only = {href: rep for href, rep in full.items() if not heat_pump.owns(href)}
    seed = {href: rep for href, rep in full.items() if heat_pump.owns(href)}
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    await _first_live_cycle(hass, coordinator, main_only, [])
    coordinator._observe._set_mode(MODE_OBSERVE)
    coordinator._session = cast(Any, object())

    with (
        patch.object(coordinator._observe, "add_hrefs") as add_hrefs,
        patch.object(coordinator, "_close_session"),
    ):
        assert await coordinator._materialize(heat_pump, seed)

    add_hrefs.assert_called_once()
    subscribed = add_hrefs.call_args.args[1]
    assert subscribed and all(heat_pump.owns(href) for href in subscribed)
    coordinator._session = None


async def test_a_rep_answered_short_keeps_its_entities_in_the_snapshot(
    hass: HomeAssistant, mock_entry, hass_storage
) -> None:
    """An href that answers without a registered entity's field mustn't
    take that entity from the next start: the banked rep keeps the field."""
    full, materialized, _ = _ehs_snapshot(hass_storage, mock_entry)
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert await coordinator.async_rehydrate()
    target = next(
        b
        for b in coordinator.bound
        if bound_id(b) in coordinator.registration.static
        and b.desc.field
        and b.desc.exists_fn is None
        and not b.desc.dynamic_presence
        and len(full.get(b.href, {})) > 2
    )
    partial = {
        **full,
        target.href: {k: v for k, v in full[target.href].items() if k != target.desc.field},
    }
    await _first_live_cycle(hass, coordinator, partial, materialized)

    banked = hass_storage[_store_key(mock_entry)]["data"]["resources"]
    assert target.desc.field in banked[target.href]
    again = LocalThingsCoordinator(hass, mock_entry)
    assert await again.async_rehydrate()
    assert again.registrable(next(b for b in again.bound if bound_id(b) == bound_id(target)))


_TV_IDENTITY = DeviceIdentity(
    manufacturer="Samsung Electronics",
    model="UE50TU7172UXXH",
    name="Samsung 7 Series (50)",
    serial=None,
    device_types=("oic.wk.d", "oic.d.tv"),
)


def _load_tv() -> dict:
    data = json.loads((FIXTURES / "tv_ue50tu7172_device.json").read_text())
    return parse_device0_batch(data["device0"])


async def test_tv_offline_load_recovers_everything_including_the_remote(
    hass: HomeAssistant, mock_entry
) -> None:
    """Set up while the TV is off, every entity recovers once it answers, the remote included."""
    resources = _load_tv()
    with _reachable(resources, identity=_TV_IDENTITY):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        entity_ids = sorted(s.entity_id for s in hass.states.async_all())
        await hass.config_entries.async_unload(mock_entry.entry_id)
        await hass.async_block_till_done()

    remote_ids = [eid for eid in entity_ids if eid.startswith("remote.")]
    assert remote_ids, f"no remote in the live set: {entity_ids}"

    with _unreachable():
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()

    with _reachable(resources, identity=_TV_IDENTITY):
        await _tick(hass)

    def _state_of(eid: str) -> str:
        state = hass.states.get(eid)
        assert state is not None, f"{eid} not in the state machine at all"
        return state.state

    stuck = [eid for eid in entity_ids if _state_of(eid) == "unavailable"]
    assert stuck == [], f"entities still unavailable after recovery: {stuck}"
    # A RemoteEntity without is_on stays "unknown", which looks unrecovered.
    remote_state = _state_of(remote_ids[0])
    assert remote_state in ("on", "off"), f"remote renders {remote_state!r}"

    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][mock_entry.entry_id]
    with patch.object(coordinator, "_async_put") as put:
        await hass.services.async_call(
            "remote",
            "send_command",
            {"entity_id": remote_ids[0], "command": ["volume_up"]},
            blocking=True,
        )
    put.assert_called_once()
    call_body = put.call_args[0][1]
    assert put.call_args[0][0] == ["sec", "tv", "remotecontrol"]
    assert call_body.get("x.com.samsung.tv.keyvalue") == "KEY_VOLUP"
