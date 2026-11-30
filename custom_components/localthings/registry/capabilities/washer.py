"""Capabilities specific to washer appliances (Samsung DA_WM_TP1-class
front-load washers).

Resources verified against two live WW90DG6U25LEU4 dumps (Table_02 course
family). Washers share the `DA_WM_` laundry board with dryers, so their
`modelNum` can't tell the two apart -- see `registry/by_type/__init__.py`'s
`_CONSUMER_PREFIX_TO_KEY` for the `description`-based detection this device
type requires.

The shared laundry surface -- power/kids-lock/remote-control OCF+vendor
fallback pairs, buzzer, energy meter, job-beginning-status, and the
/course/vs/0 cycle-select machinery -- lives in laundry.py. Only washer-
specific controls (wash settings, drum-clean tracking, dispenser dosing) are
here; they read washer-only fields off the same shared /course/vs/0 options
array.
"""

import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from ..capability import Capability
from ..entities import BinarySensorDesc, SelectDesc, SensorDesc, SwitchDesc
from .laundry import (
    LAUNDRY_OUT_TIME,
    OPTION_KIND_RINSE,
    OPTION_KIND_SOIL,
    OPTION_KIND_SPIN,
    OPTION_KIND_WATER_TEMPERATURE,
    _course_codes_from_supported_options,
    bool_option_exists,
    bool_option_light,
    bool_option_switch,
    course_narrowed_options,
    cycle_options,
    cycle_select,
    drum_clean_cycles_remaining,
    drum_clean_last_cleaned,
    hex_pairs,
    option_value,
    option_write,
    washer_cycle_fallback,
)
from .operational import OPERATIONAL_STATE, _remaining_seconds, _state_is_active

# Course_XX hex code labels (translations/en.json,
# washer_cycle_table_02.state.<id>) come from several devices, cross-checked
# rather than guessed: 23 codes from a live WW90DG6U25LEU4's editCourseList,
# matched positionally against a user's app screenshots and the printed
# manual (issue #2); 5 more (Wash+Dry, Air Wash, Cotton Dry, Synthetics Dry,
# a second distinct '1F' Intense Cold) from a WD90T654DBN/S1 combo's own
# editCourseList and screenshots (issue #22, a combo's own course set, not
# implying anything about a plain washer's '1F'); 3 more (Eco Cold, Towels,
# Self Clean+) verified directly on a WF50A8600AV/US by reading back the raw
# code after selecting each cycle on the appliance (issue #80). 2 more
# ('0A' Towels, 'B0' Mixed Load) reported for a WW90DG5G34ABLE on the same
# Table_02 family (issue #363). 7 high-range codes (A1/A7/A9/AD/59/A8/AA)
# from an AWM-US-M64-25-WD80 all-in-one, each selected on the panel and read
# back (issue #784). Several codes legitimately share a label
# across different course tables -- '21'/'65' Colors, '27'/'5E'/'78'
# Rinse+Spin, '0A'/'33'/'54'/'70' Towels -- not typos. (This list said
# "'24' Towels" until issue #343 found 24/33 transposed; 24 is Bedding.)
#
# No static fallback list is kept here: other models have different actual
# course sets, so hardcoding one device's list would show/hide the wrong
# options elsewhere. laundry.cycle_options() reads only the live
# x.com.samsung.da.editCourseList; a device that doesn't populate it gets no
# cycle select at all (see cycle_select's exists_fn). x.com.samsung.da.
# options' MostUsed_* entry was considered as a fallback source (its first
# byte matches the selected Course_XX on both dumps), but the remaining
# bytes don't decode to any confirmed course code, so it isn't used.
#
# The owner of a Korean Table_02 washer confirmed the names for its newer
# 69/6A-79/88 course-code family, including Course_69 as AI Wash. Those names
# live only in the table-scoped translation catalog; a code not confirmed by
# the owner or device metadata falls back to washer_cycle_fallback, which
# surfaces a personal-course name only -- no invented English label for an
# unrecognized standard code (PR #251 review).
#
# washer_cycle_table_00 (issue #357) is a separate, older course-code family
# reported by a WF45R6300AW/US -- confirmed by the reporter selecting each
# cycle on the appliance and reading back the raw code, the same method used
# for Table_02's WF50A8600AV/US codes above. A device reporting Table_00 with
# an unconfirmed code (FlexWash's washer_flexwash_device fixture, for
# instance) still renders that code raw rather than borrowing a Table_02
# label -- the two tables are unrelated code spaces despite a handful of
# overlapping hex values. A WD80N645OOW/EU washer-dryer's owner read six more
# out of the app (issue #736), and a WW10M86INOA/EN's owner named BD (#798).
# A WW9000HE's owner named its 22 codes from the panel (#635); none overlap
# the codes above.
# ---------------------------------------------------------------------------

# /washer/vs/0 -- wash temperature, spin speed, rinse cycle count, soil level.
# Despite the shared href, this is unrelated to dryer.DRYER_SETTINGS (also
# bound to '/washer/vs/0') -- an artifact of Samsung reusing the same OCF
# path for different device families. Only one of the two ever binds for a
# given device, since dryer and washer are separate by_type registries.


def _enabled_write(field):
    def write(p, rep, href=None):
        if p not in ("On", "Off"):
            return None
        return ["washer", "vs", "0"], {field: p}

    return write


