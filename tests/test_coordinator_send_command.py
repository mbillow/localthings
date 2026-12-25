"""Tests for LocalThingsCoordinator.async_send_command's optimistic-apply
step, specifically for x.com.samsung.da.options[] writes (issue #54).

The write itself only needs to carry the single changed token -- confirmed
on real hardware, the device merges by prefix and evicts the stale token
itself. But observe.ObserveManager.apply() does a shallow {**cached, **rep}
field merge, so handing it that same minimal single-token body would
overwrite the *whole* cached options[] field, wiping every sibling option
(other courses/levels/toggles packed into the same array) until the next
real poll lands. async_send_command must pre-merge the token into the
cached array itself before applying it optimistically, while still POSTing
only the minimal body over the wire.
"""

from __future__ import annotations

import asyncio
from typing import cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings.const import (
    CONF_HOST,
    CONF_LEAF_CERT_PEM,
    CONF_LEAF_KEY_PEM,
    CONF_PORT,
    DOMAIN,
)
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.capabilities import laundry, robot_vacuum
from custom_components.localthings.registry.capabilities.airconditioner import _climate_write
from custom_components.localthings.registry.capability import Capability
from custom_components.localthings.registry.discovery import BoundEntity
from custom_components.localthings.registry.entities import ClimateDesc
from custom_components.localthings.registry.subdevices import MAIN, Subdevice
from custom_components.localthings.transport import Transport

ENTRY_DATA = {
    CONF_HOST: "10.0.0.199",
    CONF_PORT: 49154,
    CONF_LEAF_CERT_PEM: "-----BEGIN CERTIFICATE-----\nTEST-LEAF\n-----END CERTIFICATE-----",
    CONF_LEAF_KEY_PEM: "-----BEGIN PRIVATE KEY-----\nTEST-LEAF-KEY\n-----END PRIVATE KEY-----",
}


class _FakeSendSession:
    def __init__(self):
        self.post_calls: list[tuple[list[str], dict]] = []

    def write(self, path_segs, body, timeout=None):
        self.post_calls.append((list(path_segs), body))
        return 0x44, None

    def pace(self):
        pass


@pytest.fixture
def coordinator(hass: HomeAssistant) -> LocalThingsCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=ENTRY_DATA,
        unique_id="localthings_SENDCMD-TEST",
    )
    entry.add_to_hass(hass)
    coord = LocalThingsCoordinator(hass, entry)
    coord.async_request_refresh = AsyncMock()
    coord._session = cast(Transport, _FakeSendSession())
    return coord


async def test_options_write_posts_only_the_changed_token(coordinator) -> None:
    href = "/course/vs/0"
    coordinator._observe.apply(
        href,
        {
            "x.com.samsung.da.options": ["DeviceType_0167", "Course_16", "GMT_04"],
        },
        source="poll",
    )

    desc = laundry.cycle_select(translation_key="dryer_cycle", icon="x")
    bound = BoundEntity(href=href, capability=Capability(), desc=desc)

    await coordinator.async_send_command(bound, "1D")

    posted_path, posted_body = coordinator._session.post_calls[0]
    assert posted_path == ["course", "vs", "0"]
    assert posted_body == {"x.com.samsung.da.options": ["Course_1D"]}


async def test_options_write_optimistic_cache_keeps_sibling_tokens(coordinator) -> None:
    """The regression this guards: applying the minimal wire body straight
    to the cache would wipe DeviceType_0167/GMT_04 until the next poll."""
    href = "/course/vs/0"
    coordinator._observe.apply(
        href,
        {
            "x.com.samsung.da.options": ["DeviceType_0167", "Course_16", "GMT_04"],
        },
        source="poll",
    )

    desc = laundry.cycle_select(translation_key="dryer_cycle", icon="x")
    bound = BoundEntity(href=href, capability=Capability(), desc=desc)

    await coordinator.async_send_command(bound, "1D")

    cached = coordinator._cache.get(href)
    assert cached["x.com.samsung.da.options"] == [
        "DeviceType_0167",
        "Course_1D",
        "GMT_04",
    ]


async def test_robot_vacuum_modes_write_merges_into_the_cached_list(coordinator) -> None:
    """A robot vacuum's /mode/vs/0 modes list holds one token per group
    (issue #659). Its single-token write must replace only its own group in
    the optimistic cache, and still go out as that one token."""
    href = "/mode/vs/0"
    supported = ["Control_Charging", "Control_Homing", "Turbo_On", "Turbo_Off"]
    coordinator._observe.apply(
        href,
        {
            "x.com.samsung.da.modes": ["Cleaning_Stop", "Control_Charging", "Turbo_Off"],
            "x.com.samsung.da.supportedModes": supported,
        },
        source="poll",
    )
    desc = robot_vacuum.VACUUM.entities[0]
    bound = BoundEntity(href=href, capability=robot_vacuum.VACUUM, desc=desc)

    await coordinator.async_send_command(bound, ("Control", "Homing"))

    assert coordinator._session.post_calls[0][1] == {"x.com.samsung.da.modes": ["Control_Homing"]}
    assert coordinator._cache.get(href)["x.com.samsung.da.modes"] == [
        "Cleaning_Stop",
        "Control_Homing",
        "Turbo_Off",
    ]


