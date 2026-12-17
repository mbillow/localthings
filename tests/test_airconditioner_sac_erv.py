"""Issue #1061: an energy recovery ventilator behind a MIM-H04EN."""

import json
from pathlib import Path

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

_NAME = "airconditioner_sac_erv"
_DEVICE_TYPES = ("oic.wk.d", "oic.d.airconditioner")
GOLDEN = Path(__file__).parent / "fixtures" / "golden" / f"{_NAME}.json"


def _bind(resources):
    reg = resolve(resources, device_types=_DEVICE_TYPES)
    assert reg is not None and reg.name == "airconditioner"
    gaps: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
    return gaps, bound


def _desc(bound, key):
    return next(e for b in bound for e in b.capability.entities if e.key == key)


def test_every_href_is_covered():
    gaps, _ = _bind(_load_device(_NAME))
    assert gaps == []


def test_power_mode_and_fan_speed_read():
    resources = _load_device(_NAME)
    _, bound = _bind(resources)
    state = flatten(bound, resources)
    assert state["erv_power"] is False
    assert state["erv_mode"] == "HeatEx"
    assert state["erv_fan_speed"] == "2"
    assert "climate" not in state


def test_writes_target_the_ventilator_hrefs():
    resources = _load_device(_NAME)
    _, bound = _bind(resources)
    assert _desc(bound, "erv_power").write_fn("On", {}) == (
        ["power", "ventilator", "vs", "0"],
        {"x.com.samsung.da.power": "On"},
    )
    assert _desc(bound, "erv_mode").write_fn("Bypass", {}) == (
        ["mode", "ventilator", "vs", "0"],
        {"x.com.samsung.da.modes": ["Bypass"]},
    )
    assert _desc(bound, "erv_fan_speed").write_fn("3", {}) == (
        ["airflow", "vs", "0"],
        {"x.com.samsung.da.speedLevel": "3"},
    )


def test_a_legacy_ac_keeps_airflow_for_its_climate_entity():
    resources = _load_device("airconditioner_artik051_krac_18k")
    _, bound = _bind(resources)
    assert not any(e.key == "erv_fan_speed" for b in bound for e in b.capability.entities)


def test_golden_state_keys():
    resources = _load_device(_NAME)
    _, bound = _bind(resources)
    assert sorted(flatten(bound, resources)) == json.loads(GOLDEN.read_text())["state_keys"]
