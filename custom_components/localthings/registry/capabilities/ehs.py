"""Capabilities for the Samsung EHS (Eco Heating System) air-to-water heat
pump family (TP1X_DA_AC_EHS-class, model TP1X_DA_AC_EHS_01001_0000).

An EHS unit runs two independently-controlled loops off one outdoor unit:
space heating/cooling ("zone1", through /mode/vs/0, /power/vs/0,
/temperatures/indoor/vs/0) and domestic hot water ("dhw", through
/mode/dhw/vs/0, /power/dhw/vs/0, /temperatures/dhw/vs/0). There's no shared
vocabulary with the room-AC family in airconditioner.py beyond the DA_AC_
board prefix -- EHS reports its own /mode/*/vs/0 and /temperatures/*/vs/0
shapes, not airconditioner.py's HREF_MODE/HREF_TEMP* OCF-pattern hrefs.

Each space-heating zone is an HA climate entity (issue #581), as in HA
core's smartthings integration: the zone's own power and temperature plus
the shared /mode/vs/0. zone1's older switch/select/number stay for existing
installs, disabled by default. dhw is a water_heater.py entity (see DHW
below). Both follow airconditioner.py's primary-resource-plus-sibling-reads
pattern.

Verified against a real TP1X_DA_AC_EHS_01001_0000 diagnostics dump
(firmware AEH-WW-TP1-22-AE6000_17260402, TizenRT 3.1 / DAWIT 2.0).
"""

from dataclasses import replace
from math import isfinite

from ..capability import Capability
from ..entities import (
    BinarySensorDesc,
    NumberDesc,
    SelectDesc,
    SensorDesc,
    SwitchDesc,
    WaterHeaterDesc,
    ZoneClimateDesc,
)
from . import common
from .common import lifetime_wh_to_kwh, normalize_temp_unit


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _first_mode(rep):
    """Representative scalar for a mode select -- `modes` is a single-element
    list on every dump seen, mirroring airconditioner._first_mode."""
    modes = rep.get("x.com.samsung.da.modes")
    if isinstance(modes, (list, tuple)):
        return modes[0] if modes else None
    return modes


def encode_like(value, sample):
    """`value` in the JSON type of `sample`, the field's last reported value.
    The MIM-H04EN answers 2.04 to a string setpoint but applies only a number,
    while the TP1X boards report strings (docs/investigations/ehs-mim-h04en-setpoints.md)."""
    if isinstance(sample, float):
        return float(value)
    if isinstance(sample, int) and not isinstance(sample, bool):
        number = float(value)
        return int(number) if number.is_integer() else number
    return str(float(value))


def _temp_unit(rep):
    return normalize_temp_unit(rep.get("x.com.samsung.da.unit"), "°C")


# The MIM-H04EN reports -1000/-1000 while the panel locks the zone setpoint
# (Auto, i.e. water law), #682 fixture and docs/investigations/ehs-mim-h04en-setpoints.md.
BOUND_SENTINEL = -1000.0


def setpoint_bounds(rep):
    """The resource's own (minimum, maximum) pair, or None. Both ends
    together or neither -- a board reporting only one would otherwise pair a
    real bound with an invented default, silently wrong."""
    lo = _num(rep.get("x.com.samsung.da.minimum"))
    hi = _num(rep.get("x.com.samsung.da.maximum"))
    if lo is None or hi is None or lo <= BOUND_SENTINEL or hi <= BOUND_SENTINEL:
        return None
    return (lo, hi)


def setpoint_adjustable(rep):
    # The MIM-H04EN also greys out the setpoint button while locked, same observation.
    if rep.get("x.com.samsung.da.displaycondition.button") == "Disable":
        return False
    lo = _num(rep.get("x.com.samsung.da.minimum"))
    hi = _num(rep.get("x.com.samsung.da.maximum"))
    return not any(v is not None and v <= BOUND_SENTINEL for v in (lo, hi))


def locks_in_auto(temperature_rep):
    """Whether Auto locks this zone's setpoint: the MIM-H04EN does, and it
    reports a setpoint button; TP1X boards report none and keep theirs."""
    return "x.com.samsung.da.displaycondition.button" in temperature_rep


