"""Capabilities specific to the dryer family (Samsung DA_WM_TP1/TP2-class).

Dryer-specific controls only. The shared laundry surface -- power/kids-lock/
remote-control fallback pairs, buzzer, energy meter, job-beginning-status, and
the /course/vs/0 cycle select -- lives in laundry.py.

  /washer/vs/0   -> DRYER_SETTINGS (dryLevel, dryTime, dryerType, wrinklePrevent)
  /course/vs/0   -> DRYER_COURSE (cycle select, damp alert, stay connect,
                    laundry-out reminder, wrinkle-prevent active; see below)
  /diagnosis/vs/0 -> DRYER_DIAGNOSIS
"""

from ..capability import Capability
from ..entities import BinarySensorDesc, ButtonDesc, SelectDesc, SensorDesc, SwitchDesc
from .common import ENABLE_DISABLE, diagnosis_status, option_value
from .dishwasher import consumer_model
from .laundry import (
    LAUNDRY_OUT_TIME,
    OPTION_KIND_DRY,
    OPTION_KIND_DRY_TIME,
    OPTION_KIND_WATER_TEMPERATURE,
    QUICK_DRIVE,
    bool_option_exists,
    bool_option_light,
    course_narrowed_options,
    cycle_select,
    drum_clean_cycles_remaining,
    drum_clean_last_cleaned,
    option_write,
    personal_course_labels,
)
from .operational import OPERATIONAL_STATE, with_delays_free_of_remote_control


def _wrinkle_write(p, rep, href=None):
    if p not in ("On", "Off"):
        return None
    return ["washer", "vs", "0"], {"x.com.samsung.da.wrinklePrevent": p}


def _setting_write(field):
    return lambda p, rep, href=None: (["washer", "vs", "0"], {field: p})


# dryLevel/dryTime were read-only sensors until issue #438; both carry the
# device's own supported-values list, so the options come from the board
# rather than a hardcoded tuple, and washer.WASHER_SETTINGS already writes
# dryLevel this way on combo units. Moving these from sensor to select
# changes their entity IDs (sensor.*_dry_level -> select.*_dry_level); the
# orphaned sensor rows are swept in __init__ on setup.
#
# The dryLevel write is confirmed, not just inferred from that sibling
# contract: exercised end to end on a DV5000T (DA_WM_TP2_20_COMMON) through
# Home Assistant (PR #407). That board reports isModelSettingWithoutSC true,
# so the write lands with Smart Control off -- see
# common.remote_control_required_for_write. dryTime's write is still the
# inferred one; issue #438 asks the reporter to exercise it.
DRYER_SETTINGS = Capability(
    href="/washer/vs/0",
    poll_tier="warm",
    entities=(
        # translation_key is dryer_dry_level, NOT washer.py's
        # washer_dry_level: that catalog is this same field's *other*
        # meaning on a combo, a duration in minutes ("30" -> "30 min"), and
        # reusing it would label a dryness dial in minutes. The
        # Damp/Less/Normal/More/Very vocabulary the TP1_21 boards report is
        # catalogued; the numeric None/1/2/3 that DV5000T (TP2_20) and
        # DV6800N (A51_20) report deliberately is not, so select._display
        # renders those digits raw rather than guessing a meaning for them.
        #
        # Options are narrowed to the selected course (issue #408's decode,
        # landed in #425). 0xD is the right nibble here: all five dumps
        # routing to this registry carry a 0xD group, and the WW6600R combo
        # -- whose dry dial is 0xB -- routes to the washer registry instead.
        SelectDesc(
            key="dry_level",
            field="x.com.samsung.da.dryLevel",
            icon="mdi:water-percent",
            entity_category="config",
            translation_key="dryer_dry_level",
            options=course_narrowed_options(
                OPTION_KIND_DRY,
                "x.com.samsung.da.dryLevel",
                "x.com.samsung.da.supportedDryLevel",
            ),
            write_fn=_setting_write("x.com.samsung.da.dryLevel"),
        ),
        # Narrowed on 0xE, which pairs with dry_level's 0xD rather than
        # duplicating it: on the DV6800N no course carries values for both,
        # so a dry-level course collapses this dropdown to its live value and
        # a timed course collapses dry_level's. The four boards reporting
        # supportedDryTime without a 0xE group decode to "no opinion" and
        # keep the full list.
        SelectDesc(
            key="dry_time",
            field="x.com.samsung.da.dryTime",
            icon="mdi:timer",
            entity_category="config",
            options=course_narrowed_options(
                OPTION_KIND_DRY_TIME,
                "x.com.samsung.da.dryTime",
                "x.com.samsung.da.supportedDryTime",
            ),
            exists_fn=lambda rep, resources: bool(rep.get("x.com.samsung.da.supportedDryTime")),
            write_fn=_setting_write("x.com.samsung.da.dryTime"),
        ),
        # A dryer reports its heat setting in the shared laundry field
        # waterTemperature (DVE50A8600 #79, DV45K6500EW #761); its course mask
        # narrows it on the same 0x8 nibble a washer uses.
        SelectDesc(
            key="drying_temperature",
            field="x.com.samsung.da.waterTemperature",
            icon="mdi:thermometer",
            entity_category="config",
            options=course_narrowed_options(
                OPTION_KIND_WATER_TEMPERATURE,
                "x.com.samsung.da.waterTemperature",
                "x.com.samsung.da.supportedWaterTemperature",
            ),
            exists_fn=lambda rep, resources: bool(
                rep.get("x.com.samsung.da.supportedWaterTemperature")
            ),
            write_fn=_setting_write("x.com.samsung.da.waterTemperature"),
        ),
        SensorDesc(
            key="dryer_type",
            field="x.com.samsung.da.dryerType",
            icon="mdi:tumble-dryer",
            device_class="enum",
            # 'Electricity' from the shipped fixtures (#366), 'Gas' from a
            # DV8900B (#464); an unrecognized value still passes through raw
            # via sensor.py's options property rather than breaking the entity.
            options=("electricity", "gas"),
            value_fn=lambda v: v.lower() if isinstance(v, str) else v,
        ),
        SwitchDesc(
            key="wrinkle_prevent",
            field="x.com.samsung.da.wrinklePrevent",
            icon="mdi:iron",
            value_fn=lambda v: v == "On",
            write_fn=_wrinkle_write,
        ),
    ),
)


