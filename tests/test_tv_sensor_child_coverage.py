"""Issue #987: an S95H TV nests a copy of its sound detection resource under a
per-unit UUID, which is covered without an entity."""

from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover

_TV = ("oic.wk.d", "oic.d.tv")
_PREFIX = "/00000000-0000-4000-8000-000000000000"
_SOUND = {
    "rt": ["x.com.samsung.vd.soundDetection"],
    "if": ["oic.if.s", "oic.if.baseline"],
    "x.com.samsung.vd.soundDetectionState": True,
    "x.com.samsung.vd.soundDetected": "noSound",
    "x.com.samsung.vd.supportedSoundTypes": ["noSound", "dogBarking"],
}


def test_a_nested_sound_detection_copy_binds_without_entities():
    resources = {
        "/sec/tv/switch/binary": {"rt": ["oic.r.switch.binary"], "value": True},
        "/sound/detection/vs/0": _SOUND,
        f"{_PREFIX}/sound/detection/vs/0": _SOUND,
        f"{_PREFIX}/sec/sensor/parent/category": {
            "rt": ["x.com.samsung.vd.sensor.parent.category"],
            "category": "tv",
        },
    }
    reg = resolve(resources, device_types=_TV)
    assert reg is not None and reg.name == "tv"
    unbound: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []
    assert not any("sound/detection" in b.href for b in bound)
