"""Issue #1147: the climate setpoint bounds offer both the OCF range and the
vendor resource's minimum/maximum, since a unit can take values from
either."""

from __future__ import annotations

import pytest

from custom_components.localthings.climate import LocalThingsClimate


def _range(ocf: dict, vendor: dict):
    entity = object.__new__(LocalThingsClimate)
    entity._rep = lambda href: ocf  # ty: ignore[invalid-assignment]
    entity._capability_rep = lambda href: {}  # ty: ignore[invalid-assignment]
    entity._temps_vs = lambda: vendor  # ty: ignore[invalid-assignment]
    entity._capability_temps_vs = dict  # ty: ignore[invalid-assignment]
    return entity._range()


_NEOFORTE_VENDOR = {
    "x.com.samsung.da.desired": 55,
    "x.com.samsung.da.minimum": 46,
    "x.com.samsung.da.maximum": 86,
    "x.com.samsung.da.unit": "Fahrenheit",
}


def test_a_wider_vendor_range_lowers_the_floor():
    """The SAC_NEOFORTE's OCF range is the cooling one; its units take 50."""
    ocf = {"temperature": 55, "units": "F", "range": [60, 86]}
    assert _range(ocf, _NEOFORTE_VENDOR) == [46, 86]


@pytest.mark.parametrize(
    "vendor_min",
    ["18", 18.0],
)
def test_a_narrower_vendor_range_keeps_the_ocf_one(vendor_min):
    """A WindFree reports [16, 30] on OCF and 18-30 on the vendor resource."""
    vendor = {
        "x.com.samsung.da.desired": "24",
        "x.com.samsung.da.minimum": vendor_min,
        "x.com.samsung.da.maximum": "30",
        "x.com.samsung.da.unit": "Celsius",
    }
    assert _range({"units": "C", "range": [16.0, 30.0]}, vendor) == [16.0, 30.0]


def test_ranges_in_different_units_are_not_mixed():
    ocf = {"units": "C", "range": [16.0, 30.0]}
    assert _range(ocf, _NEOFORTE_VENDOR) == [16.0, 30.0]


def test_the_vendor_range_alone_still_answers():
    assert _range({}, _NEOFORTE_VENDOR) == [46, 86]