def zone_setpoint_adjustable(temperature_rep, mode_rep):
    """setpoint_adjustable, plus Auto on a zone that locks there. The
    MIM-H04EN keeps reporting Heat's range for ~20 s after the switch."""
    if not setpoint_adjustable(temperature_rep):
        return False
    if not locks_in_auto(temperature_rep):
        return True
    return str(_first_mode(mode_rep or {})).lower() != "auto"


def _bounds(rep, default_min, default_max):
    return setpoint_bounds(rep) or (default_min, default_max)


def _step(rep, default):
    """`is None`, not `or` -- `or` collapses a genuine 0 (issue #160)."""
    step = _num(rep.get("x.com.samsung.da.increment"))
    return default if step is None else step


# Canonical zone hrefs. Mode is device-wide: zone2 has no /mode/zone2/vs/0
# on issue #581's board, so both zones' climate entities share /mode/vs/0.
HREF_ZONE_MODE = "/mode/vs/0"
HREF_ZONE1_POWER = "/power/vs/0"
HREF_ZONE1_TEMPERATURE = "/temperatures/indoor/vs/0"
HREF_ZONE2_POWER = "/power/zone2/vs/0"
HREF_ZONE2_TEMPERATURE = "/temperatures/zone2/indoor/vs/0"


def _segs(href):
    return href.strip("/").split("/")


def _zone_write(power_href, temperature_href):
    """(kind, value) -> (path_segs, body) for one zone's climate entity, same
    contract as _dhw_write below."""

    def write(payload, rep, href=None):
        kind, value = payload
        if kind == "power":
            return (_segs(power_href), {"x.com.samsung.da.power": "On" if value else "Off"})
        if kind == "mode":
            return (_segs(HREF_ZONE_MODE), {"x.com.samsung.da.modes": [value]})
        if kind == "temperature":
            # Already encoded by the entity, see encode_like.
            return (_segs(temperature_href), {"x.com.samsung.da.desired": value})
        return None

    return write


def _zone_climate(key, power_href, temperature_href):
    return ZoneClimateDesc(
        key=key,
        # Representative scalar for the snapshot; the entity reads its
        # siblings itself, like DHW's rep_fn below.
        field="x.com.samsung.da.desired",
        value_fn=_num,
        power_href=power_href,
        mode_href=HREF_ZONE_MODE,
        temperature_href=temperature_href,
        write_fn=_zone_write(power_href, temperature_href),
    )


def _zone_temperature_sensor(key):
    return SensorDesc(
        key=key,
        field="x.com.samsung.da.current",
        device_class="temperature",
        unit_fn=_temp_unit,
        state_class="measurement",
        value_fn=_num,
    )


ZONE_POWER = Capability(
    href=HREF_ZONE1_POWER,
    poll_tier="warm",
    entities=(
        SwitchDesc(
            key="zone_power",
            field="x.com.samsung.da.power",
            icon="mdi:radiator",
            enabled_default=False,
            value_fn=lambda v: v == "On",
            write_fn=lambda p, rep, href=None: (
                ["power", "vs", "0"],
                {"x.com.samsung.da.power": "On" if p == "On" else "Off"},
            ),
        ),
    ),
)

ZONE_MODE = Capability(
    href=HREF_ZONE_MODE,
    poll_tier="warm",
    entities=(
        SelectDesc(
            key="zone_mode",
            rep_fn=_first_mode,
            enabled_default=False,
            icon="mdi:sun-snowflake-variant",
            options_field="x.com.samsung.da.supportedModes",
            write_fn=lambda p, rep, href=None: (
                ["mode", "vs", "0"],
                {"x.com.samsung.da.modes": [p]},
            ),
        ),
    ),
)


def _water_law_offset(key):
    """The weather-compensation offset added to the water-law flow setpoint.
    A temperature *difference*: no device class, so Home Assistant doesn't
    convert it like an absolute temperature for °F users (#795 review)."""
    return SensorDesc(
        key=key,
        field="x.com.samsung.da.offset",
        unit_fn=_temp_unit,
        entity_category="diagnostic",
        enabled_default=False,
        value_fn=_num,
    )