async def test_robot_vacuum_start_shows_cleaning_straight_away(coordinator) -> None:
    """Start writes Cleaning_Auto only, but activity reads Control_*, and the
    settle guard holds back the poll that would report Control_Cleaning."""
    href = "/mode/vs/0"
    coordinator._observe.apply(
        href,
        {
            "x.com.samsung.da.modes": ["Cleaning_Stop", "Control_Charging", "Turbo_Off"],
            "x.com.samsung.da.supportedModes": ["Cleaning_Auto", "Cleaning_Stop"],
        },
        source="poll",
    )
    desc = robot_vacuum.VACUUM.entities[0]
    bound = BoundEntity(href=href, capability=robot_vacuum.VACUUM, desc=desc)

    await coordinator.async_send_command(bound, ("Cleaning", "Auto"))

    assert coordinator._session.post_calls[0][1] == {"x.com.samsung.da.modes": ["Cleaning_Auto"]}
    cached = coordinator._cache.get(href)
    assert cached["x.com.samsung.da.modes"] == ["Cleaning_Auto", "Control_Cleaning", "Turbo_Off"]
    assert robot_vacuum.activity(cached) == "cleaning"


# ---------------------------------------------------------------------------
# Subdevice write translation (issue #177): a composite-entity write_fn (here
# airconditioner._climate_write) returns *canonical* path_segs
# (['power', 'vs', '0']) -- async_send_command must translate that through
# bound_entity.subdevice.to_actual before POSTing, applying the optimistic
# value, and starting the settle guard, or a subdevice's climate card would
# write to (and read confirmation from) the master's resource instead of
# its own.
# ---------------------------------------------------------------------------


def _climate_bound(href: str, subdevice: Subdevice) -> BoundEntity:
    desc = ClimateDesc(key="climate", translation_key="airconditioner", write_fn=_climate_write)
    return BoundEntity(href=href, capability=Capability(), desc=desc, subdevice=subdevice)


async def test_indexed_subdevice_write_posts_to_translated_path(coordinator) -> None:
    """A power write from the bedroom subdevice's (indexed '1') climate entity
    must POST to /power/vs/1, not the master's /power/vs/0."""
    sub1 = Subdevice(kind="indexed", key="1", seed_path=("device", "1"))
    bound = _climate_bound("/mode/vs/1", sub1)

    await coordinator.async_send_command(bound, ("power", True))

    posted_path, posted_body = coordinator._session.post_calls[0]
    assert posted_path == ["power", "vs", "1"]
    assert posted_body == {"x.com.samsung.da.power": "On"}


async def test_indexed_subdevice_write_applies_optimistic_value_to_translated_href(
    coordinator,
) -> None:
    sub1 = Subdevice(kind="indexed", key="1", seed_path=("device", "1"))
    bound = _climate_bound("/mode/vs/1", sub1)

    await coordinator.async_send_command(bound, ("power", True))

    # The optimistic apply + settle guard must land on /power/vs/1 -- the
    # translated href a real device confirms this write against -- not on
    # /mode/vs/1 (bound_entity.href) or /power/vs/0 (the master's resource).
    assert coordinator._cache.get("/power/vs/1") == {"x.com.samsung.da.power": "On"}
    assert coordinator._cache.get("/power/vs/0") is None
    # The settle guard is armed on that same translated href: a stale poll
    # reporting the pre-write value must be dropped, not allowed to revert
    # the optimistic 'On' (issue #27's regression, translated to a
    # subdevice's own resource).
    applied = coordinator._observe.apply(
        "/power/vs/1",
        {"x.com.samsung.da.power": "Off"},
        source="poll",
    )
    assert applied is False
    assert coordinator._cache.get("/power/vs/1") == {"x.com.samsung.da.power": "On"}


async def test_prefixed_subdevice_write_posts_to_translated_path(coordinator) -> None:
    """A power write from a UUID-prefixed subdevice's climate entity must POST
    to /<uuid>/power/vs/0, not the bare canonical href."""
    sub_id = "6c2dff6d-ee5c-dad1-6a5e-000000000001"
    subdevice = Subdevice(kind="prefixed", key=sub_id, seed_path=(sub_id, "device", "0"))
    bound = _climate_bound(f"/{sub_id}/mode/vs/0", subdevice)

    await coordinator.async_send_command(bound, ("power", True))

    posted_path, posted_body = coordinator._session.post_calls[0]
    assert posted_path == [sub_id, "power", "vs", "0"]
    assert posted_body == {"x.com.samsung.da.power": "On"}
    assert coordinator._cache.get(f"/{sub_id}/power/vs/0") == {
        "x.com.samsung.da.power": "On",
    }


