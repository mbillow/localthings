"""Capabilities for Samsung AHD-WW-TP1-22 range hoods.

The verified device exposes its fan, two-level work lamp, washable-filter
status, and particulate sensors as distinct local OCF resources.  Fan power
and speed are combined into one HA fan entity by ``fan.py``; lamp power and
brightness remain separate controls because the device advertises them as two
independent fields.

DAWIT 3.0 generation built-in vent hood (issue #433, combi microwave):
a different board reports the vent fan/lamp/filter as one bare-field
`/hood/status/vs/0` (unrelated to `/hood/fanspeed/vs/0` above, which it
doesn't carry), with the fan-speed/lamp vocabulary in a sibling
`/hood/spec/vs/0`. The status resource itself refuses writes (4.05), but
the board takes fan, lamp and front vent commands on an unadvertised,
write-only `/hood/control/vs/0` (verified on an OT80H30), so those
controls write there and read back from the status.
"""

import datetime

from ..batch import is_stub_rep
from ..capability import Capability
from ..entities import (
    BinarySensorDesc,
    ButtonDesc,
    FanDesc,
    LightDesc,
    SelectDesc,
    SensorDesc,
    SwitchDesc,
    TimeDesc,
)
from .air_purifier import _AIR_QUALITY_SENSORS
from .air_sensing import (
    periodic_sensing_write,
    skip_status_write,
    skip_time_read,
)
from .common import (
    epoch_to_utc,
    filter_reset_button,
    has_sensor_type,
    int_or_none,
    sensor_item_value,
)


def _hood_fan_write(payload, rep, href=None):
    kind, value, *args = payload
    if kind == "power":
        power_href = args[0] if args else "/power/0"
        if power_href == "/power/0":
            return ["power", "0"], {"value": bool(value)}
        if power_href == "/power/vs/0":
            return ["power", "vs", "0"], {
                "x.com.samsung.da.power": "On" if value else "Off",
            }
        return None
    if kind == "speed":
        value = str(value)
        supported = [str(code) for code in rep.get("x.com.samsung.da.hood.supportedFanSpeed", ())]
        if not supported:
            min_s = rep.get("x.com.samsung.da.hood.settableMinFanSpeed")
            max_s = rep.get("x.com.samsung.da.hood.settableMaxFanSpeed")
            if min_s is not None and max_s is not None:
                try:
                    mn, mx = int(min_s), int(max_s)
                    supported = [str(i) for i in range(mn, mx + 1)]
                except (ValueError, TypeError):
                    pass
        if value not in supported:
            return None
        return ["hood", "fanspeed", "vs", "0"], {
            "x.com.samsung.da.hood.fanSpeed": value,
        }
    return None


HOOD_FAN = Capability(
    href="/hood/fanspeed/vs/0",
    poll_tier="hot",
    entities=(
        FanDesc(
            key="fan",
            field="x.com.samsung.da.hood.fanSpeed",
            write_fn=_hood_fan_write,
            # Not a cooking function: TP2X_DA-KS-MICROWAVE-0101X takes speed writes with
            # Remote Control off, and the coordinator's readback reports a board that doesn't.
            needs_remote_control=False,
        ),
        BinarySensorDesc(
            key="automatic_operation",
            field="x.com.samsung.da.hood.autoOperation",
            icon="mdi:fan-auto",
            entity_category="diagnostic",
            # Absent on the microwave family's built-in vent fan (issue
            # #137) -- this board has no auto-ventilation mode, unlike the
            # standalone range hood this capability was written for.
            exists_fn=lambda rep, resources: (
                is_stub_rep(rep) or "x.com.samsung.da.hood.autoOperation" in rep
            ),
            value_fn=lambda value: str(value).lower() == "on",
        ),
    ),
)


def _lamp_level_write(value, rep, href=None):
    code = str(value)
    supported = [str(level) for level in rep.get("x.com.samsung.lamp.range", ())]
    if code not in supported:
        return None
    return ["hood", "lamp", "vs", "0"], {
        "x.com.samsung.lamp.current": code,
    }


