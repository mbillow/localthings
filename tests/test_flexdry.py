"""The FlexDry's two sections, each its own appliance on the 8888 bridge."""

import pytest

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import dryer as dryer_registry
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import (
    BinarySensorDesc,
    ButtonDesc,
    SelectDesc,
    SensorDesc,
    SwitchDesc,
)
from tests.conftest import _load_device


@pytest.mark.parametrize("name", ["flexdry_drum", "flexdry_topload"])
def test_controls_are_limited_to_the_confirmed_ones(name):
    resources = _load_device(name)
    registry = resolve(resources)

    assert registry is not None and registry.name == "flexdry"
    assert registry is not dryer_registry.REGISTRY
    descriptions = [
        desc for caps in registry.capabilities.values() for cap in caps for desc in cap.entities
    ]
    assert all(
        isinstance(desc, (SensorDesc, BinarySensorDesc))
        or (
            isinstance(desc, SelectDesc)
            and desc.key in {"cycle", "dry_level", "dry_time", "dryer_temperature"}
        )
        or (isinstance(desc, SwitchDesc) and desc.key in {"wrinkle_prevent", "damp_alert"})
        or (isinstance(desc, ButtonDesc) and desc.key in {"start", "pause", "stop"})
        for desc in descriptions
    )
    for key in ("start", "pause", "stop"):
        button = next(
            desc for desc in descriptions if isinstance(desc, ButtonDesc) and desc.key == key
        )
        assert button.exists_fn is None

    if name == "flexdry_drum":
        temperature = next(
            desc
            for desc in descriptions
            if isinstance(desc, SelectDesc) and desc.key == "dryer_temperature"
        )
        course = resources["/course/vs/0"]
        course["x.com.samsung.da.options"] = ["Course_A4"]
        assert temperature.options(resources) == ["ExtraLow", "Low", "MediumLow", "Medium", "High"]
        course["x.com.samsung.da.options"] = ["Course_01"]
        assert temperature.options(resources) == ["Medium"]


def test_upper_section_binds_its_connection_flag():
    """#906: the upper section's /connected/vs/0 left the coverage repair open."""
    resources = _load_device("flexdry_topload")
    registry = resolve(resources)
    assert registry is not None and registry.name == "flexdry"
    unbound: list[str] = []
    bound = discover(
        resources, registry.capabilities, registry.pattern_capabilities, log=unbound.append
    )

    assert unbound == []
    assert flatten(bound, resources)["cloud_connected"] is True
