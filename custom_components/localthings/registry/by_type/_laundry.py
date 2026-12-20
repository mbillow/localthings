"""Capability groups the washer and dryer registries share on AWM-M64 boards."""

from ..capabilities import air_purifier, laundry, water_purifier
from ..capability import Capability

# Sound settings on the AWM-M64 washer-dryer (#784) and dryers (DV90F53AESAC,
# DV90F09F4SU3). Volume reports its own min/max/resolution (resolution 1;
# laundry.SOUND_VOLUME hardcodes the dishwasher's 5) and output reports
# deviceType+alarmInMute, so those reuse the families with matching shapes.
AWM_M64_SOUND = (
    laundry.SOUND_TONE,
    air_purifier.SOUND_VOLUME,
    water_purifier.SOUND_OUTPUT,
)

AWM_M64_IGNORED = (
    # supportedVoices are opaque voice-pack IDs ("102"/"103"); same reasoning
    # as airconditioner.py's ignore of this href.
    Capability(href="/settings/sound/voice/vs/0"),
    # Panel display accessibility (voice guide, grayscale, high contrast,
    # font size) in a nested {value, supportedValues} shape with no write
    # contract seen on any board yet.
    Capability(href="/accessibility/vs/0"),
    # Reports no fields on the AWM-EU-M64-24-WD80 washer (#952), so no
    # sibling ids to follow; registry/subdevices.py reads it where it lists some.
    Capability(href="/subdevices/vs/0"),
    # The other half's pointer back to this one (masterdeviceId) on a One Body
    # washer-dryer (AWM-KR-M64-25-ONEB, #1152): the pairing, already known from
    # /subdevices/vs/0, not state.
    Capability(href="/subdevice/vs/0"),
)

# Remote-management plumbing on a DA_WM_TP2_20_COMMON washer (#1165), the
# same hrefs a Family Hub serves (by_type/refrigerator.py): an empty micom
# hook, the remote-management state with its PIN, and the Wi-Fi RSSI.
REMOTE_MANAGEMENT_IGNORED = (
    Capability(href="/rm/micomdata/vs/0"),
    Capability(href="/rm/state/vs/0"),
    Capability(href="/rm/wifi/vs/0"),
)