HOOD_LAMP = Capability(
    href="/hood/lamp/vs/0",
    poll_tier="hot",
    entities=(
        SwitchDesc(
            key="lamp",
            field="x.com.samsung.lamp.power",
            icon="mdi:range-hood",
            value_fn=lambda value: str(value).lower() == "on",
            write_fn=lambda payload, rep, href=None: (
                ["hood", "lamp", "vs", "0"],
                {"x.com.samsung.lamp.power": "On" if payload == "On" else "Off"},
            ),
        ),
        SelectDesc(
            key="lamp_brightness",
            field="x.com.samsung.lamp.current",
            icon="mdi:brightness-6",
            translation_key="range_hood_lamp_brightness",
            options_field="x.com.samsung.lamp.range",
            write_fn=_lamp_level_write,
        ),
    ),
)


HOOD_FILTER = Capability(
    href="/filter/hoodfilter/vs/0",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="hood_filter_usage",
            field="x.com.samsung.da.filterUsage",
            unit="%",
            state_class="measurement",
            icon="mdi:air-filter",
            entity_category="diagnostic",
            value_fn=int_or_none,
        ),
        SensorDesc(
            key="hood_filter_status",
            field="x.com.samsung.da.filterStatus",
            icon="mdi:air-filter",
            entity_category="diagnostic",
            device_class="enum",
            options=("normal", "wash", "replace"),
            translation_key="filter_status",
            value_fn=lambda value: value.lower() if isinstance(value, str) else value,
        ),
        SensorDesc(
            key="hood_filter_capacity",
            field="x.com.samsung.da.filterCapacity",
            unit="h",
            icon="mdi:timer-outline",
            entity_category="diagnostic",
            enabled_default=False,
            value_fn=int_or_none,
        ),
        filter_reset_button("hood_filter_reset", "/filter/hoodfilter/vs/0"),
    ),
)


# After Run (issue #147): the hood keeps the fan running at low speed after
# it's switched off, to clear residual cooking smoke -- a feature a user
# actively watches and cancels, so none of the three entities below carry
# entity_category. No supported-values list is advertised for
# activationState, so it's read-only monitoring rather than an invented
# "enable" write; runningCancel's only observed value is the command name
# itself ('Cancel'), the same shape as operational.STOP_BUTTON.
AFTER_RUN = Capability(
    href="/afterrun/vs/0",
    poll_tier="warm",
    entities=(
        BinarySensorDesc(
            key="after_run_active",
            field="x.com.samsung.da.activationState",
            icon="mdi:fan-clock",
            value_fn=lambda value: str(value).lower() == "on",
        ),
        SensorDesc(
            key="after_run_progress",
            field="x.com.samsung.da.runningProgress",
            unit="%",
            state_class="measurement",
            icon="mdi:fan-clock",
            value_fn=int_or_none,
        ),
        ButtonDesc(
            key="after_run_cancel",
            field="",
            payload="Cancel",
            icon="mdi:fan-off",
            write_fn=lambda p, rep, href=None: (
                ["afterrun", "vs", "0"],
                {"x.com.samsung.da.runningCancel": p},
            ),
        ),
    ),
)


_HOOD_GRADES = {1: "good", 2: "normal", 3: "poor", 4: "very_poor"}
_HOOD_GRADE_OPTIONS = tuple(_HOOD_GRADES.values())
_HOOD_PARTICLE_GRADES = {**_HOOD_GRADES, 10: "processing"}
_HOOD_PM_SENSORS = tuple(row for row in _AIR_QUALITY_SENSORS if row[4] in {"pm10", "pm25", "pm1"})
_HOOD_LAST_GRADES = {f"Kr{code}": grade for code, grade in _HOOD_GRADES.items()}


def _particle_grade(items, sensor_type):
    # The hood's second value matches SmartThings' four-level display;
    # other Samsung families use different grade floors, so keep this local.
    grade = sensor_item_value(items, sensor_type, 1)
    # Direct sensing captures show all three grades become 10 until readings settle.
    return _HOOD_PARTICLE_GRADES.get(grade, str(grade) if grade is not None else None)


def _clean_level(items):
    # CleanLevel 1-4 tracks this hood's Kr1-Kr4 stored air-quality assessment.
    level = sensor_item_value(items, "CleanLevel")
    return _HOOD_GRADES.get(level, str(level) if level is not None else None)


