"""Capabilities for range/combo appliances.

Cooktop coverage comes from issue #44's TP1X_DA-KS-RANGE-0102X; the
write-only clock resource was verified on issue #404's
TP1X_DA-KS-RANGE-0101X.

Not to be confused with registry/capabilities/cooktop.py, which covers an
unrelated standalone-cooktop product (NA9300K-class) that encodes burner
state as strings inside /mode/vs/0's options array instead of the
structured /cooktop/status/vs/0 resource this module reads -- two
different OCF surfaces that happen to share the English word "cooktop".

Unlike the rest of the OCF surface, these hrefs use plain camelCase field
names (no `x.com.samsung.da.` prefix).

`/cooktop/status/vs/0` carries every burner's live state in one
`burnerList` array (indexed by `burnerNumber`), so per-burner entities are
hardcoded up to MAX_BURNERS and gated by exists_fn against whichever
indices the device actually reports -- an index absent from burnerList
just never binds.

Cooktop write surfaces here are unproven (no live device to verify against,
same caveat as oven.py's RMW writes) -- power level uses the same
read-modify-write pattern already proven safe elsewhere in this codebase.
"""

from dataclasses import replace
from datetime import datetime

from ..batch import is_stub_rep
from ..capability import Capability
from ..entities import BinarySensorDesc, ButtonDesc, SelectDesc, SensorDesc, SwitchDesc
from .common import normalize_temp_unit, option_value
from .microwave import MICROWAVE_SETTINGS, MICROWAVE_STATUS
from .oven import _IDLE_FLOOR as OVEN_IDLE_FLOOR
from .oven import OVEN_SETPOINT
from .oven import _setpoint as oven_setpoint_value

# Observed as high as 4; user-reported hardware with 5 burners exists.
# Kept a little above both since exists_fn gates unused slots out.
MAX_BURNERS = 6


_UNITS = ("Celsius", "Fahrenheit")
_ITEMS = "x.com.samsung.da.items"
_UNIT = "x.com.samsung.da.unit"
_ID = "x.com.samsung.da.id"


def _unit_item(rep):
    items = rep.get(_ITEMS)
    if not isinstance(items, list) or len(items) != 1:
        return {}
    item = items[0]
    return item if isinstance(item, dict) and item.get(_ID) == "0" else {}


def _supports_unit(rep, resources):
    # NE6717A-/AA0 accepted both directions. Other ranges report the same
    # field without necessarily accepting a change to it.
    mode = resources.get("/mode/vs/0") or {}
    options = mode.get("x.com.samsung.da.options")
    return (
        isinstance(options, list)
        and "DeviceType_NE6717A-/AA0" in options
        and _unit_item(rep).get(_UNIT) in _UNITS
    )


def _validate_unit(value, rep, resources):
    mode = resources.get("/mode/vs/0") or {}
    oven = resources.get("/oven/vs/0") or {}
    operation = resources.get("/operational/state/vs/0") or {}
    top = resources.get("/cooktopmonitoring/vs/0") or {}
    remote = resources.get("/remotectrl/vs/0") or {}
    if (
        value in _UNITS
        and _supports_unit(rep, resources)
        and remote.get("x.com.samsung.da.remoteControlEnabled") == "true"
        and _unit_item(rep).get("x.com.samsung.da.desired") == "0"
        and mode.get("x.com.samsung.da.modes") == ["NoOperation"]
        and oven.get("x.com.samsung.da.state") == "Ready"
        and operation.get("x.com.samsung.da.state") == "Ready"
        and operation.get("x.com.samsung.da.remainingTime") == "00:00:00"
        and top.get("x.com.samsung.da.cooktopRunningState") == "Ready"
        and top.get("x.com.samsung.da.warmingCenterState") == "Off"
        and _burner_mask(top) == 0
    ):
        return None
    return "range_unit_unavailable"


def _write_unit(value, rep, href=None):
    if value not in _UNITS or _unit_item(rep).get(_UNIT) not in _UNITS:
        return None
    return ["temperatures", "vs", "0"], {_ITEMS: [{_ID: "0", _UNIT: value}]}


