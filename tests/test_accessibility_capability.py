"""Read-only accessibility settings shared by fridges and laundry."""

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities import common
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import BinarySensorDesc
from tests.conftest import _load_device


def _desc(key):
    return next(e for e in common.ACCESSIBILITY.entities if e.key == key)


def test_accessibility_capability_is_cold_and_disabled_by_default():
    assert common.ACCESSIBILITY.poll_tier == "cold"
    for key in ("voice_guide", "grayscale_display", "color_inversion"):
        desc = _desc(key)
        assert isinstance(desc, BinarySensorDesc)
        assert desc.enabled_default is False


def test_accessibility_values_are_tri_state():
    voice = _desc("voice_guide")
    assert voice.value_fn({"value": "on", "supportedValues": ["on", "off"]}) is True
    assert voice.value_fn({"value": "off", "supportedValues": ["on", "off"]}) is False
    assert voice.value_fn({"value": "unknown", "supportedValues": ["on", "off"]}) is None
    assert voice.value_fn("on") is None
    assert voice.value_fn({}) is None


def test_accessibility_is_shared_by_refrigerator_and_laundry():
    for fixture in (
        "refrigerator_25k_ref_lcd_fhub",
        "washer_wf90f53adsa5",
        "dryer_dv90f53aesac",
    ):
        resources = _load_device(fixture)
        registry = resolve(resources)
        assert registry is not None
        bound = discover(resources, registry.capabilities, registry.pattern_capabilities)
        state = flatten(bound, resources)
        assert state["voice_guide"] is False
        assert state["grayscale_display"] is False
        assert state["color_inversion"] is False