async def test_main_climate_write_unaffected_by_subdevice_translation(coordinator) -> None:
    """MAIN's to_actual is the identity transform -- a device with no
    subdevices must keep posting to the exact same path as before this
    translation step existed."""
    from custom_components.localthings.registry.subdevices import MAIN

    bound = _climate_bound("/mode/vs/0", MAIN)

    await coordinator.async_send_command(bound, ("power", True))

    posted_path, _ = coordinator._session.post_calls[0]
    assert posted_path == ["power", "vs", "0"]


async def test_indexed_subdevice_climate_write_quantizes_with_its_own_temperature_step(
    coordinator,
) -> None:
    """A composite AC's write_fn (airconditioner._climate_write) reads the
    temperature step off write_fn's own `resources` argument -- if
    async_send_command handed it the raw cache snapshot (real, on-the-wire
    hrefs) instead of this subdevice's canonical_resources() view, the
    subdevice's own /temperature/control/vs/1 would be invisible under the
    canonical HREF_TEMP_CONTROL key, and the write would quantize against
    the master's step (or none at all) instead of its own."""
    sub1 = Subdevice(kind="indexed", key="1", seed_path=("device", "1"))
    coordinator._observe.apply(
        "/temperature/control/vs/0",
        {"x.com.samsung.da.increment": "1"},
        source="poll",
    )
    coordinator._observe.apply(
        "/temperature/control/vs/1",
        {"x.com.samsung.da.increment": "0.5"},
        source="poll",
    )
    bound = _climate_bound("/mode/vs/1", sub1)

    await coordinator.async_send_command(bound, ("temperature_ocf", 24.5))

    posted_path, posted_body = coordinator._session.post_calls[0]
    assert posted_path == ["temperature", "desired", "1"]
    assert posted_body == {"temperature": 24.5}


@pytest.mark.parametrize("answered", [None, {"temperature": 23.0}])
async def test_refused_write_leaves_no_value_on_an_unread_href(
    coordinator, monkeypatch, answered
) -> None:
    """Issue #1268: the refused setpoint stayed cached on an href the board
    doesn't have, which made the board look like it had it. An href that has
    answered a read is kept for the next poll to correct."""
    href = "/temperature/desired/0"
    if answered:
        coordinator._observe.apply(href, answered, source="poll")
    monkeypatch.setattr(coordinator._session, "write", lambda *a, **kw: (0x84, None))

    with pytest.raises(HomeAssistantError):
        await coordinator.async_send_command(
            _climate_bound("/mode/vs/0", MAIN), ("temperature_ocf", 24)
        )

    assert (href in coordinator.last_resources) is bool(answered)


async def test_overlapping_writes_to_an_unread_href(coordinator, monkeypatch) -> None:
    """The value goes once every write there has failed, not while a newer one
    is still pending."""
    href = "/temperature/desired/0"
    bound = _climate_bound("/mode/vs/0", MAIN)
    answers: list[asyncio.Future] = []

    async def _put(*args, **kwargs):
        answers.append(asyncio.get_running_loop().create_future())
        return await answers[-1]

    monkeypatch.setattr(coordinator, "_async_put", _put)
    writes = []
    for value in (24, 25):
        writes.append(
            asyncio.create_task(coordinator.async_send_command(bound, ("temperature_ocf", value)))
        )
        await asyncio.sleep(0)

    for left, answer, write in zip(({"temperature": 25}, {}), answers, writes, strict=True):
        answer.set_exception(HomeAssistantError("refused"))
        with pytest.raises(HomeAssistantError):
            await write
        assert coordinator.resource(href) == left


async def test_pending_write_is_not_banked_as_discovered(coordinator, monkeypatch) -> None:
    """A poll that ends while the write waits must not take its value for a
    resource the appliance answered."""
    grow = AsyncMock(return_value=True)
    monkeypatch.setattr(coordinator, "_grow", grow)

    async def _put(*args, **kwargs):
        await coordinator._regrow()
        raise HomeAssistantError("refused")

    monkeypatch.setattr(coordinator, "_async_put", _put)
    with pytest.raises(HomeAssistantError):
        await coordinator.async_send_command(
            _climate_bound("/mode/vs/0", MAIN), ("temperature_ocf", 24)
        )

    grow.assert_not_awaited()
    assert "/temperature/desired/0" not in coordinator._seen_fields
