"""TP6X_HVTL_17K humidifier air purifier over the 8888 bridge (issue #1178).

Its board token is HVTL, not the TP6X_VTL_16K's VTL, so it is routed by the
record's own deviceSubType. Humidity and Light have no mapping yet.
"""

from __future__ import annotations

import json
from pathlib import Path

from custom_components.localthings.legacy_http import table_for, to_resources, unmapped_wrappers
from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover

_FIXTURE = Path(__file__).parent / "fixtures" / "air_purifier_tp6x_hvtl_17k_8888.json"
_TABLE = table_for("Air_Purifier")


def _bodies() -> dict:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))["bodies"]


def test_routes_to_the_air_purifier_and_binds_every_resource():
    resources = to_resources(_bodies(), _TABLE)
    registry = resolve(resources)
    assert registry is not None
    assert registry.name == "air_purifier"
    unbound: list[str] = []
    bound = discover(
        resources, registry.capabilities, registry.pattern_capabilities, log=unbound.append
    )
    assert unbound == []
    state = flatten(bound, resources)
    assert state["power_switch"] is True
    assert (state["dust"], state["fine_dust"], state["odor"]) == (17, 9, 1)
    assert state["filter_progress"] == 16


def test_humidity_and_light_are_still_reported_unmapped():
    assert unmapped_wrappers(_bodies(), _TABLE) == ["Humidity", "Light"]
