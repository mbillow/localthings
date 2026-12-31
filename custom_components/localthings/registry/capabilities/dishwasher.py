"""Capabilities specific to dishwasher appliances (DW9000F-class).

Resources verified against the live device dump at 10.0.0.129.

The /course/vs/0 cycle select and its options-array machinery are shared with
washer and dryer in laundry.py; only the dishwasher-specific options (storm
wash, auto release dry) are read locally here.
"""

import dataclasses
import re

from ..batch import is_stub_rep
from ..capability import Capability
from ..entities import BinarySensorDesc, ButtonDesc, SelectDesc, SensorDesc, SwitchDesc
from . import common
from .common import active_alarm_codes, diagnosis_status
from .laundry import (
    bool_option_exists,
    bool_option_switch,
    bool_option_value,
    bool_option_write,
    cycle_select,
    drum_clean_cycles_remaining,
    hex_pairs,
    option_value,
    option_write,
)

# ---------------------------------------------------------------------------
# /dishwasher/vs/0 — cycle wash/dry settings
# ---------------------------------------------------------------------------


def _has(field):
    """Bound only where the board reports the field: the DW60BG750 (#538) has
    no heatedDry, and an absent field would otherwise show as a dead entity.
    A not-yet-fetched stub still binds, as elsewhere (issue #127)."""
    return lambda rep, resources: is_stub_rep(rep) or field in rep


def _offered(field, supported_field):
    """Bound only where the board also lists values for the field: a DW80B7070AP
    reports both boosters with no list, and refuses writes to either (#1317)."""
    return lambda rep, resources: (
        is_stub_rep(rep) or (field in rep and bool(rep.get(supported_field)))
    )


def _setting_write(field):
    return lambda p, rep, href=None: (["dishwasher", "vs", "0"], {field: p})


_HEATED_DRY = "x.com.samsung.da.heatedDry"
_OPTIONS = "x.com.samsung.da.options"


def _drying_and_storm_wash(resources):
    """The settings a write to another option resets (#1317). On a DW9000F any
    /dishwasher/vs/0 write turned Storm Wash off, and one without heatedDry
    turned drying off; a StormWashZone write turned drying off too. Sent
    together in one /device/0 write, all of them held (6 of 6).

    /dishwasher/vs/0 goes first, as measured, since a write there resets Storm
    Wash. A board without heatedDry is unmeasured and gets the plain write."""
    drying = (resources.get("/dishwasher/vs/0") or {}).get(_HEATED_DRY)
    if drying is None:
        return {}
    restated = {"/dishwasher/vs/0": {_HEATED_DRY: drying}}
    storm = option_value((resources.get("/course/vs/0") or {}).get(_OPTIONS), "StormWashZone")
    if storm is not None:
        restated["/course/vs/0"] = {_OPTIONS: option_write("StormWashZone", storm)}
    return restated


def _put_drying_and_storm_wash_back(href, settings):
    """For a board that refuses the combined write. On a DW80B7070AP every
    /dishwasher/vs/0 write flips Storm Wash and a Storm Wash write turns drying
    off, so drying goes out until the flips cancel out (25 of 25, #1317)."""
    drying = {_HEATED_DRY: settings["/dishwasher/vs/0"][_HEATED_DRY]}
    return [("/dishwasher/vs/0", drying)] * (1 if href == "/dishwasher/vs/0" else 2)


