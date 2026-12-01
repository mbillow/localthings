"""EHS (Eco Heating System) air-to-water heat pump device registry
(Samsung TP1X_DA_AC_EHS-class).

Shares the DA_AC_ board prefix with the room-AC family in
airconditioner.py, but its /mode/*/vs/0 and /temperatures/*/vs/0 resources
are its own shape (two independent loops: zone1 space heating/cooling and
dhw domestic hot water), not airconditioner.py's HREF_MODE/HREF_TEMP* OCF
pattern -- so nothing from that module is reused here except MUTE_ONCE,
whose /option/muteonce/vs/0 field shape (`muteonce`) is identical on this
family's dump.
"""

from ..capabilities import airconditioner, common, ehs, ehs_cycle, ehs_fsv, ignored
from ._base import DeviceRegistry, _build

REGISTRY = DeviceRegistry(
    name="ehs",
    capabilities=_build(
        [
            *ignored.IGNORED,
            *[c for c in common.UNIVERSAL if c is not common.ENERGY_METER],
            ehs.ENERGY_METER,
            airconditioner.MUTE_ONCE,
            ehs.ZONE_POWER,
            ehs.ZONE_MODE,
            ehs.ZONE_TEMPERATURE,
            ehs.ZONE2_TEMPERATURE,
            ehs.ZONE2_POWER,
            ehs.DHW,
            *ehs.DHW_CONSUMED,
            ehs.AWAY_MODE,
            ehs.OUTDOOR_TEMPERATURE,
            ehs.HEAT_GENERATED,
            ehs.CONTROLLER_STATUS,
            ehs_cycle.EHS_CYCLE,
            ehs.EHS_OVERVIEW,
            ehs_fsv.EHS_FSV,
            *ehs.COVERAGE,
        ]
    ),
)
