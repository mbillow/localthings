"""The Freestyle 2nd Gen projector (SP-LFF3CLAXXZC): a 2023 Tizen 9.0 board
with a light sensor, read switched on and in standby."""

import json

import pytest

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import FIXTURES, _load_device

NAME = "projector_sp_lff3cla"


def _state(name):
    resources = _load_device(name)
    dump = json.loads((FIXTURES / f"{name}_device.json").read_text())
    identity = dump["identity"]
    device_types = tuple(identity["device_types"])
    assert device_types == tuple(identity["resources"]["/oic/d"]["rt"])
    reg = resolve(resources, device_types=device_types)
    assert reg is not None
    assert reg.name == "projector"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []
    return resources, flatten(bound, resources)


@pytest.mark.parametrize("name", [NAME, f"{NAME}_standby"])
def test_routes_on_oic_d_alone(name):
    assert resolve(_load_device(name)) is None


def test_readings_switched_on():
    resources, state = _state(NAME)
    assert len(resources) == 51
    assert state == {
        "media_player": "on",
        "picture_mode": "modeDynamic",
        "now_showing": "SmartThings",
        "sound_output": "Haut-parleur de Projector",
        "illuminance": 1,
        "network_connection": "wifi",
        "channel": None,
        "open_app": None,
    }


def test_reads_as_off_in_standby():
    """In standby it answers every read with its switch off, like The Premiere."""
    resources, state = _state(f"{NAME}_standby")
    assert len(resources) == 55
    assert state["media_player"] == "off"
    assert state["now_showing"] is None
    assert state["illuminance"] == 0
    assert state["sound_output"] == "Haut-parleur de Projector"
