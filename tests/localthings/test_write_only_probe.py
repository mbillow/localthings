"""Probing an unadvertised write-only href (PR #1042's /hood/control/vs/0).

A GET answers 4.05 where the href exists and 4.04 where it doesn't. Only
those two answers decide; anything else keeps what the snapshot remembered,
so a first setup that gets no answer leaves the hood read-only.
"""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import AsyncMock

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
        self.reads: list[list[str]] = []

    def pace(self) -> None:
        pass

    def read(self, path, timeout=None):
        self.reads.append(list(path))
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


async def test_a_405_makes_the_control_href_known(hass: HomeAssistant, mock_entry) -> None:
    coordinator, session = _coordinator(hass, mock_entry, 0x85)
    await coordinator._async_probe_write_only({_STATUS: {"fanSpeed": "off"}})
    assert session.reads == [["hood", "control", "vs", "0"]]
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
    coordinator, _ = _coordinator(hass, mock_entry, 0x45)
    await coordinator._async_probe_write_only({_STATUS: {}})
    assert not coordinator.has_href(_CONTROL)


async def test_no_answer_keeps_the_snapshots_405(hass: HomeAssistant, mock_entry) -> None:
    coordinator, _ = _coordinator(
        hass, mock_entry, TimeoutError("no answer"), {"write_only_hrefs": [_CONTROL]}
    )
    await coordinator._async_probe_write_only({_STATUS: {}})
    assert coordinator.has_href(_CONTROL)


async def test_not_probed_without_the_hood_status(hass: HomeAssistant, mock_entry) -> None:
    coordinator, session = _coordinator(hass, mock_entry, 0x85)
    await coordinator._async_probe_write_only({"/oven/status/vs/0": {}})
    assert session.reads == []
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