def _wash_control_present(name):
    """Gate a /washer/vs/0 select on the device reporting the control at all
    -- either its current value (`x.com.samsung.da.<name>`) or its
    supported-values list (`...supported<Name>`).

    A real washer reports at least one of the two (a top-load WA8000T, for
    instance, has spin/rinse but no water-temperature field -- it sets
    temperature via a water valve -- so its water-temperature select was a
    valueless, optionless phantom). A device that shares this registry
    without the wash surface reports neither: the microfiber lint filter
    (issue #475) answers /washer/vs/0 with an empty rep, and these writable
    selects would otherwise bind against nothing and post to a resource it
    does not support.
    """
    value = f"x.com.samsung.da.{name}"
    supported = f"x.com.samsung.da.supported{name[0].upper()}{name[1:]}"
    return lambda rep, resources: value in rep or supported in rep


_TEMPERATURE = "x.com.samsung.da.waterTemperature"
_COMBO_DRY_TEMPERATURE = "x.com.samsung.da.comboDryTemperature"
_WRINKLE_PREVENT = "x.com.samsung.da.wrinklePrevent"
_SUPPORTED_TEMPERATURE = "x.com.samsung.da.supportedWaterTemperature"
_RINSE = "x.com.samsung.da.rinseCycles"
_SUPPORTED_RINSE = "x.com.samsung.da.supportedRinseCycles"

_temperature_options = course_narrowed_options(
    OPTION_KIND_WATER_TEMPERATURE, _TEMPERATURE, _SUPPORTED_TEMPERATURE
)
_course_rinse_options = course_narrowed_options(OPTION_KIND_RINSE, _RINSE, _SUPPORTED_RINSE)

# A 95C wash rinses at least twice on these device types. It is the rule
# Samsung's own app applies (95C sets four rinses and a lower pick is raised
# to two), and it is why a WW6500 refuses 0 and 1 rinses on Baby Care -- a
# 95C course -- although the course mask allows all six.
_HOT_WASH_DEVICE_TYPES = frozenset({"0157", "0161", "0167", "0170"})
_HOT_WASH_MIN_RINSES = 2


def _rinse_options(resources):
    options = _course_rinse_options(resources)
    course_rep = resources.get("/course/vs/0") or {}
    device_type = option_value(course_rep.get("x.com.samsung.da.options"), "DeviceType")
    washer_rep = resources.get("/washer/vs/0") or {}
    if device_type not in _HOT_WASH_DEVICE_TYPES or washer_rep.get(_TEMPERATURE) != "95":
        return options
    live = washer_rep.get(_RINSE)

    def allowed(option):
        try:
            return int(option) >= _HOT_WASH_MIN_RINSES
        except ValueError:
            return True

    return [o for o in options if o == live or allowed(o)] or options


# Drum Clean heats to 70C on boards that can heat past 60C, yet reports 60C,
# which is also the value it takes back; Samsung's app shows 70 there. Keyed
# by course table, because course codes mean different courses per table:
# 0x63 is Drum Clean on Table_00 (a WW6500's dial walk).
_DRUM_CLEAN_COURSES = {"Table_00": frozenset({"63"}), "Table_02": frozenset({"29"})}
_DRUM_CLEAN_HOT_SUPPORT = frozenset({"70", "75", "80", "90", "95"})


def _temperature_label(value, resources):
    if value != "60":
        return None
    course_rep = resources.get("/course/vs/0") or {}
    course = option_value(course_rep.get("x.com.samsung.da.options"), "Course")
    table = (resources.get("/st/washercourse/vs/0") or {}).get("x.com.samsung.da.st.courseTable")
    supported = (resources.get("/washer/vs/0") or {}).get(_SUPPORTED_TEMPERATURE) or []
    if not isinstance(course, str) or course.upper() not in _DRUM_CLEAN_COURSES.get(table, ()):
        return None
    return "70" if _DRUM_CLEAN_HOT_SUPPORT.intersection(supported) else None


# The app greys out some wash dials on a Table_02 course although the board's
# option mask still leaves two values for them (a WD90DG6G94BKU3: Eco 40-60
# and AI Wash fix their temperature, Wash+Dry also its spin, Drum Clean+ all
# three). The select then keeps only its live value, as it does where the
# mask already allows one, so Home Assistant can't offer a pick the app
# refuses. Keyed by table because course codes mean different courses per
# table.
_APP_LOCKED_DIALS = {
    "Table_02": {
        "1C": frozenset({"temperature"}),
        "2B": frozenset({"temperature"}),
        "36": frozenset({"temperature", "spin"}),
        "29": frozenset({"temperature", "spin", "rinse"}),
    }
}


def _app_locked(dial, field, options):
    def _options(resources):
        narrowed = options(resources)
        course_rep = resources.get("/course/vs/0") or {}
        course = option_value(course_rep.get("x.com.samsung.da.options"), "Course")
        course_table = resources.get("/st/washercourse/vs/0") or {}
        table = course_table.get("x.com.samsung.da.st.courseTable")
        if not isinstance(course, str):
            return narrowed
        if dial not in _APP_LOCKED_DIALS.get(table, {}).get(course.upper(), ()):
            return narrowed
        live = (resources.get("/washer/vs/0") or {}).get(field)
        return [live] if isinstance(live, str) and live in narrowed else narrowed

    return _options


