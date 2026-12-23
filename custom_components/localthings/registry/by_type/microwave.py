"""Microwave device registry (combi and plain microwaves, issues #66/#121).

Shares the oven board family's cavity/cook-cycle resource shape, so the
operational-state, door, cloud-connected, and quick-recipe-display
Capability objects are reused directly from oven.py rather than duplicated.
Cooking mode, setpoint, cavity power level, and lamp are genuinely
different for this family (different mode vocabulary, different setpoint
bounds, an extra powerLevel field, a differently-named lamp option) and are
defined fresh in capabilities/microwave.py -- see that module's docstring.

Some combi units (built-in over-the-range microwaves, issues #137/#142)
also carry the vent fan's `/hood/fanspeed/vs/0` resource, in the exact same
shape a standalone range hood reports it in -- reused directly from
range_hood.py rather than duplicated. Unlike a standalone hood, this dump
has no sibling `/power/0` or `/power/vs/0` resource; fan.py's
LocalThingsRangeHoodFan falls back to treating fan speed 0 as off in that
case (see its `_speed_zero_is_off` check).

A DAWIT 3.0 generation board (issue #433) answers none of the hrefs above
at all -- it carries its own `/oven/status/vs/0`/`/oven/spec/vs/0`/
`/oven/settings/status/vs/0` cavity resources (microwave.MICROWAVE_STATUS/
MICROWAVE_SPEC/MICROWAVE_SETTINGS) and its own `/hood/status/vs/0`/
`/hood/spec/vs/0` vent resources (range_hood.HOOD_STATUS/HOOD_SPEC), added
alongside the older hrefs above rather than replacing them -- discovery
binds whichever generation's hrefs a given device actually reports.

`/configuration/vs/0` gets the range's clock-sync button (issue #496,
NQ7000B): the write contract is the one verified on a TP1X_DA-KS range
(issue #404), and the TP6X_OV combo's 8888 bridge takes it too (#674).
"""

import dataclasses

from ..capabilities import common, dishwasher, ignored, microwave, oven, range_hood
from ..capabilities import range as range_caps
from ..entities import FanDesc
from ._base import DeviceRegistry, _build, exclude_when, read_only_when

# TP2X_DA-KS-MICROWAVE-01031 reads a fan speed write back at once (#1040). A
# standalone hood is unmeasured, so it keeps the default window.
# Named, unlike the standalone hood's, whose fan is the device itself: under
# the microwave's own name it read as missing (#1228).
VENT_FAN = dataclasses.replace(
    range_hood.HOOD_FAN,
    entities=tuple(
        dataclasses.replace(desc, write_settle_s=6.0, translation_key="hood_fan")
        if isinstance(desc, FanDesc)
        else desc
        for desc in range_hood.HOOD_FAN.entities
    ),
)

REGISTRY = DeviceRegistry(
    name="microwave",
    capabilities=_build(
        [
            # The combo's blank middle slot (#674) types as nothing, so it
            # falls back to the master's registry, this one.
            exclude_when(part, oven.is_empty_legacy_oven_slot)
            for cap in [
                *ignored.without("/configuration/vs/0"),
                *common.UNIVERSAL,
                *common.POWER,
                microwave.MICROWAVE_CAVITY,
                microwave.MICROWAVE_SETPOINT,
                microwave.MICROWAVE_TEMP_CURRENT_OCF_DUPLICATE,
                microwave.MICROWAVE_TEMP_DESIRED_OCF_DUPLICATE,
                microwave.MICROWAVE_MODE,
                oven.OVEN_OPERATIONAL_STATE,
                oven.OVEN_DOOR,
                oven.OVEN_CONNECTED,
                oven.OVEN_RECIPE_COOK,
                VENT_FAN,
                microwave.MICROWAVE_STATUS,
                microwave.MICROWAVE_SPEC,
                microwave.MICROWAVE_SETTINGS,
                range_hood.HOOD_STATUS,
                range_hood.HOOD_SPEC,
                # The same diagnosisStart shape the oven registry binds (#300),
                # reported by the NW9300MD wall combo's microwave cavity (#525).
                dishwasher.DIAGNOSIS,
            ]
            for part in read_only_when(cap, oven.is_tp6x_ov_board)
        ]
        # Not gated: the NQ70M6650DS's panel took the clock (#674).
        + [range_caps.RANGE_CLOCK_SYNC]
    ),
)