# Each reading is gated on the hood listing that sensor type, the same guard
# air_purifier.AIR_QUALITY needed for a board that reports only some of them
# (issue #414). No hood dump has been short one yet; this is the guard, not a
# fix for anything observed here.
AIR_QUALITY = Capability(
    href="/sensors/vs/0",
    poll_tier="warm",
    entities=(
        SensorDesc(
            key="clean_level",
            translation_key="range_hood_clean_level",
            device_class="enum",
            options=_HOOD_GRADE_OPTIONS,
            field="x.com.samsung.da.items",
            icon="mdi:air-filter",
            exists_fn=has_sensor_type("CleanLevel"),
            value_fn=_clean_level,
        ),
        *(
            SensorDesc(
                key=key,
                device_class=device_class,
                state_class=state_class,
                unit=unit,
                icon=icon,
                field="x.com.samsung.da.items",
                exists_fn=has_sensor_type(type_),
                value_fn=lambda items, t=type_: sensor_item_value(items, t),
            )
            for key, icon, type_, state_class, device_class, unit in _HOOD_PM_SENSORS
        ),
        *(
            SensorDesc(
                key=f"{key}_air_quality",
                translation_key=f"range_hood_{device_class}_air_quality",
                field="x.com.samsung.da.items",
                device_class="enum",
                options=tuple(_HOOD_PARTICLE_GRADES.values()),
                icon="mdi:air-filter",
                exists_fn=has_sensor_type(type_),
                value_fn=lambda items, t=type_: _particle_grade(items, t),
            )
            for key, icon, type_, state_class, device_class, unit in _HOOD_PM_SENSORS
        ),
    ),
)


def _sensing_modes(resources, *, writable=False):
    rep = resources.get("/airlevelcheck/vs/0") or {}
    if not _mode_present(rep):
        return []
    supported = rep.get("x.com.samsung.da.supportedAutoExeState")
    modes = supported if isinstance(supported, list) else []
    modes = [m for m in modes if isinstance(m, str) and m.strip()]
    current = rep.get("x.com.samsung.da.autoExeState")
    # An unadvertised current mode is shown so the select isn't unknown, but
    # only advertised modes and evidenced Sensing are written.
    if isinstance(current, str) and (not writable or current == "Sensing"):
        modes.append(current)
    if rep.get(SENSING_OBSERVED):
        modes.append("Sensing")
    info = resources.get("/information/vs/0") or {}
    board = info.get("x.com.samsung.da.modelNum")
    # Only this verified board gets the unadvertised Sensing option (#794).
    if isinstance(board, str) and board.split("|", 1)[0].upper() == "AHD-WW-TP1-22-COMMON":
        modes.insert(0, "Sensing")
    return list(dict.fromkeys(modes))


def _sensing_mode_write(payload, rep, href=None, resources=None):
    if not _mode_present(rep, resources):
        return None
    view = {**(resources or {}), "/airlevelcheck/vs/0": rep}
    if payload not in _sensing_modes(view, writable=True):
        return None
    return ["airlevelcheck", "vs", "0"], {"x.com.samsung.da.autoExeState": payload}


SENSING_OBSERVED = "x.localthings.sensingObserved"
_DND_FIELD = "x.com.samsung.da.periodicSensingSkipTime"


def _mode_present(rep, resources=None):
    value = rep.get("x.com.samsung.da.autoExeState")
    return isinstance(value, str) and bool(value.strip())


def _on_off_present(field):
    return lambda rep, resources=None: (
        isinstance(rep.get(field), str) and rep[field].casefold() in {"on", "off"}
    )


def _hood_switch_write(field, writer):
    def write(payload, rep, href=None):
        if not _on_off_present(field)(rep) or payload not in {"On", "Off"}:
            return None
        return writer(payload, rep, href)

    return write


def _window_clocks(raw):
    if not isinstance(raw, str) or len(raw) != 8 or not raw.isascii() or not raw.isdigit():
        return None
    start, end = skip_time_read("start")(raw), skip_time_read("end")(raw)
    return (start, end) if start is not None and end is not None else None