WASHER_SETTINGS = Capability(
    href="/washer/vs/0",
    entities=(
        # The wash-control selects self-gate on the device reporting
        # the control at all (see _wash_control_present) -- invisible on real
        # washers, which always report at least the value or its supported
        # list, but it drops the optionless writable phantoms a device
        # sharing this registry without a wash surface would otherwise get.
        #
        # Options are narrowed to the selected course, as the dryer's are.
        SelectDesc(
            key="wash_temperature",
            field=_TEMPERATURE,
            icon="mdi:thermometer-water",
            entity_category="config",
            options=_app_locked("temperature", _TEMPERATURE, _temperature_options),
            display_fn=_temperature_label,
            exists_fn=_wash_control_present("waterTemperature"),
            write_fn=lambda p, rep, href=None: (
                ["washer", "vs", "0"],
                {_TEMPERATURE: p},
            ),
        ),
        SelectDesc(
            key="spin_speed",
            field="x.com.samsung.da.spinLevel",
            icon="mdi:sync",
            entity_category="config",
            options=_app_locked(
                "spin",
                "x.com.samsung.da.spinLevel",
                course_narrowed_options(
                    OPTION_KIND_SPIN,
                    "x.com.samsung.da.spinLevel",
                    "x.com.samsung.da.supportedSpinLevel",
                ),
            ),
            exists_fn=_wash_control_present("spinLevel"),
            write_fn=lambda p, rep, href=None: (
                ["washer", "vs", "0"],
                {"x.com.samsung.da.spinLevel": p},
            ),
        ),
        SelectDesc(
            key="rinse_cycles",
            field=_RINSE,
            icon="mdi:water-sync",
            entity_category="config",
            options=_app_locked("rinse", _RINSE, _rinse_options),
            exists_fn=_wash_control_present("rinseCycles"),
            write_fn=lambda p, rep, href=None: (
                ["washer", "vs", "0"],
                {"x.com.samsung.da.rinseCycles": p},
            ),
        ),
        SelectDesc(
            key="soil_level",
            field="x.com.samsung.da.soilLevel",
            icon="mdi:liquid-spot",
            entity_category="config",
            options=course_narrowed_options(
                OPTION_KIND_SOIL,
                "x.com.samsung.da.soilLevel",
                "x.com.samsung.da.supportedSoilLevel",
            ),
            exists_fn=_wash_control_present("soilLevel"),
            write_fn=lambda p, rep, href=None: (
                ["washer", "vs", "0"],
                {"x.com.samsung.da.soilLevel": p},
            ),
        ),
        # Whether each reservoir auto-dispenses at all, as opposed to the
        # dose selects on /course/vs/0 below that set how much (issue #437,
        # whose washer reported detergent On and softener Off in one dump).
        # Self-gated: only boards with an auto-dispenser report the fields.
        SwitchDesc(
            key="auto_detergent",
            field="x.com.samsung.da.autoDetergentEnabled",
            icon="mdi:cup-water",
            entity_category="config",
            exists_fn=lambda rep, resources: "x.com.samsung.da.autoDetergentEnabled" in rep,
            value_fn=lambda v: v == "On",
            write_fn=_enabled_write("x.com.samsung.da.autoDetergentEnabled"),
        ),
        SwitchDesc(
            key="auto_softener",
            field="x.com.samsung.da.autoSoftenerEnabled",
            icon="mdi:flask-outline",
            entity_category="config",
            exists_fn=lambda rep, resources: "x.com.samsung.da.autoSoftenerEnabled" in rep,
            value_fn=lambda v: v == "On",
            write_fn=_enabled_write("x.com.samsung.da.autoSoftenerEnabled"),
        ),
        # Washer/dryer combo units carry a dryLevel field on the wash
        # resource itself (issue #22). Self-gates off on plain washers,
        # which never report supportedDryLevel.
        SelectDesc(
            key="dry_level",
            field="x.com.samsung.da.dryLevel",
            icon="mdi:tumble-dryer",
            entity_category="config",
            translation_key="washer_dry_level",
            options_field="x.com.samsung.da.supportedDryLevel",
            exists_fn=lambda rep, resources: bool(rep.get("x.com.samsung.da.supportedDryLevel")),
            write_fn=lambda p, rep, href=None: (
                ["washer", "vs", "0"],
                {"x.com.samsung.da.dryLevel": p},
            ),
        ),
        # The rest of a combo's dry surface on the same resource, as the
        # AWM-US-M64 washer-dryers report it (issues #784, #786). Writes take
        # the {field: value} shape dryLevel's write uses here; not yet
        # confirmed live for these three fields.
        SelectDesc(
            key="combo_dry_temperature",
            translation_key="drying_temperature",
            field=_COMBO_DRY_TEMPERATURE,
            icon="mdi:thermometer",
            entity_category="config",
            options_field="x.com.samsung.da.supportedComboDryTemperature",
            exists_fn=_wash_control_present("comboDryTemperature"),
            write_fn=lambda p, rep, href=None: (
                ["washer", "vs", "0"],
                {_COMBO_DRY_TEMPERATURE: p},
            ),
        ),
        SelectDesc(
            key="dry_time",
            field="x.com.samsung.da.dryTime",
            icon="mdi:timer",
            entity_category="config",
            options_field="x.com.samsung.da.supportedDryTime",
            exists_fn=lambda rep, resources: bool(rep.get("x.com.samsung.da.supportedDryTime")),
            write_fn=lambda p, rep, href=None: (
                ["washer", "vs", "0"],
                {"x.com.samsung.da.dryTime": p},
            ),
        ),
        SwitchDesc(
            key="wrinkle_prevent",
            field=_WRINKLE_PREVENT,
            icon="mdi:iron",
            entity_category="config",
            exists_fn=lambda rep, resources: _WRINKLE_PREVENT in rep,
            value_fn=lambda v: v == "On",
            write_fn=lambda p, rep, href=None: (
                (["washer", "vs", "0"], {_WRINKLE_PREVENT: p}) if p in ("On", "Off") else None
            ),
        ),
    ),
)

