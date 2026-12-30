"""The freezer-door repair and option, through a loaded entry (#1322)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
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


async def _door_options(hass: HomeAssistant, entry):
    options = hass.config_entries.options
    menu = await options.async_init(entry.entry_id)
    assert "freezer_door" in menu["menu_options"]
    return await options.async_configure(menu["flow_id"], {"next_step_id": "freezer_door"})


async def test_the_option_turns_decoding_on_and_off(hass: HomeAssistant, mock_entry):
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 5)
    options = hass.config_entries.options
    for chosen, shown in ((True, False), (False, True)):
        form = await _door_options(hass, mock_entry)
        mode = "xor" if chosen else "direct"
        await options.async_configure(form["flow_id"], {"freezer_door_mode": mode})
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


async def test_unreported_freezer_keeps_the_entity_and_its_raw_readings(hass, mock_entry):
    """#440: opening just the freezer still reads Close on both doors."""
    coordinator = await _load(hass, mock_entry)
    await _openings(hass, coordinator, 6, coupled=False)
    entities = er.async_entries_for_config_entry(er.async_get(hass), mock_entry.entry_id)
    (freezer,) = (e.entity_id for e in entities if e.unique_id.endswith("_door_freezer_open"))
    (cooler,) = (e.entity_id for e in entities if e.unique_id.endswith("_door_cooler_open"))
    assert hass.states.get(freezer).state == STATE_OFF
    assert _issue(hass, mock_entry) is None
    raw = coordinator.last_resources[FREEZER_HREF].copy()
    assert raw["openState"] == "Close"

    options = hass.config_entries.options
    form = await _door_options(hass, mock_entry)
    with _reads((False, False), (False, False)) as read:
        result = await options.async_configure(form["flow_id"], {"freezer_door_mode": "unreported"})
    assert result["type"] == "create_entry"
    assert [call.args[0] for call in read.await_args_list] == [COOLER_HREF, FREEZER_HREF] * 2
    await hass.async_block_till_done()
    assert hass.states.get(freezer).state == STATE_UNKNOWN
    assert hass.states.get(cooler).state == STATE_ON
    assert coordinator.entity_rep(FREEZER_HREF)[freezerdoor.FIELD] is None
    assert coordinator.entity_resources()[FREEZER_HREF][freezerdoor.FIELD] is None
    assert coordinator.last_resources[FREEZER_HREF] == raw

    await hass.config_entries.async_reload(mock_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    assert hass.states.get(freezer).state == STATE_UNKNOWN
    await _openings(hass, coordinator, 6)
    assert _issue(hass, mock_entry) is None
    assert hass.states.get(freezer).state == STATE_ON
    await _openings(hass, coordinator, 1, coupled=False)
    assert hass.states.get(freezer).state == STATE_UNKNOWN

    form = await _door_options(hass, mock_entry)
    assert form["data_schema"]({}) == {"freezer_door_mode": "unreported"}
    await options.async_configure(form["flow_id"], {"freezer_door_mode": "direct"})
    await hass.async_block_till_done()
    assert hass.states.get(freezer).state == STATE_OFF
    assert freezerdoor.FIELD not in coordinator.entity_rep(FREEZER_HREF)


@pytest.mark.parametrize(
    ("pairs", "error"),
    [
        (((False, True), (False, True)), "freezer_open"),
        (((True, False), (True, False)), "fridge_open"),
        (((False, False), (False, True)), "unsettled"),
    ],
)
async def test_unreported_requires_two_closed_readings(hass, mock_entry, pairs, error):
    await _load(hass, mock_entry)
    form = await _door_options(hass, mock_entry)
    with _reads(*pairs):
        result = await hass.config_entries.options.async_configure(
            form["flow_id"], {"freezer_door_mode": "unreported"}
        )
    assert result["step_id"] == "freezer_door"
    assert result["errors"] == {"base": error}
    assert not mock_entry.options


async def test_a_failed_check_leaves_the_previous_choice_until_a_successful_retry(hass, mock_entry):
    prior = {CONF_FREEZER_DOOR_XOR: True, "other_option": True}
    hass.config_entries.async_update_entry(mock_entry, options=prior)
    coordinator = await _load(hass, mock_entry)
    options = hass.config_entries.options
    form = await _door_options(hass, mock_entry)
    assert form["data_schema"]({}) == {"freezer_door_mode": "xor"}
    choice = {"freezer_door_mode": "unreported"}
    with patch.object(LocalThingsCoordinator, "async_raw_read", side_effect=HomeAssistantError):
        response = await options.async_configure(form["flow_id"], choice)
    assert response["errors"] == {"base": "cannot_read"}
    assert response["data_schema"]({}) == choice
    assert mock_entry.options == prior

    with _reads((False, False), (False, False)):
        await options.async_configure(response["flow_id"], choice)
    await hass.async_block_till_done()
    assert coordinator.freezer_door_diagnostics()["mode"] == "unreported"
    assert mock_entry.options[CONF_FREEZER_DOOR_XOR] is False
    assert mock_entry.options["other_option"] is True
    with _reads() as read:
        form = await _door_options(hass, mock_entry)
        await options.async_configure(form["flow_id"], choice)
        read.assert_not_awaited()
