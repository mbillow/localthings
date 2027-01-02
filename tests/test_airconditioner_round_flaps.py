"""A 360 cassette's airflow directions and its three flaps (issue #1116)."""

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.localthings.climate import LocalThingsClimate
from custom_components.localthings.registry.capabilities import airconditioner
from custom_components.localthings.registry.entities import ClimateDesc, SelectDesc
from tests.conftest import _load_device
from tests.test_subdevice_discovery import _coordinator, _discover

FIXTURE = "airconditioner_cac_360"
HREF = "/roundflaps/vs/0"
DIRECTION = "/wind/direction/vs/0"
MODES = "x.com.samsung.da.modes"


def _flaps() -> list[SelectDesc]:
    return [d for d in airconditioner.ROUND_FLAPS.entities if isinstance(d, SelectDesc)]


async def _climate(hass, fixture=FIXTURE) -> LocalThingsClimate:
    coordinator = _coordinator(hass)
    await _discover(coordinator, fixture, ("oic.d.airconditioner",))
    bound = next(b for b in coordinator.bound if isinstance(b.desc, ClimateDesc))
    return LocalThingsClimate(coordinator, bound)


async def test_offers_the_directions_the_unit_lists(hass):
    entity = await _climate(hass)

    assert entity.swing_modes == ["individual", "swing", "spot", "mid", "wide"]
    assert entity.swing_mode == "individual"


async def test_a_4_way_cassette_offers_individual_too(hass):
    entity = await _climate(hass, "airconditioner_tp1x_sac_fourway")

    assert entity.swing_modes == ["vertical", "off", "individual"]


async def test_picking_a_direction_sends_the_units_own_code(hass):
    entity = await _climate(hass)
    send = AsyncMock()

    with patch.object(entity.coordinator, "async_send_command", send):
        await entity.async_set_swing_mode("wide")

    send.assert_awaited_once_with(entity._bound, ("swing", "Wide"))


@pytest.mark.parametrize(
    ("direction", "offered"),
    [
        ({MODES: "Individual"}, True),
        ({MODES: ["Individual"]}, True),
        ({MODES: "Spot"}, False),
        ({MODES: ["Spot"]}, False),
        (None, True),
    ],
)
def test_flaps_are_offered_only_while_they_decide_the_airflow(direction, offered):
    resources: dict[str, Any] = dict(_load_device(FIXTURE))
    if direction is None:
        del resources[DIRECTION]
    else:
        resources[DIRECTION] = direction

    for desc in _flaps():
        assert desc.dynamic_presence
        assert desc.exists_fn is not None
        assert desc.exists_fn(resources[HREF], resources) is offered


def test_a_flap_writes_only_its_own_field():
    rep = _load_device(FIXTURE)[HREF]
    second = _flaps()[1]
    assert second.write_fn is not None

    assert second.write_fn("Wide", rep) == (
        ["roundflaps", "vs", "0"],
        {"x.com.samsung.da.secondFlap": "Wide"},
    )
    assert second.write_fn("Swing", rep) is None