# /course/vs/0 -- the cycle select is the shared laundry.cycle_select; the
# drum-clean and dispenser-dosing entities below are washer-specific reads
# off the same options array.

# Drum Clean+ maintenance tracking (issue #9): drum_clean_cycles_remaining/
# drum_clean_last_cleaned live in laundry.py, shared with dryer.py (issue
# #258) since both families report identical DrumCleanProposal_/
# WashingTimes_/DrumCleanLog_ tokens on the same options[] array.


# Detergent/softener auto-dispense dosing, from the same options[] array
# (issue #9). '<Prefix>LevelCtrl_<code>' is the selected dose quantity;
# '<Prefix>Level2Ctrl_<code>' is a second dial (water hardness for
# detergent, concentration for softener), matching the app's two-field
# dispenser screens. 'Supported<Prefix>Ctrl_<hexpairs>' lists the valid raw
# codes, same hex-pair shape as EditCourseList. '<Prefix>Alarm_<On/Off>' is
# a low-reservoir warning flag.
#
# Label mapping (translations/en.json's {detergent,softener}_quantity /
# detergent_water_hardness / softener_concentration) is an assumed reading
# of the single issue #9 dump + screenshots, cross-checked against the
# selected value on both dispensers, not independently verified per code --
# revisit if a second device's dump contradicts it.
def _supported_level_options(resources, prefix):
    rep = resources.get("/course/vs/0") or {}
    raw = option_value(rep.get("x.com.samsung.da.options"), f"Supported{prefix}")
    return hex_pairs(raw) if raw else []


def _level_options(prefix):
    return lambda resources: _supported_level_options(resources, prefix)


def _dosing_level(prefix):
    """Current dose code, normalized to the `Supported<prefix>` code
    format. The device reports the selected level as `<prefix>_<code>`
    un-padded (e.g. '3'), but the select's own options come from
    `Supported<prefix>_<hexpairs>` as zero-padded hex pairs (e.g. '03').
    Left as '3', the value sits outside the select's own option list and
    HA renders it 'unknown' (issue #9) -- resolve it to the matching
    zero-padded code instead."""

    def fn(rep):
        opts = rep.get("x.com.samsung.da.options")
        raw = option_value(opts, prefix)
        if raw is None:
            return None
        supported_raw = option_value(opts, f"Supported{prefix}")
        try:
            target = int(raw, 16)
        except (TypeError, ValueError):
            return raw
        for code in hex_pairs(supported_raw) if supported_raw else []:
            try:
                if int(code, 16) == target:
                    return code
            except (TypeError, ValueError):
                continue
        return raw

    return fn


def _level_write(prefix):
    def write(p, rep, href=None):
        if not rep.get("x.com.samsung.da.options"):
            return None
        # `p` is the zero-padded supported code (e.g. '03'); the device
        # stores it un-padded (e.g. '3'), matching how it's reported.
        try:
            native = format(int(p, 16), "X")
        except (TypeError, ValueError):
            native = p
        return ["course", "vs", "0"], {
            "x.com.samsung.da.options": option_write(prefix, native),
        }

    return write


def _dosing_low(prefix):
    return lambda rep: (
        option_value(rep.get("x.com.samsung.da.options"), prefix) not in (None, "Off")
    )


def _is_hex(value):
    return (
        isinstance(value, str) and bool(value) and all(c in "0123456789abcdefABCDEF" for c in value)
    )


