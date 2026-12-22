"""Which href an air conditioner's setpoint is written to (issue #1187)."""

from unittest.mock import AsyncMock

import pytest

from custom_components.localthings.climate import LocalThingsClimate
from custom_components.localthings.registry.entities import ClimateDesc
from tests.test_subdevice_discovery import _coordinator, _discover

_AC = ("oic.wk.d", "oic.d.airconditioner")


@pytest.mark.parametrize(
    ("extra", "kind", "target"),
    [
        # A current reading alone: /temperature/desired/0 answers 4.04.
        ({"/temperature/current/0": {"temperature": 21.0}}, "temperature", 25.0),
        (
            {
                "/temperature/current/0": {"temperature": 21.0},
                "/temperature/desired/0": {"temperature": 23.0},
            },
            "temperature_ocf",
            23.0,
        ),
    ],
)
async def test_the_ocf_setpoint_needs_the_whole_pair(hass, monkeypatch, extra, kind, target):
    coordinator = _coordinator(hass)
    # Advertised in every case: only an answered href is a channel.
    monkeypatch.setattr(coordinator, "has_href", lambda href: True)
    await _discover(coordinator, "airconditioner_tp1x_da_ac_rac_01011", _AC)
    for href, rep in extra.items():
        coordinator._cache.apply_rep(href, rep, "poll")
    bound = next(b for b in coordinator.bound if isinstance(b.desc, ClimateDesc))
    entity = LocalThingsClimate(coordinator, bound)
    send = AsyncMock(return_value=True)
    coordinator.async_send_command = send

    assert entity.native_target_temperature == target
    await entity.async_set_temperature(temperature=24)

    send.assert_awaited_once_with(bound, (kind, 24))
