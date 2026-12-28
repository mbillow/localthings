"""Water-purifier device registry (Samsung TP2X_WATERPURIFIER-class, issue #90)."""

from ..capabilities import common, cooktop, ignored, water_purifier
from ._base import DeviceRegistry, _build

REGISTRY = DeviceRegistry(
    name="water_purifier",
    capabilities=_build(
        [
            *ignored.IGNORED,
            *common.UNIVERSAL,
            common.WATER_FILTER,
            # Status only, as on the cooktop: a TP2X_WATERPURIFIER_20K accepts
            # diagnosisStart=Start (2.04) but reads back Ready at once with no
            # visible reaction, and the SmartThings app offers no diagnosis
            # for it, so there is no start button to expose.
            cooktop.DIAGNOSIS,
            water_purifier.DISPENSE,
            water_purifier.STATUS,
            water_purifier.FAVORITE_CAPACITY,
            water_purifier.FAVORITE_HOTWATER,
            water_purifier.COFFEE,
            water_purifier.LOCK,
            water_purifier.CUP_STATE,
            water_purifier.SOUND_MODE,
            water_purifier.SOUND_OUTPUT,
            water_purifier.SOUND_VOLUME,
            water_purifier.STATISTIC_POUR,
            *water_purifier.COVERAGE,
        ]
    ),
)