# Bubble soak / pre-wash / intensive-wash toggles, from the same options[]
# array (issue #22 follow-up). Each rides as a plain '<Prefix>_On'/'_Off'
# token, confirmed against a dump taken with Bubble Soak switched on in the
# app -- the same shape as AiOption/KidsLockBypass in this array.
#
# Each also has a hex-pair availability field (BubbleSoakSet,
# PreWashAvailableSet, IntensiveAvailableSet) with one byte per course: 'F0'
# where the app enables the control, '00' where it is grayed out. The bytes
# follow supportedOptions' course order, not editCourseList's (#511): on the
# three dumps where the orders differ, editCourseList order would enable
# bubble soak on Drain/Spin and gray out pre-wash on Cotton. exists_fn only
# runs once at setup, so validate_fn does this per-course check on every
# write instead, rejecting an on-write with a user-facing error rather than
# silently no-opping. The read/write/presence machinery is
# laundry.bool_option_switch, shared with dishwasher's toggles.
#
# Extra Rinse passes supported_options_only: its availability bytes follow
# the supportedOptions record order, and a 25-record table against a
# 21-entry editCourseList shows the two orders can differ -- so the
# edit-list fallback below must not decide its bitmap. Unresolvable data
# reports unknown and leaves the write to the appliance.
def _bool_option_switch(key, icon, prefix, availability_field, *, supported_options_only=False):
    def _supported_options_table(course_rep):
        """The supportedOptions hex table, or None when it is missing or
        malformed."""
        table = course_rep.get("x.com.samsung.da.supportedOptions")
        if isinstance(table, list):
            table = table[0] if table else None
        return table if _is_hex(table) else None

    def course_supported(rep, resources):
        """Whether the selected course allows this toggle; None when the
        availability data can't be resolved (unrecognized course, missing
        or mismatched-length bitmap)."""
        opts = rep.get("x.com.samsung.da.options") or []
        current = option_value(opts, "Course")
        course_rep = resources.get("/course/vs/0") or {}
        if supported_options_only:
            table = _supported_options_table(course_rep)
            if table is None:
                return None
            course_rep = {
                **course_rep,
                "x.com.samsung.da.supportedOptions": table,
            }
            courses = _course_codes_from_supported_options(course_rep)
        else:
            courses = _course_codes_from_supported_options(course_rep) or cycle_options(resources)
        if not current or current not in courses:
            return None
        raw = option_value(opts, availability_field)
        if supported_options_only:
            if not _is_hex(raw) or len(raw) % 2:
                return None
        elif raw is None:
            return None
        pairs = hex_pairs(raw)
        if len(pairs) != len(courses):
            return None
        return pairs[courses.index(current)] == "F0"

    def validate(p, rep, resources):
        """Reject turning on when the selected course's byte in
        `availability_field` isn't 'F0'. Turning off is never blocked, and
        unresolvable data allows the write -- a false rejection is worse
        than an occasional no-op."""
        if p != "On":
            return None
        supported = course_supported(rep, resources)
        if supported is False:
            return f"{key}_unavailable_for_cycle"
        return None

    def extra_attributes(rep, resources):
        """Report whether this option is supported for the active course."""
        supported = course_supported(rep, resources)
        return {"course_supported": supported}

    return bool_option_switch(
        key,
        icon,
        prefix,
        entity_category="config",
        gate_on_presence=True,
        validate_fn=validate,
        extra_state_attributes_fn=extra_attributes,
    )


# AddWash -- the little door for adding a forgotten sock mid-cycle -- rides
# three independent tokens on the same options[] array:
#
#   AddWashSet_<0-7>         the alarm setting, and the only writable one:
#                            a 3-bit mask over the moments it fires, bit 0
#                            rinse, bit 1 final rinse, bit 2 spin.
#   AddWashAvailable_<0-7>   the same three bits, but what the running
#                            course still permits.
#   AddWashIndicator_On/Off  the panel lamp: laundry may go in right now.
#
# Bit order confirmed by watching a WW6500 run a cycle: AddWashAvailable
# shed one bit as each moment passed (7 through Rinse, then 6, 4, and 0 as
# Spin began) and reset to 7 at the end, while the lamp tracked the phase
# with the alarm switched off throughout.


def _add_wash_mask(rep, prefix):
    """One of the 3-bit AddWash masks, or None when its token is absent,
    malformed, or outside 0-7. Never 0 for a missing token: 0 is a real
    value, and a mask this model can't represent is a wrong model rather
    than something to write back."""
    raw = option_value(rep.get("x.com.samsung.da.options"), prefix)
    try:
        mask = int(raw)
    except (TypeError, ValueError):
        return None
    return mask if 0 <= mask <= 0b111 else None


def _add_wash_any(prefix):
    """Whether any of the three moments is set in `prefix`'s mask."""

    def read(rep):
        mask = _add_wash_mask(rep, prefix)
        return None if mask is None else mask != 0

    return read


def _add_wash_set_write(mask):
    return ["course", "vs", "0"], {
        "x.com.samsung.da.options": option_write("AddWashSet", str(mask)),
    }


def _add_wash_alarm_write(p, rep, href=None):
    # Gated on the mask being readable, like the per-moment writes: a device
    # reporting a wider mask than these three bits would otherwise have it
    # truncated to 7 here, silently dropping a moment it supports.
    mask = _add_wash_mask(rep, "AddWashSet")
    if p not in ("On", "Off") or mask is None:
        return None
    if p == "On" and mask:
        # Already on, so "on" is a no-op rather than a rewrite to 7. Home
        # Assistant calls turn_on regardless of current state, so an
        # automation asserting the alarm on over a rinse-only mask would
        # otherwise widen it to all three moments with no state change on
        # this switch to point at. Distinct from the off-then-on case in
        # _add_wash_bit_switch, where there is no subset left to keep.
        return None
    return _add_wash_set_write(0b111 if p == "On" else 0)


def _add_wash_bit_switch(key, icon, bit):
    """One moment the alarm fires at, as its own bit of the mask.

    The mask is the only state, so switching the last moment off lands on 0
    and takes the alarm with it, and switching one on from 0 turns the alarm
    back on. The corollary is that switching the master off and on again
    writes 7, resetting a rinse-only selection to all three moments -- the
    appliance remembers no previous subset either, so there is nothing to
    restore.
    """

    def read(rep):
        mask = _add_wash_mask(rep, "AddWashSet")
        return None if mask is None else bool(mask >> bit & 1)

    def write(p, rep, href=None):
        mask = _add_wash_mask(rep, "AddWashSet")
        if p not in ("On", "Off") or mask is None:
            return None
        return _add_wash_set_write(mask | 1 << bit if p == "On" else mask & ~(1 << bit))

    return SwitchDesc(
        key=key,
        icon=icon,
        entity_category="config",
        exists_fn=bool_option_exists("AddWashSet"),
        rep_fn=read,
        write_fn=write,
    )


