"""Samsung RF32CB532012EM: two compartments, two ice makers and no monthly totals."""

import json

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import FIXTURES, _load_device


def test_mx_refrigerator_readings():
    resources = _load_device("refrigerator_tp1x_ref_21k_mx")
    dump = json.loads((FIXTURES / "refrigerator_tp1x_ref_21k_mx_device.json").read_text())
    identity = dump["identity"]
    device_types = tuple(identity["device_types"])
    assert device_types == tuple(identity["resources"]["/oic/d"]["rt"])
    reg = resolve(resources, device_types=device_types)
    assert reg is not None
    assert reg.name == "refrigerator"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []

    state = flatten(bound, resources)
    assert state["cooler_temperature"] == 2
    assert state["freezer_temperature"] == -18
    assert state["power_watts"] == 154
    assert state["energy_kwh"] == 1277.647
    assert state["power_energy_kwh"] == 6.267
    assert state["icemaker_one_enabled"] is False
    assert state["icemaker_two_enabled"] is False
    assert state["autofill"] is True
    assert "door_cvroom_open" not in state
    assert "energy_this_month_kwh" not in state
    assert "energy_last_month_kwh" not in state
