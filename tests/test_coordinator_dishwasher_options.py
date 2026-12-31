"""A dishwasher option goes out with the settings it would otherwise reset
(issue #1317): one /device/0 write where they span two resources."""

from __future__ import annotations

import asyncio
from typing import ClassVar, cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings.const import CONF_BYPASS_REMOTE_CONTROL, DOMAIN
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.transport import Transport
from tests.conftest import _load_device
from tests.test_coordinator_cook_start import ENTRY_DATA, _entity, _FakeSession, _load

DISHWASHER = "/dishwasher/vs/0"
COURSE = "/course/vs/0"
DA = "x.com.samsung.da."


class _Session(_FakeSession):
    refusals = 0  # how many writes to refuse first
    live: ClassVar[dict[str, dict]] = {}  # what a read answers, where not 4.04

    def read(self, path_segs, timeout=None):
        rep = self.live.get("/" + "/".join(path_segs))
        return (0x84, None) if rep is None else (0x45, rep)

    def write(self, path_segs, body, timeout=None):
        super().write(path_segs, body, timeout)
        return (0x80 if len(self.post_calls) <= self.refusals else 0x44), None


@pytest.fixture
def make(hass: HomeAssistant):
    def _make(fixture: str) -> tuple[LocalThingsCoordinator, _Session]:
        entry = MockConfigEntry(
            domain=DOMAIN,
            data=ENTRY_DATA,
            unique_id="localthings_DW-TEST",
            options={CONF_BYPASS_REMOTE_CONTROL: True},
        )
        entry.add_to_hass(hass)
        coord = LocalThingsCoordinator(hass, entry)
        coord.async_request_refresh = AsyncMock()
        session = _Session()
        coord._session = cast(Transport, session)
        _load(coord, _load_device(fixture))
        return coord, session

    return _make


def _batch(dishwasher: dict, storm_wash: str) -> tuple[list[str], list[dict]]:
    return ["device", "0"], [
        {"href": "/devices/0"},
        {"href": DISHWASHER, "rep": {f"{DA}{field}": v for field, v in dishwasher.items()}},
        {"href": COURSE, "rep": {f"{DA}options": [f"StormWashZone_{storm_wash}"]}},
    ]


@pytest.mark.parametrize(
    ("key", "payload", "expected"),
    [
        # The payloads a DW9000F held, 3 of 3 each.
        ("sanitize", "Off", _batch({"sanitize": "Off", "heatedDry": "High"}, "On")),
        # /dishwasher/vs/0 first: a write there turns Storm Wash off.
        ("storm_wash", "Off", _batch({"heatedDry": "High"}, "Off")),
        # Its own field is the one being written, not the one kept.
        ("heated_dry", "Low", _batch({"heatedDry": "Low"}, "On")),
    ],
)
async def test_an_option_goes_out_with_drying_and_storm_wash(make, key, payload, expected) -> None:
    coord, session = make("dishwasher")
    await coord.async_send_command(_entity(coord, key), payload)
    assert session.post_calls == [expected]


async def test_a_second_option_keeps_the_first_change(make) -> None:
    coord, session = make("dishwasher")
    await coord.async_send_command(_entity(coord, "heated_dry"), "Low")
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert session.post_calls[1] == _batch({"sanitize": "Off", "heatedDry": "Low"}, "On")


PLAIN = (["dishwasher", "vs", "0"], {f"{DA}sanitize": "Off"})
WITH_DRYING = (["dishwasher", "vs", "0"], {f"{DA}sanitize": "Off", f"{DA}heatedDry": "High"})


@pytest.mark.parametrize("refusals", [1, 2])
async def test_a_refused_write_is_sent_again_with_less(make, refusals) -> None:
    """Drying still fits beside the option once /device/0 is refused."""
    coord, session = make("dishwasher")
    session.refusals = refusals
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert session.post_calls[1:3] == [WITH_DRYING, DRYING if refusals == 1 else PLAIN]
    assert len(session.post_calls) == 3


DRYING = (["dishwasher", "vs", "0"], {f"{DA}heatedDry": "High"})


@pytest.mark.parametrize(
    ("key", "payload", "expected"),
    [
        # A DW80B7070AP refuses /device/0; every write to /dishwasher/vs/0 flips
        # its Storm Wash, and a Storm Wash write turns drying off (#1317).
        ("sanitize", "Off", [WITH_DRYING, DRYING]),
        (
            "storm_wash",
            "Off",
            [(["course", "vs", "0"], {f"{DA}options": ["StormWashZone_Off"]}), DRYING, DRYING],
        ),
        (
            "heated_dry",
            "Low",
            [(["dishwasher", "vs", "0"], {f"{DA}heatedDry": "Low"})] * 2,
        ),
    ],
)
async def test_a_board_that_refuses_the_batch_gets_its_settings_put_back(
    make, key, payload, expected
) -> None:
    coord, session = make("dishwasher")
    session.refusals = 1
    await coord.async_send_command(_entity(coord, key), payload)
    assert session.post_calls[1:] == expected


async def test_drying_the_appliance_just_turned_off_stays_off(make) -> None:
    """The cache still says High after a cycle change (#1317)."""
    coord, session = make("dishwasher")
    live = {**_load_device("dishwasher")[DISHWASHER], f"{DA}heatedDry": "Off"}
    session.live = {DISHWASHER: live}
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert session.post_calls == [_batch({"sanitize": "Off", "heatedDry": "Off"}, "On")]


async def test_a_change_still_settling_is_not_read_back(make) -> None:
    """A read right after a write can answer with the value before it."""
    coord, session = make("dishwasher")
    await coord.async_send_command(_entity(coord, "heated_dry"), "Low")
    session.live = {DISHWASHER: _load_device("dishwasher")[DISHWASHER]}
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert session.post_calls[1] == _batch({"sanitize": "Off", "heatedDry": "Low"}, "On")