RANGE_SETPOINT = replace(
    OVEN_SETPOINT,
    entities=(
        *OVEN_SETPOINT.entities,
        SelectDesc(
            key="range_temperature_unit",
            entity_category="config",
            icon="mdi:thermometer",
            options=_UNITS,
            rep_fn=lambda rep: _unit_item(rep).get(_UNIT),
            exists_fn=_supports_unit,
            validate_fn=_validate_unit,
            write_fn=_write_unit,
            # The idle reading changes with the unit. Wait for the full
            # representation instead of relabeling a cached Fahrenheit value.
            skip_optimistic=True,
            validation_hrefs=(
                "/remotectrl/vs/0",
                "/mode/vs/0",
                "/temperatures/vs/0",
                "/oven/vs/0",
                "/operational/state/vs/0",
                "/cooktopmonitoring/vs/0",
            ),
        ),
    ),
)


def _clock_sync_payload(now: datetime) -> str:
    """Format Home Assistant's local wall clock for the range."""
    return now.strftime("%Y-%m-%dT%H:%M:%S")


def _clock_sync_write(payload, _rep, href=None):
    """Write the generated wall clock to the range's write-only resource."""
    return ["configuration", "vs", "0"], {"x.com.samsung.da.currentTime": payload}


# The TP1X range family accepts a local wall-clock timestamp here but does not
# echo it on GET. Keeping this as a button prevents arbitrary timestamps from
# being supplied or cached and only generates the current timestamp on press.
# An NV7B4445VAK wall oven accepted the write with Remote Control off.
RANGE_CLOCK_SYNC = Capability(
    href="/configuration/vs/0",
    entities=(
        ButtonDesc(
            key="sync_clock",
            icon="mdi:clock-check-outline",
            entity_category="config",
            payload_fn=_clock_sync_payload,
            write_fn=_clock_sync_write,
            write_only=True,
            needs_remote_control=False,
        ),
    ),
)


def _burner(burner_list, i):
    for b in burner_list or []:
        if b.get("burnerNumber") == i:
            return b
    return None


def _burner_exists(i):
    return lambda rep, resources: _burner(rep.get("burnerList"), i) is not None


def _burner_field_fn(i, field):
    return lambda burner_list: (_burner(burner_list, i) or {}).get(field)


def _burner_hot_surface_fn(i):
    get_state = _burner_field_fn(i, "hotSurfaceState")
    return lambda burner_list: get_state(burner_list) not in (None, "normal")


def _burner_pan_detection_fn(i):
    return lambda burner_list: bool(_burner_field_fn(i, "panDetection")(burner_list))


def _burner_timer(burner_list, i):
    return (_burner(burner_list, i) or {}).get("timer") or {}


def _burner_timer_exists(i):
    return lambda rep, resources: "remainingTime" in _burner_timer(rep.get("burnerList"), i)


def _power_level_options(resources):
    spec = resources.get("/cooktop/spec/vs/0") or {}
    return list(spec.get("supportedPowerLevelList") or [])


def _burner_power_level_write(i):
    def write(p, rep, href=None):
        burner_list = rep.get("burnerList")
        if not burner_list:
            return None
        new_list = []
        found = False
        for b in burner_list:
            if b.get("burnerNumber") == i:
                b = dict(b)
                b["powerLevel"] = p
                found = True
            new_list.append(b)
        if not found:
            return None
        return ["cooktop", "status", "vs", "0"], {"burnerList": new_list}

    return write


