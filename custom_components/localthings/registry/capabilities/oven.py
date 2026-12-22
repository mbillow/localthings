"""Capabilities for the oven family (Samsung NV7000BS-class).

Resources verified against the live device via DTLS-CoAP. See
`local-tools/comparisons/oven-tree.md` for the full field reference.

Proven write: lamp, via /mode/vs/0 options RMW, works even with Remote
Control off. Unproven (first HA use is also the test): sound/fastPreheat/
naturalSteam (same RMW pattern), setpoint via /temperatures/vs/0 items RMW,
cook time via /operational/state/vs/0's operationTime/remainingTime, mode
select via /mode/vs/0.modes (mid-cook acceptance unknown), stop via
state='Ready', followed on OCF boards by a best-effort timer clear.

Cycle start (issue #473) is one Collection write carrying mode, setpoint
and cook time -- see cook.py. While a board that declares a startable mode
is idle, the mode, setpoint and cook-time entities hold what is chosen and
the start button sends it; mid-cook they write straight through, which the
board keeps.
"""

from ...finish import running_finish
from ..batch import is_stub_rep
from ..capability import Capability
from ..entities import (
    BinarySensorDesc,
    ButtonDesc,
    LightDesc,
    NumberDesc,
    SelectDesc,
    SensorDesc,
    SwitchDesc,
)
from . import cook
from .common import normalize_temp_unit

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SETPOINT_MIN_C = 30
SETPOINT_MAX_C = 270
SETPOINT_STEP_C = 5

# Verified against issue #44's range dump: Bake mode's modeSpec reports
# tempMinF/tempMaxF/tempIntervalF = 175/550/5. Kept separate rather than
# converted from the Celsius bounds above, which are themselves unverified.
SETPOINT_MIN_F = 175
SETPOINT_MAX_F = 550
SETPOINT_STEP_F = 5

# Mode options seen on NV7000BS-class. No dump exists so this list is
# inferred from Samsung documentation and firmware observations; the
# firmware rejects unknown modes, so a missing entry is a coverage gap, not
# a bug. Fallback for boards with modeSpec but no supportedModes; specless
# boards use cook.startable_modes -- see _oven_mode_choices below.
_OVEN_MODES = (
    "NoOperation",
    "Bake",
    "Broil",
    "Convection",
    "ConvectionBake",
    "ConvectionBroil",
    "FrozenPizzaPlus",
    "SlowCook",
    "PlateWarm",
    "AirFry",
)

_SAMSUNG_STATE_TO_OCF = {
    "Ready": "idle",
    "Run": "active",
    "Running": "active",
    "Pause": "pause",
    "Paused": "pause",
    "End": "idle",
    "Stop": "idle",
}


def _to_ocf(v):
    return _SAMSUNG_STATE_TO_OCF.get(v, v) if v is not None else None


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _percent(v):
    """A 0-100 reading, else None: TP1X microwaves report a fixed 201 for
    the whole of a running cook (#181)."""
    value = _int(v)
    return value if value is not None and 0 <= value <= 100 else None


def _finish_time(rep):
    """Timed from when the reading arrived (finish.py, #772). Gated on state
    alone: some boards leave a stale remainingTime after the cook ends."""
    return running_finish(rep, _to_ocf(rep.get("x.com.samsung.da.state")) == "active")


def _op_minutes(op_time):
    """Parse 'H:MM:SS' operationTime into integer minutes."""
    if not op_time:
        return None
    try:
        h, m, s = op_time.split(":")
        return int(h) * 60 + int(m) + (1 if int(s) > 0 else 0)
    except Exception:
        return None


def _setpoint(desired):
    """An idle oven reports desired='0' (NX60T8311SS/AA, #444), which HA
    renders as -18 °C on a metric install once the unit is Fahrenheit. 0 is
    below every SETPOINT_MIN_* bound, so it gets the same 0-means-unset
    treatment as _finish_time above."""
    v = _int(desired)
    return None if v == 0 else v


# Idle cavity value per unit: ranges floor `current` at Bake's tempMin (175 F
# on every Fahrenheit range fixture, 80 C on the Celsius one), wall ovens
# report 0. Neither is a measurement.
_IDLE_FLOOR = {"°F": 175, "°C": 80}


def _current_temp(rep):
    """None while the oven is idle and `current` sits at or below the idle
    floor. Both conditions matter: a cool-down after a cook (desired=0,
    current above the floor) still reads, and a KeepWarm cook at exactly
    175 F (desired=175) does too."""
    items = rep.get("x.com.samsung.da.items") or []
    if not items:
        return None
    current = _int(items[0].get("x.com.samsung.da.current"))
    if current is None:
        return None
    idle = _setpoint(items[0].get("x.com.samsung.da.desired")) is None
    if idle and current <= _IDLE_FLOOR.get(_oven_temp_unit(rep), 0):
        return None
    return current


