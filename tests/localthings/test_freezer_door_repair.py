"""The freezer-door repair and option, through a loaded entry (#1322)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from custom_components.localthings import freezerdoor
from custom_components.localthings.const import CONF_FREEZER_DOOR_XOR, DOMAIN, FREEZER_DOOR_ISSUE
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.freezerdoor import COOLER_HREF, FREEZER_HREF
from custom_components.localthings.registry.adapter import _key

pytestmark = pytest.mark.usefixtures("mock_coordinator_session")


def _door(open_: bool) -> dict:
    return {"openState": "Open" if open_ else "Close"}


@pytest.fixture(autouse=True)
def _short_settle_time(monkeypatch):
    monkeypatch.setattr(freezerdoor, "SETTLE_S", 0.01)


async def _load(hass: HomeAssistant, entry) -> LocalThingsCoordinator:
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN][entry.entry_id]


async def _openings(hass: HomeAssistant, coordinator, count: int, *, coupled: bool = True) -> None:
    """`count` fridge openings by push, then the fridge door left open."""
    clock = [coordinator._freezer_door.clock()]
    coordinator._freezer_door.clock = lambda: clock[0]
    changes = [(False, "sweep"), (False, "sweep"), *[(True, "observe"), (False, "observe")] * count]
    for cooler, source in [*changes, (True, "observe")]:
        clock[0] += 60
        coordinator._observe.apply(COOLER_HREF, _door(cooler), source=source)
        coordinator._observe.apply(FREEZER_HREF, _door(cooler and coupled), source=source)
    clock[0] += 60
    # The hass.add_job hop that raises or withdraws the issue.
    await asyncio.sleep(0)
    await hass.async_block_till_done()


def _issue(hass: HomeAssistant, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"{FREEZER_DOOR_ISSUE}_{entry.entry_id}")


def _reads(*pairs: tuple[bool, bool]):
    answers = [(0x45, _door(open_), None) for pair in pairs for open_ in pair]
    return patch.object(LocalThingsCoordinator, "async_raw_read", AsyncMock(side_effect=answers))


async def _pass_freezer_open(fix_flow, issue) -> dict:
    step = await fix_flow(issue.issue_id)
    assert step["step_id"] == "freezer_open"
    with _reads((False, True), (False, True)):
        step = await fix_flow(flow_id=step["flow_id"])
    assert (step["step_id"], step["errors"]) == ("both_open", {})
    return step


def _freezer_state(coordinator: LocalThingsCoordinator):
    key = next(_key(b) for b in coordinator.bound if b.href == FREEZER_HREF)
    return coordinator.data[key]


async def test_both_doors_open_turns_the_decoding_on(hass: HomeAssistant, mock_entry, fix_flow):
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 5)
    issue = _issue(hass, mock_entry)
    assert issue is not None
    assert issue.is_fixable
    assert _freezer_state(coordinator) is True

    step = await _pass_freezer_open(fix_flow, issue)
    assert CONF_FREEZER_DOOR_XOR not in mock_entry.options
    with _reads((True, False), (True, False)):
        step = await fix_flow(flow_id=step["flow_id"])
    await hass.async_block_till_done()

    assert step["type"] == "create_entry"
    assert mock_entry.options[CONF_FREEZER_DOOR_XOR] is True
    assert _issue(hass, mock_entry) is None
    # Only the fridge door is open in the cached state.
    assert _freezer_state(coordinator) is False


async def test_a_family_hub_is_left_alone_for_good(hass: HomeAssistant, mock_entry, fix_flow):
    """#1171: its freezer reads Open with an upper door open, whatever it does."""
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 5)
    step = await _pass_freezer_open(fix_flow, _issue(hass, mock_entry))
    with _reads((True, True), (True, True)):
        step = await fix_flow(flow_id=step["flow_id"])
    await hass.async_block_till_done()

    assert (step["type"], step["reason"]) == ("abort", "not_encoded")
    assert mock_entry.options[CONF_FREEZER_DOOR_XOR] is False
    assert _freezer_state(coordinator) is True

    coordinator._xor_detector = freezerdoor.XorDetector()
    await _openings(hass, coordinator, 7)
    assert _issue(hass, mock_entry) is None