# type=Water/unit=Celsius on this dump names the space-heating loop's flow/
# room setpoint, not a literal water temperature -- EHS zone control is
# leaving-water-temperature-based, same convention as the dhw loop below.
ZONE_TEMPERATURE = Capability(
    href=HREF_ZONE1_TEMPERATURE,
    poll_tier="warm",
    entities=(
        _zone_temperature_sensor("zone_temperature"),
        _zone_climate("zone_climate", HREF_ZONE1_POWER, HREF_ZONE1_TEMPERATURE),
        _water_law_offset("zone_water_law_offset"),
        NumberDesc(
            key="zone_target_temperature",
            field="x.com.samsung.da.desired",
            device_class="temperature",
            unit_fn=_temp_unit,
            entity_category="config",
            enabled_default=False,
            value_fn=_num,
            native_min_fn=lambda rep: _bounds(rep, 5.0, 30.0)[0],
            native_max_fn=lambda rep: _bounds(rep, 5.0, 30.0)[1],
            step_fn=lambda rep: _step(rep, 0.5),
            validate_fn=lambda p, rep, resources: (
                None
                if zone_setpoint_adjustable(rep, resources.get(HREF_ZONE_MODE))
                else "setpoint_not_adjustable"
            ),
            write_fn=lambda p, rep, href=None: (
                ["temperatures", "indoor", "vs", "0"],
                {"x.com.samsung.da.desired": encode_like(p, rep.get("x.com.samsung.da.desired"))},
            ),
        ),
    ),
)

# Zone 2 (issue #581, TP1X_DA_AC_EHS_01002_0000): same fields as zone1's,
# minus the temperature unit, which _temp_unit defaults to Celsius. Writes
# mirror zone1's and need live confirmation.
ZONE2_TEMPERATURE = Capability(
    href=HREF_ZONE2_TEMPERATURE,
    poll_tier="warm",
    entities=(
        _zone_temperature_sensor("zone2_temperature"),
        _zone_climate("zone2_climate", HREF_ZONE2_POWER, HREF_ZONE2_TEMPERATURE),
        _water_law_offset("zone2_water_law_offset"),
    ),
)
ZONE2_POWER = Capability(href=HREF_ZONE2_POWER, poll_tier="warm")

# Canonical dhw resource hrefs. water_heater.py binds HREF_DHW_MODE via DHW
# below and reads the sibling power/temperature hrefs off the coordinator
# snapshot -- same primary-plus-siblings shape as airconditioner.py's
# HREF_MODE/CLIMATE_CONSUMED_HREFS.
HREF_DHW_POWER = "/power/dhw/vs/0"  # on/off
HREF_DHW_MODE = "/mode/dhw/vs/0"  # primary (bound by DHW) -- current_operation
HREF_DHW_TEMPERATURE = "/temperatures/dhw/vs/0"  # current/target temperature

DHW_CONSUMED_HREFS = [HREF_DHW_POWER, HREF_DHW_TEMPERATURE]


def _dhw_write(payload, rep, href=None):
    """Map a (kind, value) command from the water_heater platform to the
    (path_segs, body) for that one sub-write -- same contract as
    airconditioner._climate_write, across the dhw loop's three resources."""
    kind, value = payload
    if kind == "power":
        return (["power", "dhw", "vs", "0"], {"x.com.samsung.da.power": "On" if value else "Off"})
    if kind == "mode":
        return (["mode", "dhw", "vs", "0"], {"x.com.samsung.da.modes": [value]})
    if kind == "temperature":
        # Already encoded by the entity, see encode_like.
        return (["temperatures", "dhw", "vs", "0"], {"x.com.samsung.da.desired": value})
    return None


DHW = Capability(
    href=HREF_DHW_MODE,
    poll_tier="warm",
    entities=(
        WaterHeaterDesc(
            key="water_heater", translation_key="dhw", rep_fn=_first_mode, write_fn=_dhw_write
        ),
    ),
)

# Power and temperature are read by the composite DHW entity above, not
# given their own entities -- coverage-only caps so discover() reports no
# gap (see airconditioner.py's CLIMATE_CONSUMED_HREFS).
DHW_CONSUMED = [Capability(href=h, poll_tier="warm") for h in DHW_CONSUMED_HREFS]

