"""Probing an unadvertised write-only href (PR #1042's /hood/control/vs/0).

A write of a field no board knows answers 2.04 where the href exists and
4.04 where it doesn't (an OT80H30, on a max_fragment_length session, where a
GET draws nothing). Only those two answers decide; anything else keeps what
the snapshot remembered, so a first setup that gets no answer leaves the
hood read-only.
"""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registration import is_included
from custom_components.localthings.registry.by_type import WRITE_ONLY_PROBES, microwave
from custom_components.localthings.registry.discovery import discover

_CONTROL = "/hood/control/vs/0"
_STATUS = "/hood/status/vs/0"


class _Session:
    def __init__(self, answer):
        self.answer = answer
        self.writes: list[tuple[list[str], dict]] = []
        self.fragment_limit_hit = False

    def close(self) -> None:
        pass

    def pace(self) -> None:
        pass

    def read(self, path, timeout=None):
        raise AssertionError("the probe must not GET: no answer under a fragment length")

    def write(self, path, body, timeout=None):
        self.writes.append((list(path), body))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer, None


def _coordinator(hass, entry, answer, stored=None) -> tuple[LocalThingsCoordinator, _Session]:
    coordinator = LocalThingsCoordinator(hass, entry)
    session = _Session(answer)
    coordinator._session = cast(Any, session)
    coordinator._snapshot_store = cast(Any, AsyncMock())
    coordinator._snapshot_store.async_load.return_value = stored
    return coordinator, session


def test_the_hood_control_href_is_probed_behind_the_hood_status() -> None:
    assert WRITE_ONLY_PROBES == {_CONTROL: _STATUS}


async def test_a_204_makes_the_control_href_known(hass: HomeAssistant, mock_entry) -> None:
    coordinator, session = _coordinator(hass, mock_entry, 0x44)
    await coordinator._async_probe_write_only({_STATUS: {"fanSpeed": "off"}})
    assert session.writes == [(["hood", "control", "vs", "0"], {"probe": "localthings"})]
    assert coordinator.has_href(_CONTROL)


async def test_a_404_drops_a_remembered_href(hass: HomeAssistant, mock_entry) -> None:
    coordinator, _ = _coordinator(hass, mock_entry, 0x84, {"write_only_hrefs": [_CONTROL]})
    coordinator._write_only_hrefs = frozenset({_CONTROL})
    await coordinator._async_probe_write_only({_STATUS: {}})
    assert not coordinator.has_href(_CONTROL)


async def test_no_answer_on_a_first_setup_stays_read_only(hass: HomeAssistant, mock_entry) -> None:
    coordinator, _ = _coordinator(hass, mock_entry, TimeoutError("no answer"))
    await coordinator._async_probe_write_only({_STATUS: {}})
    assert not coordinator.has_href(_CONTROL)


async def test_another_code_on_a_first_setup_stays_read_only(
    hass: HomeAssistant, mock_entry
) -> None:
    coordinator, _ = _coordinator(hass, mock_entry, 0x85)
    await coordinator._async_probe_write_only({_STATUS: {}})
    assert not coordinator.has_href(_CONTROL)


async def test_no_answer_keeps_the_snapshots_answer(hass: HomeAssistant, mock_entry) -> None:
    coordinator, _ = _coordinator(
        hass, mock_entry, TimeoutError("no answer"), {"write_only_hrefs": [_CONTROL]}
    )
    await coordinator._async_probe_write_only({_STATUS: {}})
    assert coordinator.has_href(_CONTROL)


async def test_not_probed_without_the_hood_status(hass: HomeAssistant, mock_entry) -> None:
    coordinator, session = _coordinator(hass, mock_entry, 0x44)
    await coordinator._async_probe_write_only({"/oven/status/vs/0": {}})
    assert session.writes == []
    assert not coordinator.has_href(_CONTROL)


async def test_the_probe_decides_between_the_switch_and_the_sensor(
    hass: HomeAssistant, mock_entry
) -> None:
    from tests.conftest import _load_device

    resources = _load_device("microwave_me80h2160raa")
    bound = {
        b.desc.key: b
        for b in discover(
            resources, microwave.REGISTRY.capabilities, microwave.REGISTRY.pattern_capabilities
        )
    }
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    controls = ("hood_fan", "hood_light", "front_vent")

    def included(key):
        return is_included(bound[key], coordinator, evidence=resources)

    assert not any(included(key) for key in controls)
    assert included("front_vent_open")

    coordinator._write_only_hrefs = frozenset({_CONTROL})
    assert all(included(key) for key in controls)
    assert not included("front_vent_open")


async def test_a_closed_session_is_reopened_for_the_probe(hass: HomeAssistant, mock_entry) -> None:
    # An MFL board's /device/1 enumeration timed out and the probe pass after
    # it closed the session; the probe must still get its answer.
    coordinator, session = _coordinator(hass, mock_entry, 0x44)
    coordinator._session = None

    def connect() -> None:
        coordinator._session = cast(Any, session)

    with patch.object(coordinator, "_connect_session", connect):
        await coordinator._async_probe_write_only({_STATUS: {}})
    assert [path for path, _ in session.writes] == [["hood", "control", "vs", "0"]]
    assert coordinator.has_href(_CONTROL)


async def test_a_session_lost_to_the_fragment_length_is_replaced(
    hass: HomeAssistant, mock_entry
) -> None:
    coordinator, lost = _coordinator(hass, mock_entry, TimeoutError("lost"))
    lost.fragment_limit_hit = True
    fresh = _Session(0x44)

    def connect() -> None:
        coordinator._session = cast(Any, fresh)

    with patch.object(coordinator, "_connect_session", connect):
        await coordinator._async_probe_write_only({_STATUS: {}})
    assert lost.writes == []
    assert [path for path, _ in fresh.writes] == [["hood", "control", "vs", "0"]]
    assert coordinator.has_href(_CONTROL)


async def test_a_failed_reconnect_stays_read_only(hass: HomeAssistant, mock_entry) -> None:
    coordinator, _ = _coordinator(hass, mock_entry, 0x44)
    coordinator._session = None

    def connect() -> None:
        raise TimeoutError("still off Wi-Fi")

    with patch.object(coordinator, "_connect_session", connect):
        await coordinator._async_probe_write_only({_STATUS: {}})
    assert not coordinator.has_href(_CONTROL)


async def test_the_microwaves_hood_fan_is_the_control_fan(hass: HomeAssistant, mock_entry) -> None:
    # The microwave registry binds a copy of HOOD_STATUS, so the fan class
    # can't be picked by identity (the OT80H30's fan had no speeds).
    from custom_components.localthings.fan import LocalThingsHoodControlFan, fan_entity
    from tests.conftest import _load_device

    resources = _load_device("microwave_me80h2160raa")
    bound = next(
        b
        for b in discover(
            resources, microwave.REGISTRY.capabilities, microwave.REGISTRY.pattern_capabilities
        )
        if b.desc.key == "hood_fan"
    )
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    assert isinstance(fan_entity(coordinator, bound), LocalThingsHoodControlFan)
