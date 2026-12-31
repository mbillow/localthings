"""Samsung TV registry (oic.d.tv, #755).

A Tizen board whose /sec/tv/* surface binds the media player, remote, channel,
apps and casting. by_type/monitor.py derives from it: a Smart Monitor is the
same board without a tuner.
"""

from ..capabilities import av, common, tv
from ..capability import Capability
from ._base import DeviceRegistry, _build, exclude_when, replacing, unpolled

TIZEN_BASE: list[Capability] = [
    *unpolled(av.IGNORED, tv.COVERAGE),
    exclude_when(av.NETWORK, tv.names_uplink),
    tv.NETWORK_INFO,
    tv.PICTURE_MODE,
    tv.AMBIENT_LIGHT,
    # PROBE_HREFS are read on every appliance (issue #301).
    common.FILE_LIST,
    common.FILE_TRANSFER,
]

REGISTRY = DeviceRegistry(
    name="tv",
    capabilities=_build(
        [
            *replacing([*TIZEN_BASE, *tv.MEDIA_SURFACE_COVERAGE], tv.TV_REPLACES),
            *tv.TV_ONLY,
            *unpolled(tv.TV_COVERAGE, av.MEDIA_RESOURCES),
        ]
    ),
    pattern_capabilities=[tv.APPDATA, *tv.SENSOR_CHILD],
    # As on the soundbar: OBSERVE has not been shown to leave the
    # SmartThings app's session alone.
    subscribe_tiers=(),
    write_settle_s=6.0,
    # In network standby the TV wakes every few minutes and answers most
    # reads; its power switch doesn't answer, or answers off (QE85QN95A).
    awake_href=tv.HREF_SWITCH,
    read_per_href_lock=True,
    unread_hrefs=tv.UNREAD_HREFS,
    empty_hrefs=tv.EMPTY_HREFS,
    pushed_hrefs=tv.PUSHED_HREFS,
)
