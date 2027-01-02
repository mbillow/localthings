"""Capabilities for Samsung/Leedarson direct-connect smart plugs
(``oic.d.smartplug``; model 7A-PL-W-A1, ``mnmn`` 0AJD, issue #1300).

Unlike the Samsung DA appliances, these outlets expose SmartThings-style
capability resources (``x.com.st.*``) at ``/capability/<name>/main/0``,
verified against a live 7A-PL-W-A1 dump::

  /capability/switch/main/0       -> x.com.st.powerswitch   (power: "on"|"off")
  /capability/powerMeter/main/0   -> x.com.st.powermeter    (power: W, int)
  /capability/energyMeter/main/0  -> x.com.st.energymeter   (energy: kWh, float)
"""

from ..capability import Capability
from ..entities import SensorDesc, SwitchDesc


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _power_w(v):
    # Clamp a transient negative reading to 0, as the DA power sensor does.
    n = _num(v)
    return 0.0 if (n is not None and n < 0) else n


def _energy_kwh(v):
    # Already reported in kWh (unlike the DA appliances' Wh counters), so no
    # /1000 scaling. A negative reading is treated as unknown so a
    # total_increasing sensor never books a spurious meter reset.
    n = _num(v)
    return round(n, 3) if (n is not None and n >= 0) else None


SWITCH = Capability(
    href="/capability/switch/main/0",
    poll_tier="hot",
    entities=(
        SwitchDesc(
            key="power_switch",
            field="power",
            value_fn=lambda v: v == "on",
            write_fn=lambda p, rep, href=None: (
                ["capability", "switch", "main", "0"],
                {"power": "on" if p == "On" else "off"},
            ),
        ),
    ),
)

POWER_METER = Capability(
    href="/capability/powerMeter/main/0",
    poll_tier="warm",
    entities=(
        SensorDesc(
            key="power_watts",
            field="power",
            device_class="power",
            state_class="measurement",
            unit="W",
            value_fn=_power_w,
        ),
    ),
)

ENERGY_METER = Capability(
    href="/capability/energyMeter/main/0",
    poll_tier="warm",
    entities=(
        SensorDesc(
            key="energy_kwh",
            field="energy",
            device_class="energy",
            state_class="total_increasing",
            unit="kWh",
            value_fn=_energy_kwh,
        ),
    ),
)
