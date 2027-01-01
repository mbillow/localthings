"""/device/0 leaves out `if`, which decides between the Power switch and its
read-only sensor. A restart takes it from the snapshot, so the switch isn't
registered until a direct reply brings `if`."""

from __future__ import annotations

from typing import cast
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registration import bound_id
from custom_components.localthings.registry.subdevices import MAIN
from custom_components.localthings.transport import Transport
from tests.conftest import FakeCoapSession, _discover_full, _load_device, _load_device_full

HREF = "/power/vs/0"
READ_ONLY = ["oic.if.baseline", "oic.if.s"]
WRITABLE = ["oic.if.baseline", "oic.if.a"]


def _summary(resources: dict) -> dict:
    return {
        href: {k: v for k, v in rep.items() if k not in ("rt", "if")}
        for href, rep in resources.items()
    }


async def _restart(hass, entry, banked, live, subdevices=(), direct=None) -> LocalThingsCoordinator:
    """Start on a snapshot of `banked`, then run the first poll on `live`. With
    `direct`, the power resource then answers for itself and a second poll runs."""
    coordinator = LocalThingsCoordinator(hass, entry)
    await coordinator._async_save_snapshot(banked, list(subdevices))
    assert await coordinator.async_rehydrate()
    coordinator._session = cast(Transport, FakeCoapSession({}))

    def _enumerate(resources):
        coordinator.subdevices = list(subdevices)
        return resources

    with (
        patch.object(coordinator, "_poll_once", side_effect=lambda: dict(live)),
        patch.object(coordinator, "_enumerate_subdevices_blocking", side_effect=_enumerate),
        patch.object(coordinator, "_attempt_observe_mode"),
        patch.object(coordinator, "_maybe_retry_observe_mode"),
        patch.object(coordinator, "_run_subpolls"),
    ):
        await coordinator._async_update_data()
        if direct is not None:
            coordinator._observe.apply(HREF, direct, source="observe")
            await coordinator._async_update_data()
        await hass.async_block_till_done(wait_background_tasks=True)
    return coordinator


def _power(coordinator, subdevice=MAIN) -> set[str]:
    return {
        bound_id(b)[0]
        for b in coordinator.bound
        if b.desc.key == "power_switch" and b.subdevice == subdevice and coordinator.registrable(b)
    }


@pytest.mark.parametrize(
    ("interfaces", "platform"), [(READ_ONLY, "binary_sensor"), (WRITABLE, "switch")]
)
async def test_restart_registers_only_the_entity_the_interface_calls_for(
    hass: HomeAssistant, mock_entry, interfaces, platform
) -> None:
    full = _load_device("range_tp1x_da_ks_range_0101x")
    full[HREF] = {**full[HREF], "if": interfaces}

    coordinator = await _restart(hass, mock_entry, full, _summary(full))

    assert _power(coordinator) == {platform}
    assert coordinator._banked_resources[HREF]["if"] == interfaces


async def test_a_live_interface_wins_over_the_snapshot(hass: HomeAssistant, mock_entry) -> None:
    full = _load_device("range_tp1x_da_ks_range_0101x")
    live = {**_summary(full), HREF: {**full[HREF], "if": WRITABLE}}

    coordinator = await _restart(hass, mock_entry, full, live)

    assert coordinator.resource(HREF)["if"] == WRITABLE


async def test_a_changed_interface_reaches_the_snapshot(hass: HomeAssistant, mock_entry) -> None:
    full = _load_device("range_tp1x_da_ks_range_0101x")
    direct = {**full[HREF], "if": WRITABLE}

    coordinator = await _restart(hass, mock_entry, full, _summary(full), direct=direct)
    assert coordinator._banked_resources[HREF]["if"] == WRITABLE

    again = await _restart(hass, mock_entry, coordinator._banked_resources, _summary(full))
    assert _power(again) == {"switch"}


async def test_a_stub_stays_a_stub(hass: HomeAssistant, mock_entry) -> None:
    full = _load_device("range_tp1x_da_ks_range_0101x")
    live = {**_summary(full), HREF: {"href": HREF}}

    coordinator = await _restart(hass, mock_entry, full, live)

    assert coordinator.resource(HREF) == {"href": HREF}


async def test_restart_covers_a_second_unit(hass: HomeAssistant, mock_entry) -> None:
    main, oic_res, seeds = _load_device_full("microwave_nw9300md")
    _, subdevices, _, full, _ = _discover_full(main, oic_res, seeds)
    units = [su for su in subdevices if "if" in full.get(su.to_actual(HREF), {})]
    assert units

    coordinator = await _restart(hass, mock_entry, full, _summary(full), subdevices)

    for su in (MAIN, *units):
        assert _power(coordinator, su) == {"binary_sensor"}
