"""Climate platform for Local Things.

The first composite entity in this integration: a single HA climate card
that unifies several OCF resources of a Samsung air conditioner. Unlike
every other platform here (one descriptor -> one resource field), a climate
entity reads power, HVAC mode, current/target temperature, fan (wind)
strength, swing (wind direction) and the convenient-mode preset from
*different* resources.

It binds one primary `BoundEntity` (the `/mode/vs/0` capability) so the
registry still tracks it, and reads the sibling resources straight from the
coordinator snapshot via `coordinator.resource(href)`.

Writes go through `coordinator.async_send_command(bound, (kind, value))`:
the CLIMATE capability's `write_fn` maps each `(kind, value)` payload to the
right `(path_segs, body)`, and `async_send_command` applies the optimistic
value/settle guard to that resource's own href -- not the bound
`/mode/vs/0` href -- so one descriptor drives writes across power, mode,
temperature and wind resources alike.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from homeassistant.components.climate import (
    PRESET_NONE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import LocalThingsCoordinator
from .entity import LocalThingsEntity, async_add_bound_entities
from .registry.capabilities.airconditioner import (
    HREF_AIRFLOW as AIRFLOW_HREF,
)
from .registry.capabilities.airconditioner import (
    HREF_CONVENIENT as CONVENIENT_HREF,
)

# The AC's canonical resource hrefs live in the capability module (the single
# source of truth shared with its COVERAGE caps); power prefers the OCF-standard
# href, falling back to the vendor one, mirroring common.POWER_GENERIC /
# POWER_VS_FALLBACK.
from .registry.capabilities.airconditioner import (
    HREF_MODE as MODE_HREF,
)
from .registry.capabilities.airconditioner import (
    HREF_POWER as POWER_HREF,
)
from .registry.capabilities.airconditioner import (
    HREF_POWER_VS as POWER_VS_HREF,
)
from .registry.capabilities.airconditioner import (
    HREF_TEMP_CURRENT as TEMP_CURRENT_HREF,
)
from .registry.capabilities.airconditioner import (
    HREF_TEMP_DESIRED as TEMP_DESIRED_HREF,
)
from .registry.capabilities.airconditioner import (
    HREF_TEMPS_INDOOR_VS as TEMPS_INDOOR_VS_HREF,
)
from .registry.capabilities.airconditioner import (
    HREF_TEMPS_VS as TEMPS_VS_HREF,
)
from .registry.capabilities.airconditioner import (
    HREF_WIND_DIRECTION as WIND_DIRECTION_HREF,
)
from .registry.capabilities.airconditioner import (
    HREF_WIND_OSCILLATION as WIND_OSCILLATION_HREF,
)
from .registry.capabilities.airconditioner import (
    HREF_WIND_STRENGTH as WIND_STRENGTH_HREF,
)
from .registry.capabilities.airconditioner import (
    _temperature_step,
    _temps_indoor_item,
    extend_option_code_bit,
    has_extend_option_code,
    has_heating_capacity,
    has_option_code,
    is_legacy_board,
    option_code_bit,
)
from .registry.capabilities.common import normalize_temp_unit
from .registry.entities import ClimateDesc, ZoneClimateDesc
from .zone_climate import LocalThingsZoneClimate

_LOGGER = logging.getLogger(__name__)

_MODES_FIELD = "x.com.samsung.da.modes"
_SUPPORTED_FIELD = "x.com.samsung.da.supportedModes"

# --- device code <-> HA value maps -----------------------------------------
# HVAC mode: Samsung /mode/vs/0 modes <-> HA HVACMode (excluding OFF, which is
# driven by the power resource).
_DEVICE_TO_HVAC: dict[str, HVACMode] = {
    # Cool and Dry with Auto Clean, going by the names, read as their base
    # mode (ARTIK051_DONGLE_FAC_18K, #844). Listed before 'Cool'/'Dry' so
    # those stay the reverse map's fallback.
    "CoolClean": HVACMode.COOL,
    "DryClean": HVACMode.DRY,
    "Cool": HVACMode.COOL,
    # AI Air Combo ventilator (TP1X_DA-AC-RHS-01001, #551). Listed before
    # 'Dry' so that stays the reverse map's fallback.
    "IndoorDehumidification": HVACMode.DRY,
    "Dry": HVACMode.DRY,
    # The fresh-air ventilators' fan-only modes (ACA-KR-TP2-21-AN9000, #522;
    # TP1X_DA-AC-RHS-01001, #551). Fan-only gives the climate card an on
    # state; the ventilation_mode select tells them apart. Listed before
    # 'Fan'/'Wind' so neither becomes the reverse map's fallback.
    "Purification": HVACMode.FAN_ONLY,
    "Ventilation": HVACMode.FAN_ONLY,
    "SmartVentilation": HVACMode.FAN_ONLY,
    "AutoVentilation": HVACMode.FAN_ONLY,
    "FreshAirIntake": HVACMode.FAN_ONLY,
    "IndoorPurification": HVACMode.FAN_ONLY,
    # Fan-only is spelled 'Wind' on some boards and 'Fan' on others; both map
    # to FAN_ONLY. _device_code_for_hvac() resolves the write-side code from
    # the unit's own supportedModes, so this reverse map is only a fallback
    # for a unit with no supportedModes at all. 'Fan' listed first so the
    # {v: k} comprehension below has 'Wind' win that fallback (last-key-wins,
    # preserving the original single-spelling behavior).
    "Fan": HVACMode.FAN_ONLY,
    "Wind": HVACMode.FAN_ONLY,
    # A single-setpoint "device decides" mode -> HA AUTO, not HEAT_COOL
    # (which implies a two-setpoint heat+cool range these units don't have).
    "Auto": HVACMode.AUTO,
    "Heat": HVACMode.HEAT,
}
_HVAC_TO_DEVICE = {v: k for k, v in _DEVICE_TO_HVAC.items()}

# AI-driven auto-comfort mode (issue #93, A-CAWW-TP2-20-COMMON): 'AIComfort'
# isn't a distinct thermodynamic operation like Cool/Dry/Heat, it's an AI
# overlay on the device's own 'Auto' -- the unit reports both as separate,
# mutually-exclusive supportedModes entries. hvac_mode reports AUTO (same as
# plain 'Auto') and a dedicated 'ai_comfort' preset carries the distinction.
# Not reachable via async_set_hvac_mode -- entered/left only through the
# preset, since there's no HVACMode value for it to write back to.
_AI_COMFORT_MODE = "AIComfort"
PRESET_AI_COMFORT = "ai_comfort"

# Codes in /mode/vs/0's supportedModes that are option/capability flags, not
# selectable thermodynamic operations -- dropped silently rather than
# tripping the issue #93 unmapped-code warning on every start.
#
# HOMECARE_WIZARD_V2 (issue #235, TP2X_RAC_20K) also appears in
# /configuration/vs/0's airconOptionList alongside other capability flags,
# and the unit's own current `modes` never reported it active -- consistent
# with an echoed capability flag, not a genuine mode. Unlike _AI_COMFORT_MODE,
# not modeled as a preset either: nothing confirms it's user-selectable.
_NON_HVAC_OPTION_CODES = frozenset({"HOMECARE_WIZARD_V2"})

# Seconds to let a legacy board settle into Cool before the WindFree token is
# written after it -- see _legacy_preset_needs_cool for the measurement.
_NANO_AFTER_MODE_DELAY = 3

# Fan (wind strength): device codes "0".."4" -> HA standard fan constants where
# a clean match exists so they auto-localize; "turbo" is custom (translated).
_DEVICE_TO_FAN: dict[str, str] = {
    "0": "auto",
    "1": "low",
    "2": "medium",
    "3": "high",
    "4": "turbo",
}
_FAN_TO_DEVICE = {v: k for k, v in _DEVICE_TO_FAN.items()}

# Swing (wind direction): all map onto HA standard swing constants (auto-localize).
_DEVICE_TO_SWING: dict[str, str] = {
    "Fix": "off",
    "All": "both",
    "Up_And_Low": "vertical",
    "Left_And_Right": "horizontal",  # issue #75
}
_SWING_TO_DEVICE = {v: k for k, v in _DEVICE_TO_SWING.items()}

# /wind/direction/vs/0 also carries a round cassette's airflow shapes (#1116).
# Kept apart from the scale above, which boards that list no directions get
# whole. Individual hands each flap to its own select, as on a 4-way cassette.
_DEVICE_TO_DIRECTION: dict[str, str] = {
    **_DEVICE_TO_SWING,
    "Swing": "swing",
    "Spot": "spot",
    "Mid": "mid",
    "Wide": "wide",
    "Individual": "individual",
}
_DIRECTION_TO_DEVICE = {v: k for k, v in _DEVICE_TO_DIRECTION.items()}


# Swing fallback via /wind/oscillation/vs/0 (issue #126): boards without
# WIND_DIRECTION_HREF report two independent Swing|Fix toggles instead of
# one combined code. Same HA vocabulary as _DEVICE_TO_SWING above.
def _oscillation_swing(rep: dict) -> str | None:
    vertical = rep.get("vertical")
    horizontal = rep.get("horizontal")
    if vertical is None and horizontal is None:
        return None
    v = vertical == "Swing"
    h = horizontal == "Swing"
    if v and h:
        return "both"
    if v:
        return "vertical"
    if h:
        return "horizontal"
    return "off"


def _wind_strength_label(code, rep: dict) -> str:
    """Human label for a /wind/strength/vs/0 code from the device's own
    modesName array (parallel-indexed with supportedModes), lowercased --
    used only for codes _DEVICE_TO_FAN doesn't already cover (issue #155:
    a board using codes "0"/"31"-"35" instead of the "0"-"4" scale
    _DEVICE_TO_FAN was built from, with modesName giving the real labels).
    Falls back to the raw code lowercased when modesName is absent or
    misaligned."""
    supported = rep.get("x.com.samsung.da.supportedModes") or []
    names = rep.get("x.com.samsung.da.modesName") or []
    if code in supported and len(names) == len(supported):
        return str(names[supported.index(code)]).lower()
    return str(code).lower()


# Preset (convenient mode): resolved dynamically from the device's own
# /mode/convenient/vs/0 supportedModes -- no per-model table. Device 'Off'
# maps to PRESET_NONE; every other code is exposed lowercased and labelled
# in translations, so any board's convenient modes surface without code
# changes, and an unlabelled code renders as its raw value.
def _preset_to_ha(code) -> str:
    return PRESET_NONE if code == "Off" else str(code).lower()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: LocalThingsCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_bound_entities(
        entry,
        coordinator,
        async_add_entities,
        lambda b: isinstance(b.desc, (ClimateDesc, ZoneClimateDesc)),
        lambda b: (
            LocalThingsClimate(coordinator, b)
            if isinstance(b.desc, ClimateDesc)
            else LocalThingsZoneClimate(coordinator, b)
        ),
    )


def _first(value):
    """Samsung `modes` is a single-element list on some resources, a scalar on
    others. Return the first element of a list, else the value itself."""
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _temps_vs_item(rep: dict) -> dict:
    """First item of the vendor `/temperatures/vs/0` items[] array.

    Newer AC firmware (Tizen Lite) doesn't expose the OCF-standard
    /temperature/current/0 + /temperature/desired/0 pair; it packs current/
    desired/minimum/maximum/increment/unit into this one resource's
    items[0] instead. Returns {} when absent, so callers fall through
    cleanly.
    """
    items = rep.get("x.com.samsung.da.items")
    if isinstance(items, (list, tuple)) and items and isinstance(items[0], dict):
        return items[0]
    return {}


def _same_unit(ocf_units, vendor_unit) -> bool:
    """Whether the OCF resource's `units` ('C'/'F') names the vendor item's
    `unit` ('Celsius'/'Fahrenheit')."""
    return (
        isinstance(ocf_units, str)
        and isinstance(vendor_unit, str)
        and bool(ocf_units)
        and vendor_unit[:1].upper() == ocf_units[:1].upper()
    )


class LocalThingsClimate(LocalThingsEntity, ClimateEntity):
    """Composite climate entity for a Samsung air conditioner."""

    # Opts out of the deprecated auto-added TURN_ON/OFF backwards compat.
    _enable_turn_on_off_backwards_compatibility = False

    def __init__(self, coordinator: LocalThingsCoordinator, bound) -> None:
        super().__init__(coordinator, bound)
        self._attr_name = None  # primary entity: no name suffix
        self._attr_supported_features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.FAN_MODE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        # (href, raw device code) pairs already logged by _warn_unmapped --
        # these properties are read on every refresh, so an un-deduped
        # warning would spam the log for a genuinely unrecognized code.
        self._warned_unmapped: set[tuple[str, str]] = set()

    @property
    def supported_features(self) -> ClimateEntityFeature:
        # HA renders an empty menu if a flag has no matching options; a
        # MIM-H04EN's indoor units report no presets at all (#983).
        features = self._attr_supported_features
        if self.swing_modes:
            features |= ClimateEntityFeature.SWING_MODE
        if self.preset_modes:
            features |= ClimateEntityFeature.PRESET_MODE
        return features

    # -- resource helpers ---------------------------------------------------

    # Preset codes on legacy ARTIK051 boards, learned by driving the same unit
    # through its cloud integration and reading the local token back each time:
    # Nano=windFree, Quiet, Comfort, 2Step, Speed=Fast Turbo, Off=none.
    _LEGACY_PRESET_CODES = ("Off", "Nano", "Quiet", "Comfort", "2Step", "Speed")

    # Good Sleep occupies the same Comode_ slot as the presets above, so a unit
    # running it reports Comode_Sleep -- or Comode_NanoSleep, which the board
    # will produce by itself when nano wind is asked for while the timer runs.
    # Neither is in the list above, and a preset_mode outside preset_modes is
    # not a state HA allows, so they are added for boards that have the Sleep_
    # token these codes come with.
    _LEGACY_SLEEP_PRESET_CODES = ("Sleep", "NanoSleep")

    # HVAC modes _legacy_preset_codes() has a rule for. Anything else is a mode
    # this transcription has never seen, which is the same "cannot judge" case as
    # a board that publishes no capability map -- and gets the same fallback.
    _LEGACY_KNOWN_HVAC = frozenset(
        {"Cool", "Heat", "HeatClean", "Dry", "Fan", "Wind", "Auto", _AI_COMFORT_MODE}
    )

    # Which comfort modes a legacy board offers in which HVAC mode, and which of
    # them it has at all. Both come from the appliance rather than from a table
    # per model: the unit publishes its capabilities as two bit maps in
    # /mode/vs/0's options (OptionCode, ExtendOptionCode), and its own app gates
    # each item on a bit plus the current mode. _legacy_preset_codes() below is
    # that logic, transcribed from the app's updateOptionsList() so the two can be
    # compared line by line, with the bit each rule reads named in the comment.
    #
    # Confirmed against an ARTIK051_KRAC_18K whose owner read the same lists off
    # the remote and the app: WindFree in Cool/Dry/Fan and (being an 18K model)
    # Auto but never Heat, and Fast Turbo and Comfort in Heat because oc[12] is
    # set. d'light Cool is gated the same way on oc[2], which is zero here -- and
    # the appliance refuses the token locally too.
    #
    # Single User is deliberately not modelled, though the app does gate it on
    # oc[3] / oc[11]: it has no token of its own. The app's own Single User
    # command sends `Comode_Smart` -- the Smart Saver token -- with a hardcoded
    # 24 desired alongside it, so there is nothing to write that would be
    # distinguishable from the Smart preset below, and no name to give it that
    # the appliance would recognise.

    def _legacy_preset_codes(self, hvac: str, options: list, rep: dict) -> list[str]:
        """Comfort-mode codes this unit offers in this HVAC mode.

        Derived only for boards that publish *both* capability maps. One map on
        its own is not enough: every eoc-gated rule would then read None, and
        None means "this board does not publish the map", never "the feature is
        absent". The FAC/CAC boards on record carry only the older map, with
        values small enough that RAC bit positions all read as zeros, so
        requiring both also keeps these rules inside the family they were
        documented for.

        Within the derived path, a bit that cannot be read (a malformed or
        over-wide token) is treated as permission rather than denial for the
        codes the unconditional list already carried -- losing a working preset
        to a parsing failure is worse than offering one too many. Codes that were
        never in that list (d'light) still need their bit to be explicitly set.
        """
        if (
            not has_option_code(rep)
            or not has_extend_option_code(rep)
            or hvac not in self._LEGACY_KNOWN_HVAC
        ):
            return list(self._LEGACY_PRESET_CODES)

        cool = hvac in ("Cool", _AI_COMFORT_MODE)
        heat = hvac in ("Heat", "HeatClean")
        codes = ["Off"]
        # WindFree: shown on eoc[31]; disabled in Heat, in AIComfort, and in Auto
        # unless this is an 18K model (eoc[30]), where the app switches to Cool for
        # it instead -- which is what _legacy_preset_needs_cool does.
        nano_mode_ok = not heat and hvac != _AI_COMFORT_MODE
        if hvac == "Auto":
            nano_mode_ok = extend_option_code_bit(rep, 30) is not False
        if extend_option_code_bit(rep, 31) is not False and nano_mode_ok:
            codes.append("Nano")
        if cool or (heat and option_code_bit(rep, 12) is not False):  # Fast Turbo
            codes.append("Speed")
        if cool:
            codes.append("2Step")
        if cool and option_code_bit(rep, 2):  # d'light Cool -- needs the bit set
            codes.append("DlightCool")
        # Quiet reads oc[10] with no mode condition in the app, but the owner of
        # the unit above sees it in Cool and Heat only, on the remote as well as
        # in the app -- the observation wins over the reading.
        if option_code_bit(rep, 10) is not False and (cool or heat):
            codes.append("Quiet")
        if cool or (heat and option_code_bit(rep, 12) is not False):  # Comfort
            codes.append("Comfort")
        # Smart Saver has no bit of its own and the app hides it from every single
        # RAC outright (showSaverOption = false), yet the appliance accepts it and
        # behaves as Samsung documents -- so absence from the app is not absence
        # from the hardware. Cool-only, per that documentation.
        if hvac == "Cool":
            codes.append("Smart")
        # Good Sleep, which shares this slot: the app enables it in Cool, Heat and
        # AIComfort only. Both codes, because the board turns Sleep into NanoSleep
        # by itself when WindFree is running.
        if (cool or heat) and any(
            isinstance(option, str) and option.startswith("Sleep_") for option in options
        ):
            codes += self._LEGACY_SLEEP_PRESET_CODES
        return codes

    def _legacy_convenient(self, mode_rep: dict | None = None) -> dict:
        """A /mode/convenient/vs/0-shaped rep built from the Comode_* token in
        /mode/vs/0's options, for boards that have no convenient resource.
        `mode_rep` defaults to the live one; the option list passes the
        capability view's so presets survive an offline load."""
        if mode_rep is None:
            mode_rep = self._rep(MODE_HREF)
        options = mode_rep.get("x.com.samsung.da.options") or []
        active = next(
            (o.split("_", 1)[1] for o in options if isinstance(o, str) and o.startswith("Comode_")),
            None,
        )
        if active is None:
            return {}

        codes = self._legacy_preset_codes(_first(mode_rep.get(_MODES_FIELD)), options, mode_rep)
        # Whatever the unit is actually running has to be listed whether the
        # rules expect it there or not -- a preset_mode outside preset_modes is
        # not a state HA allows, and the appliance has the last word on what it
        # is doing (a remote can put it in a mode these rules would not offer).
        if active not in codes:
            codes.append(active)
        return {_MODES_FIELD: [active], _SUPPORTED_FIELD: codes}

    def _legacy_airflow(self) -> dict:
        """The /airflow/vs/0 rep, but only when it is the fan/swing channel
        to use -- i.e. this board has no /wind/strength/vs/0.

        Delegates the board-generation test to is_legacy_board (the same
        test the token entities in capabilities/airconditioner.py use)
        instead of re-implementing it, using self._resources (issue #177)
        rather than a presence dict built from coordinator.resource()'s
        truthiness -- resource() collapses "href absent" and "href present
        but empty" to the same falsy value, while is_legacy_board tests key
        membership. Reads through self._rep, not coordinator.resource()
        directly, so a subdevice's own /airflow/vs/1 gets translated first,
        like every other sibling read below.
        """
        if not self._legacy_airflow_board():
            return {}
        return self._rep(AIRFLOW_HREF)

    def _legacy_airflow_board(self) -> bool:
        """The board-generation test alone, for the option lists.

        Reads the capability view, so it still answers during an offline
        load -- where _legacy_airflow's rep deliberately does not, being a
        value. Without this the fan and swing lists come back empty before
        the first poll and HomeKit builds an accessory with neither.
        """
        return is_legacy_board(self._capability_resources)

    def _legacy_preset(self) -> bool:
        """Whether presets come from the Comode_* token rather than a
        resource. Gated on the same board test as _legacy_airflow, not on
        the convenient rep being empty alone: newer boards carry Comode
        tokens too, so a momentarily empty /mode/convenient/vs/0 must not
        silently switch the preset path over.

        Reads the raw href directly rather than through self._rep's own
        CONVENIENT_HREF fallback -- that fallback IS the legacy_convenient()
        rep this method is deciding whether to use, so routing through it
        would make the resource never look empty.
        """
        convenient_href = self._bound.subdevice.to_actual(CONVENIENT_HREF)
        return not self.coordinator.resource(convenient_href) and self._legacy_airflow_channel()

    def _legacy_airflow_channel(self) -> bool:
        """Whether /airflow/vs/0 is this board's fan/swing channel, from the
        capability view -- so the preset list and the preset write agree on
        a unit whose airflow resource hasn't answered yet."""
        return self._legacy_airflow_board() and bool(self._capability_rep(AIRFLOW_HREF))

    def _capability_rep(self, href: str) -> dict:
        """The base capability view, plus _rep's Comode_* synthesis for a
        legacy board's presets, built from the capability view's mode rep."""
        rep = super()._capability_rep(href)
        if not rep and href == CONVENIENT_HREF and self._legacy_airflow_channel():
            return self._legacy_convenient(super()._capability_rep(MODE_HREF))
        return rep

    def _rep(self, href: str) -> dict:
        """`href` is one of this module's canonical HREF_* constants,
        translated through this bound entity's own subdevice (issue #177)
        to the real on-the-wire href -- identity for MAIN."""
        rep = self.coordinator.resource(self._bound.subdevice.to_actual(href)) or {}
        if not rep and href == CONVENIENT_HREF and self._legacy_airflow():
            return self._legacy_convenient()
        return rep

    def _is_on(self) -> bool:
        # Prefer the vendor /power/vs/0 -- the OCF /power/0 is absent on many
        # boards and a stale mirror on some, so reading it first showed
        # pre-write state after a power toggle (issue #53).
        power = self._rep(POWER_VS_HREF).get("x.com.samsung.da.power")
        if power is not None:
            return str(power).lower() == "on"
        return bool(self._rep(POWER_HREF).get("value"))

    def _supported(self, href: str) -> list[str]:
        """The resource's own supportedModes, plus any code this unit has
        been seen in but never advertised (issue #327, learned.py).

        Both the option lists (preset_modes, fan_modes, ...) and the write
        paths resolve codes through here, so a learned code is selectable
        and writable by virtue of appearing in one list.

        Falls back to the capability view for what hasn't answered, so an
        offline load or a silent sub-unit doesn't publish an hvac_modes of
        nothing but OFF -- see coordinator.capability_canonical.
        """
        rep = self._rep(href) or self._capability_rep(href)
        supported = list(rep.get(_SUPPORTED_FIELD) or [])
        if href == MODE_HREF and "Heat" not in supported and has_heating_capacity(rep):
            # The TP6X_RAC bridge leaves Heat off a heat pump's list (#589).
            # Reading 'Heat' is confirmed; writing it is not yet.
            supported.append("Heat")
        learned = self.coordinator.learned_modes(self._bound.subdevice.to_actual(href))
        return supported + [code for code in learned if code not in supported]

    def _warn_unmapped(self, href: str, code: str) -> None:
        """Log once per (href, code) when a device-reported mode has no
        entry in the relevant device<->HA map, so a real gap surfaces in
        the log instead of silently vanishing (issue #93).

        Falls back to `unique_id` when `entity_id` is unset (issue #235):
        this can fire during setup's first discovery pass, before the
        entity is added to hass, when entity_id is still None."""
        key = (href, code)
        if key in self._warned_unmapped:
            return
        self._warned_unmapped.add(key)
        _LOGGER.warning(
            "%s: device mode %r on %s has no HA mapping and was dropped; "
            "please file an issue with your diagnostics dump",
            self.entity_id or self.unique_id,
            code,
            href,
        )

    def _read_mode(self, href: str, mapping: dict):
        """Current mode of a wind/convenient resource, mapped to its HA value."""
        raw = _first(self._rep(href).get(_MODES_FIELD))
        if raw is not None and raw not in mapping:
            self._warn_unmapped(href, raw)
        return mapping.get(raw)

    def _read_modes(self, href: str, mapping: dict) -> list[str]:
        """Supported modes of a resource, mapped to HA values (unknowns dropped)."""
        supported = self._supported(href)
        for c in supported:
            if c not in mapping:
                self._warn_unmapped(href, c)
        return [mapping[c] for c in supported if c in mapping]

    # -- temperature --------------------------------------------------------

    def _ocf_temp_authoritative(self) -> bool:
        """True when the OCF /temperature/{current,desired}/0 pair is the
        authoritative channel, signalled by /temperature/current/0 being
        present. Those boards honor reads/writes on /temperature/desired/0
        and ignore the vendor /temperatures/vs/0; boards without the pair
        are the reverse. Confirmed on live units of both kinds.

        A lone current reading isn't the pair: a TP1X_DA-AC-RAC-01011 answers
        a /temperature/desired/0 write with 4.04 (#1187). A desired href that
        is only advertised, never answered, doesn't count either."""
        return bool(self._rep(TEMP_CURRENT_HREF)) and bool(self._rep(TEMP_DESIRED_HREF))

    def _temps_vs(self) -> dict:
        """Vendor temperature item: /temperatures/vs/0's items[0], or a
        multi-indoor system AC's flat /temperatures/indoor/vs/0 (same field
        names, no items[] wrapper) when the former is absent. {} when neither."""
        return _temps_vs_item(self._rep(TEMPS_VS_HREF)) or _temps_indoor_item(
            self._rep(TEMPS_INDOOR_VS_HREF)
        )

    def _uses_indoor_vendor(self) -> bool:
        """True when the writable setpoint lives on the flat
        /temperatures/indoor/vs/0 (system AC) rather than /temperatures/vs/0's
        items[] array -- selects the write channel in async_set_temperature."""
        return not _temps_vs_item(self._rep(TEMPS_VS_HREF)) and bool(
            _temps_indoor_item(self._rep(TEMPS_INDOOR_VS_HREF))
        )

    @property
    def native_temperature_unit(self) -> str:
        raw = self._rep(TEMP_DESIRED_HREF).get("units")
        if raw is None:
            raw = self._temps_vs().get("x.com.samsung.da.unit")
        return (
            UnitOfTemperature.FAHRENHEIT
            if normalize_temp_unit(raw, "°C") == "°F"
            else UnitOfTemperature.CELSIUS
        )

    @property
    def native_current_temperature(self):
        v = _num(self._rep(TEMP_CURRENT_HREF).get("temperature"))
        if v is None:
            v = _num(self._temps_vs().get("x.com.samsung.da.current"))
        return v

    @property
    def native_target_temperature(self):
        # Read from the same channel writes go to (see async_set_temperature):
        # OCF /temperature/desired/0 on boards with the full OCF pair, vendor
        # /temperatures/vs/0 otherwise -- with the other as fallback.
        ocf = _num(self._rep(TEMP_DESIRED_HREF).get("temperature"))
        vs = _num(self._temps_vs().get("x.com.samsung.da.desired"))
        if self._ocf_temp_authoritative():
            return ocf if ocf is not None else vs
        return vs if vs is not None else ocf

    # Older cores need aliases; newer cores must not see deprecated members.
    if not TYPE_CHECKING and not hasattr(ClimateEntity, "native_temperature_unit"):
        temperature_unit = native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    def _capability_temps_vs(self) -> dict:
        """`_temps_vs` through the capability view, for the setpoint bounds
        alone -- the current and desired readings stay on the live cache."""
        return _temps_vs_item(self._capability_rep(TEMPS_VS_HREF)) or _temps_indoor_item(
            self._capability_rep(TEMPS_INDOOR_VS_HREF)
        )

    def _range(self) -> list | None:
        """The setpoint bounds, falling back to the capability view.

        Home Assistant publishes min_temp/max_temp as capability attributes
        and HomeKit freezes them into the target-temperature characteristic
        at accessory creation, so an offline load answering with HA's generic
        7-35 defaults leaves a slider that writes values the unit rejects.
        """
        ocf = self._rep(TEMP_DESIRED_HREF) or self._capability_rep(TEMP_DESIRED_HREF)
        r = ocf.get("range")
        item = self._temps_vs() or self._capability_temps_vs()
        lo = _num(item.get("x.com.samsung.da.minimum"))
        hi = _num(item.get("x.com.samsung.da.maximum"))
        vendor = [lo, hi] if (lo is not None and hi is not None) else None
        if not (isinstance(r, (list, tuple)) and len(r) == 2):
            return vendor
        # Neither range is enforced on its own: a SAC_NEOFORTE on a MIM-H05UN
        # reports [60, 86] °F on the OCF resource but 46-86 on the vendor one,
        # and takes 50 through either (#1147), while other boards report the
        # OCF range wider. Offer both, when they're in the same unit.
        if vendor is not None and _same_unit(ocf.get("units"), item.get("x.com.samsung.da.unit")):
            return [min(float(r[0]), lo), max(float(r[1]), hi)]
        return r

    @property
    def min_temp(self) -> float:
        r = self._range()
        return float(r[0]) if r else super().min_temp

    @property
    def max_temp(self) -> float:
        r = self._range()
        return float(r[1]) if r else super().max_temp

    @property
    def target_temperature_step(self) -> float:
        # Shared with the write path (airconditioner._climate_write) so a
        # step read here always matches the step a write is quantized to --
        # the capability view is this entity's own subdevice's canonical view
        # (issue #177), the same shape _temperature_step expects, and keeps
        # answering across an offline load like the other capabilities.
        return _temperature_step(self._capability_resources) or 1.0

    # -- hvac mode ----------------------------------------------------------

    @property
    def hvac_mode(self) -> HVACMode:
        if not self._is_on():
            return HVACMode.OFF
        device = _first(self._rep(MODE_HREF).get(_MODES_FIELD))
        if device == _AI_COMFORT_MODE:
            return HVACMode.AUTO
        if (
            device is not None
            and device not in _DEVICE_TO_HVAC
            and device not in _NON_HVAC_OPTION_CODES
        ):
            self._warn_unmapped(MODE_HREF, device)
        return _DEVICE_TO_HVAC.get(device, HVACMode.AUTO)

    @property
    def hvac_modes(self) -> list[HVACMode]:
        modes = [HVACMode.OFF]
        for m in self._supported(MODE_HREF):
            if m == _AI_COMFORT_MODE or m in _NON_HVAC_OPTION_CODES:
                continue
            mapped = _DEVICE_TO_HVAC.get(m)
            if mapped is None:
                self._warn_unmapped(MODE_HREF, m)
                continue
            if mapped not in modes:
                modes.append(mapped)
        # hvac_mode reads AIComfort as AUTO, so a unit with no plain Auto (the
        # AI Air Combo ventilator, #551) still needs AUTO offered for it.
        if HVACMode.AUTO not in modes and _AI_COMFORT_MODE in self._supported(MODE_HREF):
            modes.append(HVACMode.AUTO)
        return modes

    # -- fan / swing / preset ----------------------------------------------

    @property
    def fan_mode(self):
        airflow = self._legacy_airflow()
        if airflow:
            return _DEVICE_TO_FAN.get(str(airflow.get("x.com.samsung.da.speedLevel")))
        rep = self._rep(WIND_STRENGTH_HREF)
        code = _first(rep.get(_MODES_FIELD))
        if code is None:
            return None
        return _DEVICE_TO_FAN.get(code) or _wind_strength_label(code, rep)

    @property
    def fan_modes(self) -> list[str]:
        if self._legacy_airflow_board():
            return self._legacy_airflow_options(
                "x.com.samsung.da.supportedSpeedLevels",
                "x.com.samsung.da.speedLevel",
                _DEVICE_TO_FAN,
            )
        rep = self._rep(WIND_STRENGTH_HREF)
        modes = []
        for code in self._supported(WIND_STRENGTH_HREF):
            mode = _DEVICE_TO_FAN.get(code) or _wind_strength_label(code, rep)
            if mode not in modes:
                modes.append(mode)
        return modes

    def _legacy_airflow_options(
        self, field: str, current: str, mapping: dict[str, str]
    ) -> list[str]:
        """HA values for the codes /airflow/vs/0 lists in `field`, or the
        whole scale when it lists none it can map. A MIM-H04EN's console
        lists four speeds and two directions (#984); older boards list
        nothing. The unit's `current` code is offered too: a state outside
        the options list is not one HA can show as selected."""
        rep = self._rep(AIRFLOW_HREF)
        codes = rep.get(field) or self._capability_rep(AIRFLOW_HREF).get(field) or ()
        modes = []
        for code in codes:
            mode = mapping.get(str(code))
            if mode is None:
                self._warn_unmapped(AIRFLOW_HREF, str(code))
            elif mode not in modes:
                modes.append(mode)
        if not modes:
            return list(mapping.values())
        active = mapping.get(str(rep.get(current)))
        if active is not None and active not in modes:
            modes.append(active)
        return modes

    def _swing_via_direction(self) -> bool:
        """True when WIND_DIRECTION_HREF is the swing channel to use --
        signalled by its presence. Boards without it (issue #126) report
        the 2-axis oscillation resource instead; see _oscillation_swing."""
        return bool(self._capability_rep(WIND_DIRECTION_HREF))

    @property
    def swing_mode(self):
        airflow = self._legacy_airflow()
        if airflow:
            return _DEVICE_TO_SWING.get(airflow.get("x.com.samsung.da.direction"))
        if self._swing_via_direction():
            return self._read_mode(WIND_DIRECTION_HREF, _DEVICE_TO_DIRECTION)
        return _oscillation_swing(self._rep(WIND_OSCILLATION_HREF))

    @property
    def swing_modes(self) -> list[str]:
        if self._legacy_airflow_board():
            return self._legacy_airflow_options(
                "x.com.samsung.da.supportedDirections",
                "x.com.samsung.da.direction",
                _DEVICE_TO_SWING,
            )
        if self._swing_via_direction():
            return self._read_modes(WIND_DIRECTION_HREF, _DEVICE_TO_DIRECTION)
        if self._capability_rep(WIND_OSCILLATION_HREF):
            return list(_SWING_TO_DEVICE.keys())
        return []

    @property
    def preset_mode(self):
        if _first(self._rep(MODE_HREF).get(_MODES_FIELD)) == _AI_COMFORT_MODE:
            return PRESET_AI_COMFORT
        code = _first(self._rep(CONVENIENT_HREF).get(_MODES_FIELD))
        return _preset_to_ha(code) if code is not None else None

    @property
    def preset_modes(self) -> list[str]:
        modes = [_preset_to_ha(c) for c in self._supported(CONVENIENT_HREF)]
        if _AI_COMFORT_MODE in self._supported(MODE_HREF):
            modes.append(PRESET_AI_COMFORT)
        return modes

    # -- writes -------------------------------------------------------------

    def _device_code_for_hvac(self, hvac_mode: HVACMode):
        """Device mode code for an HA hvac_mode, chosen from this unit's own
        supportedModes -- fan-only is 'Wind' on some boards and 'Fan' on
        others, so the reverse map alone can't pick the code this unit
        accepts. The current mode wins when it already is one: a
        ventilator's three modes are all fan-only, and turning it on must not
        swap SmartVentilation for Purification."""
        current = _first(self._rep(MODE_HREF).get(_MODES_FIELD))
        if _DEVICE_TO_HVAC.get(current) == hvac_mode:
            return current
        supported = self._supported(MODE_HREF)
        for code in supported:
            if _DEVICE_TO_HVAC.get(code) == hvac_mode:
                return code
        if hvac_mode == HVACMode.AUTO and _AI_COMFORT_MODE in supported:
            return _AI_COMFORT_MODE  # same reasoning as hvac_modes' AUTO fallback
        return _HVAC_TO_DEVICE.get(hvac_mode)

    async def async_set_temperature(self, **kwargs) -> None:
        # HA's set_temperature service can carry an optional hvac_mode;
        # honor it (setting the mode also powers the unit on) so a dashboard
        # "turn on to Auto 24" button doesn't set the setpoint alone.
        hvac_mode = kwargs.get("hvac_mode")
        temp = kwargs.get("temperature")
        if hvac_mode == HVACMode.OFF:
            if temp is None:
                await self.async_set_hvac_mode(hvac_mode)
            else:
                await self._turn_off_with_setpoint(temp)
            return
        if hvac_mode is not None:
            await self.async_set_hvac_mode(hvac_mode)
        if temp is not None:
            await self._write_setpoint(temp)

    async def _turn_off_with_setpoint(self, temp) -> None:
        """Write the setpoint, then switch off (#964).

        The setpoint goes first, while a running unit still takes writes, and
        without a refresh, which would hold up the power-off. A refused one
        must not leave the unit on. On a unit already off a refusal is only
        logged, since not every board takes a setpoint then.
        """
        was_on = self._is_on()
        try:
            await self._write_setpoint(temp, refresh=False)
        except HomeAssistantError as err:
            if was_on:
                raise
            _LOGGER.warning("Setpoint refused while the unit is off: %s", err)
        finally:
            await self.async_set_hvac_mode(HVACMode.OFF)

    async def _write_setpoint(self, temp, **send_options) -> None:
        """Write the setpoint, after any write that has to go out ahead of it."""
        # OCF-pair boards write /temperature/desired/0; vendor boards write
        # /temperatures/vs/0 (see airconditioner._climate_write).
        kind = "temperature"
        ocf_accepted = False
        if self._ocf_temp_authoritative():
            kind = "temperature_ocf"
        elif self._uses_indoor_vendor():
            ocf_accepted = await self._write_ocf_setpoint_first(temp)
            kind = "temperature_indoor"
        try:
            await self.coordinator.async_send_command(self._bound, (kind, temp), **send_options)
        except HomeAssistantError as err:
            # On the kits that drop the vendor write the OCF one is the setpoint,
            # so a refusal here isn't a failed command.
            if not ocf_accepted or err.translation_key != "command_refused":
                raise
            _LOGGER.warning("Vendor setpoint refused after the OCF one was accepted: %s", err)

    async def _write_ocf_setpoint_first(self, temp) -> bool:
        """Also write the setpoint to an indoor unit's OCF
        /temperature/desired/0 when the kit advertises it. True when the kit
        accepted it.

        Kits on firmware 20260320.1 acknowledge the vendor
        /temperatures/indoor/vs/0 write and drop it, while the OCF write
        holds (#923, #992). Another kit on the same firmware applied the
        vendor write (#809), so both go out with the vendor write last, and a
        kit that honors it ends where it did before.
        """
        href = self._bound.subdevice.to_actual(TEMP_DESIRED_HREF)
        if not self.coordinator.has_href(href):
            return False
        try:
            return await self.coordinator.async_send_command(
                self._bound, ("temperature_ocf", temp), refresh=False
            )
        except HomeAssistantError as err:
            # On the kits that drop the vendor write this one is the setpoint.
            _LOGGER.warning("OCF setpoint write to %s failed: %s", href, err)
            return False

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.coordinator.async_send_command(self._bound, ("power", False))
            return
        device = self._device_code_for_hvac(hvac_mode)
        if device is None:
            return
        powered_on = False
        if not self._is_on():
            # Power on without a refresh (a mode write is refused while off): the board powers
            # on in its last mode, and waiting for the poll left an MIM-H04N kit in Cool 10-20 s.
            powered_on = await self.coordinator.async_send_command(
                self._bound, ("power", True), refresh=False
            )
        # The board might answer 4.00 to a write of the mode it is already in
        if device == _first(self._rep(MODE_HREF).get(_MODES_FIELD)):
            if powered_on:
                await self.coordinator.async_request_refresh()
            return
        try:
            await self.coordinator.async_send_command(self._bound, ("mode", device))
        except HomeAssistantError:
            if not powered_on:
                raise
            # A board not ready for the mode write right after power-on gets the old poll's
            # delay; the refresh also stops the entity showing off if the retry fails.
            await self.coordinator.async_request_refresh()
            await self.coordinator.async_send_command(self._bound, ("mode", device))

    async def async_turn_on(self) -> None:
        await self.coordinator.async_send_command(self._bound, ("power", True))

    async def async_turn_off(self) -> None:
        await self.coordinator.async_send_command(self._bound, ("power", False))

    async def _set_mapped(self, kind: str, mapping: dict, value: str) -> None:
        """Map an HA fan/swing/preset value back to its device code and write it."""
        device = mapping.get(value)
        if device is not None:
            await self.coordinator.async_send_command(self._bound, (kind, device))

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        if self._legacy_airflow():
            level = _FAN_TO_DEVICE.get(fan_mode)
            if level is not None:
                await self.coordinator.async_send_command(self._bound, ("fan_legacy", level))
            return
        supported = self._supported(WIND_STRENGTH_HREF)
        device = _FAN_TO_DEVICE.get(fan_mode)
        # A static hit is only trustworthy if this unit's own supportedModes
        # includes that code -- a board can use non-standard codes (issue
        # #155) while still spelling a standard label in modesName, so the
        # static guess could be a plausible code the device never
        # advertised. Fall through to the live scan when it isn't one of
        # this unit's own codes.
        if device is None or (supported and device not in supported):
            rep = self._rep(WIND_STRENGTH_HREF)
            for code in supported:
                if _wind_strength_label(code, rep) == fan_mode:
                    device = code
                    break
        if device is not None:
            await self.coordinator.async_send_command(self._bound, ("fan", device))

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        if self._legacy_airflow():
            code = _SWING_TO_DEVICE.get(swing_mode)
            if code is not None:
                await self.coordinator.async_send_command(self._bound, ("swing_legacy", code))
            return
        if self._swing_via_direction():
            await self._set_mapped("swing", _DIRECTION_TO_DEVICE, swing_mode)
            return
        if self._rep(WIND_OSCILLATION_HREF):
            await self.coordinator.async_send_command(self._bound, ("oscillation", swing_mode))

    async def _legacy_preset_needs_cool(self, code: str) -> None:
        """Switch a legacy board to Cool first when the preset needs it.

        WindFree does not exist in Auto: `["Comode_Nano"]` written while the unit
        is in Auto is answered 2.04 Changed and dropped (measured, still
        Comode_Off at +8s and +45s), and putting `modes: Cool` in the *same* POST
        does not help -- the mode moves and the token is still dropped, so the
        board judges the option against the mode it was in. Sent as its own write
        first, it holds. The appliance's own app pairs `modes: Cool` with its nano
        command for the same reason.

        Auto only. The app's builder also covers AIComfort, but its
        `updateOptionsList()` disables the WindFree button there outright, so that
        pairing can never fire -- and `_legacy_preset_codes()` likewise does not
        offer `Nano` in AIComfort, which would leave such a branch unreachable.

        The pause is measured, not padding: back to back (same session, no gap at
        all) the token was dropped again, two seconds apart it held. Three is that
        with a little margin, and it only ever runs for this one preset in this
        one HVAC mode.
        """
        if not self._legacy_preset() or code != "Nano":
            return
        if _first(self._rep(MODE_HREF).get(_MODES_FIELD)) != "Auto":
            return
        # Same resolver the rest of the platform uses -- the device code for an HA
        # mode is read off the unit's own supportedModes rather than assumed.
        await self.coordinator.async_send_command(
            self._bound, ("mode", self._device_code_for_hvac(HVACMode.COOL))
        )
        await asyncio.sleep(_NANO_AFTER_MODE_DELAY)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if preset_mode == PRESET_AI_COMFORT:
            # Writes the primary mode resource, not the convenient one --
            # 'AIComfort' lives in /mode/vs/0 alongside Cool/Dry/Auto, not in
            # /mode/convenient/vs/0 with Quiet/Smart/Speed/Sleep.
            await self.coordinator.async_send_command(self._bound, ("mode", _AI_COMFORT_MODE))
            return
        # Reverse-resolve against the unit's own supportedModes (codes aren't
        # a fixed transform of the HA value -- e.g. 'NanoSleep' -> 'nanosleep').
        for code in self._supported(CONVENIENT_HREF):
            if _preset_to_ha(code) == preset_mode:
                await self._legacy_preset_needs_cool(code)
                kind = "preset_legacy" if self._legacy_preset() else "preset"
                await self.coordinator.async_send_command(self._bound, (kind, code))
                return
