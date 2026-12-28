"""A dishwasher option goes out with the settings it would otherwise reset
(issue #1317): one /device/0 write where they span two resources."""

from __future__ import annotations

from typing import cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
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
    refuse_batch = False

    def write(self, path_segs, body, timeout=None):
        super().write(path_segs, body, timeout)
        refused = self.refuse_batch and list(path_segs) == ["device", "0"]
        return (0x80 if refused else 0x44), None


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


def _batch(dishwasher: dict, storm_wash: str) -> tuple[list[str], dict[str, dict]]:
    return ["device", "0"], {
        DISHWASHER: {f"{DA}{field}": value for field, value in dishwasher.items()},
        COURSE: {f"{DA}options": [f"StormWashZone_{storm_wash}"]},
    }


def _sent(post) -> tuple[list[str], dict[str, dict]]:
    """A Collection write as {href: rep}, once its leading marker checks out."""
    path, body = post
    assert body[0] == {"href": "/devices/0"}
    return path, {element["href"]: element["rep"] for element in body[1:]}


@pytest.mark.parametrize(
    ("key", "payload", "expected"),
    [
        # The payloads a DW9000F held, 3 of 3 each.
        ("sanitize", "Off", _batch({"sanitize": "Off", "heatedDry": "High"}, "On")),
        ("storm_wash", "Off", _batch({"heatedDry": "High"}, "Off")),
        # Its own field is the one being written, not the one kept.
        ("heated_dry", "Low", _batch({"heatedDry": "Low"}, "On")),
    ],
)
async def test_an_option_goes_out_with_drying_and_storm_wash(make, key, payload, expected) -> None:
    coord, session = make("dishwasher")
    await coord.async_send_command(_entity(coord, key), payload)
    assert [_sent(post) for post in session.post_calls] == [expected]


async def test_a_second_option_keeps_the_first_change(make) -> None:
    coord, session = make("dishwasher")
    await coord.async_send_command(_entity(coord, "heated_dry"), "Low")
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert _sent(session.post_calls[1]) == _batch({"sanitize": "Off", "heatedDry": "Low"}, "On")


async def test_a_refused_batch_falls_back_to_the_plain_write(make) -> None:
    coord, session = make("dishwasher")
    session.refuse_batch = True
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert [path for path, _ in session.post_calls] == [["device", "0"], ["dishwasher", "vs", "0"]]
    assert session.post_calls[1][1] == {f"{DA}sanitize": "Off"}


async def test_a_per_href_board_gets_no_batch(make) -> None:
    """It answers no /device/0, but drying still fits in the same write."""
    coord, session = make("dishwasher")
    coord._flat = True
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert session.post_calls == [
        (["dishwasher", "vs", "0"], {f"{DA}sanitize": "Off", f"{DA}heatedDry": "High"})
    ]


async def test_drying_alone_stays_in_the_same_resource(make) -> None:
    """A DW8000F reports heatedDry but no StormWashZone."""
    coord, session = make("dishwasher_dw90f79f1u01")
    await coord.async_send_command(_entity(coord, "sanitize"), "Off")
    assert session.post_calls == [
        (["dishwasher", "vs", "0"], {f"{DA}sanitizingwash": "Off", f"{DA}heatedDry": "Low"})
    ]


async def test_a_board_with_neither_setting_writes_as_before(make) -> None:
    coord, session = make("dishwasher_dw60bg750")
    await coord.async_send_command(_entity(coord, "wash_zone"), "OFF_ON")
    assert session.post_calls == [(["dishwasher", "vs", "0"], {f"{DA}selectedZone": "OFF_ON"})]


async def test_the_other_options_stay_in_the_cache(make) -> None:
    coord, _ = make("dishwasher")
    await coord.async_send_command(_entity(coord, "storm_wash"), "Off")
    options = coord.resource(COURSE)[f"{DA}options"]
    assert "StormWashZone_Off" in options
    assert "AutoDoorRelease_On" in options
    assert coord.resource(DISHWASHER)[f"{DA}heatedDry"] == "High"
