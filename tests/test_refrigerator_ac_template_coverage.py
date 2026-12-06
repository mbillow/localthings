"""Issue #975: an RB38C674CSA (TP1X_REF_21K) also serves an air conditioner's
idle resources, which are covered without entities."""

from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

# Trimmed from the diagnostics in #975.
_AC_TEMPLATE = {
    "/humidity/0": {"humidity": 0},
    "/humidity/vs/0": {
        "x.com.samsung.da.humidity": "0",
        "x.com.samsung.da.fivepercentHumidity": "31",
    },
    "/mode/convenient/vs/0": {
        "x.com.samsung.da.modes": "Off",
        "x.com.samsung.da.supportedModes": ["Off", "Sleep", "Quiet", "Smart", "Speed", "Nano"],
    },
    "/option/airpurify/vs/0": {
        "x.com.samsung.da.modes": "Off",
        "x.com.samsung.da.supportedModes": ["On", "Off"],
    },
    "/option/autoclean/vs/0": {
        "x.com.samsung.da.status": "Stop",
        "x.com.samsung.da.settingStatus": "Off",
        "x.com.samsung.da.progress": "0",
    },
    "/personality/presence/vs/0": {
        "x.com.samsung.da.items": [{"x.com.samsung.da.id": "", "x.com.samsung.da.value": ""}]
    },
    "/sensors/vs/0": {
        "x.com.samsung.da.items": [
            {
                "x.com.samsung.da.id": "1",
                "x.com.samsung.da.type": "Odor",
                "x.com.samsung.da.value": ["0"],
            }
        ]
    },
    "/temperature/control/vs/0": {"x.com.samsung.da.increment": "1"},
    "/wind/direction/vs/0": {
        "x.com.samsung.da.modes": "Fix",
        "x.com.samsung.da.supportedModes": ["Fix", "All", "Up_And_Low", "Left_And_Right"],
    },
    "/wind/strength/vs/0": {
        "x.com.samsung.da.modes": "1",
        "x.com.samsung.da.supportedModes": ["0", "1", "2", "3", "4"],
    },
}


def test_ac_template_resources_bind_without_entities_on_a_refrigerator():
    resources = {**_load_device("refrigerator_tp1x_ref_21k_eu"), **_AC_TEMPLATE}
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.refrigerator"))
    assert reg is not None and reg.name == "refrigerator"
    unbound: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert not set(_AC_TEMPLATE) & set(unbound)
    assert not any(b.href in _AC_TEMPLATE for b in bound)