# Deliberately a plain config switch, not water_heater's AWAY_MODE feature.
# HA core's smartthings integration wires this same Samsung capability up
# to WaterHeaterEntityFeature.AWAY_MODE, so the divergence is worth
# stating: /option/outgoing/vs/0 is device-wide (one `away` flag covering
# zone1 too, with no dhw-scoped sibling href). Hanging it off the DHW card
# would present a device-wide setting as hot-water-only.
AWAY_MODE = Capability(
    href="/option/outgoing/vs/0",
    poll_tier="cold",
    entities=(
        SwitchDesc(
            key="away_mode",
            field="x.com.samsung.da.away",
            icon="mdi:home-export-outline",
            entity_category="config",
            value_fn=lambda v: v == "On",
            write_fn=lambda p, rep, href=None: (
                ["option", "outgoing", "vs", "0"],
                {"x.com.samsung.da.away": "On" if p == "On" else "Off"},
            ),
        ),
    ),
)

# Read on the MIM-H04EN Wi-Fi kit's heat pump (#682); the TP1X boards don't
# report these.
OUTDOOR_TEMPERATURE = Capability(
    href="/temperatures/outside/vs/0",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="outdoor_temperature",
            exists_fn=lambda rep, resources: not has_overview(resources, "outsidetemp"),
            field="x.com.samsung.da.current",
            device_class="temperature",
            state_class="measurement",
            unit="°C",
            unit_fn=_temp_unit,
            value_fn=_num,
        ),
    ),
)

# The MIM-H04EN kit reports one counter under both cumulativePower and
# cumulativeConsumption (#682), so the second would be a duplicate sensor.
ENERGY_METER = replace(
    common.ENERGY_METER,
    entities=tuple(e for e in common.ENERGY_METER.entities if e.key != "power_energy_kwh"),
)

# The heat delivered, next to /energy/consumption/vs/0's electricity used.
HEAT_GENERATED = Capability(
    href="/energy/generation/vs/0",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="heat_generated_kwh",
            field="x.com.samsung.da.cumulativeGeneration",
            device_class="energy",
            state_class="total_increasing",
            unit="kWh",
            value_fn=lifetime_wh_to_kwh,
        ),
    ),
)

CONTROLLER_STATUS = Capability(
    href="/controllerstatus/ehs/vs/0",
    poll_tier="warm",
    entities=(
        BinarySensorDesc(
            key="booster_heater",
            exists_fn=lambda rep, resources: not has_overview(resources, "boosterheater"),
            field="x.com.samsung.da.ehs.boosterHeater",
            device_class="running",
            value_fn=lambda v: v is True or v == "true",
        ),
        # Only "Room" seen so far, so the raw value rather than an enum.
        SensorDesc(
            key="three_way_valve",
            field="x.com.samsung.da.ehs.3wayValve",
            icon="mdi:valve",
            entity_category="diagnostic",
        ),
    ),
)


# MIM-E03FN reports live decimal strings (including decimal commas) here,
# unlike the integer-quantized EHS cycle temperatures.
def _overview_number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", ".")
    number = _num(value)
    return number if number is not None and isfinite(number) else None


def _overview_running(value):
    if isinstance(value, str):
        return {"on": True, "off": False}.get(value.strip().lower())
    return value if isinstance(value, bool) else None


def has_overview(resources, field):
    return "x.com.samsung.da." + field in (resources.get("/overview/vs/0") or {})


def _overview_field(field):
    return lambda rep, resources: "x.com.samsung.da." + field in rep


# The MIM-E03FN reports LPM and bar. A missing or unknown unit falls back to
# those, since Home Assistant rejects a flow or pressure sensor without one.
def _flow_unit(rep):
    unit = str(rep.get("x.com.samsung.da.waterflowunit", "")).upper()
    return {"GPM": "gal/min"}.get(unit, "L/min")


def _pressure_unit(rep):
    unit = str(rep.get("x.com.samsung.da.pressureunit", "")).lower()
    return {"psi": "psi", "kpa": "kPa", "mpa": "MPa"}.get(unit, "bar")


