"""TP1X_DA-AC-AIR-01031 deodorizing and dust-collector filters and UV
sterilizer (#927), the reporter's reps added to the TP1X purifier capture."""

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

ADDED = {
    "/filter/deodorfilter/vs/0": {
        "x.com.samsung.da.filterUsage": "12",
        "x.com.samsung.da.filterUsageResolution": "1",
        "x.com.samsung.da.filterCapacity": "1440",
        "x.com.samsung.da.filterCapacityUnit": "Hour",
        "x.com.samsung.da.filterStatus": "normal",
        "x.com.samsung.da.filterResetType": ["uvRegeneratable"],
    },
    "/filter/dustcollectorfilter/vs/0": {
        "x.com.samsung.da.filterUsage": "0",
        "x.com.samsung.da.filterUsageResolution": "1",
        "x.com.samsung.da.filterCapacity": "1440",
        "x.com.samsung.da.filterCapacityUnit": "Hour",
        "x.com.samsung.da.filterStatus": "Wash",
        "x.com.samsung.da.filterResetType": ["washable"],
    },
    "/uv/setting/vs/0": {"mode": "TypeB", "supportedModes": ["TypeA", "TypeB", "TypeC"]},
    "/uv/sterilization/vs/0": {"operation": "On"},
}


def _bound():
    resources = {**_load_device("air_purifier_tp1x_da_ac_air"), **ADDED}
    reg = resolve(resources)
    assert reg is not None and reg.name == "air_purifier"
    gaps = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
    return bound, resources, gaps


def test_the_filter_and_uv_resources_bind():
    _, _, gaps = _bound()
    assert not set(ADDED) & set(gaps)


def test_each_filter_reads_its_own_usage_and_status():
    bound, resources, _gaps = _bound()
    state = flatten(bound, resources)
    assert state["deodorization_filter_usage"] == 12
    assert state["deodorization_filter_status"] == "normal"
    assert state["dust_collector_filter_usage"] == 0
    assert state["dust_collector_filter_status"] == "wash"
    assert state["uv_sterilization_type"] == "TypeB"
    assert state["uv_sterilization"] is True


def test_no_reset_button_for_self_regenerating_or_washable_filters():
    bound, _resources, _gaps = _bound()
    keys = {b.desc.key for b in bound}
    assert "deodorization_filter_reset" not in keys
    assert "dust_collector_filter_reset" not in keys