def _local_window(raw, now):
    clocks = _window_clocks(raw)
    if clocks is None or raw == "00000000":
        return None
    start, end = clocks
    utc_now = now.astimezone(datetime.UTC)
    anchor = datetime.datetime.combine(utc_now.date(), start, datetime.UTC)
    if anchor < utc_now:
        anchor += datetime.timedelta(days=1)
    offset = anchor.astimezone(now.tzinfo).utcoffset()
    assert offset is not None
    return tuple(
        (datetime.datetime.combine(now.date(), clock) + offset).time() for clock in (start, end)
    )


def _hood_dnd_read(part):
    def read(raw, now):
        clocks = _local_window(raw, now)
        return clocks[0 if part == "start" else 1] if clocks is not None else None

    return read


def _next_local_start(value, now):
    utc_now = now.astimezone(datetime.UTC)
    for days in (0, 1):
        date = now.date() + datetime.timedelta(days=days)
        requested = datetime.datetime.combine(date, value.replace(tzinfo=None))
        candidates = []
        for fold in (0, 1):
            local = requested.replace(tzinfo=now.tzinfo, fold=fold)
            utc = local.astimezone(datetime.UTC)
            roundtrip = utc.astimezone(now.tzinfo)
            # Gaps move forward by the gap; folds pick the next real occurrence.
            if utc >= utc_now and roundtrip.replace(tzinfo=None) >= requested:
                candidates.append((utc, roundtrip))
        if candidates:
            return min(candidates, key=lambda pair: pair[0])[1]
    raise ValueError("No next local clock occurrence")


# A stored UTC window still drifts seasonally; reload never rewrites it.
def _hood_dnd_payload(value, now):
    return value, now


def _hood_dnd_write(part):
    def write(payload, rep, href=None):
        value, now = payload
        raw = rep.get(_DND_FIELD)
        if _window_clocks(raw) is None:
            return None
        start, end = _local_window(raw, now) or (datetime.time(0), datetime.time(0))
        if part == "start":
            start = value
        else:
            end = value
        anchor = _next_local_start(start, now)
        start = anchor.time()
        offset = anchor.utcoffset()
        assert offset is not None
        fixed_zone = datetime.timezone(offset)
        clocks = [
            datetime.datetime.combine(now.date(), clock, fixed_zone).astimezone(datetime.UTC)
            for clock in (start, end)
        ]
        return ["airlevelcheck", "vs", "0"], {
            _DND_FIELD: "".join(c.strftime("%H%M") for c in clocks)
        }

    return write


AIR_LEVEL_CHECK = Capability(
    href="/airlevelcheck/vs/0",
    poll_tier="warm",
    entities=(
        SwitchDesc(
            key="periodic_air_sensing",
            translation_key="smart_ventilate",
            field="x.com.samsung.da.periodicSensingActivationState",
            icon="mdi:fan-auto",
            entity_category="config",
            exists_fn=_on_off_present("x.com.samsung.da.periodicSensingActivationState"),
            dynamic_presence=True,
            value_fn=lambda value: str(value).lower() == "on",
            write_fn=_hood_switch_write(
                "x.com.samsung.da.periodicSensingActivationState", periodic_sensing_write
            ),
        ),
        SelectDesc(
            key="automatic_ventilation_state",
            translation_key="smart_ventilate_mode",
            field="x.com.samsung.da.autoExeState",
            options=_sensing_modes,
            icon="mdi:fan-auto",
            entity_category="config",
            exists_fn=_mode_present,
            dynamic_presence=True,
            write_fn=_sensing_mode_write,
        ),
        SwitchDesc(
            key="hood_do_not_disturb",
            field="x.com.samsung.da.periodicSensingSkipStatus",
            icon="mdi:sleep",
            entity_category="config",
            exists_fn=_on_off_present("x.com.samsung.da.periodicSensingSkipStatus"),
            dynamic_presence=True,
            value_fn=lambda value: str(value).lower() == "on",
            write_fn=_hood_switch_write(
                "x.com.samsung.da.periodicSensingSkipStatus", skip_status_write
            ),
        ),
        *(
            TimeDesc(
                key=f"hood_do_not_disturb_{part}",
                field="x.com.samsung.da.periodicSensingSkipTime",
                icon=f"mdi:clock-{part}",
                entity_category="config",
                exists_fn=lambda rep, resources: _window_clocks(rep.get(_DND_FIELD)) is not None,
                dynamic_presence=True,
                native_value_fn=_hood_dnd_read(part),
                payload_fn=_hood_dnd_payload,
                write_fn=_hood_dnd_write(part),
            )
            for part in ("start", "end")
        ),
        SensorDesc(
            key="air_sensing_interval",
            field="x.com.samsung.da.periodicSensingInterval",
            device_class="duration",
            unit="s",
            icon="mdi:timer-cog",
            entity_category="diagnostic",
            exists_fn=lambda rep, resources: (
                rep.get("x.com.samsung.da.periodicSensingInterval") is not None
            ),
            value_fn=int_or_none,
        ),
        SensorDesc(
            key="air_sensing_state",
            field="x.com.samsung.da.sensingState",
            icon="mdi:radar",
            entity_category="diagnostic",
        ),
        SensorDesc(
            key="last_air_sensing_time",
            field="x.com.samsung.da.lastSensingTime",
            device_class="timestamp",
            entity_category="diagnostic",
            value_fn=epoch_to_utc,
        ),
        SensorDesc(
            key="last_air_sensing_level",
            translation_key="range_hood_last_air_sensing_level",
            device_class="enum",
            options=_HOOD_GRADE_OPTIONS,
            # Kr1-Kr4 track CleanLevel 1-4 in this hood's recorded last results.
            value_fn=lambda value: (
                _HOOD_LAST_GRADES.get(value, value) if isinstance(value, str) else None
            ),
            field="x.com.samsung.da.lastSensingLevel",
            icon="mdi:air-filter",
            entity_category="diagnostic",
        ),
    ),
)


