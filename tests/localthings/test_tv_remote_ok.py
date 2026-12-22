"""OK goes out as KEY_OK, the key a TV selects with."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from tests.localthings.test_tv_remote_off import _keys, _press, _setup


@pytest.mark.parametrize("command", ["KEY_ENTER", "KEY_OK", "ok", "OK", "enter"])
async def test_ok_goes_out_as_key_ok(hass: HomeAssistant, command: str) -> None:
    _coordinator, session = await _setup(hass)

    await _press(hass, command)

    assert _keys(session) == ["KEY_OK"]


async def test_a_held_enter_is_a_held_ok(hass: HomeAssistant) -> None:
    _coordinator, session = await _setup(hass)
    entity_id = hass.states.async_all("remote")[0].entity_id

    await hass.services.async_call(
        "remote",
        "send_command",
        {"entity_id": entity_id, "command": ["KEY_ENTER"], "hold_secs": 0.01},
        blocking=True,
    )

    assert _keys(session) == ["KEY_OK", "KEY_OK"]


async def test_other_keys_pass_through(hass: HomeAssistant) -> None:
    _coordinator, session = await _setup(hass)

    await _press(hass, "KEY_RETURN", "KEY_SELECT")

    assert _keys(session) == ["KEY_RETURN", "KEY_SELECT"]
