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

# Trimmed from the LCD_A311D_OV_PP_US_23K diagnostics in #959.
_CAMERA_AND_SETTINGS = {
    **_CAMERA,
    "/webrtc/vs/0": {
        "rt": ["x.com.samsung.da.webrtc"],
        "if": ["oic.if.a"],
        "stunUrl": "stun:stun.st-av.net",
        "supportedFeatures": {"bundle": "true", "order": "video/audio", "audio": "recvonly"},
    },
    "/accessibility/vs/0": {
        "rt": ["x.com.samsung.da.accessibility"],
        "if": ["oic.if.a"],
        "voiceguide": {"value": "off", "supportedValues": ["on", "off"]},
        "grayscale": {"value": "off", "supportedValues": ["on", "off"]},
        "colorinversion": {"value": "off", "supportedValues": ["on", "off"]},
    },
    "/settings/sound/mode/vs/0": {
        "rt": ["x.com.samsung.da.settings.sound.mode"],
        "if": ["oic.if.a"],
        "mode": "voice",
        "supportedModes": ["voice", "tone", "mute"],
    },
    "/settings/sound/output/vs/0": {
        "rt": ["x.com.samsung.da.settings.sound.output"],
        "if": ["oic.if.a"],
        "deviceType": "speaker",
        "alarmInMute": "true",
    },
    "/settings/sound/tone/vs/0": {
        "rt": ["x.com.samsung.da.settings.sound.tone"],
        "if": ["oic.if.a"],
        "tone": "1",
        "supportedTones": ["1", "2", "3"],
    },
    "/settings/sound/voice/vs/0": {
        "rt": ["x.com.samsung.da.settings.sound.voice"],
        "if": ["oic.if.a"],
        "voice": "102",
        "supportedVoices": ["102", "103"],
    },
    "/settings/sound/volume/vs/0": {
        "rt": ["x.com.samsung.da.settings.sound.volume"],
        "if": ["oic.if.a"],
        "level": "7",
        "minLevel": "0",
        "maxLevel": "15",
        "resolution": "1",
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


def test_the_webrtc_accessibility_and_sound_settings_are_covered():
    gaps, bound = _gaps(_CAMERA_AND_SETTINGS)
    assert not set(_CAMERA_AND_SETTINGS) & set(gaps)
    assert not any(b.href in _CAMERA_AND_SETTINGS for b in bound)