AUTO_VENTILATION = Capability(
    href="/autoventilation/vs/0",
    poll_tier="warm",
    entities=(
        SensorDesc(
            key="auto_ventilation_action",
            field="action",
            icon="mdi:fan-auto",
        ),
    ),
)


# ---------------------------------------------------------------------------
# DAWIT 3.0 generation (issue #433) -- see module docstring.
# ---------------------------------------------------------------------------


def _hood_fan_speed_options(resources):
    """The spec resource's full fanSpeedList. `unavailableFanSpeedList` on
    the status rep is deliberately not subtracted: it says what can't be
    selected right now, and this is a sensor that has to be able to render
    whatever the device reports."""
    spec = resources.get("/hood/spec/vs/0") or {}
    return list(spec.get("fanSpeedList") or ())


def _hood_lamp_options(resources):
    spec = resources.get("/hood/spec/vs/0") or {}
    return list(spec.get("lampStateList") or ())


def _hood_filter_alarm(items):
    for item in items or ():
        if not isinstance(item, dict):
            continue
        alarm = item.get("alarm")
        # Falsy (missing, '', JSON null) all mean no alarm -- str(None) is
        # 'none', so a bare `not in ("off", "")` would read a null as active.
        if alarm and str(alarm).lower() != "off":
            return True
    return False


HOOD_CONTROL_PATH = ["hood", "control", "vs", "0"]
HOOD_FAN_OFF = "off"

# Hood micoms whose /hood/control/vs/0 write contract was verified on
# hardware (an OT80H30, PR #1042). #433's ME80H2160RAA reports the same
# micom, so it binds too; another DAWIT hood stays read-only until checked.
_VERIFIED_HOOD_CONTROL_MICOMS = frozenset({"OT80H30-/AA0"})


def _hood_control_verified(resources):
    spec = resources.get("/hood/spec/vs/0") or {}
    return spec.get("micomModelId") in _VERIFIED_HOOD_CONTROL_MICOMS


# The lamp's write vocabulary differs from what status reports: writing
# low/high reads back as medium/on, and writing medium or on is ignored.
_HOOD_LAMP_BRIGHTNESS = {"off": 0, "medium": 128, "on": 255}


def hood_fan_speeds(resources):
    """The spec's running speeds, slowest first: everything but off."""
    return [s for s in _hood_fan_speed_options(resources) if s != HOOD_FAN_OFF]


def _hood_fan_exists(rep, resources):
    return (
        "fanSpeed" in rep and _hood_control_verified(resources) and bool(hood_fan_speeds(resources))
    )


def _hood_fan_write(speed, rep, href=None, resources=None):
    if speed != HOOD_FAN_OFF and speed not in hood_fan_speeds(resources or {}):
        return None
    return HOOD_CONTROL_PATH, {"fanSpeed": speed}