@pytest.mark.parametrize(
    ("pair", "error"),
    [
        # Only the fridge door open, on an encoded fridge: at the second step
        # this would read as a Family Hub.
        ((True, True), "fridge_open"),
        ((False, False), "freezer_closed"),
    ],
)
async def test_the_wrong_door_at_the_first_step_saves_nothing(
    hass: HomeAssistant, mock_entry, fix_flow, pair, error
):
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 5)
    step = await fix_flow(_issue(hass, mock_entry).issue_id)
    with _reads(pair, pair):
        step = await fix_flow(flow_id=step["flow_id"])
    assert (step["step_id"], step["errors"]) == ("freezer_open", {"base": error})
    assert CONF_FREEZER_DOOR_XOR not in mock_entry.options
    assert _issue(hass, mock_entry) is not None

    with _reads((False, True), (False, True)):
        step = await fix_flow(flow_id=step["flow_id"])
    assert step["step_id"] == "both_open"


@pytest.mark.parametrize(
    ("reads", "error"),
    [
        (((False, False), (False, False)), "fridge_closed"),
        (((True, False), (True, True)), "unsettled"),
    ],
)
async def test_an_unclear_test_can_be_repeated(
    hass: HomeAssistant, mock_entry, fix_flow, reads, error
):
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 5)
    step = await _pass_freezer_open(fix_flow, _issue(hass, mock_entry))
    with _reads(*reads):
        step = await fix_flow(flow_id=step["flow_id"])
    assert step["errors"] == {"base": error}
    assert CONF_FREEZER_DOOR_XOR not in mock_entry.options

    with patch.object(LocalThingsCoordinator, "async_raw_read", side_effect=HomeAssistantError):
        step = await fix_flow(flow_id=step["flow_id"])
    assert step["errors"] == {"base": "cannot_read"}

    with _reads((True, False), (True, False)):
        step = await fix_flow(flow_id=step["flow_id"])
    assert step["type"] == "create_entry"


async def test_the_flow_says_when_the_appliance_is_not_loaded(
    hass: HomeAssistant, mock_entry, fix_flow
):
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 5)
    step = await fix_flow(_issue(hass, mock_entry).issue_id)
    await hass.config_entries.async_unload(mock_entry.entry_id)
    step = await fix_flow(flow_id=step["flow_id"])
    assert (step["type"], step["reason"]) == ("abort", "not_loaded")


async def test_an_ordinary_fridge_is_never_asked(hass: HomeAssistant, mock_entry):
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 8, coupled=False)
    assert _issue(hass, mock_entry) is None


async def test_not_asked_while_already_decoding(hass: HomeAssistant, mock_entry):
    with patch.object(freezerdoor, "xor_encoded", return_value=True):
        coordinator = await _load(hass, mock_entry)
        await _openings(hass, coordinator, 8)
        assert _freezer_state(coordinator) is False
    assert _issue(hass, mock_entry) is None


async def test_separate_openings_withdraw_an_unanswered_repair_only(
    hass: HomeAssistant, mock_entry
):
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 5)
    assert _issue(hass, mock_entry) is not None
    await _openings(hass, coordinator, 1, coupled=False)
    assert _issue(hass, mock_entry) is not None
    await _openings(hass, coordinator, 6, coupled=False)
    assert _issue(hass, mock_entry) is None

    await _openings(hass, coordinator, 11)
    ir.async_ignore_issue(hass, DOMAIN, _issue(hass, mock_entry).issue_id, True)
    await _openings(hass, coordinator, 6, coupled=False)
    await _openings(hass, coordinator, 11)
    assert _issue(hass, mock_entry).dismissed_version is not None


async def test_an_unanswered_repair_survives_a_reload(hass: HomeAssistant, mock_entry):
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 5)
    issue = _issue(hass, mock_entry)
    assert issue.is_persistent
    await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, mock_entry) is not None


async def test_the_option_turns_decoding_on_and_off(hass: HomeAssistant, mock_entry):
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 5)
    options = hass.config_entries.options
    for chosen, shown in ((True, False), (False, True)):
        menu = await options.async_init(mock_entry.entry_id)
        assert "freezer_door" in menu["menu_options"]
        form = await options.async_configure(menu["flow_id"], {"next_step_id": "freezer_door"})
        await options.async_configure(form["flow_id"], {CONF_FREEZER_DOOR_XOR: chosen})
        await hass.async_block_till_done()
        assert mock_entry.options[CONF_FREEZER_DOOR_XOR] is chosen
        assert _freezer_state(coordinator) is shown
        assert _issue(hass, mock_entry) is None
        assert coordinator.freezer_door_diagnostics()["decoding"] is chosen


async def test_the_option_overrides_the_built_in_default(hass: HomeAssistant, mock_entry):
    hass.config_entries.async_update_entry(mock_entry, options={CONF_FREEZER_DOOR_XOR: False})
    with patch.object(freezerdoor, "xor_encoded", return_value=True):
        coordinator = await _load(hass, mock_entry)
        assert coordinator.freezer_door_diagnostics()["decoding"] is False
