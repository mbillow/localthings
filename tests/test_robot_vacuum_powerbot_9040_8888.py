"""POWERbot 9040 robot vacuum over the 8888 bridge (#1209): the resources only
a robot has, and its writes as the bridge takes them."""

import pytest

from custom_components.localthings.legacy_http import table_for, to_resources, to_write
from custom_components.localthings.registry.capabilities import robot_vacuum as rv
from tests.conftest import _load_device

FIXTURE = "robot_vacuum_powerbot_9040_8888"
TABLE = table_for("Robot_Cleaner")
BATTERY = "/energy/battery/vs/0"
CHARGE = {"EnergyConsumption": {"batteryCharge": 100}}


def test_the_battery_reads_where_the_other_robots_keep_it():
    assert to_resources(CHARGE, TABLE) == {BATTERY: {"x.com.samsung.da.batteryCharge": 100}}


@pytest.mark.parametrize("device_type", ["Washer", "Refrigerator", None])
def test_only_a_robot_reads_its_battery_there(device_type):
    assert to_resources(CHARGE, table_for(device_type)) == {}


def test_a_type_with_its_own_resources_keeps_the_shared_ones():
    assert {r.wrapper for r in table_for(None)} < {r.wrapper for r in TABLE}


@pytest.mark.parametrize(
    ("group", "value"),
    [("Cleaning", "Auto"), ("Control", "Homing"), ("Turbo", "Silence"), ("Turbo", "On")],
)
def test_a_command_goes_out_as_one_mode_token(group, value):
    rep = _load_device(FIXTURE)[rv.HREF_MODE]
    write = rv._vacuum_write((group, value), rep)
    assert write is not None
    segs, body = write

    assert to_write([("/" + "/".join(segs), body)], TABLE) == {
        "Device": {"Mode": {"modes": [f"{group}_{value}"]}}
    }


def test_turbo_is_offered_when_only_turning_it_off_is_listed():
    rep = _load_device(FIXTURE)[rv.HREF_MODE]

    assert rv.fan_speed(rv.group_value(rep, rv.TURBO)) == "turbo"
    assert rv.fan_speed_list(rep) == ["normal", "quiet", "turbo"]
    assert rv.turbo_value("turbo", rep) == "On"
