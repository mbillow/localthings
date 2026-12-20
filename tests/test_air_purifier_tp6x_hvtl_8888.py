"""TP6X_HVTL_17K humidifier air purifier over the 8888 bridge (issue #1178).

Its board token is HVTL, not the TP6X_VTL_16K's VTL, so it is routed by the
record's own deviceSubType. Its Humidity lands where the CoAP dehumidifiers
keep theirs; the humidifier switch reads the Humidi_ option flag. Both writes
are unconfirmed on hardware. Light has no mapping yet.
"""

from __future__ import annotations

import json
from pathlib import Path

from custom_components.localthings.legacy_http import (
    table_for,
    to_resources,
    to_write,
    unmapped_wrappers,
)
from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities import air_purifier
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
    assert (state["humidity"], state["target_humidity"]) == (35, 60)
    assert state["humidifier"] is False
    # speedLevel is its fan control, as on the TP6X_VTL_16K.
    assert "airflow_fan" in state
    assert "fan_speed_level" not in state


def test_only_light_is_still_reported_unmapped():
    assert unmapped_wrappers(_bodies(), _TABLE) == ["Light"]


def _write(capability, key: str, payload) -> dict:
    desc = next(d for d in capability.entities if d.key == key)
    rep = to_resources(_bodies(), _TABLE)[capability.href]
    path, patch = desc.write_fn(payload, rep)
    return to_write([("/" + "/".join(path), patch)], _TABLE)


def test_the_target_humidity_goes_back_as_a_number_on_humidity():
    assert _write(air_purifier.HUMIDITY, "target_humidity", 55) == {
        "Device": {"Humidity": {"desired": 55}}
    }


def test_the_humidifier_switch_writes_one_humidi_token():
    assert _write(air_purifier.MODE, "humidifier", "On") == {
        "Device": {"Mode": {"options": ["Humidi_On"]}}
    }


def test_a_coap_purifiers_empty_humidity_href_stays_ignored():
    rep: dict = {}
    assert air_purifier.HUMIDITY.match_fn is not None
    assert not air_purifier.HUMIDITY.match_fn(rep, {})


def test_a_humidity_reading_without_a_target_gets_no_target_number():
    rep = {"x.com.samsung.da.humidity": "40"}
    target = next(d for d in air_purifier.HUMIDITY.entities if d.key == "target_humidity")
    assert target.exists_fn is not None
    assert not target.exists_fn(rep, {})
    assert target.exists_fn({**rep, "x.com.samsung.da.desiredHumidity": "60"}, {})


def test_the_fan_write_goes_to_wind_speed_level():
    assert _write(air_purifier.AIRFLOW_LEVEL_FAN, "airflow_fan", ("speed", 2)) == {
        "Device": {"Wind": {"speedLevel": 2}}
    }
