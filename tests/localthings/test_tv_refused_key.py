"""A pre-shared key the TV no longer accepts."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock, patch

import pytest
from homeassistant.core import HomeAssistant
from smartthings_local.errors import SessionError

from custom_components.localthings.const import CONF_MAC, DOMAIN
from custom_components.localthings.probing import CredentialHint
from tests.localthings.test_tv_turn_on_fast import _transport
from tests.localthings.test_tv_wake_on_lan import TV_MAC, _load_while_off, _tv_entry

DIAGNOSE = "smartthings_local.protocol.dtls_probe.diagnose_dtls_handshake"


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


def _reauths(hass: HomeAssistant) -> list:
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"]["source"] == "reauth"
    ]


async def _refuse(hass, coordinator, errors, alert) -> Mock:
    hint = "custom_components.localthings.config_flow.probing.read_credential_hint"
    with (
        _transport(None) as create,
        patch(DIAGNOSE, return_value=Mock(alert=alert)) as diagnose,
        patch(hint, return_value=CredentialHint()),
        patch.object(coordinator, "_rediscover_port", return_value=None),
    ):
        create.side_effect = [_CutTransport(e) for e in errors]
        for _ in errors:
            await coordinator.async_refresh()
        await asyncio.sleep(0)
        await hass.async_block_till_done(wait_background_tasks=True)
    return diagnose


async def test_a_key_the_tv_refuses_asks_for_a_new_one(hass: HomeAssistant, loaded_off) -> None:
    # As on a TV whose port moved: every other poll only finds the old port dead.
    errors = [SessionError(), TimeoutError(), SessionError(), TimeoutError()]
    assert not (await _refuse(hass, loaded_off, errors, (2, "unknown_psk_identity"))).called
    assert not _reauths(hass)

    await _refuse(hass, loaded_off, [SessionError()], (2, "unknown_psk_identity"))
    assert len(_reauths(hass)) == 1

    diagnose = await _refuse(hass, loaded_off, [SessionError()] * 4, (2, "unknown_psk_identity"))
    assert not diagnose.called
    assert len(_reauths(hass)) == 1


@pytest.mark.parametrize("alert", [None, (2, "handshake_failure"), (1, "close_notify")])
async def test_another_refusal_asks_for_nothing(hass: HomeAssistant, loaded_off, alert) -> None:
    diagnose = await _refuse(hass, loaded_off, [SessionError()] * 3, alert)

    assert diagnose.called
    assert not _reauths(hass)
    assert loaded_off._refusals == 0


async def test_a_tv_that_is_only_off_asks_for_nothing(hass: HomeAssistant, loaded_off) -> None:
    diagnose = await _refuse(hass, loaded_off, [TimeoutError()] * 5, (2, "unknown_psk_identity"))

    assert not diagnose.called
    assert not _reauths(hass)