DISHWASHER_SETTINGS = Capability(
    href="/dishwasher/vs/0",
    entities=tuple(
        dataclasses.replace(
            desc,
            restate_fn=_drying_and_storm_wash,
            put_back_fn=_put_drying_and_storm_wash_back,
        )
        for desc in (
            # DW8000F-class boards report the same panel option as
            # sanitizingwash (supportedSanitizingWash: Off/On) instead of
            # sanitize; read and write whichever field the board reports.
            SwitchDesc(
                key="sanitize",
                field="x.com.samsung.da.sanitize",
                icon="mdi:bacteria",
                exists_fn=lambda rep, resources: (
                    is_stub_rep(rep)
                    or "x.com.samsung.da.sanitize" in rep
                    or "x.com.samsung.da.sanitizingwash" in rep
                ),
                rep_fn=lambda rep: (
                    rep.get("x.com.samsung.da.sanitizingwash", rep.get("x.com.samsung.da.sanitize"))
                    == "On"
                ),
                write_fn=lambda p, rep, href=None: (
                    ["dishwasher", "vs", "0"],
                    {
                        (
                            "x.com.samsung.da.sanitizingwash"
                            if "x.com.samsung.da.sanitizingwash" in rep
                            else "x.com.samsung.da.sanitize"
                        ): "On" if p == "On" else "Off"
                    },
                ),
            ),
            # Rinse Plus: supportedAddRinse is ["0", "1"] on the DW8000F.
            SwitchDesc(
                key="add_rinse",
                field="x.com.samsung.da.addRinse",
                translation_key="extra_rinse",
                icon="mdi:water-plus",
                exists_fn=_has("x.com.samsung.da.addRinse"),
                value_fn=lambda v: v == "1",
                write_fn=lambda p, rep, href=None: (
                    ["dishwasher", "vs", "0"],
                    {"x.com.samsung.da.addRinse": "1" if p == "On" else "0"},
                ),
            ),
            SwitchDesc(
                key="speed_booster",
                field="x.com.samsung.da.speedBooster",
                icon="mdi:fast-forward",
                exists_fn=_offered(
                    "x.com.samsung.da.speedBooster", "x.com.samsung.da.supportedSpeedBooster"
                ),
                value_fn=lambda v: v == "On",
                write_fn=lambda p, rep, href=None: (
                    ["dishwasher", "vs", "0"],
                    {"x.com.samsung.da.speedBooster": "On" if p == "On" else "Off"},
                ),
            ),
            # highTemperatureDry is the panel's Hi-Temp Wash button, not a dry option. Written both
            # ways on the DW80R9950 only; the DW5000C reports it too but is untested.
            SwitchDesc(
                key="hi_temp_wash",
                field="x.com.samsung.da.highTemperatureDry",
                icon="mdi:thermometer-high",
                exists_fn=_has("x.com.samsung.da.highTemperatureDry"),
                value_fn=lambda v: v == "On",
                write_fn=lambda p, rep, href=None: (
                    ["dishwasher", "vs", "0"],
                    {"x.com.samsung.da.highTemperatureDry": "On" if p == "On" else "Off"},
                ),
            ),
            # The panel's Zone Booster sets ON_OFF; OFF_ON and ON_ON written locally reverted within
            # a minute (DW80R9950).
            SwitchDesc(
                key="zone_booster",
                field="x.com.samsung.da.zoneBooster",
                icon="mdi:water-plus",
                exists_fn=_offered(
                    "x.com.samsung.da.zoneBooster", "x.com.samsung.da.supportedZoneBooster"
                ),
                value_fn=lambda v: v != "OFF_OFF",
                write_fn=lambda p, rep, href=None: (
                    ["dishwasher", "vs", "0"],
                    {"x.com.samsung.da.zoneBooster": "ON_OFF" if p == "On" else "OFF_OFF"},
                ),
            ),
            SelectDesc(
                key="heated_dry",
                field="x.com.samsung.da.heatedDry",
                icon="mdi:heat-wave",
                options_field="x.com.samsung.da.supportedHeatedDry",
                exists_fn=_has("x.com.samsung.da.heatedDry"),
                write_fn=_setting_write("x.com.samsung.da.heatedDry"),
            ),
            # How much rinse aid each rinse takes, 0 for none. On a DW90F89P0USRAA
            # the app lists seven doses and shows the fifth for a reading of 4;
            # writing 5 moved it to the sixth, with Smart Control off.
            SelectDesc(
                key="rinse_aid_dose",
                field="x.com.samsung.da.rinseLevel",
                icon="mdi:water-opacity",
                entity_category="config",
                options_field="x.com.samsung.da.supportedRinseLevel",
                exists_fn=_has("x.com.samsung.da.rinseLevel"),
                write_fn=_setting_write("x.com.samsung.da.rinseLevel"),
            ),
            # Which racks wash, as UPPER_LOWER: the DW60BG750 (#538) offers OFF_ON
            # and ON_ON. The reporter confirmed OFF_ON is the panel's lower-rack-only
            # zone wash.
            SelectDesc(
                key="wash_zone",
                field="x.com.samsung.da.selectedZone",
                icon="mdi:dishwasher",
                translation_key="wash_zone",
                options_field="x.com.samsung.da.supportedSelectedZone",
                exists_fn=_has("x.com.samsung.da.selectedZone"),
                write_fn=_setting_write("x.com.samsung.da.selectedZone"),
            ),
        )
    ),
)

