"""Issue #1065: a 2-in-1 FAC's per-unit FilterProgress on /consumable/vs/0."""

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

_DEVICE_TYPES = ("oic.wk.d", "oic.d.airconditioner")


def _consumable(progress):
    return {
        "x.com.samsung.da.items": [
            {"x.com.samsung.da.state": progress, "x.com.samsung.da.name": "FilterProgress"}
        ]
    }


def test_filter_progress_binds_on_the_2in1_fac():
    resources = {
        **_load_device("airconditioner_fac_bora_2in1"),
        "/consumable/vs/0": _consumable("27"),
    }
    reg = resolve(resources, device_types=_DEVICE_TYPES)
    assert reg is not None and reg.name == "airconditioner"
    gaps: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
    assert "/consumable/vs/0" not in gaps
    assert flatten(bound, resources)["filter_progress"] == 27


def test_a_consumable_list_without_filter_progress_binds_no_sensor():
    resources = {
        **_load_device("airconditioner_fac_bora_2in1"),
        "/consumable/vs/0": {
            "x.com.samsung.da.items": [
                {"x.com.samsung.da.state": "5", "x.com.samsung.da.name": "Other"}
            ]
        },
    }
    reg = resolve(resources, device_types=_DEVICE_TYPES)
    assert reg is not None
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities)
    assert "filter_progress" not in flatten(bound, resources)
