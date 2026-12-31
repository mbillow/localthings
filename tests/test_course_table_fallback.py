"""A /course/vs/0 read with no Course_ token must not drop the selected
course (issue #1362).

An AWM-KR-AILP dryer answers some reads of that resource with an
``x.com.samsung.da.options`` array holding only its clean log, which left
``select.dryer_cycle`` reading unknown for most of every 30 s. The board's
own course-table resource keeps the selection, so it stands in.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings import cloudcourse
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.capabilities import laundry
from tests.conftest import _load_device
from tests.test_subdevice_discovery import ENTRY_DATA

CLEAN_LOG = "DrumComboDryCleanLog_2026-07-15T07:51:09|2026-08-16T09:23:58"


async def _coordinator(hass: HomeAssistant, fixture: str) -> LocalThingsCoordinator:
    entry = MockConfigEntry(domain="localthings", data=ENTRY_DATA, unique_id="localthings_1362")
    entry.add_to_hass(hass)
    coordinator = LocalThingsCoordinator(hass, entry)
    resources = _load_device(fixture)
    coordinator._run_discovery(resources)
    for href, rep in resources.items():
        coordinator._observe.apply(href, rep, source="poll")
    await hass.async_block_till_done()
    return coordinator


def _cycle(coordinator: LocalThingsCoordinator):
    return flatten(coordinator.bound, coordinator.entity_resources()).get("cycle")


@pytest.mark.parametrize(("fixture", "course"), [("dryer", "16"), ("washer", "1C")])
async def test_a_read_without_the_course_token_keeps_the_cycle(
    hass: HomeAssistant, fixture: str, course: str
) -> None:
    coordinator = await _coordinator(hass, fixture)
    assert _cycle(coordinator) == course

    coordinator._observe.apply(
        cloudcourse.COURSE_HREF,
        {"x.com.samsung.da.options": [CLEAN_LOG]},
        source="poll",
    )
    assert _cycle(coordinator) == course


def test_the_token_is_filled_in_only_where_the_board_reported_none() -> None:
    resources = {"/st/dryercourse/vs/0": {"x.com.samsung.da.st.dryerMode": "Table_03_Course_F1"}}
    rep = {"x.com.samsung.da.options": [CLEAN_LOG]}
    assert laundry.with_reencoded_course(rep, resources)["x.com.samsung.da.options"] == [
        CLEAN_LOG,
        "Course_F1",
    ]

    reported = {"x.com.samsung.da.options": ["Course_53", CLEAN_LOG]}
    assert laundry.with_reencoded_course(reported, resources) == reported
    assert laundry.with_reencoded_course({}, resources) == {}


@pytest.mark.parametrize(
    "mode",
    [
        "Table_02_Course_",  # no course selected -- both microfiber dumps
        "Table_03_Course_F1F2",
        "AutoLinkCycle_",
        42,
    ],
)
def test_nothing_but_a_course_code_is_read_as_one(mode) -> None:
    resources = {"/st/dryercourse/vs/0": {"x.com.samsung.da.st.dryerMode": mode}}
    rep = {"x.com.samsung.da.options": [CLEAN_LOG]}
    assert laundry.with_reencoded_course(rep, resources) == rep


def test_two_course_resources_that_disagree_decide_nothing() -> None:
    """A washer-dryer reports the same code on both (the AWM-M64 dumps), so
    a pair that differs says nothing about which course this resource is."""
    rep = {"x.com.samsung.da.options": [CLEAN_LOG]}
    agree = {
        "/st/washercourse/vs/0": {"x.com.samsung.da.st.washerMode": "Table_02_Course_65"},
        "/st/dryercourse/vs/0": {"x.com.samsung.da.st.dryerMode": "AutoLinkCycle_65"},
    }
    assert laundry.with_reencoded_course(rep, agree)["x.com.samsung.da.options"][-1] == "Course_65"

    disagree = {
        "/st/washercourse/vs/0": {"x.com.samsung.da.st.washerMode": "Table_02_Course_65"},
        "/st/dryercourse/vs/0": {"x.com.samsung.da.st.dryerMode": "AutoLinkCycle_A1"},
    }
    assert laundry.with_reencoded_course(rep, disagree) == rep