# ---------------------------------------------------------------------------
# Options-array helpers (shared by lamp, sound, fastpreheat, naturalsteam)
# ---------------------------------------------------------------------------


def _option_value(options, prefix):
    """Find `<prefix>_<value>` in an options array and return <value>."""
    for o in options or []:
        if isinstance(o, str) and o.startswith(prefix + "_"):
            return o.split("_", 1)[1]
    return None


def _has_option(prefix):
    """exists_fn for an options-array switch: bind only when the device's
    own options[] actually carries a `<prefix>_<value>` token.

    fast_preheat/natural_steam were shipped unconditionally (no exists_fn)
    as an unverified guess -- issue #183's dump reports neither token in
    its options[] at all, so both switches were phantom controls that
    "don't appear to do anything."

    `is_stub_rep(rep) or` keeps the same stub carve-out as cooktop.py's
    identical exists_fn: a stub /device/0 seed rep has no options[] at all,
    and without this a genuinely-present token would never get a first
    chance to bind.
    """
    return lambda rep, resources: (
        is_stub_rep(rep) or _option_value(rep.get("x.com.samsung.da.options"), prefix) is not None
    )


def _has_reservoir(rep, resources):
    options = rep.get("x.com.samsung.da.options")
    return is_stub_rep(rep) or (
        isinstance(options, list)
        and all(
            _option_value(options, name) is not None
            for name in ("waterTankInSwitch", "waterTankOutSwitch")
        )
    )


def _reservoir_open(options):
    """NV51K7770S observations confirmed these positions with the door open (#666)."""
    if not isinstance(options, list):
        return None
    switches = {
        option
        for option in options
        if isinstance(option, str)
        and option.startswith(("waterTankInSwitch_", "waterTankOutSwitch_"))
    }
    if switches == {"waterTankInSwitch_On", "waterTankOutSwitch_Off"}:
        return False
    if switches == {"waterTankInSwitch_Off", "waterTankOutSwitch_On"}:
        return True
    return None


def is_tp6x_ov_board(resources):
    """The NQ70M6650DS combo's 8888 board (#674). It answers every write
    `204`, but runs a remote cook only once Start is pressed at the panel,
    and a setpoint written while idle clears the chosen mode."""
    information = resources.get("/information/vs/0") or {}
    board = str(information.get("x.com.samsung.da.modelNum", "")).split("|", 1)[0]
    return board.startswith("TP6X_OV_")


def is_empty_legacy_oven_slot(resources):
    """The blank `/devices/1` a combo's 8888 bridge answers between its
    microwave (0) and oven (2), and leaves out of `/devices`. The
    NQ70M6650DS's (#674) has no cavity type or modes and is powered off; the
    NW9300MD's (#681) has no modes and no Operation at all, only a constant
    0 degree Temperatures."""
    mode = resources.get("/mode/vs/0") or {}
    if mode.get("x.com.samsung.da.supportedModes"):
        return False
    if is_tp6x_ov_board(resources):
        return (
            _option_value(mode.get("x.com.samsung.da.options"), "DeviceType") == "NULL"
            and (resources.get("/power/vs/0") or {}).get("x.com.samsung.da.power") == "Off"
        )
    # The description stands in when the linked Information read failed
    # (legacy_http_transport._with_record_description).
    information = resources.get("/information/vs/0") or {}
    description = information.get("x.com.samsung.da.description")
    return (
        (
            is_lcd_ov_wall_16k(information.get("x.com.samsung.da.modelNum"))
            or (isinstance(description, str) and description.startswith("LCD_OV_WALL_16K"))
        )
        and "/operational/state/vs/0" not in resources
        and "/power/vs/0" not in resources
    )


def _option_write(prefix, new_value):
    """A one-token x.com.samsung.da.options write, mirroring
    laundry.option_write. NOT independently confirmed on an oven -- issue
    #54 only confirmed prefix-merge-on-write for a washer's /course/vs/0;
    this extrapolates the same contract here. If some oven replaces the
    field outright instead of merging, this would drop every other option
    on the next write -- revisit if a real device report surfaces that."""
    return [f"{prefix}_{new_value}"]


# ---------------------------------------------------------------------------
# Write functions
# ---------------------------------------------------------------------------


def _oven_setpoint_write(p, rep, href=None):
    """RMW write to /temperatures/vs/0 items array."""
    try:
        temp = float(p)
    except (TypeError, ValueError):
        return None
    min_v, max_v, step_v = _setpoint_bounds(rep)
    temp_i = int(round(temp / step_v) * step_v)
    if not (min_v <= temp_i <= max_v):
        return None
    items = rep.get("x.com.samsung.da.items")
    if not items:
        return None
    items = [dict(it) for it in items]
    items[0]["x.com.samsung.da.desired"] = str(temp_i)
    return ["temperatures", "vs", "0"], {"x.com.samsung.da.items": items}


