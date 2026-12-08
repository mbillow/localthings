"""Issue #1014: a TP1X_REF_21K fridge also serves an oven's idle resources,
which are covered without entities."""

import json

from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

# Trimmed from the diagnostics in #1014.
_OVEN_TEMPLATE = {
    "/connected/vs/0": {
        "rt": ["x.com.samsung.da.connected"],
        "x.com.samsung.da.connected": "On",
    },
    "/operational/state/vs/0": {
        "rt": ["x.com.samsung.da.operation"],
        "x.com.samsung.da.state": "Ready",
        "x.com.samsung.da.operationTime": "00:00:00",
        "x.com.samsung.da.remainingTime": "00:00:00",
        "x.com.samsung.da.progressPercentage": "0",
    },
    # The fridge's own /mode/vs/0 carries an NV7000BS oven's options and
    # modeSpec too.
    "/mode/vs/0": {
        "x.com.samsung.da.supportedModes": [
            "HOMECARE_WIZARD_V2",
            "ENERGY_REPORT_MODEL",
            "18K_REF_OUTDOOR_CONTROL_V2",
        ],
        "x.com.samsung.da.modes": ["RVACATION_OFF", "FCONVERT_FREEZER"],
        "x.com.samsung.da.options": ["DeviceType_NV7000BS/ET6", "UpperLamp_Off"],
        "x.com.samsung.da.defaultMode": "Convection",
        "x.com.samsung.da.modeSpec": json.dumps(
            [
                {"mode": mode}
                for mode in (
                    "Autocook",
                    "Convection",
                    "TopHeatPluseConvection",
                    "Conventional",
                    "LargeGrill",
                    "SmallGrill",
                    "BottomHeatPluseConvection",
                    "PlateWarm",
                    "KeepWarm",
                    "Bottom",
                    "EcoConvection",
                    "FanGrill",
                    "Defrost",
                    "SteamClean",
                )
            ]
        ),
    },
    "/oven/vs/0": {
        "rt": ["x.com.samsung.da.oven"],
        "x.com.samsung.da.state": "Ready",
        "x.com.samsung.da.recipe": "00000000000000",
    },
}

# /mode/vs/0 is the fridge's own resource, bound as usual.
_COVERED = {"/connected/vs/0", "/operational/state/vs/0", "/oven/vs/0"}


def test_oven_template_resources_bind_without_entities_on_a_refrigerator():
    resources = {**_load_device("refrigerator_tp1x_ref_21k_eu"), **_OVEN_TEMPLATE}
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.refrigerator"))
    assert reg is not None and reg.name == "refrigerator"
    unbound: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert not _COVERED & set(unbound)
    assert not any(b.href in _COVERED for b in bound)


def test_oven_template_does_not_route_the_fridge_to_an_oven():
    """Resource signatures run before /oic/d, so the oven-shaped /mode/vs/0
    and /oven/vs/0 must not match an oven signature on their own."""
    resources = {**_load_device("refrigerator_tp1x_ref_21k_eu"), **_OVEN_TEMPLATE}
    reg = resolve(resources)
    assert reg is not None and reg.name == "refrigerator"