def _add_wash_indicator(rep):
    raw = option_value(rep.get("x.com.samsung.da.options"), "AddWashIndicator")
    return raw.lower() == "on" if isinstance(raw, str) else None


# QuickWash_<Not_Used|Off|On>: Not_Used means the model has no QuickWash at
# all, the other two whether it is selected. Read-only; nothing writes it,
# the app included.
_QUICK_WASH_STATES = ("not_used", "off", "on")


def _quick_wash(rep):
    raw = option_value(rep.get("x.com.samsung.da.options"), "QuickWash")
    if not isinstance(raw, str):
        return None
    state = raw.lower()
    return state if state in _QUICK_WASH_STATES else None


def _combo_dry_clean_remaining(rep):
    return drum_clean_cycles_remaining(rep, "DrumComboDryCleanProposal", "WashingComboDryingTimes")


def _combo_dry_clean_last(rep):
    return drum_clean_last_cleaned(rep, "DrumComboDryCleanLog")


def _washer_course_label(value, resources):
    """Personal-course name, else raw hex code to avoid cosmetic splitting."""
    label = washer_cycle_fallback(value, resources)
    if label is not None:
        return label
    if _is_hex(value) and len(value) == 2:
        return value
    return None


# AI Energy Mode (#946, WW11BB534DAES3): the app turns it on with a DRLC
# event on /drlc/vs/0, and the washer reports it back as SavingMode_On on
# /course/vs/0. Writing SavingMode_On to the course is answered 2.04 and
# ignored. A start stamped an hour in the past held on every try, the
# current time not reliably. The event lasts the 1440 minutes written.
HREF_DRLC = "/drlc/vs/0"
_DRLC = "x.com.samsung.da."
_DRLC_MINUTES = 1440
# Renewed once less than this is left, so an event outlives a long HA outage.
AI_ENERGY_RENEW_BEFORE = timedelta(hours=12)


def _drlc_body(on: bool, now: datetime) -> dict:
    if not on:
        return {
            _DRLC + "drlcLevel": "0",
            _DRLC + "durationminutes": "0",
            _DRLC + "start": "0000-00-00T00:00:00Z",
            _DRLC + "override": "Off",
        }
    start = now.astimezone(UTC) - timedelta(hours=1)
    return {
        _DRLC + "drlcLevel": "2",
        _DRLC + "durationminutes": str(_DRLC_MINUTES),
        _DRLC + "start": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        _DRLC + "override": "Off",
    }


def _ai_energy_write(p, _rep, href=None):
    if p not in ("On", "Off"):
        return None
    return ["drlc", "vs", "0"], _drlc_body(p == "On", datetime.now(UTC))


def _drlc_controls_ai_energy(resources) -> bool:
    """A board with /energy/ailevel/vs/0 already has a confirmed AI energy
    control (#40), so the DRLC one stands down there."""
    return HREF_DRLC in resources and "/energy/ailevel/vs/0" not in resources


def _ai_energy_exists(rep, resources):
    return (
        _drlc_controls_ai_energy(resources)
        and option_value(rep.get("x.com.samsung.da.options"), "SavingMode") is not None
    )


