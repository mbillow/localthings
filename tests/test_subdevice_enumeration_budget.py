"""Issue #1060: the subdevice enumeration budget grows with listed units."""

from custom_components.localthings.coordinator import LocalThingsCoordinator


def _budget(rep):
    return LocalThingsCoordinator._subdevice_enumeration_budget({"/subdevices/vs/0": rep})


def test_a_device_listing_no_units_keeps_the_base_budget():
    assert LocalThingsCoordinator._subdevice_enumeration_budget({}) == 15.0


def test_a_ten_unit_bridge_gets_time_for_every_seed():
    assert _budget({"x.com.samsung.da.subdeviceIdList": [f"id{n}" for n in range(10)]}) == 45.0


def test_items_count_when_the_id_list_is_unreadable():
    assert (
        _budget(
            {"x.com.samsung.da.subdeviceIdList": "REDACTED", "x.com.samsung.da.items": [{}] * 11}
        )
        == 49.5
    )


def test_the_budget_is_capped():
    assert _budget({"x.com.samsung.da.subdeviceIdList": [f"id{n}" for n in range(64)]}) == 90.0