async def test_an_option_refused_alone_as_well_is_an_error(make) -> None:
    coord, session = make("dishwasher")
    session.refusals = 3
    with pytest.raises(HomeAssistantError):
        await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert len(session.post_calls) == 3


async def test_a_board_that_refuses_drying_still_takes_the_option(make) -> None:
    coord, session = make("dishwasher_dw90f79f1u01")
    session.refusals = 1
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert session.post_calls[1] == (["dishwasher", "vs", "0"], {f"{DA}sanitizingwash": "Off"})


async def test_a_per_href_board_gets_no_batch(make) -> None:
    """It answers no /device/0, but drying still fits in the same write."""
    coord, session = make("dishwasher")
    coord._flat = True
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert session.post_calls == [WITH_DRYING]


async def test_drying_alone_stays_in_the_same_resource(make) -> None:
    """A DW8000F reports heatedDry but no StormWashZone."""
    coord, session = make("dishwasher_dw90f79f1u01")
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert session.post_calls == [
        (["dishwasher", "vs", "0"], {f"{DA}sanitizingwash": "Off", f"{DA}heatedDry": "Low"})
    ]


@pytest.mark.parametrize("fixture", ["dishwasher_dw60bg750", "dishwasher_dw5000c_cloud"])
async def test_a_board_without_heated_dry_writes_as_before(make, fixture) -> None:
    """The DW5000C does report StormWashZone, but nobody has measured one."""
    coord, session = make(fixture)
    await coord.async_send_command(_entity(coord, "wash_zone"), "OFF_ON")
    assert session.post_calls == [(["dishwasher", "vs", "0"], {f"{DA}selectedZone": "OFF_ON"})]


async def test_the_other_options_stay_in_the_cache(make) -> None:
    coord, _ = make("dishwasher")
    await coord.async_send_command(_entity(coord, "storm_wash"), "Off")
    options = coord.resource(COURSE)[f"{DA}options"]
    assert "StormWashZone_Off" in options
    assert "AutoDoorRelease_On" in options
    assert coord.resource(DISHWASHER)[f"{DA}heatedDry"] == "High"


FLIPPED = {COURSE: {f"{DA}options": ["StormWashZone_On"]}}
STORM_OFF = (["course", "vs", "0"], {f"{DA}options": ["StormWashZone_Off"]})


async def test_storm_wash_is_written_again_when_the_put_back_undid_it(make) -> None:
    """One of the two drying writes lost, or a board that resets Storm Wash
    on each instead of flipping it."""
    coord, session = make("dishwasher")
    session.refusals = 1
    session.live = FLIPPED
    await coord.async_send_command(_entity(coord, "storm_wash"), "Off")
    assert session.post_calls[1:] == [STORM_OFF, DRYING, DRYING, STORM_OFF]


async def test_drying_put_back_is_not_read_back_by_the_next_option(make) -> None:
    coord, session = make("dishwasher")
    session.refusals = 1
    await coord.async_send_command(_entity(coord, "storm_wash"), "Off")
    stale = {**_load_device("dishwasher")[DISHWASHER], f"{DA}heatedDry": "Off"}
    session.live = {DISHWASHER: stale}
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert session.post_calls[-1] == _batch({"sanitize": "Off", "heatedDry": "High"}, "Off")


async def test_a_command_cancelled_during_the_read_drops_its_settle_guard(make) -> None:
    coord, session = make("dishwasher")
    command = asyncio.ensure_future(coord.async_send_command(_entity(coord, "sanitize"), "Off"))
    async with coord._session_lock:
        for _ in range(5):
            await asyncio.sleep(0)
        assert coord._observe.settle_deadline(DISHWASHER) is not None
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
    assert coord._observe.settle_deadline(DISHWASHER) is None
    assert session.post_calls == []


def _with_download_slot(make):
    """No captured dishwasher has both the slot and a drying setting."""
    coord, session = make("dishwasher")
    course = _load_device("dishwasher")[COURSE]
    slot = ["CloudExtraCourse_8E8D", "DownloadCourseList_8D"]
    options = [*course[f"{DA}options"], *slot]
    _load(coord, {**_load_device("dishwasher"), COURSE: {**course, f"{DA}options": options}})
    return coord, session


async def test_the_download_cycle_goes_out_with_drying_and_storm_wash(make) -> None:
    coord, session = _with_download_slot(make)
    await coord.async_send_command(_entity(coord, "download_cycle"), "8E")
    ((path, elements),) = session.post_calls
    assert path == ["device", "0"]
    assert elements[1] == {"href": DISHWASHER, "rep": {f"{DA}heatedDry": "High"}}
    assert elements[2]["href"] == COURSE
    assert sorted(elements[2]["rep"][f"{DA}options"]) == [
        "DownloadCourseList_8E",
        "StormWashZone_On",
    ]


async def test_a_refused_download_cycle_batch_puts_drying_back(make) -> None:
    coord, session = _with_download_slot(make)
    session.refusals = 1
    await coord.async_send_command(_entity(coord, "download_cycle"), "8E")
    path, body = session.post_calls[1]
    assert path == ["course", "vs", "0"]
    assert "DownloadCourseList_8E" in body[f"{DA}options"]
    assert session.post_calls[2:] == [DRYING, DRYING]


async def test_a_download_cycle_without_a_drying_setting_goes_out_alone(make) -> None:
    coord, session = make("dishwasher_dw60bg750")
    await coord.async_send_command(_entity(coord, "download_cycle"), "13")
    assert session.post_calls == [
        (["course", "vs", "0"], {f"{DA}options": ["DownloadCourseList_13"]})
    ]
