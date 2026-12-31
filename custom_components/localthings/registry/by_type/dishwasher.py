"""Dishwasher device registry."""

from ..capabilities import common, dishwasher, ignored, laundry, operational
from ._base import DeviceRegistry, _build, replacing

REGISTRY = DeviceRegistry(
    name="dishwasher",
    capabilities=_build(
        [
            *ignored.without(dishwasher.HREF_SUBMODE),
            # Dishwasher ALARMS adds rinse_aid_empty to the shared alarm_code.
            *replacing(common.UNIVERSAL, [dishwasher.ALARMS]),
            *common.POWER,
            common.WATER_METER,
            common.WATER_FILTER,
            operational.OPERATIONAL_STATE,
            dishwasher.CYCLE_OPTIONS,
            dishwasher.DISHWASHER_SETTINGS,
            dishwasher.DIAGNOSIS,
            dishwasher.OPERATION_ORIGIN,
            dishwasher.WATER_HARDNESS,
            laundry.JOB_BEGINNING_STATUS,
            laundry.DOOR_LED,
            # Volume_Off/Low/Med/High on the DW80H73WBI0U1 (#821).
            laundry.BUZZER_SOUND,
            laundry.SOUND_MODE,
            laundry.SOUND_VOLUME,
        ]
    ),
)