def is_lcd_ov_wall_16k(model):
    """Exact board token used by the NV51K7770S (#572, #662)."""
    return isinstance(model, str) and model.split("|", 1)[0] == "LCD_OV_WALL_16K"


def _oven_times_body(hms, resources):
    body = {"x.com.samsung.da.operationTime": hms}
    model = ((resources or {}).get("/information/vs/0") or {}).get("x.com.samsung.da.modelNum")
    # The NV51K7770S answers a running timer edit that also sends
    # remainingTime with 4.00; operationTime alone is accepted (#662).
    if not is_lcd_ov_wall_16k(model):
        body["x.com.samsung.da.remainingTime"] = hms
    return body


def _cook_time_write(p, rep, href=None, resources=None):
    """Write the requested cook duration from minutes."""
    try:
        minutes = round(float(p))
    except (TypeError, ValueError):
        return None
    if not (0 <= minutes <= 1439):
        return None
    h, m = divmod(minutes, 60)
    hms = f"{h:02d}:{m:02d}:00"
    return ["operational", "state", "vs", "0"], _oven_times_body(hms, resources)


def _oven_stop_write(p, rep, href=None):
    """Stop with the single-resource write proven on every oven-family board."""
    return ["operational", "state", "vs", "0"], {"x.com.samsung.da.state": p}


def _oven_clear_timers_follow_up(p, rep, resources=None):
    """Best-effort second write clearing stale cook timers after Stop.

    Skipped when both timers already read zero, so an already-idle oven gets
    no extra write. The Stop itself stays `state: Ready` so a firmware that
    refuses these timer fields cannot prevent the oven from stopping.
    """
    rep = rep or {}
    timers = ("x.com.samsung.da.operationTime", "x.com.samsung.da.remainingTime")
    if not any(rep.get(field) not in (None, "", "00:00:00") for field in timers):
        return None
    return ["operational", "state", "vs", "0"], _oven_times_body("00:00:00", resources)


def _oven_mode_choices(resources):
    """Writable modes: specless ovens use the same policy as cooking preparation."""
    rep = resources.get("/mode/vs/0") or {}
    if rep.get(cook.MODE_SPEC) is None:
        return cook.startable_modes(resources)
    live = rep.get("x.com.samsung.da.supportedModes")
    # An empty list is a lower zone with its divider out (cook.share_mode_spec).
    if not live and not cook.zoned(resources):
        return list(_OVEN_MODES)
    return cook.selectable_modes(live or [])


def _oven_mode_options(resources):
    choices = _oven_mode_choices(resources)
    # Ranges (every range fixture, plus #404's) and the #277 wall oven idle
    # in NoOperation but leave it out of supportedModes; HA's select drops a
    # current option that isn't in the list, so the idle state showed as
    # Unknown. Listing it makes it selectable too, which _oven_mode_validate
    # turns into a user-facing error rather than a silent no-op.
    if "NoOperation" not in choices:
        choices.insert(0, "NoOperation")
    rep = resources.get("/mode/vs/0") or {}
    current = cook.current_mode(resources)
    # HA needs a panel-started program in the list to display it. The writer
    # uses only _oven_mode_choices, so this does not enable a write of it.
    if rep.get(cook.MODE_SPEC) is None and current and current not in choices:
        choices.append(current)
    return choices


def _oven_mode_validate(p, rep, resources):
    """NoOperation is what the oven reports while idle; it is in the select
    so the idle state displays, not because the oven accepts it as a mode
    (#445 review). Picking it used to fall through to _oven_mode_write's
    None and the coordinator's warning-and-return, so the user saw nothing
    happen. Other values pass through to the writer or cooking preparation
    checks."""
    if p == "NoOperation":
        return "oven_mode_idle_not_selectable"
    return None


def _oven_mode_write(p, rep, href=None, resources=None):
    # The cavity's view, not its raw rep: a zoned lower cavity's modes come
    # from the board's modeSpec (cook.share_mode_spec).
    resources = resources or {}
    view = {**resources, "/mode/vs/0": resources.get("/mode/vs/0") or rep}
    if p == "NoOperation" or p not in _oven_mode_choices(view):
        return None
    return ["mode", "vs", "0"], {"x.com.samsung.da.modes": [p]}


def _option_is_on(prefix):
    """value_fn for an on/off token; the NV9900J spells it lowercase (#1189)."""
    return lambda opts: (_option_value(opts, prefix) or "").lower() == "on"


