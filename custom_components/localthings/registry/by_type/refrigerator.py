"""Refrigerator device registry."""

from ..capabilities import av, common, dishwasher, fridge, ignored, laundry, water_purifier
from ..capability import Capability
from ._base import DeviceRegistry, _build, unpolled

# The Family Hub screen's own resources (issue #823's 25K_REF_LCD_FHUB10.0),
# none of them refrigeration state.
_FAMILY_HUB_SCREEN = (
    # Display accessibility (voice guide, grayscale, color inversion, font
    # size) in the nested {value, supportedValues} shape the washer panel
    # reports too, with no write contract seen on either.
    Capability(href="/accessibility/vs/0"),
    # The photo frame's content list: file ids, MIME types and expiry
    # times of the images the screen shows.
    Capability(href="/udo/contents/provider/vs/0"),
    # Speaker volume (26K_REF_LCD_FHUB11.0, #960 and #961),
    # a bare level with no range.
    Capability(href="/audio/vs/0"),
    # Whether the family memo board is supported, and over which transport.
    Capability(href="/contents/familypost/vs/0"),
    # A single "changed" flag for the AI food list.
    Capability(href="/foodlist/ai/vs/0"),
)

# Per-href /oic/res resources read on a Family Hub (25K_REF_LCD_FHUB10.0,
# issues #1092 and #1137), beyond av.TIZEN_PLUMBING. Wrapped in unpolled() so
# flat discovery covers them once without re-reading them on every sweep.
_FAMILY_HUB_PER_HREF = (
    # Wi-Fi only on fridges, so skip av.NETWORK's ethernet/wifi sensor.
    Capability(href="/WiFiConfResURI"),
    # Never read live (registry/flat.py skips the raw ZIP); bound for captures.
    Capability(href="/devicelog/file"),
    # Remote-management PIN, state, Wi-Fi RSSI, screen-capture metadata
    # (540x960 capture status and touch list; identical awake and off, #1092),
    # and empty event/micom hooks.
    Capability(href="/mot/setting/vs/0"),
    Capability(href="/rm/eventupdate/vs/0"),
    Capability(href="/rm/micomdata/vs/0"),
    Capability(href="/rm/screen/vs/0"),
    Capability(href="/rm/state/vs/0"),
    Capability(href="/rm/wifi/vs/0"),
    # Static renderer capabilities (image/video MIME types and http/https
    # transports, no state, #1092), encrypted HASS state with an empty command
    # hook, and idle noise-diagnosis service.
    Capability(href="/contents/renderer/vs/0"),
    Capability(href="/hass/command/vs/0"),
    Capability(href="/hass/state/vs/0"),
    Capability(href="/noise/diagnosis/vs/0"),
)

# The ARF-WW-M64-25-COMMON board (issue #1220).
_ARF_M64_IGNORED = (
    # Opaque voice-pack ids, as on the washers (_laundry.AWM_M64_IGNORED).
    Capability(href="/settings/sound/voice/vs/0"),
    # A STUN server and media directions, not state.
    Capability(href="/webrtc/vs/0"),
)

# An air conditioner's resources that an RB38C674CSA's TP1X_REF_21K firmware
# also serves (issue #975), every one at its idle default: humidity 0, wind,
# air purification, auto clean and dust/odor sensors reading 0.
_AC_TEMPLATE = tuple(
    Capability(href=href)
    for href in (
        "/humidity/0",
        "/humidity/vs/0",
        "/mode/convenient/vs/0",
        "/option/airpurify/vs/0",
        "/option/autoclean/vs/0",
        "/personality/presence/vs/0",
        "/sensors/vs/0",
        "/temperature/control/vs/0",
        "/wind/direction/vs/0",
        "/wind/strength/vs/0",
    )
)

# The same firmware's oven template (issue #1014): an idle cook state with a
# zero recipe and zero times, and a "connected" flag, on a fridge with no oven.
_OVEN_TEMPLATE = (
    Capability(href="/connected/vs/0"),
    Capability(href="/operational/state/vs/0"),
    Capability(href="/oven/vs/0"),
)

REGISTRY = DeviceRegistry(
    name="refrigerator",
    calibrates_power=True,
    capabilities=_build(
        [
            *ignored.IGNORED,
            *_FAMILY_HUB_SCREEN,
            *_ARF_M64_IGNORED,
            *unpolled(av.TIZEN_PLUMBING, _FAMILY_HUB_PER_HREF),
            *_AC_TEMPLATE,
            *_OVEN_TEMPLATE,
            # A kimchi fridge's list of racks it can scan barcodes into
            # (issue #1008), static and with no scan state.
            Capability(href="/barcode/kimchi/vs/0"),
            # A misspelled copy of common.SELF_CHECK's resource, whose own href
            # field reads "/selfcheck/vs/0" (issue #1324).
            Capability(href="/selfcheheck/vs"),
            *common.UNIVERSAL,
            *common.POWER,
            fridge.STATUS_LOCK,
            fridge.DOOR_ALERT,
            # Issue #495's AILITE_REF_25K: same voice/fixedTone/mute sound
            # mode, alarmInMute output and min/max/resolution volume shapes
            # the water purifier reports -- each reads its own live
            # supported list/range, so it's reused rather than copied.
            water_purifier.SOUND_MODE,
            water_purifier.SOUND_OUTPUT,
            water_purifier.SOUND_VOLUME,
            laundry.SOUND_TONE,
            common.WATER_FILTER,
            fridge.AIR_FILTER,
            fridge.DEODOR_FILTER,
            fridge.AUTO_DOOR_TIMER,
            fridge.WINECELLAR_PANTRY_ZONE,
            fridge.WINECELLAR_INFO,
            dishwasher.DIAGNOSIS,
            fridge.ICEMAKER_NIGHTTIME,
            fridge.DEFROST_PREDICTION,
            fridge.FLEX_ZONE,
            fridge.REFRIGERATION,
            fridge.AUTOFILL,
            fridge.WELCOME_LIGHTING,
            fridge.CABINET_LIGHT,
            fridge.CABINET_LIGHT_ENHANCED,
            fridge.SABBATH,
            fridge.BEVERAGE_ZONE,
            fridge.PANTRY_ZONE,
            fridge.DEFROST_DELAY,
            fridge.DEFROST_DELAY_NATIVE_DUPLICATE,
            fridge.DEFROST_BLOCK_STATUS,
            fridge.DEFINITE_TEMPERATURE_COOLER,
            fridge.DEFINITE_TEMPERATURE_FREEZER,
            fridge.DOORS_FALLBACK,
            fridge.TEMPERATURES_FALLBACK,
            fridge.ICEMAKER_STATUS_FALLBACK,
            fridge.ICEMAKER_STATUS_NATIVE_DUPLICATE,
            fridge.REFRIGERATION_FALLBACK,
        ]
    ),
    pattern_capabilities=[
        fridge.TEMP_CURRENT_GENERIC,
        fridge.TEMP_SETPOINT,
        fridge.ICEMAKER_GENERIC,
        fridge.DOOR_GENERIC,
        fridge.KIMCHI_ZONE,
        fridge.KIMCHI_DOOR_GENERIC,
        fridge.AUTO_DOOR_VARIANT,
    ],
)
