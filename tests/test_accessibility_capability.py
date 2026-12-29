"""Read-only accessibility settings shared by fridges, laundry and ovens."""

from custom_components.localthings.registry.capabilities import common
from custom_components.localthings.registry.entities import BinarySensorDesc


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