def _burner_entities(i):
    exists = _burner_exists(i)
    n = i + 1
    return (
        SelectDesc(
            key=f"burner_{i}_power_level",
            field="burnerList",
            icon="mdi:knob",
            translation_key="range_burner_power_level",
            translation_placeholders={"number": str(n)},
            options=_power_level_options,
            exists_fn=exists,
            value_fn=_burner_field_fn(i, "powerLevel"),
            write_fn=_burner_power_level_write(i),
        ),
        SensorDesc(
            key=f"burner_{i}_state",
            field="burnerList",
            icon="mdi:stove",
            translation_key="burner_state",
            translation_placeholders={"number": str(n)},
            exists_fn=exists,
            value_fn=_burner_field_fn(i, "operationState"),
        ),
        # Seconds: an 18-minute timer read cookingTime 1080, and remainingTime
        # fell by 48 in about 46 s (#1305). It reads 0 with no timer set.
        SensorDesc(
            key=f"burner_{i}_timer_remaining",
            field="burnerList",
            icon="mdi:timer-sand",
            device_class="duration",
            unit="s",
            translation_key="burner_timer_remaining",
            translation_placeholders={"number": str(n)},
            exists_fn=_burner_timer_exists(i),
            value_fn=lambda burner_list: _burner_timer(burner_list, i).get("remainingTime"),
        ),
        BinarySensorDesc(
            key=f"burner_{i}_hot_surface",
            field="burnerList",
            device_class="heat",
            translation_key="burner_hot_surface",
            translation_placeholders={"number": str(n)},
            exists_fn=exists,
            value_fn=_burner_hot_surface_fn(i),
        ),
        BinarySensorDesc(
            key=f"burner_{i}_pan_detected",
            field="burnerList",
            icon="mdi:pot",
            translation_key="burner_pan_detected",
            translation_placeholders={"number": str(n)},
            entity_category="diagnostic",
            exists_fn=exists,
            value_fn=_burner_pan_detection_fn(i),
        ),
    )


def _locks_at_the_panel_only(resources):
    """An NSI6DG9900SR (LCD_S905D3_RANGE_NE91_US_24K) left every childLock
    and kidsLock write unanswered, locked or not, while its sound writes
    answered at once. Locking it at the panel moves /kidslock/vs/0 with
    childLock, so common's child lock sensor still reports it."""
    information = resources.get("/information/vs/0") or {}
    board = str(information.get("x.com.samsung.da.modelNum", "")).split("|", 1)[0]
    return board.startswith("LCD_S905D3_RANGE_")


def _child_lock_write(p, rep, href=None):
    if p not in ("On", "Off"):
        return None
    return ["cooktop", "status", "vs", "0"], {"childLock": p.lower()}


COOKTOP_STATUS = Capability(
    href="/cooktop/status/vs/0",
    poll_tier="hot",
    entities=(
        SensorDesc(key="cooktop_state", field="operationState", icon="mdi:pot-steam"),
        # The cooktop section's own on/off (issue #86), distinct from
        # common.POWER's whole-appliance switch. Read-only: no live device
        # to confirm remotely turning it on wouldn't leave a burner active
        # unattended.
        BinarySensorDesc(
            key="cooktop_power",
            field="power",
            device_class="power",
            icon="mdi:pot-steam",
            value_fn=lambda v: str(v).lower() == "on",
        ),
        # Safe to write -- a lock toggle, not a heat control -- via a
        # direct single-field PUT, no RMW needed. No device_class:
        # SwitchDeviceClass only has 'outlet'/'switch', not 'lock' --
        # passing it crashed switch platform setup for the whole device
        # (issue #349, same bug as water_purifier.py's lock switches).
        SwitchDesc(
            key="cooktop_child_lock",
            field="childLock",
            entity_category="config",
            icon="mdi:lock",
            exists_fn=lambda rep, resources: not _locks_at_the_panel_only(resources),
            value_fn=lambda v: str(v).lower() == "on",
            write_fn=_child_lock_write,
        ),
        *[e for i in range(MAX_BURNERS) for e in _burner_entities(i)],
    ),
)

# Static burner-count/power-level-list metadata, read directly by
# COOKTOP_STATUS's power-level select (options=_power_level_options)
# rather than exposed through its own entity.
COOKTOP_SPEC = Capability(href="/cooktop/spec/vs/0")