# /course/vs/0 -- cycle selection, shared with washer/dishwasher via
# laundry.cycle_select. Course display names live in translations under
# entity.select.dryer_cycle (Table_03, DV5000-class). Codes '01' Normal and
# '06' Time dry were confirmed on a DVE50A8600V/A3 by selecting each cycle
# on the appliance and reading back the raw code (issue #80); '51' Eco
# Cotton, '53' AI Dry+, and '4e' Self Dry the same way on a DV90DG6845LHU5
# (issue #244); '42' Refresh, '44' Quick Dry and '47' Pet Care Dry named by
# a DVE54CG7150DA3 owner (issue #781). /st/dryercourse/vs/0 re-encodes the same selected course
# and is ignored (ignored.py), mirroring /st/washercourse/vs/0 for washers.
#
# dryer_cycle_table_00 is a separate, older course-code family reported by
# a DVE45R6300W/A3 (issue #357), confirmed the same way: the reporter
# selected each cycle on the appliance and read back the resulting raw
# code. It shares no codes with Table_03 above -- 'a5' Bedding here and
# '01' Normal are both table-scoped, so a Table_03 dryer never picks up a
# Table_00 label or vice versa (see laundry.cycle_select's table_href).
# A DV6800N -- same DA_WM_A51_20_COMMON board, also Table_00 -- confirmed
# 14 more courses the same way (issue #394); its /course/vs/0 supportedOptions
# only advertises a different subset of this same table (each model exposes
# whichever courses its hardware supports), not a conflicting code family --
# the one code both reporters confirmed, 'a5', means Bedding on both. Folded
# into the same catalog entry below rather than a new one. A DV10R8540GV/SA,
# also A51, added 12 more read off its panel (issue #1067).
# DV22N6850HX, also A51, adds eight more cycle codes (issue #464).
#
# Drum Clean+ maintenance tracking (issue #258) reuses washer.py's
# DrumCleanProposal_/WashingTimes_/DrumCleanLog_ tokens on this same
# options[] array -- see laundry.drum_clean_cycles_remaining/
# drum_clean_last_cleaned. No separate heat-exchanger-clean tracking was
# found on either dump #258 supplied, so if the app surfaces that reminder,
# it isn't computed from anything this integration can read locally.
# Damp Alert maps to MixedLoadBell; its Enable/Disable vocabulary requires a
# dedicated writer. The per-course bitmap is not confirmed enough to safely
# reject a write, so this control stays ungated.
def _enable_option_write(prefix):
    def write(p, rep, href=None):
        if p == "On":
            value = "Enable"
        elif p == "Off":
            value = "Disable"
        else:
            return None
        if not rep.get("x.com.samsung.da.options"):
            return None
        return ["course", "vs", "0"], {
            "x.com.samsung.da.options": option_write(prefix, value),
        }

    return write


def _enabled(value):
    """On for Enable, off for Disable, unknown when only a status is reported."""
    return None if value is None else value == "Enable"


def _enable_option_switch(key: str, icon: str, prefix: str) -> SwitchDesc:
    return SwitchDesc(
        key=key,
        icon=icon,
        entity_category="config",
        exists_fn=bool_option_exists(prefix),
        # Only the setting; see common._SHARED_PREFIX_SETTINGS.
        rep_fn=lambda rep: _enabled(
            option_value(rep.get("x.com.samsung.da.options"), prefix, ENABLE_DISABLE)
        ),
        write_fn=_enable_option_write(prefix),
    )