def _overview_temp_unit(resources):
    """The overview omits the temperature unit even on Fahrenheit systems."""
    cycle = resources.get("/ehscycle/vs/0") or {}
    unit = normalize_temp_unit(cycle.get("unit"), "")
    if unit:
        return unit
    for zone in ("outside", "indoor", "dhw"):
        rep = resources.get(f"/temperatures/{zone}/vs/0") or {}
        unit = normalize_temp_unit(rep.get("x.com.samsung.da.unit"), "")
        if unit:
            return unit
    return "°C"


def _overview_numeric(key, field, device_class, unit_fn=None):
    return SensorDesc(
        key=key,
        field="x.com.samsung.da." + field,
        exists_fn=_overview_field(field),
        device_class=device_class,
        unit_fn=unit_fn,
        resource_unit_fn=_overview_temp_unit if device_class == "temperature" else None,
        state_class="measurement",
        value_fn=_overview_number,
    )


def _overview_binary(key, field, device_class="running"):
    return BinarySensorDesc(
        key=key,
        field="x.com.samsung.da." + field,
        exists_fn=_overview_field(field),
        device_class=device_class,
        value_fn=_overview_running,
    )


EHS_OVERVIEW = Capability(
    href="/overview/vs/0",
    poll_tier="warm",
    entities=(
        _overview_numeric("flow_temperature", "compwaterouttemp", "temperature"),
        _overview_numeric("return_temperature", "compwaterintemp", "temperature"),
        _overview_numeric("flow_rate", "lpm", "volume_flow_rate", _flow_unit),
        _overview_numeric("outdoor_temperature", "outsidetemp", "temperature"),
        _overview_numeric(
            "water_pressure",
            "waterpressure",
            "pressure",
            _pressure_unit,
        ),
        _overview_binary("compressor", "comp"),
        _overview_binary("water_pump", "waterpump"),
        _overview_binary("backup_heater", "heater"),
        _overview_binary("booster_heater", "boosterheater"),
        _overview_binary("dhw_flow", "waterflowdhw", None),
        _overview_binary("zone1_flow", "waterflowzone1", None),
        SensorDesc(
            key="outdoor_operating_mode",
            field="x.com.samsung.da.outdoormode",
            exists_fn=_overview_field("outdoormode"),
            device_class="enum",
            options=("heating",),
            value_fn=lambda v: v.strip().lower() if isinstance(v, str) else None,
            icon="mdi:heat-pump",
        ),
    ),
)


# EHS-scoped coverage: opaque vendor plumbing or resources with no
# confirmed write contract on this dump. Not in the global ignored.IGNORED
# since these are EHS-only shapes needing their own verification elsewhere.
_EHS_IGNORED = [
    "/availablecontrolsets/vs/0",  # opaque hex-encoded control-set bitmap (id: EHS)
    "/da/softreset/vs/0",  # soft-reset trigger plumbing
    "/diagnosis/vs/0",  # empty {} on this dump
    "/option/dhwdisplay/vs/0",  # front-panel DHW-display show/hide, cosmetic only
    "/reserverulesets/vs/0",  # opaque hex-encoded schedule reservation blob
    "/sac/installationinfo/vs/0",  # static outdoor/indoor installation info, diagnostic only
    "/actions/zone1/vs/0",  # zone1 schedule/timer program -- unmodeled for now
    "/actions/zone2/vs/0",  # zone2 schedule/timer program -- unmodeled for now
    "/actions/dhw/vs/0",  # DHW schedule/timer program -- unmodeled for now
    "/frequencyratio/vs/0",  # compressor frequency ratio with no unit or scale (#682)
    "/subdevice/vs/0",  # the Wi-Fi kit's registration record for this heat pump (#682)
    # Listed by the MIM-E03FN but not read in its dump (#1118). Each needs a
    # captured payload and a verified write before it gets an entity.
    "/accessibility/vs/0",
    "/option/a2a/vs/0",
    "/option/emergencymode/vs/0",
    "/option/pvcontrol/vs/0",
    "/option/quiet/vs/0",
    "/subscription/vs/0",
    # Seven 130-byte binary telemetry records about five minutes apart, hex
    # encoded (#1105). Not decoded yet.
    "/rm/micomdata/vs/0",
]

COVERAGE = [Capability(href=h) for h in _EHS_IGNORED]
