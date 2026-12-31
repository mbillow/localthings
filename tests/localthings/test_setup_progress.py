"""Setup probes that outlast the submitted request (#742, #1302).

A probe can take minutes and a reverse proxy often allows a request 60 s, so a
slow one moves behind a progress screen.
"""

from __future__ import annotations

import asyncio
import threading
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings import config_flow
from custom_components.localthings.config_flow import (
    CannotConnect,
    NonApplianceStack,
    TvServiceCanBeEnabled,
)
from custom_components.localthings.const import (
    CONF_DEVICE_KEY,
    CONF_DEVICE_TOKEN,
    CONF_HOST,
    DOMAIN,
)

from .conftest import MOCK_HOST, _probe_result
from .test_legacy_flow import LEGACY_DEVICE, _legacy_entry, legacy_bridge  # noqa: F401

PROBE_INFO = _probe_result(recognized=True)
FLOW = "custom_components.localthings.config_flow"


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(config_flow, "_SUBMIT_WAIT_S", 0)


@contextmanager
def _held_probe(*outcomes):
    """Probes that finish only once released, in turn; yields (release, calls)."""
    release = threading.Event()
    calls: list[tuple] = []
    results = iter(outcomes)

    def _probe(*args):
        calls.append(args)
        assert release.wait(5)
        release.clear()
        outcome = next(results)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with (
        patch(f"{FLOW}._probe_and_validate", _probe),
        patch("custom_components.localthings.async_setup_entry", return_value=True),
    ):
        try:
            yield release, calls
        finally:
            release.set()


async def _submit(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    return await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: MOCK_HOST})


async def _finish(hass: HomeAssistant, result, release: threading.Event):
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_action"] == "probing"
    assert result["description_placeholders"] == {"host": MOCK_HOST}
    release.set()
    await hass.async_block_till_done()
    return await hass.config_entries.flow.async_configure(result["flow_id"])


async def test_a_slow_probe_shows_progress_and_then_creates_the_entry(hass: HomeAssistant):
    with _held_probe(PROBE_INFO) as (release, _):
        result = await _finish(hass, await _submit(hass), release)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == MOCK_HOST


async def test_a_slow_failure_returns_to_the_form_with_its_error(hass: HomeAssistant):
    with _held_probe(CannotConnect("nothing there"), PROBE_INFO) as (release, _):
        result = await _finish(hass, await _submit(hass), release)
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": CannotConnect.error_key}

        # The form takes another try.
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: MOCK_HOST}
        )
        result = await _finish(hass, result, release)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_a_slow_probe_can_end_in_a_menu_that_probes_again(hass: HomeAssistant):
    with _held_probe(NonApplianceStack("helper only"), PROBE_INFO) as (release, _):
        result = await _finish(hass, await _submit(hass), release)
        assert result["type"] is FlowResultType.MENU
        assert result["step_id"] == "non_appliance_stack"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "retry_probe"}
        )
        result = await _finish(hass, result, release)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_an_abort_from_a_slow_probe_ends_the_flow(hass: HomeAssistant):
    MockConfigEntry(
        domain=DOMAIN, unique_id=f"localthings_{PROBE_INFO['device_key']}", version=4
    ).add_to_hass(hass)
    with _held_probe(PROBE_INFO) as (release, _):
        result = await _finish(hass, await _submit(hass), release)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_turning_a_tv_service_on_reaches_a_slow_probe(hass: HomeAssistant):
    """The permission outlives the request that gave it, but not the probe."""
    offline = TvServiceCanBeEnabled("offline", device_key="tv", ocf_device_id="tv-di")
    with _held_probe(offline, CannotConnect("gone"), PROBE_INFO) as (release, calls):
        result = await _finish(hass, await _submit(hass), release)
        assert result["step_id"] == "tv_service_offline"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "tv_service_enable"}
        )
        result = await _finish(hass, result, release)
        assert result["type"] is FlowResultType.FORM

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: MOCK_HOST}
        )
        await _finish(hass, result, release)
    assert [args[6] for args in calls] == [None, "tv-di", None]