# settingTime (seconds) is the hot-surface auto-shutoff timer's configured
# duration; state on/off is whether the feature itself is enabled -- not a
# live "surface is hot right now" alert (that's COOKTOP_STATUS's per-burner
# hot_surface). No write contract verified, so read-only for now.
COOKTOP_SAFETY = Capability(
    href="/cooktop/settings/status/vs/0",
    poll_tier="warm",
    entities=(
        BinarySensorDesc(
            key="cooktop_safety_shutoff_enabled",
            field="safetyAlert",
            entity_category="diagnostic",
            value_fn=lambda v: (v or {}).get("state") == "on",
        ),
    ),
)

# Bluetooth meat probe (issue #86). All-idle sentinel values when
# disconnected (operationBurnerNumber -1, temperatures 0) -- no special
# gating, matching cooktop.PAIRED_HOOD_STATUS's precedent of showing a
# disconnected accessory's fields plainly rather than hiding the capability.
PROBE_STATUS = Capability(
    href="/bluetooth/probe/status/vs/0",
    poll_tier="warm",
    entities=(
        BinarySensorDesc(
            key="probe_connected",
            field="connectionState",
            device_class="connectivity",
            value_fn=lambda v: str(v).lower() == "connected",
        ),
        SensorDesc(
            key="probe_battery",
            field="batteryPercentage",
            device_class="battery",
            state_class="measurement",
            unit="%",
            entity_category="diagnostic",
        ),
        SensorDesc(
            key="probe_temperature",
            field="currentTemperature",
            device_class="temperature",
            state_class="measurement",
            unit_fn=lambda rep: normalize_temp_unit(rep.get("temperatureUnit"), "°C"),
        ),
        SensorDesc(
            key="probe_target_temperature",
            field="targetTemperature",
            device_class="temperature",
            entity_category="diagnostic",
            unit_fn=lambda rep: normalize_temp_unit(rep.get("temperatureUnit"), "°C"),
        ),
    ),
)

# Some range boards (issue #74) report no /cooktop/status/vs/0 burner
# array at all -- their local API only exposes this coarse monitoring
# resource. `warmingCenterState`'s full value set isn't confirmed, so it
# stays a plain sensor rather than a guessed switch/select.
#
# `cooktopMonitoring` is a bitmask of lit burners, one bit per knob. Verified
# on a gas NX60T8311SS/AA (TP2X -0101X) by lighting each burner alone: bits
# 0-4 are front-left, back-left, center, back-right, front-right, and the
# value is unaffected by flame level. On an electric NE6516A-class board it is
# a 0/1 cooktop-in-use flag instead: one element or two both read 1 (issue
# #450). So the decoded entities (a count plus one binary sensor per bit) are
# gated on the `Fuel_Gas` token in /mode/vs/0 options[], which no electric NE
# board reports, or on `_fuel_is_gas`'s NY exception, and every other board
# gets the raw value as a diagnostic sensor, kept so other electric models can
# show whether theirs differs.
#
# The mask can't say how many burners exist (a four-burner board just never
# sets bit 4), so the width is the layout it was verified on. A board that
# also publishes the per-burner /cooktop/status/vs/0 burnerList gets its
# burners from there and the decoded set stands down (no fixture carries
# both today).
_MASK_BURNERS = 5


def _burner_mask(rep):
    try:
        return int(rep.get("x.com.samsung.da.cooktopMonitoring"))
    except (TypeError, ValueError):
        return None


def _mask_bit_fn(bit):
    def read(rep):
        mask = _burner_mask(rep)
        return None if mask is None else bool(mask >> bit & 1)

    return read


def _active_burners(rep):
    mask = _burner_mask(rep)
    return None if mask is None else bin(mask).count("1")


def _mask_present(rep):
    return is_stub_rep(rep) or _burner_mask(rep) is not None


def _fuel_is_gas(resources):
    """`Fuel_Gas` in /mode/vs/0 options[], or no Fuel_ token on an NY model. A
    not-yet-fetched stub gets the same optimistic carve-out every exists_fn
    gives its own rep."""
    rep = resources.get("/mode/vs/0") or {}
    if is_stub_rep(rep):
        return True
    options = rep.get("x.com.samsung.da.options")
    fuel = option_value(options, "Fuel")
    if fuel is not None:
        return fuel == "Gas"
    # The NY9100DW reports no Fuel_ token, yet lighting each burner alone
    # produced the gas bit map above (issue #767).
    return (option_value(options, "DeviceType") or "").startswith("NY")


