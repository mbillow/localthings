"""Issue #1091: the XOR-encoded freezer door, and the sweep race found with it."""

from __future__ import annotations

import asyncio
from typing import Any, cast

import cbor2
import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.localthings import freezerdoor
from custom_components.localthings.const import DOMAIN
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.freezerdoor import (
    COOLER_HREF,
    FREEZER_HREF,
    SETTLE_S,
    FreezerDoor,
    xor_encoded,
)
from custom_components.localthings.registry.adapter import _key, flatten
from tests.conftest import _load_device
from tests.test_subdevice_discovery import ENTRY_DATA

# nesuarez's RL34C652CSA, and minimicro34's RB34C605CS9 on the same board.
XOR_MODEL = "TP1X_REF_21K|70687341|00050126001611304100000030010000"
PLAIN_MODEL = "TP1X_REF_21K|00156941|00050126001611304100000030010000"


def _door(open_: bool) -> dict:
    return {"rt": ["oic.r.door"], "openState": "Open" if open_ else "Close"}


def _decoder(cooler: bool, freezer_raw: bool) -> FreezerDoor:
    door = FreezerDoor()
    door.observe(COOLER_HREF, _door(cooler), 0.0)
    door.observe(FREEZER_HREF, _door(freezer_raw), 0.0)
    return door


@pytest.mark.parametrize(
    ("cooler", "freezer_raw", "freezer_open"),
    [
        (False, False, False),  # both closed
        (True, True, False),  # fridge only
        (False, True, True),  # freezer only
        (True, False, True),  # both open
    ],
)
def test_the_four_live_reads_decode(cooler, freezer_raw, freezer_open):
    assert _decoder(cooler, freezer_raw).value(0.0) is freezer_open


def test_unknown_until_both_doors_are_known():
    door = FreezerDoor()
    door.observe(FREEZER_HREF, _door(True), 0.0)
    assert door.value(0.0) is None


def test_a_fridge_open_and_close_never_flashes_the_freezer():
    """#1091's 12:31:16 pair: the cooler push leads on open, the freezer one
    on close, each about 1 s apart."""
    door = _decoder(False, False)
    seen = []
    for t, href, open_ in [
        (100.0, COOLER_HREF, True),
        (101.0, FREEZER_HREF, True),
        (114.0, FREEZER_HREF, False),
        (115.0, COOLER_HREF, False),
    ]:
        door.observe(href, _door(open_), t)
        seen += [door.value(t), door.value(t + 0.5)]
    seen.append(door.value(115.0 + SETTLE_S))
    assert not any(seen)


def test_a_freezer_open_shows_once_settled():
    door = _decoder(False, False)
    assert door.observe(FREEZER_HREF, _door(True), 50.0) is True
    assert door.value(50.0 + SETTLE_S / 2) is False
    assert door.value(50.0 + SETTLE_S) is True


def test_an_unchanged_rep_starts_no_window():
    door = _decoder(False, True)
    assert door.observe(FREEZER_HREF, _door(True), 10.0) is False
    assert door.value(10.0) is True


def test_only_the_listed_model_is_gated():
    assert xor_encoded({"x.com.samsung.da.modelNum": XOR_MODEL})
    assert not xor_encoded({"x.com.samsung.da.modelNum": PLAIN_MODEL})
    assert not xor_encoded({})
    assert not xor_encoded(None)


# ---- coordinator wiring ---------------------------------------------------


async def _flush(hass: HomeAssistant) -> None:
    """The hass.add_job hop _on_rep_applied takes to arm the recheck."""
    for _ in range(3):
        await asyncio.sleep(0)
    await hass.async_block_till_done()


async def _coordinator(hass: HomeAssistant, model: str) -> LocalThingsCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{model}")
    entry.add_to_hass(hass)
    coordinator = LocalThingsCoordinator(hass, entry)
    resources: dict[str, Any] = _load_device("refrigerator_tp1x_ref_21k_eu")
    info = resources["/information/vs/0"]
    resources["/information/vs/0"] = {**info, "x.com.samsung.da.modelNum": model}
    coordinator._run_discovery(resources)
    for href, rep in resources.items():
        coordinator._observe.apply(href, rep, source="poll")
    await hass.async_block_till_done()
    return coordinator


