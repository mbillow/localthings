"""Issue #923: a system AC kit's setpoint goes to the OCF /temperature/desired/0
as well as the vendor /temperatures/indoor/vs/0, vendor last."""

from dataclasses import replace
from unittest.mock import AsyncMock, call

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.localthings.climate import LocalThingsClimate
from custom_components.localthings.const import DOMAIN
from custom_components.localthings.registry.entities import ClimateDesc
from tests.test_subdevice_discovery import _coordinator, _discover

_AC = ("oic.wk.d", "oic.d.airconditioner")


def _refused(href: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="command_refused",
        translation_placeholders={"href": href, "error": "unavailable"},
    )


async def _climate(hass, advertised: bool):
    coordinator = _coordinator(hass)
    await _discover(coordinator, "airconditioner_aim_h04n_system_ac", _AC)
    links = [{"href": "/temperatures/indoor/vs/0"}]
    if advertised:
        links.append({"href": "/temperature/desired/0", "if": ["oic.if.a"]})
    identity = coordinator._identity
    assert identity is not None
    coordinator._identity = replace(identity, raw={**identity.raw, "/oic/res": [{"links": links}]})
    bound = next(b for b in coordinator.bound if isinstance(b.desc, ClimateDesc))
    entity = LocalThingsClimate(coordinator, bound)
    send = AsyncMock(return_value=True)
    coordinator.async_send_command = send
    return entity, send


async def test_an_advertised_ocf_setpoint_is_written_before_the_vendor_one(hass):
    entity, send = await _climate(hass, advertised=True)
    await entity.async_set_temperature(temperature=23)
    assert send.await_args_list == [
        call(entity._bound, ("temperature_ocf", 23), refresh=False),
        call(entity._bound, ("temperature_indoor", 23)),
    ]


async def test_without_the_ocf_setpoint_only_the_vendor_one_is_written(hass):
    entity, send = await _climate(hass, advertised=False)
    await entity.async_set_temperature(temperature=23)
    assert send.await_args_list == [call(entity._bound, ("temperature_indoor", 23))]


async def test_a_failed_ocf_write_is_logged_and_still_sends_the_vendor_one(hass, caplog):
    entity, send = await _climate(hass, advertised=True)
    send.side_effect = [HomeAssistantError("timed out"), True]
    await entity.async_set_temperature(temperature=23)
    assert send.await_args_list[-1] == call(entity._bound, ("temperature_indoor", 23))
    assert any(
        r.levelname == "WARNING" and "OCF setpoint write" in r.getMessage() for r in caplog.records
    )


async def test_a_failed_vendor_write_still_raises(hass):
    entity, send = await _climate(hass, advertised=True)
    send.side_effect = [True, HomeAssistantError("timed out")]
    with pytest.raises(HomeAssistantError):
        await entity.async_set_temperature(temperature=23)


async def test_a_vendor_write_refused_after_an_accepted_ocf_one_is_only_logged(hass, caplog):
    """#1310: a kit can refuse the vendor write inside a 2.04 and still hold the
    setpoint the OCF write gave it."""
    entity, send = await _climate(hass, advertised=True)
    send.side_effect = [True, _refused("/temperatures/indoor/vs/0")]
    await entity.async_set_temperature(temperature=23)
    assert send.await_count == 2
    assert any(
        r.levelname == "WARNING" and "Vendor setpoint refused" in r.getMessage()
        for r in caplog.records
    )


async def test_a_setpoint_refused_on_both_channels_raises(hass):
    entity, send = await _climate(hass, advertised=True)
    send.side_effect = [_refused("/temperature/desired/0"), _refused("/temperatures/indoor/vs/0")]
    with pytest.raises(HomeAssistantError):
        await entity.async_set_temperature(temperature=23)


async def test_a_refused_vendor_write_raises_where_there_is_no_ocf_setpoint(hass):
    entity, send = await _climate(hass, advertised=False)
    send.side_effect = [_refused("/temperatures/indoor/vs/0")]
    with pytest.raises(HomeAssistantError):
        await entity.async_set_temperature(temperature=23)
