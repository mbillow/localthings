"""Issues #954 and #968: robot vacuum resources that bind no entity."""

from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

_DEVICE_TYPES = ("oic.wk.d", "oic.d.robotcleaner")


def _gaps_and_bound(extra):
    resources = {**_load_device("robot_vacuum_jetbot_combo"), **extra}
    reg = resolve(resources, device_types=_DEVICE_TYPES)
    assert reg is not None and reg.name == "robot_vacuum"
    gaps: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
    return gaps, bound


def test_the_smartthings_token_resource_is_covered():
    # The diagnostics redact the rep whole, so the fields here are a stand-in.
    extra = {"/smartthings/token/vs/0": {"if": ["oic.if.a"]}}
    gaps, bound = _gaps_and_bound(extra)
    assert not set(extra) & set(gaps)
    assert not any(b.href in extra for b in bound)


# From the POWERBOT_9500_19P diagnostics in #954; the PIN values are redacted.
_POWERBOT_9500 = {
    "/location/vs/0": {"rt": ["x.com.samsung.da.location"], "if": ["oic.if.a"]},
    "/map/areamove/vs/0": {
        "rt": ["x.com.samsung.da.areamove"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.mapId": "0",
        "x.com.samsung.da.supportedAreaName": ["Kitchen", "Hall"],
    },
    "/map/update/vs/0": {
        "rt": ["x.com.samsung.da.mapupdate"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.mapId": "0",
    },
    "/pet/report/vs/0": {
        "rt": ["x.com.samsung.da.petReport"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.isReportCompleted": "False",
    },
    "/rm/micomdata/vs/0": {
        "rt": ["x.com.samsung.da.rm.micomdata"],
        "if": ["oic.if.a"],
        "x.com.samsung.rm.micomdataLength": 0,
    },
    "/rm/pincode/vs/0": {
        "rt": ["x.com.samsung.da.rmpincode"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.pincode": "<REDACTED_KEY>",
    },
    "/rm/state/vs/0": {
        "rt": ["x.com.samsung.da.rm.state"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.rmState": "disable",
        "x.com.samsung.da.rmPincode": "<REDACTED_KEY>",
        "x.com.samsung.da.rmfileTransResult": 1,
    },
    "/speaker/level/vs/0": {
        "rt": ["x.com.samsung.da.speakerLevel"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.speakerLevel": "mute",
    },
    "/voicefeedback/vs/0": {
        "rt": ["x.com.samsung.da.voicefeedback"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.locale": "en_US_W",
        "x.com.samsung.da.supportedLocales": ["ko_KR_W", "en_US_W", "de_DE"],
    },
}


def test_the_powerbot_9500_plumbing_and_pin_resources_are_covered():
    gaps, bound = _gaps_and_bound(_POWERBOT_9500)
    assert not set(_POWERBOT_9500) & set(gaps)
    assert not any(b.href in _POWERBOT_9500 for b in bound)