def ai_energy_renewal_due(resources: dict, now: datetime) -> bool:
    """Whether AI Energy Mode is on and its DRLC event ends within
    AI_ENERGY_RENEW_BEFORE. Read from the device, so it holds across restarts;
    an event with no readable start or duration is left alone."""
    if not _drlc_controls_ai_energy(resources):
        return False
    course = resources.get("/course/vs/0") or {}
    if option_value(course.get("x.com.samsung.da.options"), "SavingMode") != "On":
        return False
    drlc = resources.get(HREF_DRLC) or {}
    try:
        start = datetime.strptime(drlc[_DRLC + "start"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        minutes = int(drlc[_DRLC + "durationminutes"])
    except (KeyError, TypeError, ValueError):
        return False
    if minutes <= 0:
        return False
    return start + timedelta(minutes=minutes) - now < AI_ENERGY_RENEW_BEFORE


AI_ENERGY_MODE = SwitchDesc(
    key="ai_energy_mode",
    icon="mdi:leaf",
    entity_category="config",
    exists_fn=_ai_energy_exists,
    rep_fn=lambda rep: option_value(rep.get("x.com.samsung.da.options"), "SavingMode") == "On",
    write_fn=_ai_energy_write,
    # Confirmed with Smart Control off and in standby (#946).
    needs_remote_control=False,
)

# Whether the washer is saving energy right now: Off idle, On during a cycle
# with AI Energy Mode applied (#946).
DRLC = Capability(
    href=HREF_DRLC,
    poll_tier="cold",
    entities=(
        BinarySensorDesc(
            key="energy_saving_active",
            field=_DRLC + "realSaving",
            icon="mdi:leaf",
            value_fn=lambda v: str(v).lower() == "on",
        ),
    ),
)


WASHER_COURSE = Capability(
    href="/course/vs/0",
    # Warm so course and Extra Rinse changes receive Observe push updates.
    poll_tier="warm",
    entities=(
        cycle_select(
            translation_key="washer_cycle",
            icon="mdi:washing-machine",
            table_href="/st/washercourse/vs/0",
            display_fn=_washer_course_label,
        ),
        # Same lamp token and write contract as dryer.DRYER_COURSE.
        bool_option_light(
            "drum_light",
            "mdi:lightbulb",
            "DrumLight",
        ),
        _bool_option_switch(
            "extra_rinse",
            "mdi:water-plus",
            "ExtraRinse",
            "ExtraRinseSet",
            supported_options_only=True,
        ),
        SensorDesc(
            key="drum_clean_cycles_remaining",
            unit="cycles",
            icon="mdi:washing-machine-alert",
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
        # The same reminder for a combo's drying cycles (issue #786): the
        # AWM-US-M64 reports DrumComboDryCleanProposal_30 against
        # WashingComboDryingTimes_<n>, and logs DrumComboDryCleanLog_<ISO>.
        SensorDesc(
            key="combo_dry_clean_cycles_remaining",
            unit="cycles",
            icon="mdi:tumble-dryer-alert",
            state_class="measurement",
            exists_fn=lambda rep, resources: _combo_dry_clean_remaining(rep) is not None,
            rep_fn=_combo_dry_clean_remaining,
        ),
        SensorDesc(
            key="combo_dry_clean_last_cleaned",
            device_class="timestamp",
            icon="mdi:calendar-clock",
            entity_category="diagnostic",
            exists_fn=bool_option_exists("DrumComboDryCleanLog"),
            rep_fn=_combo_dry_clean_last,
        ),
        # Reports the post-cycle anti-wrinkle tumble, as on a dryer.
        BinarySensorDesc(
            key="wrinkle_prevent_active",
            icon="mdi:iron-outline",
            exists_fn=bool_option_exists("WrinklePreventRunning"),
            rep_fn=lambda rep: (
                option_value(rep.get("x.com.samsung.da.options"), "WrinklePreventRunning") == "On"
            ),
        ),
        AI_ENERGY_MODE,
        SelectDesc(
            key="detergent_quantity",
            icon="mdi:cup-water",
            translation_key="detergent_quantity",
            entity_category="config",
            options=_level_options("DetergentLevelCtrl"),
            exists_fn=lambda rep, resources: bool(_level_options("DetergentLevelCtrl")(resources)),
            rep_fn=_dosing_level("DetergentLevelCtrl"),
            write_fn=_level_write("DetergentLevelCtrl"),
        ),
        SelectDesc(
            key="detergent_water_hardness",
            icon="mdi:water-opacity",
            translation_key="detergent_water_hardness",
            entity_category="config",
            options=_level_options("DetergentLevel2Ctrl"),
            exists_fn=lambda rep, resources: bool(_level_options("DetergentLevel2Ctrl")(resources)),
            rep_fn=_dosing_level("DetergentLevel2Ctrl"),
            write_fn=_level_write("DetergentLevel2Ctrl"),
        ),
        SelectDesc(
            key="softener_quantity",
            icon="mdi:flask-outline",
            translation_key="softener_quantity",
            entity_category="config",
            options=_level_options("SoftenerLevelCtrl"),
            exists_fn=lambda rep, resources: bool(_level_options("SoftenerLevelCtrl")(resources)),
            rep_fn=_dosing_level("SoftenerLevelCtrl"),
            write_fn=_level_write("SoftenerLevelCtrl"),
        ),
        SelectDesc(
            key="softener_concentration",
            icon="mdi:flask-plus-outline",
            translation_key="softener_concentration",
            entity_category="config",
            options=_level_options("SoftenerLevel2Ctrl"),
            exists_fn=lambda rep, resources: bool(_level_options("SoftenerLevel2Ctrl")(resources)),
            rep_fn=_dosing_level("SoftenerLevel2Ctrl"),
            write_fn=_level_write("SoftenerLevel2Ctrl"),
        ),
        BinarySensorDesc(
            key="detergent_low",
            device_class="problem",
            icon="mdi:alert-circle-outline",
            exists_fn=bool_option_exists("DetergentAlarm"),
            rep_fn=_dosing_low("DetergentAlarm"),
        ),
        BinarySensorDesc(
            key="softener_low",
            device_class="problem",
            icon="mdi:alert-circle-outline",
            exists_fn=bool_option_exists("SoftenerAlarm"),
            rep_fn=_dosing_low("SoftenerAlarm"),
        ),
        _bool_option_switch("bubble_soak", "mdi:chart-bubble", "BubbleSoak", "BubbleSoakSet"),
        _bool_option_switch(
            "pre_wash", "mdi:washing-machine", "PreWashSetting", "PreWashAvailableSet"
        ),
        _bool_option_switch(
            "intensive", "mdi:washing-machine", "IntensiveSetting", "IntensiveAvailableSet"
        ),
        SwitchDesc(
            key="add_wash_alarm",
            icon="mdi:bell-ring",
            entity_category="config",
            exists_fn=bool_option_exists("AddWashSet"),
            rep_fn=_add_wash_any("AddWashSet"),
            write_fn=_add_wash_alarm_write,
        ),
        _add_wash_bit_switch("add_wash_alarm_rinse", "mdi:water", 0),
        _add_wash_bit_switch("add_wash_alarm_final_rinse", "mdi:water-check", 1),
        _add_wash_bit_switch("add_wash_alarm_spin", "mdi:sync", 2),
        # On at rest: an idle washer reports AddWashAvailable_7 and the mask
        # only empties as the cycle consumes each moment. This says the cycle
        # permits AddWash, not that laundry can go in now -- that is
        # add_wash_indicator.
        BinarySensorDesc(
            key="add_wash_available",
            icon="mdi:tshirt-crew-outline",
            entity_category="diagnostic",
            exists_fn=bool_option_exists("AddWashAvailable"),
            rep_fn=_add_wash_any("AddWashAvailable"),
        ),
        BinarySensorDesc(
            key="add_wash_indicator",
            icon="mdi:door-open",
            exists_fn=bool_option_exists("AddWashIndicator"),
            rep_fn=_add_wash_indicator,
        ),
        LAUNDRY_OUT_TIME,
        SensorDesc(
            key="quick_wash",
            icon="mdi:timer-fast-outline",
            device_class="enum",
            options=_QUICK_WASH_STATES,
            entity_category="diagnostic",
            exists_fn=lambda rep, resources: _quick_wash(rep) is not None,
            rep_fn=_quick_wash,
        ),
    ),
)


# supportedProgress is not a fixed list on a washer: it gains Prewash while
# pre-wash is selected and Delaywash while a delayed start is set (watched
# on a WW6500's panel), so it is the one place those choices show on boards
# with no token of their own for them.
_SUPPORTED_PROGRESS = "x.com.samsung.da.supportedProgress"


def _progress_lists(stage):
    def read(rep):
        stages = rep.get(_SUPPORTED_PROGRESS)
        return stage in stages if isinstance(stages, list) else None

    return read


def _washes(rep):
    """A wash cycle's stage list. The microfiber filter sharing this
    registry reports supportedProgress too, with filter stages only."""
    stages = rep.get(_SUPPORTED_PROGRESS)
    return isinstance(stages, list) and "Wash" in stages


def _pre_wash_selected_exists(rep, resources):
    # A board reporting PreWashSetting already has the pre_wash switch.
    course_rep = resources.get("/course/vs/0") or {}
    has_switch = option_value(course_rep.get("x.com.samsung.da.options"), "PreWashSetting")
    return _washes(rep) and has_switch is None


def _delay_wash_set_exists(rep, resources):
    # A board reporting a delay field already shows it on delay_start_hours.
    has_field = "x.com.samsung.da.delayEndTime" in rep or "x.com.samsung.da.delayStartTime" in rep
    return _washes(rep) and not has_field


# A combo splits its progress into the wash and dry phases (issues #784,
# #786): progressPercentageWashing/Drying beside the overall figure, and
# remainingWashTime beside remainingTime. Zero outside a running cycle, like
# progress_percentage, since idle boards keep the last cycle's numbers. Gated
# on the dry figure: a plain WF80H reports the wash ones too, where they only
# repeat the overall progress.
def _phase_percentage(field):
    def read(rep):
        if not _state_is_active(rep):
            return 0
        try:
            return int(rep[field])
        except (KeyError, TypeError, ValueError):
            return None

    return read


def _wash_remaining_minutes(rep):
    if not _state_is_active(rep):
        return None
    total_s = _remaining_seconds(rep.get(_REMAINING_WASH_TIME))
    return None if total_s is None else math.ceil(total_s / 60)


_WASHING_PERCENT = "x.com.samsung.da.progressPercentageWashing"
_DRYING_PERCENT = "x.com.samsung.da.progressPercentageDrying"
_REMAINING_WASH_TIME = "x.com.samsung.da.remainingWashTime"


def _has_dry_phase(rep):
    return _DRYING_PERCENT in rep


_COMBO_PHASE_SENSORS = (
    SensorDesc(
        key="wash_progress_percentage",
        icon="mdi:washing-machine",
        unit="%",
        state_class="measurement",
        exists_fn=lambda rep, resources: _has_dry_phase(rep) and _WASHING_PERCENT in rep,
        rep_fn=_phase_percentage(_WASHING_PERCENT),
    ),
    SensorDesc(
        key="dry_progress_percentage",
        icon="mdi:tumble-dryer",
        unit="%",
        state_class="measurement",
        exists_fn=lambda rep, resources: _has_dry_phase(rep),
        rep_fn=_phase_percentage(_DRYING_PERCENT),
    ),
    SensorDesc(
        key="wash_remaining_minutes",
        icon="mdi:clock-outline",
        unit="min",
        device_class="duration",
        state_class="measurement",
        exists_fn=lambda rep, resources: _has_dry_phase(rep) and _REMAINING_WASH_TIME in rep,
        rep_fn=_wash_remaining_minutes,
    ),
)


# The shared operational state, plus what supportedProgress says about a
# washer's own options. A dishwasher lists Prewash on every course, so these
# stay out of the shared capability.
WASHER_OPERATIONAL_STATE = replace(
    OPERATIONAL_STATE,
    entities=(
        *OPERATIONAL_STATE.entities,
        *_COMBO_PHASE_SENSORS,
        BinarySensorDesc(
            key="pre_wash_selected",
            icon="mdi:washing-machine",
            exists_fn=_pre_wash_selected_exists,
            rep_fn=_progress_lists("Prewash"),
        ),
        BinarySensorDesc(
            key="delay_wash_set",
            icon="mdi:timer-sand",
            exists_fn=_delay_wash_set_exists,
            rep_fn=_progress_lists("Delaywash"),
        ),
    ),
)
