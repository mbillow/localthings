"""The power correction repair, option and storage, through a loaded entry
(#1156). The fixture fridge reports 93 W."""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.localthings import powerscale
from custom_components.localthings.const import CONF_POWER_CORRECTION, DOMAIN, POWER_ISSUE
from custom_components.localthings.coordinator import LocalThingsCoordinator, power_scale_store
from custom_components.localthings.registry.by_type import registry_for

pytestmark = pytest.mark.usefixtures("mock_coordinator_session")

MEASURED = {
    **powerscale.PowerCalibrator().snapshot(),
    "power_wh": 30_000.0,
    "energy_wh": 2000.0,
    "seconds": 25 * 3600.0,
    "changes": 200,
}


async def _load(hass: HomeAssistant, entry, stored: dict | None = None) -> LocalThingsCoordinator:
    if stored is not None:
        await power_scale_store(hass, entry).async_save(stored)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN][entry.entry_id]


def _issue(hass: HomeAssistant, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{POWER_ISSUE}_{entry.entry_id}")


async def _options(hass: HomeAssistant, entry, **answer) -> None:
    options = hass.config_entries.options
    menu = await options.async_init(entry.entry_id)
    form = await options.async_configure(menu["flow_id"], {"next_step_id": "power_correction"})
    await options.async_configure(form["flow_id"], answer)
    await hass.async_block_till_done()


async def test_applying_divides_the_power_and_leaves_the_reading(
    hass: HomeAssistant, mock_entry, fix_flow
):
    coordinator = await _load(hass, mock_entry, MEASURED)
    assert coordinator.data["power_watts"] == 93.0
    energy = coordinator.data["energy_kwh"]

    menu = await fix_flow(_issue(hass, mock_entry).issue_id)
    assert menu["menu_options"] == ["apply", "decline"]
    assert menu["description_placeholders"]["factor"] == "15.0"
    assert menu["description_placeholders"]["reported"] == "1200"
    assert menu["description_placeholders"]["counted"] == "80"
    assert coordinator.data["power_watts"] == 93.0

    done = await fix_flow(flow_id=menu["flow_id"], next_step_id="apply")
    await hass.async_block_till_done()
    assert done["type"] == "create_entry"
    assert _issue(hass, mock_entry) is None
    assert coordinator.data["power_watts"] == 6.2
    assert coordinator.data["energy_kwh"] == energy
    assert coordinator.resource(powerscale.HREF)[powerscale.POWER] == "93"
    assert coordinator.entity_rep(powerscale.HREF)[powerscale.POWER] == 6.2


async def test_the_factor_survives_a_restart(hass: HomeAssistant, mock_entry, fix_flow):
    await _load(hass, mock_entry, MEASURED)
    menu = await fix_flow(_issue(hass, mock_entry).issue_id)
    await fix_flow(flow_id=menu["flow_id"], next_step_id="apply")
    await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()

    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    # An entry with a snapshot makes its first poll in the background.
    await coordinator.async_refresh()
    assert coordinator.data["power_watts"] == 6.2
    assert coordinator.power_correction_diagnostics()["factor"] == 15.0
    assert coordinator.power_correction_diagnostics()["locked"] is False
    assert _issue(hass, mock_entry) is None


async def test_declining_is_final(hass: HomeAssistant, mock_entry, fix_flow):
    coordinator = await _load(hass, mock_entry, MEASURED)
    menu = await fix_flow(_issue(hass, mock_entry).issue_id)
    done = await fix_flow(flow_id=menu["flow_id"], next_step_id="decline")
    assert done["type"] == "create_entry"
    assert mock_entry.options[CONF_POWER_CORRECTION] is False
    assert coordinator.data["power_watts"] == 93.0

    await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, mock_entry) is None


async def test_an_ignored_repair_stays_ignored(hass: HomeAssistant, mock_entry):
    await _load(hass, mock_entry, MEASURED)
    ir.async_ignore_issue(hass, DOMAIN, _issue(hass, mock_entry).issue_id, True)
    await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, mock_entry).dismissed_version is not None


async def test_readings_that_no_longer_qualify_change_nothing(
    hass: HomeAssistant, mock_entry, fix_flow
):
    coordinator = await _load(hass, mock_entry, MEASURED)
    menu = await fix_flow(_issue(hass, mock_entry).issue_id)
    coordinator._power_scale.reset()
    done = await fix_flow(flow_id=menu["flow_id"], next_step_id="apply")
    assert (done["type"], done["reason"]) == ("abort", "not_needed")
    assert coordinator.data["power_watts"] == 93.0
    assert _issue(hass, mock_entry) is None