def _mask_decoded(rep, resources):
    if (resources.get("/cooktop/status/vs/0") or {}).get("burnerList"):
        return False
    return _mask_present(rep) and _fuel_is_gas(resources)


def _mask_raw_only(rep, resources):
    return _mask_present(rep) and not _mask_decoded(rep, resources)


COOKTOP_MONITORING = Capability(
    href="/cooktopmonitoring/vs/0",
    poll_tier="warm",
    entities=(
        SensorDesc(
            key="cooktop_running_state",
            field="x.com.samsung.da.cooktopRunningState",
            icon="mdi:pot-steam-outline",
        ),
        SensorDesc(
            key="warming_center_state",
            field="x.com.samsung.da.warmingCenterState",
            icon="mdi:heat-wave",
            entity_category="diagnostic",
        ),
        SensorDesc(
            key="cooktop_monitoring",
            icon="mdi:fire",
            entity_category="diagnostic",
            rep_fn=_burner_mask,
            exists_fn=_mask_raw_only,
        ),
        SensorDesc(
            key="active_burners",
            icon="mdi:fire",
            state_class="measurement",
            rep_fn=_active_burners,
            exists_fn=_mask_decoded,
            supersedes=(("sensor", "cooktop_monitoring"),),
        ),
        *(
            BinarySensorDesc(
                key=f"cooktop_burner_{bit + 1}",
                icon="mdi:gas-burner",
                translation_key="cooktop_burner",
                translation_placeholders={"number": str(bit + 1)},
                rep_fn=_mask_bit_fn(bit),
                exists_fn=_mask_decoded,
            )
            for bit in range(_MASK_BURNERS)
        ),
    ),
)


# Some electric ranges report cooktop status only as tokens in /mode/vs/0's
# options array. NE59M6850SS/AA testing confirmed the four position bits;
# unlike /cooktopmonitoring/vs/0, this is not the gas-range mask.
_OPTIONS = "x.com.samsung.da.options"
_OPTIONS_BURNERS = (
    ("front_left_burner", 1),
    ("rear_left_burner", 2),
    ("rear_right_burner", 8),
    ("front_right_burner", 16),
)


def _options_cooktop_mask(rep):
    options = rep.get(_OPTIONS)
    if not isinstance(options, list):
        return None
    values = [
        item.removeprefix("Cooktop_")
        for item in options
        if isinstance(item, str) and item.startswith("Cooktop_")
    ]
    if len(values) != 1 or not values[0].isdecimal():
        return None
    mask = int(values[0])
    # The tested layout uses bits 0, 1, 3, and 4. Bit 2 has not
    # been identified, so don't interpret unknown masks as all-off.
    return mask if mask & ~27 == 0 else None


def _options_warming_level(rep):
    options = rep.get(_OPTIONS)
    if not isinstance(options, list):
        return None
    levels = [
        item.removeprefix("WarmingCenter_")
        for item in options
        if isinstance(item, str) and item.startswith("WarmingCenter_")
    ]
    if len(levels) != 1 or levels[0] not in ("Off", "Low", "Mid", "High"):
        return None
    return levels[0]


def _options_burner_fn(bit):
    def read(rep):
        mask = _options_cooktop_mask(rep)
        return None if mask is None else bool(mask & bit)

    return read


def _options_cooktop_active(rep):
    mask = _options_cooktop_mask(rep)
    warming = _options_warming_level(rep)
    if mask is None or warming is None:
        return None
    return bool(mask) or warming != "Off"


