"""A TV handshake cut halfway, which the TV goes on answering."""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.core import HomeAssistant
from smartthings_local.errors import SessionClosedError

from custom_components.localthings.const import CONF_MAC, DOMAIN
from custom_components.localthings.transport import local_source_port, spare_source_port
from tests.localthings.test_tv_media_player_tu7172 import FakeTvSession
from tests.localthings.test_tv_turn_on_fast import _transport
from tests.localthings.test_tv_wake_on_lan import TV_MAC, _load_while_off, _tv_entry


@pytest.fixture
async def loaded_off(hass: HomeAssistant):
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _load_while_off(hass, entry)
    return hass.data[DOMAIN][entry.entry_id]


class _CutTransport:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def connect(self) -> None:
        raise self._error

    def close(self) -> None:
        pass


def _ports(create) -> list[int]:
    return [call.kwargs["local_port"] for call in create.call_args_list]


@pytest.mark.parametrize("error", [TimeoutError("cut"), SessionClosedError()])
async def test_after_a_cut_handshake_the_other_port_is_used(
    hass: HomeAssistant, loaded_off, error
) -> None:
    host = loaded_off._entry.data["host"]
    ports = {False: local_source_port(host), True: spare_source_port(host)}
    first = loaded_off._use_spare_port
    session = FakeTvSession()
    with _transport(session) as create:
        create.side_effect = [_CutTransport(error), session, session]
        with pytest.raises(type(error)):
            await hass.async_add_executor_job(loaded_off._open_session, 1)
        await hass.async_add_executor_job(loaded_off._open_session, 1)
        # The port that worked is kept, so a reconnect replaces its own peer.
        await hass.async_add_executor_job(loaded_off._open_session, 1)

    assert _ports(create) == [ports[first], ports[not first], ports[not first]]


async def test_only_a_tv_changes_its_source_port(hass: HomeAssistant, loaded_off) -> None:
    loaded_off._use_spare_port = False
    loaded_off.device_type_name = "washer"
    with _transport(None) as create:
        create.side_effect = lambda *a, **k: _CutTransport(TimeoutError("cut"))
        for _ in range(2):
            with pytest.raises(TimeoutError):
                await hass.async_add_executor_job(loaded_off._open_session, 1)

    assert _ports(create) == [local_source_port(loaded_off._entry.data["host"])] * 2


def test_the_spare_port_is_fixed_and_never_the_main_one() -> None:
    for n in range(256):
        host = f"10.0.0.{n}"
        for earlier in ([], [f"10.0.1.{n}"]):
            spare = spare_source_port(host, earlier)
            assert spare == spare_source_port(host, earlier)
            assert spare != local_source_port(host, earlier)
            assert 61256 <= spare <= 65535


@pytest.mark.parametrize(
    ("waking", "short", "cut"), [(True, True, False), (True, False, True), (False, True, True)]
)
async def test_an_announcement_spares_only_a_wakes_short_handshake(
    hass: HomeAssistant, loaded_off, waking, short, cut
) -> None:
    if short:
        loaded_off.av.coming_on.expect_on()
    loaded_off._connecting = connecting = Mock()
    with (
        patch.object(loaded_off.av, "wake_running", return_value=waking),
        patch.object(loaded_off.av.coming_on, "async_announced_look", AsyncMock()),
    ):
        loaded_off.async_device_announced()
        await loaded_off._announce_task
    loaded_off._connecting = None

    assert connecting.cancel_connect.called is cut
