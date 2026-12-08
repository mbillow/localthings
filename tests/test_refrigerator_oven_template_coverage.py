"""Issue #1014: a TP1X_REF_21K fridge also serves an oven's idle resources,
which are covered without entities."""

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
    "/oven/vs/0": {
        "rt": ["x.com.samsung.da.oven"],
        "x.com.samsung.da.state": "Ready",
        "x.com.samsung.da.recipe": "00000000000000",
    },
}


def test_oven_template_resources_bind_without_entities_on_a_refrigerator():
    resources = {**_load_device("refrigerator_tp1x_ref_21k_eu"), **_OVEN_TEMPLATE}
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.refrigerator"))
    assert reg is not None and reg.name == "refrigerator"
    unbound: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert not set(_OVEN_TEMPLATE) & set(unbound)
    assert not any(b.href in _OVEN_TEMPLATE for b in bound)