def _hood_light_exists(rep, resources):
    return (
        "lamp" in rep
        and _hood_control_verified(resources)
        and set(_hood_lamp_options(resources)) == set(_HOOD_LAMP_BRIGHTNESS)
    )


def _hood_light_write(brightness, rep, href=None):
    try:
        brightness = int(brightness)
    except (TypeError, ValueError):
        return None
    level = "off" if brightness <= 0 else "low" if brightness <= 128 else "high"
    return HOOD_CONTROL_PATH, {"lamp": level}


def _front_vent_write(payload, rep, href=None):
    if payload not in ("On", "Off"):
        return None
    return HOOD_CONTROL_PATH, {"frontVent": payload.lower()}


# Every hood command is write-only: nothing about /hood/control/vs/0 can be
# cached, and the confirming poll reads the result from the status.
def _is_command(_payload):
    return True


HOOD_STATUS = Capability(
    href="/hood/status/vs/0",
    poll_tier="hot",
    entities=(
        SensorDesc(
            key="hood_fan_speed",
            field="fanSpeed",
            icon="mdi:fan",
            device_class="enum",
            options=_hood_fan_speed_options,
            # Both vocabularies live only on the sibling spec resource, so
            # gate off rather than register an enum sensor with no options
            # on a board reporting status without spec.
            exists_fn=lambda rep, resources: bool(_hood_fan_speed_options(resources)),
        ),
        SensorDesc(
            key="hood_lamp",
            field="lamp",
            icon="mdi:track-light",
            device_class="enum",
            options=_hood_lamp_options,
            exists_fn=lambda rep, resources: bool(_hood_lamp_options(resources)),
        ),
        FanDesc(
            key="hood_fan",
            field="fanSpeed",
            exists_fn=_hood_fan_exists,
            write_fn=_hood_fan_write,
            command_fn=_is_command,
            needs_remote_control=False,
        ),
        LightDesc(
            key="hood_light",
            field="lamp",
            icon="mdi:track-light",
            supports_brightness=True,
            exists_fn=_hood_light_exists,
            value_fn=lambda v: _HOOD_LAMP_BRIGHTNESS.get(v),
            write_fn=_hood_light_write,
            command_fn=_is_command,
            needs_remote_control=False,
        ),
        BinarySensorDesc(
            key="grease_filter_alarm",
            field="filter",
            device_class="problem",
            entity_category="diagnostic",
            icon="mdi:air-filter",
            value_fn=_hood_filter_alarm,
        ),
        # Meaning not confirmed beyond the field name -- raw on/off
        # passthrough, same caution as AUTO_VENTILATION's `action` above.
        # Only on a board without the verified front_vent switch below.
        BinarySensorDesc(
            key="front_vent_open",
            field="frontVent",
            entity_category="diagnostic",
            icon="mdi:fan",
            value_fn=lambda v: str(v).lower() == "on",
            exists_fn=lambda rep, resources: not _hood_control_verified(resources),
        ),
        # The over-the-range unit's front exhaust, verified writable
        # through /hood/control/vs/0 like the fan and light.
        SwitchDesc(
            key="front_vent",
            field="frontVent",
            icon="mdi:fan",
            value_fn=lambda v: str(v).lower() == "on",
            exists_fn=lambda rep, resources: _hood_control_verified(resources),
            write_fn=_front_vent_write,
            command_fn=_is_command,
            needs_remote_control=False,
            supersedes=(("binary_sensor", "front_vent_open"),),
        ),
    ),
)

# Static fan-speed/lamp vocabulary + hood type metadata, read live by
# HOOD_STATUS's two enum sensors -- same pattern as range.py's COOKTOP_SPEC.
HOOD_SPEC = Capability(href="/hood/spec/vs/0")


# Resource plumbing and opaque feature-negotiation fields that are specific to
# this family.  Bare capabilities mark them covered without creating entities.
COVERAGE = [
    Capability(href=href)
    for href in (
        "/power/0",
        "/power/vs/0",
        "/mode/vs/0",
        "/personality/presence/vs/0",
        "/availablecontrolsets/vs/0",
        "/da/softreset/vs/0",
    )
]