OPTIONS_COOKTOP_ENTITIES = (
    *(
        BinarySensorDesc(
            key=key,
            icon="mdi:stove",
            rep_fn=_options_burner_fn(bit),
            exists_fn=lambda rep, resources: _options_cooktop_mask(rep) is not None,
        )
        for key, bit in _OPTIONS_BURNERS
    ),
    SensorDesc(
        key="warming_center_level",
        icon="mdi:heat-wave",
        rep_fn=_options_warming_level,
        exists_fn=lambda rep, resources: _options_warming_level(rep) is not None,
    ),
    BinarySensorDesc(
        key="cooktop_active",
        icon="mdi:stove",
        rep_fn=_options_cooktop_active,
        exists_fn=lambda rep, resources: (
            _options_cooktop_mask(rep) is not None and _options_warming_level(rep) is not None
        ),
    ),
)


# ---------------------------------------------------------------------------
# DAWIT 3.0 oven half (issue #726, OS70H30E / TP1X_DA-KS-RANGE-0103X)
#
# The ME80H microwave's bare-field `/oven/status/vs/0` generation (see
# microwave.py), on a range: no /oven/vs/0, /mode/vs/0, /temperatures/vs/0 or
# /doors/vs/0. Read-only for the same reason as that microwave's.
# ---------------------------------------------------------------------------

_SHARED_STATUS_KEYS = frozenset(
    {
        "machine_state",
        "cycle_active",
        "door_open",
        "child_lock",
        "cooking_mode",
        "cook_time",
        "cook_time_remaining",
        "cook_finish_time",
        "sub_operation",
    }
)
_SHARED_SETTINGS_KEYS = frozenset({"beep", "display_time_auto_sync"})


def _no_ocf_cavity(rep, resources):
    """Keeps these off a range that also serves the OCF cavity, whose oven
    capabilities bind the same keys."""
    return "/oven/vs/0" not in resources


def _status_temperature_unit(rep):
    return normalize_temp_unit((rep.get("temperature") or {}).get("unit"), default="°F")


def _status_target(rep):
    """0 at rest means unset, as on the other ovens (#444)."""
    return oven_setpoint_value((rep.get("temperature") or {}).get("target"))


def _status_current(rep):
    """None at rest while the cavity sits at its idle floor, as on the other
    ovens: 175 F on this range is Bake's tempMin, not a reading."""
    temperature = rep.get("temperature") or {}
    try:
        current = float(temperature["current"])
    except (KeyError, TypeError, ValueError):
        return None
    floor = OVEN_IDLE_FLOOR.get(_status_temperature_unit(rep), 0)
    if _status_target(rep) is None and current <= floor:
        return None
    return current


def _reports(field):
    return lambda rep, resources: field in rep


def _on(v):
    return str(v).lower() == "on"


DAWIT_OVEN_STATUS = Capability(
    href="/oven/status/vs/0",
    match_fn=_no_ocf_cavity,
    poll_tier="hot",
    entities=(
        *(e for e in MICROWAVE_STATUS.entities if e.key in _SHARED_STATUS_KEYS),
        SensorDesc(
            key="current_temp_c",
            device_class="temperature",
            state_class="measurement",
            unit_fn=_status_temperature_unit,
            rep_fn=_status_current,
            exists_fn=_reports("temperature"),
        ),
        SensorDesc(
            key="oven_setpoint",
            device_class="temperature",
            unit_fn=_status_temperature_unit,
            rep_fn=_status_target,
            exists_fn=_reports("temperature"),
        ),
        BinarySensorDesc(
            key="lamp",
            field="lamp",
            device_class="light",
            exists_fn=_reports("lamp"),
            value_fn=_on,
        ),
        BinarySensorDesc(
            key="remote_control",
            field="smartControl",
            device_class="connectivity",
            exists_fn=_reports("smartControl"),
            value_fn=_on,
        ),
    ),
)

DAWIT_OVEN_SETTINGS = replace(
    MICROWAVE_SETTINGS,
    match_fn=_no_ocf_cavity,
    entities=(
        *(e for e in MICROWAVE_SETTINGS.entities if e.key in _SHARED_SETTINGS_KEYS),
        BinarySensorDesc(
            key="energy_saving",
            field="12HourEnergySaving",
            entity_category="diagnostic",
            icon="mdi:leaf",
            exists_fn=_reports("12HourEnergySaving"),
            value_fn=_on,
        ),
    ),
)