# /course/vs/0 -- cycle selection (shared laundry.cycle_select) plus the
# dishwasher-only StormWashZone / AutoDoorRelease toggles riding in the same
# options array (shared laundry.bool_option_switch). Course display names
# live in translations under entity.select.dishwasher_cycle.
#
# '83'/'86' were transposed in that catalog until issue #226: the original
# fixture's own live editCourseList puts them back to back, exactly the
# kind of adjacent pair a manual screenshot transcription slips on. The
# reporter's live confirmation (selecting 'Normal' ran the physical Express
# 60 program and vice versa) settled it: '86' is Express 60, '83' is Normal.
#
# Drum Clean+ maintenance tracking reuses washer.py/dryer.py's (issues #9,
# #258) DrumCleanProposal_/WashingTimes_/DrumCleanLog_ tokens riding on this
# same options[] array -- a live dump confirmed the dishwasher reports the
# identical trio (WashingTimes_18/DrumCleanProposal_20, plus a '|'-joined
# DrumCleanLog_ history matching the dryer's multi-entry shape), so
# laundry.drum_clean_cycles_remaining applies unchanged.
#
# laundry.drum_clean_last_cleaned (DrumCleanLog_'s own newest entry) is
# deliberately NOT wired up here (issue #398): a live dishwasher dump
# showed it moving every 30-90s on its own, including well after a cycle
# had already finished -- unlike the washer/dryer reports this reader was
# built from (issues #9, #258), it never settles on a value worth showing.

# The consumer model in /information/vs/0's description
# (`DA_DW_TP1_21_COMMON_DW8700B/DD92-0008041_0001`). Course labels differ by
# model: #251's owner confirmed 8A as Normal, while the DW8700B
# (DW60BG850B00ET, #718) names it Eco in SmartThings, in English and Italian.
_CONSUMER_MODEL = re.compile(r"_([A-Z0-9]+)/DD\d")


def consumer_model(resources):
    info = resources.get("/information/vs/0") or {}
    match = _CONSUMER_MODEL.search(info.get("x.com.samsung.da.description") or "")
    return match.group(1) if match else None


_DOWNLOAD_SLOT = "DownloadCourseList"


def _download_cycles(resources):
    """The extra cycles the panel's Download Cycle can hold."""
    options = (resources.get("/course/vs/0") or {}).get(_OPTIONS)
    return hex_pairs(option_value(options, "CloudExtraCourse") or "")


def _download_cycle(rep):
    return option_value(rep.get(_OPTIONS), _DOWNLOAD_SLOT)


def _download_cycle_write(p, rep, href=None, resources=None):
    if p not in _download_cycles({"/course/vs/0": rep}):
        return None
    return ["course", "vs", "0"], {_OPTIONS: option_write(_DOWNLOAD_SLOT, p)}


# Which extra cycle the panel's Download Cycle runs. Written both ways on a
# DW60DG790I00U1, which kept every other option (#1382). It has no Storm Wash,
# whose own write to this resource turns drying off elsewhere (#1317), so the
# same settings go along here.
DOWNLOAD_CYCLE = SelectDesc(
    key="download_cycle",
    icon="mdi:download-circle-outline",
    entity_category="config",
    options=_download_cycles,
    exists_fn=lambda rep, resources: (
        _download_cycle(rep) is not None and bool(_download_cycles(resources))
    ),
    late_evidence=True,
    rep_fn=_download_cycle,
    write_fn=_download_cycle_write,
    restate_fn=_drying_and_storm_wash,
    put_back_fn=_put_drying_and_storm_wash_back,
)