async def test_closing_the_dialog_cancels_a_slow_probe(hass: HomeAssistant):
    """Cancelling the task leaves the executor job running, so the job's own
    event is what ends a port search in it (#1363)."""
    with _held_probe(PROBE_INFO) as (release, calls):
        result = await _submit(hass)
        flow = hass.config_entries.flow._progress[result["flow_id"]]
        assert isinstance(flow, config_flow.LocalThingsConfigFlow)
        task = flow._probe_task
        assert task is not None
        for _ in range(500):
            if calls:
                break
            await asyncio.sleep(0.01)
        cancel = calls[0][-1]
        assert not cancel.is_set()
        hass.config_entries.flow.async_abort(result["flow_id"])
        assert cancel.is_set()
        release.set()
        await hass.async_block_till_done()
    assert task.cancelled()
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_a_slow_reconfigure_shows_progress(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "10.0.0.9"}, version=4)
    entry.add_to_hass(hass)
    with _held_probe(CannotConnect("nothing there")) as (release, _):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: MOCK_HOST}
        )
        result = await _finish(hass, result, release)
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": CannotConnect.error_key}


async def test_a_slow_reauth_reloads_only_once_its_result_is_shown(
    hass: HomeAssistant,
    legacy_bridge,  # noqa: F811
    monkeypatch,
):
    """A reload ends the entry's reauth flows, so one during the progress
    screen would leave the dialog with an error."""
    release = threading.Event()

    def _slow(*args):
        assert release.wait(5)
        return LEGACY_DEVICE

    # Not through the fixture's mock, which the test hass runs in the event loop.
    monkeypatch.setattr(config_flow, "_probe_legacy", _slow)
    entry = _legacy_entry(hass)
    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICE_TOKEN: "new-token"}
    )
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    release.set()
    await hass.async_block_till_done()
    # Saved even if the browser never comes back for the result.
    assert entry.data[CONF_DEVICE_TOKEN] == "new-token"
    assert hass.config_entries.flow.async_progress()

    result = await hass.config_entries.flow.async_configure(result["flow_id"])
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"


async def test_a_lost_browser_does_not_block_adding_the_appliance_again(hass: HomeAssistant):
    """The first flow still waits for someone to collect its result."""
    with _held_probe(PROBE_INFO, PROBE_INFO) as (release, _):
        await _submit(hass)
        release.set()
        await hass.async_block_till_done()
        assert not hass.config_entries.async_entries(DOMAIN)

        result = await _finish(hass, await _submit(hass), release)
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_a_lost_browser_does_not_lose_a_reconfigured_address(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_HOST: "10.0.0.9", CONF_DEVICE_KEY: PROBE_INFO["device_key"]},
        unique_id=f"localthings_{PROBE_INFO['device_key']}",
        version=4,
    )
    entry.add_to_hass(hass)
    with _held_probe(PROBE_INFO) as (release, _):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: MOCK_HOST})
        release.set()
        await hass.async_block_till_done()
        assert entry.data[CONF_HOST] == MOCK_HOST

        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["reason"] == "reconfigure_successful"


async def test_a_second_submission_joins_the_probe_already_running(
    hass: HomeAssistant, monkeypatch
):
    """Two windows on one flow, both submitted before the first gives up waiting."""
    monkeypatch.setattr(config_flow, "_SUBMIT_WAIT_S", 5)
    with _held_probe(CannotConnect("nothing there")) as (release, calls):
        flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        first = hass.async_create_task(
            hass.config_entries.flow.async_configure(flow["flow_id"], {CONF_HOST: MOCK_HOST})
        )
        second = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_HOST: MOCK_HOST}
        )
        assert second["type"] is FlowResultType.SHOW_PROGRESS
        release.set()
        assert (await first)["errors"] == {"base": CannotConnect.error_key}
        await hass.async_block_till_done()
    assert len(calls) == 1