def _dryer_course_label(value, resources):
    """A personal course (F1-FA) under the name the dryer reports for it, as
    for a washer (issue #1362); any other code verbatim, so an unknown one
    doesn't fall into select._display's cosmetic camel-split ('3E' -> '3 E').
    """
    if not isinstance(value, str):
        return value
    return personal_course_labels(resources).get(value.upper()) or value


DRYER_COURSE = Capability(
    href="/course/vs/0",
    # Warm, not cold: same push reasoning as washer.WASHER_COURSE --
    # observe only subscribes hot/warm hrefs.
    poll_tier="warm",
    entities=(
        cycle_select(
            translation_key="dryer_cycle",
            icon="mdi:tumble-dryer",
            # AWM-M64 dryers (DV90F09F4SU2) report only AutoLinkCycle_<code>
            # on /st/dryercourse and put the course table on /st/washercourse.
            table_href=("/st/dryercourse/vs/0", "/st/washercourse/vs/0"),
            # DV8000CK (DV22DB8790BE) labels 0d Rack Dry / 48 Room Care+
            # were confirmed on that model only; other Table_03 dryers
            # (e.g. AWM-M64 combos without a rack) keep the shared catalog.
            variant_fn=consumer_model,
            display_fn=_dryer_course_label,
        ),
        # DVE53BB8900TA3 reports door/panel lamp changes and accepts this while off.
        bool_option_light("drum_light", "mdi:lightbulb", "DrumLight"),
        QUICK_DRIVE,
        _enable_option_switch("damp_alert", "mdi:bell-ring-outline", "MixedLoadBell"),
        # SeamlessControl keeps Smart Control on after a cycle. A TP6X_DRYER
        # DV80M8214AW held each write across a reload and readback (#889).
        # Both writes are unconfirmed on any other dryer, CoAP ones included,
        # which offer them from the same tokens.
        _enable_option_switch("stay_connect", "mdi:wifi-lock", "SeamlessControl"),
        LAUNDRY_OUT_TIME,
        # Reports the active post-cycle tumble, distinct from the
        # wrinkle_prevent switch on /washer/vs/0 that arms it.
        BinarySensorDesc(
            key="wrinkle_prevent_active",
            icon="mdi:iron-outline",
            exists_fn=bool_option_exists("WrinklePreventRunning"),
            rep_fn=lambda rep: (
                option_value(rep.get("x.com.samsung.da.options"), "WrinklePreventRunning") == "On"
            ),
        ),
        SensorDesc(
            key="drum_clean_cycles_remaining",
            unit="cycles",
            icon="mdi:tumble-dryer-alert",
            state_class="measurement",
            exists_fn=lambda rep, resources: drum_clean_cycles_remaining(rep) is not None,
            rep_fn=drum_clean_cycles_remaining,
        ),
        SensorDesc(
            key="drum_clean_last_cleaned",
            device_class="timestamp",
            icon="mdi:calendar-clock",
            entity_category="diagnostic",
            exists_fn=lambda rep, resources: drum_clean_last_cleaned(rep) is not None,
            rep_fn=drum_clean_last_cleaned,
        ),
    ),
)


def _is_tp1_21_board(resources) -> bool:
    info = (resources or {}).get("/information/vs/0") or {}
    return str(info.get("x.com.samsung.da.modelNum", "")).startswith("DA_WM_TP1_21_")


DRYER_DIAGNOSIS = Capability(
    href="/diagnosis/vs/0",
    poll_tier="warm",
    entities=(
        SensorDesc(
            key="diagnosis",
            icon="mdi:stethoscope",
            field="x.com.samsung.da.diagnosisStart",
            entity_category="diagnostic",
            device_class="enum",
            options=("ready", "pause"),
            value_fn=diagnosis_status,
        ),
        # The washer's button through dishwasher.DIAGNOSIS, on the board where
        # a dryer serves the same /diagnosis/vs/0 (DV90DB7845GEU4, #1017). The
        # sensor keeps its own key so existing entity IDs don't change.
        ButtonDesc(
            key="diagnosis_start",
            field="",
            payload="Start",
            icon="mdi:play-circle-outline",
            entity_category="diagnostic",
            exists_fn=lambda rep, resources: _is_tp1_21_board(resources),
            write_fn=lambda p, rep, href=None: (
                ["diagnosis", "vs", "0"],
                {"x.com.samsung.da.diagnosisStart": p},
            ),
        ),
    ),
)


# The shared operational state, with the delays a dryer writes without Smart
# Control (see with_delays_free_of_remote_control).
DRYER_OPERATIONAL_STATE = with_delays_free_of_remote_control(OPERATIONAL_STATE)