async def test_the_flow_says_when_the_appliance_is_not_loaded(
    hass: HomeAssistant, mock_entry, fix_flow
):
    await _load(hass, mock_entry, MEASURED)
    issue = _issue(hass, mock_entry)
    await hass.config_entries.async_unload(mock_entry.entry_id)
    done = await fix_flow(issue.issue_id)
    assert (done["type"], done["reason"]) == ("abort", "not_loaded")


async def test_the_option_turns_an_accepted_correction_off_and_on(hass: HomeAssistant, mock_entry):
    accepted = {**MEASURED, "factor": 15.0, "factor_at": MEASURED["seconds"]}
    coordinator = await _load(hass, mock_entry, accepted)
    assert coordinator.data["power_watts"] == 6.2

    answer = {"restart_power_calibration": False}
    await _options(hass, mock_entry, power_correction=False, **answer)
    assert coordinator.data["power_watts"] == 93.0
    await _options(hass, mock_entry, power_correction=True, **answer)
    assert coordinator.data["power_watts"] == 6.2


async def test_measuring_again_forgets_the_factor_for_good(hass: HomeAssistant, mock_entry):
    accepted = {**MEASURED, "factor": 15.0, "factor_at": MEASURED["seconds"], "locked": True}
    coordinator = await _load(hass, mock_entry, accepted)
    await _options(hass, mock_entry, power_correction=True, restart_power_calibration=True)
    assert "restart_power_calibration" not in mock_entry.options
    assert coordinator.data["power_watts"] == 93.0

    await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.power_correction_diagnostics()["factor"] is None
    assert coordinator.power_correction_diagnostics()["measured_hours"] == 0


async def _read_energy(hass: HomeAssistant, coordinator, count: int) -> None:
    clock = [coordinator._power_scale.clock()]
    coordinator._power_scale.clock = lambda: clock[0]
    rep = coordinator.resource(powerscale.HREF)
    start = int(rep[powerscale.ENERGY])
    for i in range(1, count + 1):
        clock[0] += 60
        coordinator._observe.apply(
            powerscale.HREF,
            {**rep, powerscale.POWER: str(900 + i), powerscale.ENERGY: str(start + i)},
            source="sweep",
        )
    # The hass.add_job hop.
    await asyncio.sleep(0)
    await hass.async_block_till_done()


async def test_measuring_is_stored_on_unload_not_on_every_poll(
    hass: HomeAssistant, mock_entry, monkeypatch
):
    coordinator = await _load(hass, mock_entry)
    saves = []
    save = coordinator._power_scale_store.async_save

    async def _save(data):
        saves.append(data)
        await save(data)

    monkeypatch.setattr(coordinator._power_scale_store, "async_save", _save)
    await _read_energy(hass, coordinator, 20)
    measured = coordinator.power_correction_diagnostics()["measured_kwh"]
    assert measured > 0
    assert saves == []

    monkeypatch.setattr(coordinator, "_POWER_SCALE_SAVE_S", 0.0)
    await _read_energy(hass, coordinator, 3)
    assert saves

    await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert coordinator.power_correction_diagnostics()["measured_kwh"] > measured


async def test_an_outage_ends_the_open_window(hass: HomeAssistant, mock_entry):
    coordinator = await _load(hass, mock_entry)
    await _read_energy(hass, coordinator, 5)
    assert coordinator._power_scale._window is not None
    coordinator._device_unreachable("device unreachable", TimeoutError("timed out"))
    assert coordinator._power_scale._window is None


async def test_nothing_is_measured_while_turned_off(hass: HomeAssistant, mock_entry):
    hass.config_entries.async_update_entry(mock_entry, options={CONF_POWER_CORRECTION: False})
    coordinator = await _load(hass, mock_entry)
    await _read_energy(hass, coordinator, 20)
    assert coordinator.power_correction_diagnostics()["measured_kwh"] == 0


async def test_removing_the_entry_removes_the_calibration(hass: HomeAssistant, mock_entry):
    await _load(hass, mock_entry, MEASURED)
    await hass.config_entries.async_remove(mock_entry.entry_id)
    assert await power_scale_store(hass, mock_entry).async_load() is None


def test_only_refrigerators_are_measured():
    """An air conditioner's stuck or placeholder power never gets this far."""
    assert registry_for("refrigerator").calibrates_power
    assert not registry_for("airconditioner").calibrates_power
    assert not registry_for(None).calibrates_power