def _option_switch_write(prefix):
    """Factory for a single-token on/off options-array write -- lamp, sound,
    fast_preheat, natural_steam, energy_saving, and cooktop_on_alert were all
    a byte-for-byte copy of this same shape, one per prefix. The value keeps
    the case the board reports it in."""

    def write(p, rep, href=None):
        if p not in ("On", "Off"):
            return None
        options = rep.get("x.com.samsung.da.options")
        if not options:
            return None
        if (_option_value(options, prefix) or "").islower():
            p = p.lower()
        return ["mode", "vs", "0"], {
            "x.com.samsung.da.options": _option_write(prefix, p),
        }

    return write


# The NI9100DW range reports one AmbientLightingColor_ token and no list of
# supported colors; these three are the ones its SmartThings app offers, each
# written and seen to change the light on that range.
_AMBIENT_LIGHT_COLORS = ("Natural", "Cool", "Warm")


def _ambient_light_write(p, rep, href=None):
    if not isinstance(p, bool) or not rep.get("x.com.samsung.da.options"):
        return None
    return ["mode", "vs", "0"], {
        "x.com.samsung.da.options": _option_write("AmbientLighting", "On" if p else "Off"),
    }


def _ambient_light_color_write(p, rep, href=None):
    if p not in _AMBIENT_LIGHT_COLORS or not rep.get("x.com.samsung.da.options"):
        return None
    return ["mode", "vs", "0"], {
        "x.com.samsung.da.options": _option_write("AmbientLightingColor", p),
    }


def _mode_setpoint_bounds(rep, resources):
    """The current (or held) mode's own range from modeSpec; None falls
    back to the static per-unit bounds below."""
    bounds = cook.temp_bounds(resources)
    return tuple(float(b) for b in bounds) if bounds else None


