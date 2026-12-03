"""Oven device registry."""

from ..capabilities import common, dishwasher, ignored, oven
from ..capabilities import range as range_caps
from ..capability import Capability
from ._base import DeviceRegistry, _build, read_only_when

# Bound with no entity: no control is confirmed for any of these.
_COVERAGE = (
    # The camera's streaming availability and onboarding state, with no
    # control to expose (LCD_A311D_OV_QMD_AU_22K, #957).
    Capability(href="/camera/streaming/vs/0"),
    # STUN server and the audio direction for that camera
    # (LCD_A311D_OV_PP_US_23K, #959).
    Capability(href="/webrtc/vs/0"),
    # Panel display accessibility, in the nested shape the washer and Family
    # Hub report; no write seen.
    Capability(href="/accessibility/vs/0"),
    # Sound settings. No write is confirmed on an oven, and OVEN_MODE's Sound
    # option switch may overlap them, so they bind no entity yet.
    *(
        Capability(href=f"/settings/sound/{name}/vs/0")
        for name in ("mode", "output", "tone", "voice", "volume")
    ),
)

REGISTRY = DeviceRegistry(
    name="oven",
    capabilities=_build(
        [
            part
            for cap in [
                *ignored.without("/configuration/vs/0"),
                *common.UNIVERSAL,
                *common.POWER,
                *_COVERAGE,
                oven.OVEN_CAVITY,
                oven.OVEN_SETPOINT,
                oven.OVEN_TEMP_CURRENT_OCF,
                oven.OVEN_TEMP_DESIRED_OCF,
                oven.OVEN_PROBE_CURRENT_OCF,
                oven.OVEN_PROBE_DESIRED_OCF,
                oven.OVEN_MODE,
                oven.OVEN_OPERATIONAL_STATE,
                oven.OVEN_DOOR,
                oven.OVEN_CONNECTED,
                oven.OVEN_SPEC,
                oven.OVEN_RECIPE_COOK,
                # issue #300: /diagnosis/vs/0 is the same diagnosisStart shape
                # dishwasher.py and airconditioner.py already reuse.
                dishwasher.DIAGNOSIS,
                # The range's clock write (#404), confirmed to set the clock on
                # an NV7B4445VAK wall oven.
                range_caps.RANGE_CLOCK_SYNC,
            ]
            # The combo's oven cavity (#674).
            for part in read_only_when(cap, oven.is_tp6x_ov_board)
        ]
    ),
)