CYCLE_OPTIONS = Capability(
    href="/course/vs/0",
    entities=(
        cycle_select(
            translation_key="dishwasher_cycle",
            icon="mdi:dishwasher",
            variant_fn=consumer_model,
        ),
        DOWNLOAD_CYCLE,
        dataclasses.replace(
            bool_option_switch("storm_wash", "mdi:weather-lightning-rainy", "StormWashZone"),
            # A DW60DG790I00U1 has no Storm Wash and no such token (#1382).
            exists_fn=lambda rep, resources: (
                is_stub_rep(rep) or bool_option_exists("StormWashZone")(rep, resources)
            ),
            restate_fn=_drying_and_storm_wash,
            put_back_fn=_put_drying_and_storm_wash_back,
        ),
        bool_option_switch(
            "auto_release_dry", "mdi:door-open", "AutoDoorRelease", gate_on_presence=True
        ),
        # Written both ways on the DW80R9950 only; the DW5000C and DW60BG750 report Sound_ too
        # but are untested.
        SwitchDesc(
            key="sound",
            icon="mdi:volume-high",
            entity_category="config",
            exists_fn=lambda rep, resources: (
                "/settings/sound/mode/vs/0" not in resources
                and bool_option_exists("Sound")(rep, resources)
            ),
            rep_fn=bool_option_value("Sound"),
            write_fn=bool_option_write("Sound"),
        ),
        SensorDesc(
            key="drum_clean_cycles_remaining",
            unit="cycles",
            icon="mdi:dishwasher-alert",
            state_class="measurement",
            exists_fn=lambda rep, resources: drum_clean_cycles_remaining(rep) is not None,
            rep_fn=drum_clean_cycles_remaining,
        ),
    ),
)

# ---------------------------------------------------------------------------
# Self-diagnostic trigger and last-operation-source sensor
# ---------------------------------------------------------------------------

DIAGNOSIS = Capability(
    href="/diagnosis/vs/0",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="diagnosis_status",
            field="x.com.samsung.da.diagnosisStart",
            icon="mdi:stethoscope",
            entity_category="diagnostic",
            device_class="enum",
            options=("ready", "pause"),
            value_fn=diagnosis_status,
        ),
        ButtonDesc(
            key="diagnosis_start",
            field="",
            payload="Start",
            icon="mdi:play-circle-outline",
            entity_category="diagnostic",
            write_fn=lambda p, rep, href=None: (
                ["diagnosis", "vs", "0"],
                {"x.com.samsung.da.diagnosisStart": p},
            ),
        ),
    ),
)

OPERATION_ORIGIN = Capability(
    href="/operation/origin/vs/0",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="operation_origin", field="origin", icon="mdi:remote", entity_category="diagnostic"
        ),
    ),
)


HREF_SUBMODE = "/wm/submode/vs/0"
_SUPPORTED_HARDNESS = "supportedWaterHardness"


def _has_water_softener(resources):
    return bool((resources.get(HREF_SUBMODE) or {}).get(_SUPPORTED_HARDNESS))


# The water softener's hardness setting, 0-5 where SmartThings shows H1-H6.
# Written both ways on a DW60DG790I00U1 (#1382). Boards without a softener
# report only a display temperature unit here.
WATER_HARDNESS = Capability(
    href=HREF_SUBMODE,
    poll_tier="cold",
    entities=(
        SelectDesc(
            key="water_hardness",
            field="setWaterHardness",
            icon="mdi:water-percent",
            entity_category="config",
            options_field=_SUPPORTED_HARDNESS,
            exists_fn=lambda rep, resources: (
                "setWaterHardness" in rep and _has_water_softener(resources)
            ),
            late_evidence=True,
            write_fn=lambda p, rep, href=None: (
                ["wm", "submode", "vs", "0"],
                {"setWaterHardness": p},
            ),
        ),
    ),
)


# /alarms/vs/0 -- the shared alarm_code sensor plus a rinse-aid-empty
# problem sensor. A DW8000F reports RinseA_Empty there when the rinse aid
# runs out (seen live alongside DoorA_Opened); the code is dishwasher-only,
# so it rides a dishwasher copy of common.ALARMS rather than the shared
# capability every family binds. No field gate, same reasoning as
# alarm_code itself: the items array only lists firing alarms, so there is
# no always-present marker to gate presence on.
ALARMS = dataclasses.replace(
    common.ALARMS,
    entities=(
        *common.ALARMS.entities,
        BinarySensorDesc(
            key="rinse_aid_empty",
            device_class="problem",
            icon="mdi:alert-circle-outline",
            rep_fn=lambda rep: (
                "RinseA_Empty" in active_alarm_codes(rep.get("x.com.samsung.da.items"))
            ),
        ),
        # Seen firing on a DW60DG790I00U1 (#1382). Only a machine with a water
        # softener has salt to run out of, and it lists its hardness settings.
        BinarySensorDesc(
            key="salt_empty",
            device_class="problem",
            icon="mdi:shaker-outline",
            exists_fn=lambda rep, resources: _has_water_softener(resources),
            late_evidence=True,
            rep_fn=lambda rep: (
                "SaltA_Empty" in active_alarm_codes(rep.get("x.com.samsung.da.items"))
            ),
        ),
    ),
)