def _cook_time_bounds(rep, resources):
    """Before a start, the held mode's own time limits in whole minutes.
    Mid-cook the static 0-1439 stays: those writes predate modeSpec and are
    known to hold."""
    if not cook.operation_ready(resources):
        return None
    spec = cook.mode_specs(resources).get(cook.current_mode(resources) or "")
    if spec is None or spec.time_max is None:
        return None
    return float(-(-(spec.time_min or 0) // 60)), float(spec.time_max // 60), 1.0


START_COOKING_BUTTON = ButtonDesc(
    key="start_cooking",
    icon="mdi:play",
    cook_param=cook.PARAM_START,
    exists_fn=cook.can_start,
)

OVEN_STOP_BUTTON = ButtonDesc(
    key="stop",
    field="",
    payload="Ready",
    icon="mdi:stop",
    needs_remote_control=False,
    write_fn=_oven_stop_write,
    follow_up_fn=_oven_clear_timers_follow_up,
)


# ---------------------------------------------------------------------------
# Capabilities
# ---------------------------------------------------------------------------

OVEN_OPERATIONAL_STATE = Capability(
    href="/operational/state/vs/0",
    poll_tier="hot",
    entities=(
        SensorDesc(
            key="machine_state",
            field="x.com.samsung.da.state",
            icon="mdi:stove",
            device_class="enum",
            options=("idle", "active", "pause"),
            translation_key="machine_state",
            value_fn=_to_ocf,
        ),
        BinarySensorDesc(
            key="cycle_active",
            field="x.com.samsung.da.state",
            device_class="running",
            value_fn=lambda v: _SAMSUNG_STATE_TO_OCF.get(v) == "active",
        ),
        # Range firmware parks progressPercentage at 1 while Ready (every range
        # fixture, the TP2X wall oven) and still reads 1 one second into a
        # timed bake (#183's cook-started dump). Same not-active-means-0 rule
        # as operational.py's shared sensor.
        SensorDesc(
            key="progress_percentage",
            unit="%",
            state_class="measurement",
            rep_fn=lambda rep: (
                0
                if _SAMSUNG_STATE_TO_OCF.get(rep.get("x.com.samsung.da.state")) != "active"
                else _percent(rep.get("x.com.samsung.da.progressPercentage"))
            ),
        ),
        SensorDesc(
            key="operation_time_minutes",
            field="x.com.samsung.da.operationTime",
            unit="min",
            state_class="measurement",
            value_fn=_op_minutes,
        ),
        SensorDesc(
            key="finish_time",
            device_class="timestamp",
            hysteresis=True,
            rep_fn=_finish_time,
        ),
        NumberDesc(
            key="cook_time",
            mode="box",
            field="x.com.samsung.da.operationTime",
            unit="min",
            native_min=0,
            native_max=1439,
            step=1.0,
            icon="mdi:timer",
            bounds_fn=_cook_time_bounds,
            value_fn=_op_minutes,
            write_fn=_cook_time_write,
            cook_param=cook.PARAM_DURATION,
        ),
        OVEN_STOP_BUTTON,
        START_COOKING_BUTTON,
    ),
)

OVEN_CAVITY = Capability(
    href="/oven/vs/0",
    poll_tier="hot",
    entities=(
        # Ready and Preheat from the fixtures, Cooking and Finish from issue
        # #183's dumps of a timed bake; an unseen value passes through raw via
        # sensor.py's options property.
        SensorDesc(
            key="oven_state",
            field="x.com.samsung.da.state",
            device_class="enum",
            options=("ready", "preheat", "cooking", "finish"),
            value_fn=lambda v: v.lower() if isinstance(v, str) else v,
        ),
    ),
)


def _oven_temp_unit(rep):
    """Same shape/risk as fridge.py's TEMPERATURES_FALLBACK: this aggregate
    `/temperatures/vs/0` items[] resource carries a per-item `unit` field
    that was previously hardcoded away (issue #7). Keeps the verified '°C'
    default when the field is absent, but reads it live -- issue #44's
    range dump is the first to report 'Fahrenheit' here."""
    items = rep.get("x.com.samsung.da.items") or []
    unit = items[0].get("x.com.samsung.da.unit") if items else None
    return normalize_temp_unit(unit, default="°C")


_PROBE_ITEM_ID = "1"


def _probe_item(rep):
    """The food probe's entry in `/temperatures/vs/0`'s items[], or None.

    Keyed by id rather than array position: #490's probe cavity alone has
    item 1 with increment 1 against the cavity's 5. Confirmed on the
    NV51K7770S with a 150°F target and 107°F current reading (#665).
    """
    for item in rep.get("x.com.samsung.da.items") or []:
        if item.get("x.com.samsung.da.id") == _PROBE_ITEM_ID:
            return item
    return None


def _probe_field(rep, field):
    item = _probe_item(rep)
    return _int(item.get(field)) if item else None


def _probe_target_bounds(rep, resources=None):
    """(min, max, step) of the probe target from the board's own modeSpec."""
    return cook.probe_bounds(resources) if resources else None


def _probe_target_writable(rep, resources):
    """A probe is plugged in, the board declares a probe range (none without a
    modeSpec does) and a cook is under way. The probe's target is a second write
    after the cavity's own, so it is never offered while the oven is idle."""
    return (
        _probe_connected(rep, resources)
        and cook.probe_bounds(resources) is not None
        and not cook.is_idle(resources)
    )


def _probe_target_write(p, rep, href=None, resources=None):
    """Write the probe's target as item 1 of /temperatures/vs/0 on its own,
    with the item's unit. Item 0 is the cavity's setpoint and is left alone."""
    try:
        temp = float(p)
    except (TypeError, ValueError):
        return None
    item = _probe_item(rep)
    bounds = _probe_target_bounds(rep, resources)
    if item is None or bounds is None or cook.is_idle(resources or {}):
        return None
    min_v, max_v, step_v = bounds
    value = int(round(temp / step_v) * step_v)
    if not (min_v <= value <= max_v):
        return None
    body_item = {"x.com.samsung.da.id": _PROBE_ITEM_ID, "x.com.samsung.da.desired": str(value)}
    unit = item.get("x.com.samsung.da.unit")
    if unit:
        body_item["x.com.samsung.da.unit"] = unit
    return ["temperatures", "vs", "0"], {"x.com.samsung.da.items": [body_item]}


def _probe_temp_unit(rep):
    item = _probe_item(rep)
    unit = item.get("x.com.samsung.da.unit") if item else None
    return normalize_temp_unit(unit, default="°C")


def _probe_connected(rep, resources):
    """True only while a probe is actually plugged in.

    An empty socket can still report zero readings, so use the
    `meatprobe_<state>` token in `/mode/vs/0`'s options[]. The NV51K7770S
    confirms connected/disconnected; retain the non-disconnected gate for
    other boards.
    """
    if _probe_item(rep) is None:
        return False
    mode = resources.get("/mode/vs/0") or {}
    state = _option_value(mode.get("x.com.samsung.da.options"), "meatprobe")
    return state is not None and state.lower() != "disconnected"


def _bounds_for_unit(unit):
    """(min, max, step) for `unit` -- see the SETPOINT_*_C/_F constants
    above for provenance. Bounds must track the unit shown by unit_fn, or
    the HA slider's range silently mismatches its own displayed unit."""
    if unit == "°F":
        return SETPOINT_MIN_F, SETPOINT_MAX_F, SETPOINT_STEP_F
    return SETPOINT_MIN_C, SETPOINT_MAX_C, SETPOINT_STEP_C


def _setpoint_bounds(rep):
    return _bounds_for_unit(_oven_temp_unit(rep))


OVEN_SETPOINT = Capability(
    href="/temperatures/vs/0",
    poll_tier="hot",
    entities=(
        # NumberDesc first — test_oven_setpoint_write_is_read_modify_write uses entities[0]
        NumberDesc(
            key="oven_setpoint",
            mode="box",
            field="x.com.samsung.da.items",
            device_class="temperature",
            unit_fn=_oven_temp_unit,
            native_min=float(SETPOINT_MIN_C),
            native_max=float(SETPOINT_MAX_C),
            step=float(SETPOINT_STEP_C),
            icon="mdi:thermometer-chevron-up",
            native_min_fn=lambda rep: float(_setpoint_bounds(rep)[0]),
            native_max_fn=lambda rep: float(_setpoint_bounds(rep)[1]),
            step_fn=lambda rep: float(_setpoint_bounds(rep)[2]),
            bounds_fn=_mode_setpoint_bounds,
            value_fn=lambda items: _setpoint(
                items[0].get("x.com.samsung.da.desired") if items else None
            ),
            write_fn=_oven_setpoint_write,
            cook_param=cook.PARAM_TEMPERATURE,
        ),
        SensorDesc(
            key="current_temp_c",
            device_class="temperature",
            state_class="measurement",
            unit_fn=_oven_temp_unit,
            rep_fn=_current_temp,
        ),
        # The food probe rides in the same items[] array as items[1], which
        # was being dropped (issue #490 -- only items[0] was ever read).
        SensorDesc(
            key="food_probe_temp",
            dynamic_presence=True,
            device_class="temperature",
            state_class="measurement",
            unit_fn=_probe_temp_unit,
            exists_fn=_probe_connected,
            rep_fn=lambda rep: _probe_field(rep, "x.com.samsung.da.current"),
        ),
        SensorDesc(
            key="food_probe_setpoint",
            dynamic_presence=True,
            device_class="temperature",
            unit_fn=_probe_temp_unit,
            entity_category="diagnostic",
            exists_fn=_probe_connected,
            rep_fn=lambda rep: _probe_field(rep, "x.com.samsung.da.desired"),
        ),
        # Item 1 alone is accepted mid-cook on an NV7000BS. It follows the
        # cavity's setpoint, which idle ovens discard, so it exists only mid-cook.
        NumberDesc(
            key="food_probe_target",
            dynamic_presence=True,
            mode="box",
            field="x.com.samsung.da.items",
            device_class="temperature",
            unit_fn=_probe_temp_unit,
            icon="mdi:thermometer-probe",
            exists_fn=_probe_target_writable,
            bounds_fn=_probe_target_bounds,
            value_fn=lambda items: next(
                (
                    _int(i.get("x.com.samsung.da.desired"))
                    for i in items or []
                    if i.get("x.com.samsung.da.id") == _PROBE_ITEM_ID
                ),
                None,
            ),
            write_fn=_probe_target_write,
        ),
    ),
)

# OCF-standard temperature pair, as a fallback behind the vendor array
# above (issue #490): the ARTIK051 wall oven reports both, and the vendor
# array is the superset there (unit, setpoint increment, cavity and probe
# in one rep, and the only proven write contract). So these bind the hrefs
# -- which is what keeps them out of `unbound_hrefs` -- but stand down
# while it is present, as common.py's POWER_VS_FALLBACK does in reverse.
#
# Exact hrefs, not an href_prefix pattern: `discover()` only clears an
# href that an exact-href capability claims, so a declining pattern cap
# would leave the gap open. They share the vendor entities' keys, so at
# most one materializes and the unique_ids match either way.

_VENDOR_TEMPS_HREF = "/temperatures/vs/0"


def _no_vendor_temps(rep, resources):
    return _VENDOR_TEMPS_HREF not in resources


def _ocf_temp_unit(rep):
    """OCF's own `units` field ('C'/'F'), not the vendor `unit` spelling."""
    return normalize_temp_unit(rep.get("units"), default="°C")


def _ocf_setpoint_bounds(rep):
    return _bounds_for_unit(_ocf_temp_unit(rep))


def _ocf_probe_connected(rep, resources):
    """The same socket gate `_probe_connected` applies to the vendor array,
    read here off `/mode/vs/0` alone -- an empty socket reports a live 0 on
    these hrefs too, and a permanent 0 degree probe is what the gate is
    for."""
    mode = resources.get("/mode/vs/0") or {}
    state = _option_value(mode.get("x.com.samsung.da.options"), "meatprobe")
    return state is not None and state.lower() != "disconnected"


def _ocf_setpoint_write(p, rep, href=None):
    """Write the OCF resource directly -- reached only on a board with no
    vendor array to RMW, so there is no `/temperatures/vs/0` fallback to
    prefer the way fridge.py's `_temp_setpoint_write` has. Unconfirmed on
    hardware: no dump in the corpus has this pair without the vendor one.
    """
    if not href:
        return None
    return ([s for s in href.strip("/").split("/") if s], {"temperature": round(float(p))})


OVEN_TEMP_CURRENT_OCF = Capability(
    href="/temperature/current/cook/0",
    match_fn=_no_vendor_temps,
    poll_tier="hot",
    entities=(
        SensorDesc(
            key="current_temp_c",
            field="temperature",
            device_class="temperature",
            state_class="measurement",
            unit_fn=_ocf_temp_unit,
        ),
    ),
)

OVEN_TEMP_DESIRED_OCF = Capability(
    href="/temperature/desired/cook/0",
    match_fn=_no_vendor_temps,
    poll_tier="hot",
    entities=(
        NumberDesc(
            key="oven_setpoint",
            field="temperature",
            device_class="temperature",
            unit_fn=_ocf_temp_unit,
            native_min=float(SETPOINT_MIN_C),
            native_max=float(SETPOINT_MAX_C),
            step=float(SETPOINT_STEP_C),
            native_min_fn=lambda rep: float(_ocf_setpoint_bounds(rep)[0]),
            native_max_fn=lambda rep: float(_ocf_setpoint_bounds(rep)[1]),
            step_fn=lambda rep: float(_ocf_setpoint_bounds(rep)[2]),
            icon="mdi:thermometer-chevron-up",
            write_fn=_ocf_setpoint_write,
        ),
    ),
)

OVEN_PROBE_CURRENT_OCF = Capability(
    href="/temperature/current/prob/0",
    match_fn=_no_vendor_temps,
    poll_tier="hot",
    entities=(
        SensorDesc(
            key="food_probe_temp",
            dynamic_presence=True,
            field="temperature",
            device_class="temperature",
            state_class="measurement",
            unit_fn=_ocf_temp_unit,
            exists_fn=_ocf_probe_connected,
        ),
    ),
)

OVEN_PROBE_DESIRED_OCF = Capability(
    href="/temperature/desired/prob/0",
    match_fn=_no_vendor_temps,
    poll_tier="hot",
    entities=(
        SensorDesc(
            key="food_probe_setpoint",
            dynamic_presence=True,
            field="temperature",
            device_class="temperature",
            entity_category="diagnostic",
            unit_fn=_ocf_temp_unit,
            exists_fn=_ocf_probe_connected,
        ),
    ),
)

OVEN_DOOR = Capability(
    href="/doors/vs/0",
    poll_tier="hot",
    entities=(
        BinarySensorDesc(
            key="door_open",
            field="x.com.samsung.da.items",
            device_class="door",
            value_fn=lambda items: (
                items[0].get("x.com.samsung.da.openState") == "Open" if items else None
            ),
        ),
    ),
)


def _is_lower_cavity(rep, resources):
    """The same signal coordinator._cavity_label names the device by."""
    return cook.cavity(resources) == "Lower"


OVEN_CONNECTED = Capability(
    href="/connected/vs/0",
    poll_tier="warm",
    entities=(
        # A lower cavity's copy of this field is the divider below, so it is
        # not also shown as a connectivity sensor there.
        BinarySensorDesc(
            key="cloud_connected",
            field="x.com.samsung.da.connected",
            device_class="connectivity",
            entity_category="diagnostic",
            exists_fn=lambda rep, resources: not _is_lower_cavity(rep, resources),
            value_fn=lambda v: v == "On",
        ),
        # On a lower cavity this flag is whether the divider is in, which
        # SmartThings reports as ovenCavityStatus: On with the upper cavity
        # offering only Upper* modes (issue #324), Off with whole-oven modes.
        BinarySensorDesc(
            key="divider",
            field="x.com.samsung.da.connected",
            icon="mdi:view-split-horizontal",
            exists_fn=_is_lower_cavity,
            value_fn=lambda v: {"On": True, "Off": False}.get(v),
        ),
    ),
)

# Static cavity capability metadata -- no per-cavity data varies at runtime
# on any dump seen so far. Bound with no entities purely for coverage.
OVEN_SPEC = Capability(href="/oven/spec/vs/0")

# Quick-recipe display blob (combi microwave, issue #121) -- every field
# blank on the only dump seen, no documented write contract.
OVEN_RECIPE_COOK = Capability(href="/recipe/cook/vs/0")

OVEN_MODE = Capability(
    href="/mode/vs/0",
    poll_tier="warm",
    entities=(
        # SelectDesc first — test_oven_mode_options_nonempty uses entities[0]
        SelectDesc(
            key="oven_mode",
            field="x.com.samsung.da.modes",
            icon="mdi:tune",
            options=_oven_mode_options,
            value_fn=lambda v: v[0] if v else None,
            write_fn=_oven_mode_write,
            validate_fn=_oven_mode_validate,
            cook_param=cook.PARAM_MODE,
        ),
        BinarySensorDesc(
            key="reservoir_open",
            field="x.com.samsung.da.options",
            device_class="opening",
            icon="mdi:cup-water",
            exists_fn=_has_reservoir,
            value_fn=_reservoir_open,
        ),
        # No exists_fn on the NV7000BS-class board this was proven against
        # (UpperLamp_ is always in its options[]) -- but issue #300's
        # steam-oven-class WALLOVEN board's options[] has no UpperLamp_
        # token at all, so this was a phantom, always-off, write-does-
        # nothing switch there. Same fastpreheat/NaturalSteam-class gap
        # issue #183 already fixed on the other switches below.
        # Lamp, sound and energy_saving waive Remote Control, as
        # the SmartThings app does (issues #183, #500; the lamp write is
        # proven with it off, see the module docstring). None of them heats
        # or starts anything, and the coordinator reads each one back and
        # reports it if the oven dropped it. fast_preheat, natural_steam,
        # cooktop_on_alert, mode, setpoint and cook time stay gated.
        SwitchDesc(
            key="lamp",
            field="x.com.samsung.da.options",
            icon="mdi:track-light",
            exists_fn=_has_option("UpperLamp"),
            value_fn=lambda opts: _option_value(opts, "UpperLamp") == "On",
            write_fn=_option_switch_write("UpperLamp"),
            needs_remote_control=False,
        ),
        # The NI9100DW range's ambient lighting and its two settings. Every
        # value of all three was written with Remote Control on and changed
        # the range (the link switch shown toggling in the SmartThings app).
        # Untried with Remote Control off, so these stay gated for now.
        LightDesc(
            key="ambient_light",
            field="x.com.samsung.da.options",
            icon="mdi:led-strip-variant",
            exists_fn=_has_option("AmbientLighting"),
            value_fn=lambda opts: _option_value(opts, "AmbientLighting") == "On",
            write_fn=_ambient_light_write,
        ),
        SelectDesc(
            key="ambient_light_color",
            field="x.com.samsung.da.options",
            icon="mdi:palette",
            entity_category="config",
            options=_AMBIENT_LIGHT_COLORS,
            exists_fn=_has_option("AmbientLightingColor"),
            value_fn=lambda opts: _option_value(opts, "AmbientLightingColor"),
            write_fn=_ambient_light_color_write,
        ),
        # The app's "Link to On/Off State": on, the ambient light follows the
        # range's power; off, it stays lit with the range off.
        SwitchDesc(
            key="ambient_light_follows_power",
            field="x.com.samsung.da.options",
            icon="mdi:link-variant",
            entity_category="config",
            exists_fn=_has_option("LinkToPowerAndAmbientLighting"),
            value_fn=lambda opts: _option_value(opts, "LinkToPowerAndAmbientLighting") == "On",
            write_fn=_option_switch_write("LinkToPowerAndAmbientLighting"),
        ),
        SwitchDesc(
            key="sound",
            field="x.com.samsung.da.options",
            icon="mdi:volume-high",
            entity_category="config",
            exists_fn=_has_option("Sound"),
            prune_when_excluded=True,
            value_fn=lambda opts: _option_value(opts, "Sound") == "On",
            write_fn=_option_switch_write("Sound"),
            needs_remote_control=False,
        ),
        SwitchDesc(
            key="fast_preheat",
            field="x.com.samsung.da.options",
            icon="mdi:fire",
            exists_fn=_has_option("fastpreheat"),
            value_fn=_option_is_on("fastpreheat"),
            write_fn=_option_switch_write("fastpreheat"),
        ),
        SwitchDesc(
            key="natural_steam",
            field="x.com.samsung.da.options",
            icon="mdi:kettle-steam",
            exists_fn=_has_option("NaturalSteam"),
            value_fn=lambda opts: _option_value(opts, "NaturalSteam") == "On",
            write_fn=_option_switch_write("NaturalSteam"),
        ),
        # 120-hour energy-saving standby (issue #183): confirmed present in
        # this unit's options[] -- unlike fast_preheat/natural_steam above,
        # this token is real on this hardware, just previously unbound.
        SwitchDesc(
            key="energy_saving",
            field="x.com.samsung.da.options",
            icon="mdi:leaf",
            entity_category="config",
            exists_fn=_has_option("EnergySaving"),
            value_fn=lambda opts: _option_value(opts, "EnergySaving") == "On",
            write_fn=_option_switch_write("EnergySaving"),
            needs_remote_control=False,
        ),
        # Cooktop-on alert (issue #183): also confirmed present
        # (BurnerOnAlert_Off) though the reporter noted it mainly matters for
        # the SmartThings app's own alerting, not local automation.
        SwitchDesc(
            key="cooktop_on_alert",
            field="x.com.samsung.da.options",
            icon="mdi:alert-circle-outline",
            entity_category="config",
            exists_fn=_has_option("BurnerOnAlert"),
            value_fn=lambda opts: _option_value(opts, "BurnerOnAlert") == "On",
            write_fn=_option_switch_write("BurnerOnAlert"),
        ),
    ),
)
