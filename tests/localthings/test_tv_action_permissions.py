"""The TV actions take the same permission as the TV's remote entity."""

from __future__ import annotations

import pytest
from homeassistant.auth.permissions import PermissionLookup
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import Unauthorized, UnknownUser
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockUser

from custom_components.localthings.const import DOMAIN
from tests.localthings.test_tv_settings import _device_id, _setup_tv

_ACTIONS = [
    ("search", {"query": "big buck bunny"}),
    ("open_settings", {"page": "picturemode"}),
    ("set_sleep_timer", {"minutes": 1}),
    ("forget_known_apps", {}),
]


@pytest.fixture
def user(hass: HomeAssistant, hass_read_only_user) -> MockUser:
    """An ordinary non-admin user, who may control every entity."""
    user = MockUser().add_to_hass(hass)
    user.perm_lookup = PermissionLookup(er.async_get(hass), dr.async_get(hass))
    user.mock_policy({"entities": True})
    return user


def _remote(hass: HomeAssistant) -> str:
    (state,) = hass.states.async_all("remote")
    return state.entity_id


async def _call(hass: HomeAssistant, action: str, data: dict, user_id: str | None) -> None:
    await hass.services.async_call(
        DOMAIN,
        action,
        {"device_id": _device_id(hass), **data},
        blocking=True,
        context=Context(user_id=user_id),
    )


@pytest.fixture
def forgotten(monkeypatch) -> list[bool]:
    """Set once forget_known_apps gets through; it writes nothing to the TV."""
    calls: list[bool] = []
    monkeypatch.setattr(
        "custom_components.localthings.coordinator.LocalThingsCoordinator.forget_known_apps",
        lambda self: calls.append(True),
    )
    return calls


@pytest.mark.parametrize(("action", "data"), _ACTIONS)
async def test_a_read_only_user_is_refused(
    hass: HomeAssistant, hass_read_only_user, forgotten, action, data
) -> None:
    session = await _setup_tv(hass)
    writes = list(session.writes)

    with pytest.raises(Unauthorized):
        await _call(hass, action, data, hass_read_only_user.id)
    assert session.writes == writes
    assert not forgotten


@pytest.mark.parametrize(("action", "data"), _ACTIONS)
async def test_an_ordinary_user_an_admin_and_an_automation_are_not(
    hass: HomeAssistant, hass_admin_user, user, forgotten, action, data
) -> None:
    session = await _setup_tv(hass)

    for user_id in (user.id, hass_admin_user.id, None):
        done = len(session.writes) + len(forgotten)
        await _call(hass, action, data, user_id)
        assert len(session.writes) + len(forgotten) > done


@pytest.mark.parametrize("allowed", [True, False])
async def test_the_remote_entitys_permission_decides(hass: HomeAssistant, user, allowed) -> None:
    session = await _setup_tv(hass)
    writes = len(session.writes)
    user.mock_policy(
        {
            "entities": {
                "all": {"control": not allowed},
                "entity_ids": {_remote(hass): {"control": allowed}},
            }
        }
    )

    if allowed:
        await _call(hass, "set_sleep_timer", {"minutes": 1}, user.id)
        assert len(session.writes) > writes
    else:
        with pytest.raises(Unauthorized):
            await _call(hass, "set_sleep_timer", {"minutes": 1}, user.id)
        assert len(session.writes) == writes


async def test_a_disabled_remote_entity_still_counts(hass: HomeAssistant, user) -> None:
    session = await _setup_tv(hass)
    writes = len(session.writes)
    er.async_get(hass).async_update_entity(_remote(hass), disabled_by=er.RegistryEntryDisabler.USER)

    await _call(hass, "set_sleep_timer", {"minutes": 1}, user.id)
    assert len(session.writes) > writes


async def test_only_an_admin_gets_through_when_the_remote_entity_is_deleted(
    hass: HomeAssistant, hass_admin_user, user
) -> None:
    session = await _setup_tv(hass)
    er.async_get(hass).async_remove(_remote(hass))
    writes = len(session.writes)

    with pytest.raises(Unauthorized):
        await _call(hass, "set_sleep_timer", {"minutes": 1}, user.id)
    assert len(session.writes) == writes
    await _call(hass, "set_sleep_timer", {"minutes": 1}, hass_admin_user.id)
    assert len(session.writes) > writes


async def test_unknown_and_inactive_users_are_refused(hass: HomeAssistant, user) -> None:
    await _setup_tv(hass)

    with pytest.raises(UnknownUser):
        await _call(hass, "set_sleep_timer", {"minutes": 1}, "unknown-user")
    user.is_active = False
    with pytest.raises(Unauthorized):
        await _call(hass, "set_sleep_timer", {"minutes": 1}, user.id)