def _freezer_state(coordinator: LocalThingsCoordinator):
    key = next(_key(b) for b in coordinator.bound if b.href == FREEZER_HREF)
    return flatten(coordinator.bound, coordinator.entity_resources())[key]


async def test_fridge_only_open_leaves_the_freezer_closed(hass: HomeAssistant):
    coordinator = await _coordinator(hass, XOR_MODEL)
    coordinator._observe.apply(COOLER_HREF, _door(True), source="observe")
    coordinator._observe.apply(FREEZER_HREF, _door(True), source="observe")
    assert _freezer_state(coordinator) is False
    await coordinator.async_close()


async def test_a_freezer_open_is_pushed_once_settled(hass: HomeAssistant):
    coordinator = await _coordinator(hass, XOR_MODEL)
    clock = [1000.0]
    coordinator._freezer_door.clock = lambda: clock[0]
    coordinator._observe.apply(FREEZER_HREF, _door(True), source="observe")
    await _flush(hass)
    assert _freezer_state(coordinator) is False
    assert coordinator._freezer_door_recheck is not None

    clock[0] += SETTLE_S + 0.1
    assert _freezer_state(coordinator) is True
    await coordinator.async_close()
    assert coordinator._freezer_door_recheck is None


async def test_other_models_read_the_raw_freezer_resource(hass: HomeAssistant):
    coordinator = await _coordinator(hass, PLAIN_MODEL)
    coordinator._observe.apply(FREEZER_HREF, _door(True), source="observe")
    await _flush(hass)
    assert freezerdoor.FIELD not in coordinator.entity_resources()[FREEZER_HREF]
    assert _freezer_state(coordinator) is True
    assert coordinator._freezer_door_recheck is None
    await coordinator.async_close()


async def test_entity_rep_matches_entity_resources(hass: HomeAssistant):
    coordinator = await _coordinator(hass, XOR_MODEL)
    coordinator._observe.apply(COOLER_HREF, _door(True), source="observe")
    coordinator._observe.apply(FREEZER_HREF, _door(True), source="observe")
    assert coordinator.entity_rep(FREEZER_HREF)[freezerdoor.FIELD] is False
    await coordinator.async_close()


async def test_a_poll_keeps_a_door_push_that_landed_mid_sweep(hass: HomeAssistant):
    """#1091's 12:34:33 log: the freezer push arrived while /device/0 was
    being read, and the sweep's older Open replaced it."""
    from unittest.mock import patch

    coordinator = await _coordinator(hass, PLAIN_MODEL)
    coordinator._observe.apply(FREEZER_HREF, _door(True), source="observe")
    swept = {**coordinator.last_resources, FREEZER_HREF: _door(True)}

    def _sweep():
        coordinator._observe.on_notification(FREEZER_HREF, cbor2.dumps(_door(False)))
        return swept

    with patch.object(coordinator, "_poll_once", side_effect=_sweep):
        await coordinator._async_update_data()

    assert coordinator.resource(FREEZER_HREF)["openState"] == "Close"
    await coordinator.async_close()


async def test_a_sub_poll_keeps_a_door_push_that_landed_mid_read(hass: HomeAssistant):
    """The hot sub-poll reads first and applies after, like the sweep."""
    from unittest.mock import patch

    coordinator = await _coordinator(hass, PLAIN_MODEL)
    coordinator._observe.apply(FREEZER_HREF, _door(True), source="observe")
    coordinator._session = cast(Any, object())

    def _read(*_args, **_kwargs):
        coordinator._observe.on_notification(FREEZER_HREF, cbor2.dumps(_door(False)))
        yield FREEZER_HREF, _door(True)

    with (
        patch("custom_components.localthings.coordinator.iter_resources", _read),
        patch("custom_components.localthings.coordinator._fragment_lost", return_value=False),
    ):
        coordinator._poll_hrefs_blocking([FREEZER_HREF])

    assert coordinator.resource(FREEZER_HREF)["openState"] == "Close"
    coordinator._session = None
    await coordinator.async_close()


async def test_a_close_before_the_recheck_hop_leaves_no_timer(hass: HomeAssistant):
    coordinator = await _coordinator(hass, XOR_MODEL)
    coordinator._observe.apply(FREEZER_HREF, _door(True), source="observe")
    await coordinator.async_close()
    await _flush(hass)
    assert coordinator._freezer_door_recheck is None
