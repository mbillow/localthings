"""Issues #957 and #959: an oven with an AI camera reports its streaming resources."""

from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

_CAMERA = {
    "/camera/streaming/vs/0": {
        "rt": ["streaming"],
        "if": ["oic.if.a"],
        "isStreamingAvailable": True,
        "onBoardingAVP": "Cancel",
        "isOnBoardingAVP": "Registered",
    },
}


def _gaps(extra):
    resources = {**_load_device("oven_tp2x_ks_walloven"), **extra}
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.oven"))
    assert reg is not None and reg.name == "oven"
    gaps: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
    return gaps, bound


def test_the_camera_streaming_flags_are_covered():
    gaps, bound = _gaps(_CAMERA)
    assert not set(_CAMERA) & set(gaps)
    assert not any(b.href in _CAMERA for b in bound)
