"""Unit tests for the smart-plug capabilities (oic.d.smartplug; Samsung/
Leedarson 7A-PL-W-A1, mnmn 0AJD, issue #1300).

The golden regression covers read values via the fixture; these cover the
switch write payload and the meter value transforms, which it does not.
"""

from custom_components.localthings.registry.by_type import for_device_by_oic_type
from custom_components.localthings.registry.capabilities import smart_plug


def _entity(cap, key):
    return next(d for d in cap.entities if d.key == key)


def test_routes_by_oic_type_to_the_three_capabilities():
    reg = for_device_by_oic_type(("oic.d.smartplug", "oic.wk.d"))
    assert reg is not None
    assert reg.name == "smart_plug"
    assert set(reg.capabilities) >= {
        "/capability/switch/main/0",
        "/capability/powerMeter/main/0",
        "/capability/energyMeter/main/0",
    }


def test_switch_reads_and_writes_the_power_field():
    sw = _entity(smart_plug.SWITCH, "power_switch")
    assert sw.value_fn("on") is True
    assert sw.value_fn("off") is False
    assert sw.write_fn("On", {}) == (["capability", "switch", "main", "0"], {"power": "on"})
    assert sw.write_fn("Off", {}) == (["capability", "switch", "main", "0"], {"power": "off"})


def test_power_meter_clamps_negative_to_zero():
    pw = _entity(smart_plug.POWER_METER, "power_watts")
    assert pw.value_fn(94) == 94.0
    assert pw.value_fn(0) == 0.0
    assert pw.value_fn(-5) == 0.0
    assert pw.device_class == "power"
    assert pw.state_class == "measurement"
    assert pw.unit == "W"


def test_energy_meter_is_kwh_total_increasing():
    en = _entity(smart_plug.ENERGY_METER, "energy_kwh")
    # Reported in kWh already (unlike the DA appliances' Wh counters): no /1000.
    assert en.value_fn(0.0) == 0.0
    assert en.value_fn(1.234567) == 1.235
    # A negative reading reads as unknown, so a total_increasing sensor never
    # books a spurious meter reset.
    assert en.value_fn(-1) is None
    assert en.device_class == "energy"
    assert en.state_class == "total_increasing"
    assert en.unit == "kWh"
