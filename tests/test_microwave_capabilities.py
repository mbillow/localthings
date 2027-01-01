"""Unit tests for the microwave-family capabilities (issue #121/#66 split
into their own device type instead of being folded into oven.py)."""

from custom_components.localthings.registry.by_type import (
    for_device_by_model,
    resolve,
)
from custom_components.localthings.registry.capabilities import microwave, oven, range_hood
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import (
    BinarySensorDesc,
    FanDesc,
    LightDesc,
    NumberDesc,
    SelectDesc,
    SwitchDesc,
)

# ---------------------------------------------------------------------------
# Device-type detection + full-dump coverage
# ---------------------------------------------------------------------------


def test_microwave_fixture_resolves_and_has_no_unbound_hrefs():
    from tests.conftest import _load_device

    resources = _load_device("microwave_mw7300b")
    info = resources["/information/vs/0"]
    reg = for_device_by_model(
        info["x.com.samsung.da.modelNum"], info["x.com.samsung.da.description"]
    )
    assert reg is not None
    assert reg.name == "microwave"

    unbound = []
    discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []


def test_ocf_cook_temperatures_bind_beside_the_vendor_array():
    """#709: the LCD_R18_SCO board reports /temperature/{current,desired}/
    cook/0 with the same reading as /temperatures/vs/0; they bind without
    adding or changing an entity."""
    from custom_components.localthings.registry.adapter import flatten
    from tests.conftest import _load_device

    resources = _load_device("microwave_mw7300b")
    reg = resolve(resources)
    assert reg is not None
    before = flatten(discover(resources, reg.capabilities), resources)
    resources = {
        **resources,
        "/temperature/current/cook/0": {"temperature": 0.0},
        "/temperature/desired/cook/0": {"temperature": 0.0},
    }

    unbound: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)

    assert unbound == []
    assert flatten(bound, resources) == before


def test_cavity_state_is_the_ovens_lower_case_enum():
    """#703: the oven's cavity state has been a lower-case enum since
    v0.35.0; the microwave's now reads the same."""
    from custom_components.localthings.registry.entities import SensorDesc

    desc = next(d for d in microwave.MICROWAVE_CAVITY.entities if d.key == "cavity_state")
    oven_desc = next(d for d in oven.OVEN_CAVITY.entities if d.key == "oven_state")
    assert isinstance(desc, SensorDesc) and isinstance(oven_desc, SensorDesc)

    assert desc.value_fn("Ready") == "ready"
    assert desc.value_fn("Finish") == "finish"
    assert (desc.device_class, desc.options) == (oven_desc.device_class, oven_desc.options)


def test_microwave_hood_fan_fixture_resolves_and_has_no_unbound_hrefs():
    """Issues #137/#142: `/hood/fanspeed/vs/0` (the combi unit's built-in
    vent fan) was previously unbound on this family."""
    from tests.conftest import _load_device

    resources = _load_device("microwave_me7500d")
    info = resources["/information/vs/0"]
    reg = for_device_by_model(
        info["x.com.samsung.da.modelNum"], info["x.com.samsung.da.description"]
    )
    assert reg is not None
    assert reg.name == "microwave"

    unbound = []
    discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []


def test_qooker_fixture_resolves_as_microwave_and_has_no_unbound_hrefs():
    """Bespoke Qooker MW7500A is microwave-shaped despite both its OCF type
    and internal board token saying oven."""
    from tests.conftest import _load_device

    resources = _load_device("qooker_mw7500a")

    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.oven"))

    assert reg is not None
    assert reg.name == "microwave"
    unbound = []
    bound = discover(
        resources,
        reg.capabilities,
        reg.pattern_capabilities,
        log=unbound.append,
    )
    assert unbound == []
    keys = {entity.desc.key for entity in bound}
    assert {"cooking_mode", "power_level", "setpoint"} <= keys
    assert "oven_mode" not in keys


# ---------------------------------------------------------------------------
# MICROWAVE_SETPOINT — NumberDesc with RMW write semantics
# ---------------------------------------------------------------------------


def _microwave_setpoint_desc():
    return next(e for e in microwave.MICROWAVE_SETPOINT.entities if isinstance(e, NumberDesc))


def test_microwave_setpoint_write_is_read_modify_write():
    desc = _microwave_setpoint_desc()
    rep = {"x.com.samsung.da.items": [{"x.com.samsung.da.desired": "0"}]}
    assert desc.write_fn is not None
    result = desc.write_fn(180, rep)
    assert result is not None
    path, body = result
    assert path == ["temperatures", "vs", "0"]
    assert body["x.com.samsung.da.items"][0]["x.com.samsung.da.desired"] == "180"


def test_microwave_setpoint_rmw_preserves_other_item_fields():
    desc = _microwave_setpoint_desc()
    rep = {
        "x.com.samsung.da.items": [
            {
                "x.com.samsung.da.current": "150",
                "x.com.samsung.da.desired": "150",
            }
        ]
    }
    assert desc.write_fn is not None
    result = desc.write_fn(180, rep)
    assert result is not None
    _path, body = result
    item = body["x.com.samsung.da.items"][0]
    assert item["x.com.samsung.da.desired"] == "180"
    assert item["x.com.samsung.da.current"] == "150"


def test_microwave_setpoint_clamps_to_step():
    desc = _microwave_setpoint_desc()
    rep = {"x.com.samsung.da.items": [{"x.com.samsung.da.desired": "0"}]}
    assert desc.write_fn is not None
    result = desc.write_fn(182, rep)  # nearest 5 = 180
    assert result is not None
    _, body = result
    assert body["x.com.samsung.da.items"][0]["x.com.samsung.da.desired"] == "180"


def test_microwave_setpoint_rejects_out_of_range():
    desc = _microwave_setpoint_desc()
    rep = {"x.com.samsung.da.items": [{"x.com.samsung.da.desired": "100"}]}
    assert desc.write_fn is not None
    assert desc.write_fn(20, rep) is None  # below min (40)
    assert desc.write_fn(210, rep) is None  # above max (200)


def test_microwave_setpoint_rejects_missing_items():
    desc = _microwave_setpoint_desc()
    assert desc.write_fn is not None
    assert desc.write_fn(180, {}) is None


def _nq7000b_resources(mode=None):
    from tests.conftest import _load_device

    resources = _load_device("microwave_nq7000b")
    if mode is not None:
        resources["/mode/vs/0"] = {**resources["/mode/vs/0"], "x.com.samsung.da.modes": [mode]}
    return resources


def test_microwave_setpoint_bounds_follow_active_mode_spec():
    """Issue #496: the NQ7000B's modeSpec goes to 230°C in its oven modes,
    past the 200°C the fixed bounds allowed."""
    desc = _microwave_setpoint_desc()
    assert desc.bounds_fn is not None
    assert desc.bounds_fn({}, _nq7000b_resources("Convection")) == (40.0, 230.0, 5.0)
    assert desc.bounds_fn({}, _nq7000b_resources("KeepWarm")) == (60.0, 100.0, 5.0)
    assert desc.bounds_fn({}, _nq7000b_resources("MicroWaveGrill")) == (40.0, 200.0, 5.0)


def test_microwave_setpoint_bounds_widen_across_modes_without_active_range():
    desc = _microwave_setpoint_desc()
    assert desc.bounds_fn is not None
    # Idle ('NoOperation') and plain MicroWave report no temperature range.
    assert desc.bounds_fn({}, _nq7000b_resources()) == (40.0, 230.0, 5.0)
    assert desc.bounds_fn({}, _nq7000b_resources("MicroWave")) == (40.0, 230.0, 5.0)


def test_microwave_setpoint_bounds_fall_back_without_mode_spec():
    desc = _microwave_setpoint_desc()
    assert desc.bounds_fn is not None
    assert desc.bounds_fn({}, {}) == (40.0, 200.0, 5.0)
    garbled = {"/mode/vs/0": {"x.com.samsung.da.modeSpec": "not json"}}
    assert desc.bounds_fn({}, garbled) == (40.0, 200.0, 5.0)


def test_microwave_setpoint_write_validates_against_mode_spec():
    desc = _microwave_setpoint_desc()
    rep = {"x.com.samsung.da.items": [{"x.com.samsung.da.desired": "0"}]}
    assert desc.write_fn is not None
    convection = _nq7000b_resources("Convection")
    result = desc.write_fn(230, rep, "/temperatures/vs/0", convection)
    assert result is not None
    assert result[1]["x.com.samsung.da.items"][0]["x.com.samsung.da.desired"] == "230"
    assert desc.write_fn(235, rep, "/temperatures/vs/0", convection) is None
    keep_warm = _nq7000b_resources("KeepWarm")
    assert desc.write_fn(150, rep, "/temperatures/vs/0", keep_warm) is None


def test_microwave_setpoint_is_unset_while_idle():
    desc = _microwave_setpoint_desc()
    assert desc.value_fn is not None
    assert desc.value_fn([{"x.com.samsung.da.desired": "0"}]) is None
    assert desc.value_fn([{"x.com.samsung.da.desired": "180"}]) == 180


def test_microwave_setpoint_exists_only_for_celsius():
    """No Fahrenheit dump exists for this family (unlike oven.py's, verified
    against issue #44) -- the writable setpoint stays hidden rather than
    showing unverified bounds under the wrong unit."""
    desc = _microwave_setpoint_desc()
    celsius_rep = {"x.com.samsung.da.items": [{"x.com.samsung.da.unit": "Celsius"}]}
    fahrenheit_rep = {"x.com.samsung.da.items": [{"x.com.samsung.da.unit": "Fahrenheit"}]}
    assert desc.exists_fn is not None
    assert desc.exists_fn(celsius_rep, {}) is True
    assert desc.exists_fn(fahrenheit_rep, {}) is False


# ---------------------------------------------------------------------------
# MICROWAVE_CAVITY — power_level sensor
# ---------------------------------------------------------------------------


def test_power_level_parses_watt_suffix():
    """Issue #121's combi dump reports e.g. '0W'."""
    desc = next(e for e in microwave.MICROWAVE_CAVITY.entities if e.key == "power_level")
    assert desc.value_fn("900W") == 900


def test_power_level_parses_bare_number():
    """Issue #137's plain microwave reports the bare number, no 'W' suffix."""
    desc = next(e for e in microwave.MICROWAVE_CAVITY.entities if e.key == "power_level")
    assert desc.value_fn("0") == 0


def test_power_level_handles_missing_value():
    desc = next(e for e in microwave.MICROWAVE_CAVITY.entities if e.key == "power_level")
    assert desc.value_fn(None) is None


# ---------------------------------------------------------------------------
# MICROWAVE_MODE — SelectDesc with non-empty, family-specific options
# ---------------------------------------------------------------------------


def _microwave_cooking_mode_desc():
    return next(e for e in microwave.MICROWAVE_MODE.entities if isinstance(e, SelectDesc))


def test_microwave_mode_options_nonempty():
    desc = _microwave_cooking_mode_desc()
    assert callable(desc.options)
    options = desc.options({})
    assert len(options) > 0
    assert "MicroWave" in options
    assert "AirFryer" in options  # distinct spelling from oven.py's 'AirFry'


def test_microwave_mode_options_reads_live_supported_modes():
    """issue #152's ME7500D reports only 4 of the 11 union-of-all-dumps
    _MICROWAVE_MODES -- the live supportedModes list is used verbatim when
    present, same live-first pattern as oven._oven_mode_options, instead of
    offering users modes their own unit doesn't have."""
    desc = _microwave_cooking_mode_desc()
    resources = {
        "/mode/vs/0": {
            "x.com.samsung.da.supportedModes": ["NoOperation", "MicroWave", "Autocook", "KeepWarm"],
        }
    }
    assert desc.options(resources) == ["NoOperation", "MicroWave", "Autocook", "KeepWarm"]


def test_microwave_mode_options_drop_homecare_wizard():
    """Same as the oven (#600): the LCD_R18 microwave lists
    HOMECARE_WIZARD_V2 among its supportedModes."""
    desc = _microwave_cooking_mode_desc()
    rep = {"x.com.samsung.da.supportedModes": ["Convection", "HOMECARE_WIZARD_V2"]}
    assert desc.options({"/mode/vs/0": rep}) == ["Convection"]
    assert desc.write_fn("HOMECARE_WIZARD_V2", rep) is None


def test_microwave_mode_write_round_trips():
    desc = _microwave_cooking_mode_desc()
    assert desc.write_fn is not None
    result = desc.write_fn("MicroWave", {})
    assert result is not None
    path, body = result
    assert path == ["mode", "vs", "0"]
    assert body["x.com.samsung.da.modes"] == ["MicroWave"]


def test_microwave_mode_rejects_unknown():
    desc = _microwave_cooking_mode_desc()
    assert desc.write_fn is not None
    assert desc.write_fn("SpaghettiMode", {}) is None


def test_microwave_mode_write_validates_against_live_supported_modes():
    """A device reporting its own supportedModes is validated against that
    list, not the static union-of-all-dumps fallback -- 'AirFryer' is a
    valid _MICROWAVE_MODES entry but must still be rejected for a unit
    whose own supportedModes doesn't include it."""
    desc = _microwave_cooking_mode_desc()
    rep = {"x.com.samsung.da.supportedModes": ["NoOperation", "MicroWave", "Autocook", "KeepWarm"]}
    assert desc.write_fn is not None
    result = desc.write_fn("MicroWave", rep)
    assert result is not None
    path, body = result
    assert path == ["mode", "vs", "0"]
    assert body["x.com.samsung.da.modes"] == ["MicroWave"]
    assert desc.write_fn("AirFryer", rep) is None


# ---------------------------------------------------------------------------
# MICROWAVE_MODE — lamp/sound options-array writes
# ---------------------------------------------------------------------------


def test_sound_write_is_single_token():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "sound" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["Sound_On"]}
    assert desc.write_fn is not None
    result = desc.write_fn("Off", rep)
    assert result is not None
    path, body = result
    assert path == ["mode", "vs", "0"]
    assert body == {"x.com.samsung.da.options": ["Sound_Off"]}


def test_lamp_gated_absent_when_no_lamp_option():
    """Issue #121's combi dump has no 'Lamp_*' token at all -- unlike
    oven.py's lamp switch (assumed universal), this one self-gates off."""
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "lamp" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["DeviceType_MW7300B-/EU1", "Sound_Off"]}
    assert desc.exists_fn is not None
    assert desc.exists_fn(rep, {}) is False


def test_lamp_gated_present_when_lamp_option_reported():
    """Issue #137's plain microwave reports 'Lamp_Off'."""
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "lamp" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["Lamp_Off", "Sound_On"]}
    assert desc.exists_fn is not None
    assert desc.exists_fn(rep, {}) is True


def test_lamp_write_is_single_token():
    """issue #152: the device has never been observed accepting 'On' --
    only 'High'/'Off' -- so the switch's "on" write uses 'High'."""
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "lamp" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["Lamp_Off"]}
    assert desc.write_fn is not None
    result = desc.write_fn("On", rep)
    assert result is not None
    path, body = result
    assert path == ["mode", "vs", "0"]
    assert body == {"x.com.samsung.da.options": ["Lamp_High"]}


def test_lamp_write_requires_existing_options():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "lamp" and isinstance(e, SwitchDesc)
    )
    assert desc.write_fn is not None
    assert desc.write_fn("On", {}) is None


def test_lamp_reads_off_as_false():
    desc = next(e for e in microwave.MICROWAVE_MODE.entities if e.key == "lamp")
    assert desc.value_fn(["Lamp_Off"]) is False


def test_lamp_reads_any_non_off_level_as_true():
    """issue #152's ME7500D reports 'Lamp_High', not the binary 'Lamp_On'
    #137's dump implied -- any non-Off/non-absent value must read as on, not
    just a literal 'On'."""
    desc = next(e for e in microwave.MICROWAVE_MODE.entities if e.key == "lamp")
    assert desc.value_fn(["Lamp_High"]) is True


def test_upper_lamp_gated_present_and_reads_state():
    """Oven-class combis (NQ7000B, issue #496) spell the token 'UpperLamp'."""
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "lamp" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["UpperLamp_Off", "Sound_Off"]}
    assert desc.exists_fn is not None
    assert desc.exists_fn(rep, {}) is True
    assert desc.value_fn(["UpperLamp_Off"]) is False
    assert desc.value_fn(["UpperLamp_On"]) is True


def test_upper_lamp_write_uses_oven_on_off_values():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "lamp" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["UpperTimerState_Ready", "UpperLamp_Off"]}
    assert desc.write_fn is not None
    assert desc.write_fn("On", rep) == (
        ["mode", "vs", "0"],
        {"x.com.samsung.da.options": ["UpperLamp_On"]},
    )
    assert desc.write_fn("Off", rep) == (
        ["mode", "vs", "0"],
        {"x.com.samsung.da.options": ["UpperLamp_Off"]},
    )


def _lamp_level():
    return next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "lamp_level" and isinstance(e, SelectDesc)
    )


def test_lamp_level_offers_three_levels_and_reads_the_token():
    """Issue #181: the ME7500D's light has Low as well as High."""
    desc = _lamp_level()
    assert tuple(desc.options) == ("Off", "Low", "High")
    assert desc.value_fn(["Sound_On", "Lamp_Low"]) == "Low"
    assert desc.value_fn(["Lamp_High"]) == "High"


def test_lamp_level_writes_each_level_as_one_token():
    desc = _lamp_level()
    rep = {"x.com.samsung.da.options": ["Lamp_Off"]}
    assert desc.write_fn is not None
    for level in ("Off", "Low", "High"):
        assert desc.write_fn(level, rep) == (
            ["mode", "vs", "0"],
            {"x.com.samsung.da.options": [f"Lamp_{level}"]},
        )
    assert desc.write_fn("Medium", rep) is None
    assert desc.write_fn("Low", {}) is None


def test_lamp_level_gated_to_the_bare_lamp_token():
    """UpperLamp boards (NQ7000B, issue #496) only have On/Off, and the
    combi dump (issue #121) has no lamp at all."""
    desc = _lamp_level()
    assert desc.exists_fn is not None
    assert desc.exists_fn({"x.com.samsung.da.options": ["Lamp_Off"]}, {}) is True
    assert desc.exists_fn({"x.com.samsung.da.options": ["UpperLamp_Off"]}, {}) is False
    assert desc.exists_fn({"x.com.samsung.da.options": ["Sound_Off"]}, {}) is False


def test_nq7000b_fixture_resolves_as_microwave_with_lamp_and_clock_sync():
    """Issue #496: NQ7000B declares oic.d.oven but has the microwave
    surface; it binds fully, with the UpperLamp switch and clock sync."""
    from tests.conftest import _load_device

    resources = _load_device("microwave_nq7000b")
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.oven"))

    assert reg is not None
    assert reg.name == "microwave"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []
    keys = {entity.desc.key for entity in bound}
    assert {"cooking_mode", "power_level", "lamp", "sync_clock"} <= keys
    assert "oven_mode" not in keys


def test_microwave_without_configuration_has_no_clock_sync():
    from tests.conftest import _load_device

    resources = _load_device("microwave_mw7300b")
    reg = resolve(resources)
    assert reg is not None
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities)
    assert all(entity.desc.key != "sync_clock" for entity in bound)


# ---------------------------------------------------------------------------
# MICROWAVE_MODE — filter_remind/remind_beep options-array writes (issue #181)
# ---------------------------------------------------------------------------


def test_filter_remind_gated_absent_when_no_option():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "filter_remind" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["DeviceType_MW7300B-/EU1", "Sound_Off"]}
    assert desc.exists_fn is not None
    assert desc.exists_fn(rep, {}) is False


def test_filter_remind_gated_present_when_option_reported():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "filter_remind" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["FilterRemind_Off"]}
    assert desc.exists_fn is not None
    assert desc.exists_fn(rep, {}) is True


def test_filter_remind_reads_on_off():
    desc = next(e for e in microwave.MICROWAVE_MODE.entities if e.key == "filter_remind")
    assert desc.value_fn(["FilterRemind_On"]) is True
    assert desc.value_fn(["FilterRemind_Off"]) is False


def test_filter_remind_write_is_single_token():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "filter_remind" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["FilterRemind_Off"]}
    assert desc.write_fn is not None
    result = desc.write_fn("On", rep)
    assert result is not None
    path, body = result
    assert path == ["mode", "vs", "0"]
    assert body == {"x.com.samsung.da.options": ["FilterRemind_On"]}


def test_filter_remind_write_requires_existing_options():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "filter_remind" and isinstance(e, SwitchDesc)
    )
    assert desc.write_fn is not None
    assert desc.write_fn("On", {}) is None


def test_remind_beep_gated_absent_when_no_option():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "remind_beep" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["DeviceType_MW7300B-/EU1", "Sound_Off"]}
    assert desc.exists_fn is not None
    assert desc.exists_fn(rep, {}) is False


def test_remind_beep_gated_present_when_option_reported():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "remind_beep" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["RemindBeep_On"]}
    assert desc.exists_fn is not None
    assert desc.exists_fn(rep, {}) is True


def test_remind_beep_reads_on_off():
    desc = next(e for e in microwave.MICROWAVE_MODE.entities if e.key == "remind_beep")
    assert desc.value_fn(["RemindBeep_On"]) is True
    assert desc.value_fn(["RemindBeep_Off"]) is False


def test_remind_beep_write_is_single_token():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "remind_beep" and isinstance(e, SwitchDesc)
    )
    rep = {"x.com.samsung.da.options": ["RemindBeep_On"]}
    assert desc.write_fn is not None
    result = desc.write_fn("Off", rep)
    assert result is not None
    path, body = result
    assert path == ["mode", "vs", "0"]
    assert body == {"x.com.samsung.da.options": ["RemindBeep_Off"]}


def test_remind_beep_write_requires_existing_options():
    desc = next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if e.key == "remind_beep" and isinstance(e, SwitchDesc)
    )
    assert desc.write_fn is not None
    assert desc.write_fn("On", {}) is None


# ---------------------------------------------------------------------------
# DAWIT 3.0 generation (issue #433) -- /oven/status/vs/0, /oven/spec/vs/0,
# /oven/settings/status/vs/0, and the analogous built-in vent hood.
# ---------------------------------------------------------------------------


def _me80h2160raa():
    from tests.conftest import _load_device

    resources = _load_device("microwave_me80h2160raa")
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.microwave"))
    return reg, resources


def test_me80h2160raa_fixture_resolves_and_has_no_unbound_hrefs():
    reg, resources = _me80h2160raa()
    assert reg is not None
    assert reg.name == "microwave"

    unbound = []
    discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []


def test_dawit_generation_writes_only_the_hood_control():
    """Issue #433's reporter got CoAP 4.05 (Method Not Allowed) writing
    every one of this generation's status resources, so nothing writes to
    them. The hood's fan, light and front vent write to the separate,
    write-only /hood/control/vs/0 instead, verified on an OT80H30."""
    reg, resources = _me80h2160raa()
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities)
    writable = sorted({b.desc.key for b in bound if getattr(b.desc, "write_fn", None) is not None})
    assert writable == ["front_vent", "hood_fan", "hood_light"]
    fan = _hood_entity("hood_fan", FanDesc)
    light = _hood_entity("hood_light", LightDesc)
    assert fan.write_fn is not None and light.write_fn is not None
    assert fan.write_fn("low", {}, None, resources)[0] == ["hood", "control", "vs", "0"]
    assert light.write_fn(255, {})[0] == ["hood", "control", "vs", "0"]
    for desc in (fan, light):
        assert desc.command_fn is not None and desc.command_fn(None) is True
        assert desc.needs_remote_control is False


def _status_entity(key, cls=None):
    return next(
        e
        for e in microwave.MICROWAVE_STATUS.entities
        if e.key == key and (cls is None or isinstance(e, cls))
    )


def _hood_entity(key, cls=None):
    return next(
        e
        for e in range_hood.HOOD_STATUS.entities
        if e.key == key and (cls is None or isinstance(e, cls))
    )


def test_status_machine_state_maps_operation_to_ocf():
    desc = _status_entity("machine_state")
    assert desc.value_fn("ready") == "idle"
    assert desc.value_fn("run") == "active"
    assert desc.value_fn("pause") == "pause"


def test_status_cycle_active_reflects_operation():
    desc = _status_entity("cycle_active")
    assert desc.value_fn("run") is True
    assert desc.value_fn("ready") is False


def test_status_door_open_reads_nested_state():
    desc = _status_entity("door_open")
    assert desc.value_fn({"state": "open"}) is True
    assert desc.value_fn({"state": "closed"}) is False
    assert desc.value_fn(None) is False


def test_status_child_lock_polarity_matches_the_shared_lock_sensor():
    """device_class='lock' is inverted in HA -- On means unlocked, the
    same reading common.KIDS_LOCK_GENERIC ships."""
    desc = _status_entity("child_lock", BinarySensorDesc)
    assert desc.device_class == "lock"
    assert desc.value_fn("off") is True
    assert desc.value_fn("on") is False


def test_status_cooking_mode_uses_the_shared_catalog_states():
    """The device's PascalCase mode names map onto the state keys
    select.cooking_mode already ships, so this generation reads the same
    as the older one."""
    desc = _status_entity("cooking_mode")
    assert desc.value_fn({"name": "MicroWave"}) == "micro_wave"
    assert desc.value_fn({"name": "NoOperation"}) == "no_operation"
    assert desc.value_fn(None) is None


def test_status_cooking_mode_options_read_the_live_list():
    """availableModeList, mapped the same way -- no hardcoded vocabulary.
    It omits NoOperation (mode.name's resting value); sensor.py's
    `options` property admits the live value, so nothing unions it here."""
    desc = _status_entity("cooking_mode")
    resources = {
        "/oven/status/vs/0": {
            "availableModeList": ["MicroWave", "Autocook", "KeepWarm"],
            "mode": {"name": "NoOperation"},
        }
    }
    assert desc.options(resources) == ["micro_wave", "autocook", "keep_warm"]
    assert desc.options({}) == []


def test_status_power_level_takes_its_unit_from_the_device():
    desc = _status_entity("power_level")
    assert desc.value_fn({"unit": "percentage", "setting": 60}) == 60
    assert desc.value_fn({"unit": "percentage"}) is None
    assert desc.unit_fn({"microwavePowerLevel": {"unit": "percentage"}}) == "%"
    assert desc.unit_fn({"microwavePowerLevel": {"unit": "grams"}}) is None
    assert desc.unit_fn({}) is None


def test_status_cook_time_reads_seconds():
    """/oven/spec/vs/0 caps `time` at 6039 = 99*60 + 99, the 99:99 these
    panels count down from -- which is what fixes the unit as seconds."""
    setting = _status_entity("cook_time")
    remaining = _status_entity("cook_time_remaining")
    assert (setting.unit, setting.device_class) == ("s", "duration")
    assert setting.value_fn({"setting": 90, "remaining": 45}) == 90
    assert remaining.value_fn({"setting": 90, "remaining": 45}) == 45
    assert remaining.value_fn({}) is None


def test_status_cook_finish_time_parses_iso_and_blanks_to_none():
    desc = _status_entity("cook_finish_time")
    assert desc.value_fn({"completion": ""}) is None
    assert desc.value_fn({}) is None
    parsed = desc.value_fn({"completion": "2026-09-01T23:14:23"})
    assert parsed is not None and parsed.year == 2026


def test_settings_are_binary_sensors_not_switches():
    keys = {e.key for e in microwave.MICROWAVE_SETTINGS.entities}
    assert keys == {"beep", "remind_beep", "display_time_auto_sync"}
    for desc in microwave.MICROWAVE_SETTINGS.entities:
        assert isinstance(desc, BinarySensorDesc), desc.key
        assert desc.value_fn("on") is True
        assert desc.value_fn("off") is False


def test_settings_has_no_orphan_unit_format_sensors():
    """weightUnit/timeFormat are deliberately unbound -- see the
    capability's comment."""
    keys = {e.key for e in microwave.MICROWAVE_SETTINGS.entities}
    assert "weight_unit" not in keys
    assert "time_format" not in keys


def test_hood_options_read_the_spec_resource():
    """The status rep carries no vocabulary of its own; both lists live on
    the sibling /hood/spec/vs/0."""
    resources = {
        "/hood/spec/vs/0": {
            "fanSpeedList": ["off", "low", "medium", "high", "boost"],
            "lampStateList": ["off", "medium", "on"],
        }
    }
    assert _hood_entity("hood_fan_speed").options(resources) == [
        "off",
        "low",
        "medium",
        "high",
        "boost",
    ]
    assert _hood_entity("hood_lamp").options(resources) == ["off", "medium", "on"]


def test_hood_fan_speed_options_keep_currently_unavailable_speeds():
    """unavailableFanSpeedList says what can't be *selected* right now.
    Nothing here is selectable, and an enum sensor still has to render
    whatever the device reports, so the list isn't subtracted."""
    resources = {
        "/hood/spec/vs/0": {"fanSpeedList": ["off", "low", "boost"]},
        "/hood/status/vs/0": {"unavailableFanSpeedList": ["boost"], "fanSpeed": "boost"},
    }
    assert _hood_entity("hood_fan_speed").options(resources) == ["off", "low", "boost"]


def test_hood_entities_gated_off_without_spec():
    """An enum sensor with no options is a broken entity in HA, so both
    stand down on a board reporting status without its spec sibling."""
    status = {"fanSpeed": "off", "lamp": "off"}
    for key in ("hood_fan_speed", "hood_lamp"):
        desc = _hood_entity(key)
        assert desc.exists_fn(status, {"/hood/status/vs/0": status}) is False
        assert (
            desc.exists_fn(
                status,
                {
                    "/hood/status/vs/0": status,
                    "/hood/spec/vs/0": {
                        "fanSpeedList": ["off", "low"],
                        "lampStateList": ["off", "on"],
                    },
                },
            )
            is True
        )


def test_hood_grease_filter_alarm_detects_any_active_alarm():
    desc = _hood_entity("grease_filter_alarm")
    assert desc.value_fn([{"filterType": "greaseFilter", "alarm": "off"}]) is False
    assert desc.value_fn([{"filterType": "greaseFilter", "alarm": "on"}]) is True
    # A null/blank alarm is no alarm -- str(None).lower() is 'none', which
    # a bare != "off" check would read as active.
    assert desc.value_fn([{"filterType": "greaseFilter", "alarm": None}]) is False
    assert desc.value_fn([{"filterType": "greaseFilter"}]) is False
    assert desc.value_fn([]) is False
    assert desc.value_fn(None) is False


def test_hood_front_vent_switch_reads_and_writes_on_off():
    desc = _hood_entity("front_vent", SwitchDesc)
    assert desc.value_fn("on") is True
    assert desc.value_fn("off") is False
    assert desc.write_fn is not None
    assert desc.write_fn("On", {}) == (["hood", "control", "vs", "0"], {"frontVent": "on"})
    assert desc.write_fn("Off", {}) == (["hood", "control", "vs", "0"], {"frontVent": "off"})
    assert desc.write_fn("Open", {}) is None
    assert desc.supersedes == (("binary_sensor", "front_vent_open"),)


# ---------------------------------------------------------------------------
# MICROWAVE_MODE — lamp lights (#568)
# ---------------------------------------------------------------------------


def _lamp(*, brightness: bool):
    return next(
        e
        for e in microwave.MICROWAVE_MODE.entities
        if isinstance(e, LightDesc) and e.supports_brightness is brightness
    )


def test_lamp_descriptors_are_mutually_exclusive():
    bare = _lamp(brightness=True)
    upper = _lamp(brightness=False)
    assert bare.exists_fn is not None
    assert upper.exists_fn is not None

    no_lamp = {"x.com.samsung.da.options": ["DeviceType_MW7300B-/EU1", "Sound_Off"]}
    assert bare.exists_fn(no_lamp, {}) is False
    assert upper.exists_fn(no_lamp, {}) is False

    bare_lamp = {"x.com.samsung.da.options": ["Lamp_Off", "Sound_On"]}
    assert bare.exists_fn(bare_lamp, {}) is True
    assert upper.exists_fn(bare_lamp, {}) is False

    upper_lamp = {"x.com.samsung.da.options": ["UpperLamp_Off", "Sound_Off"]}
    assert bare.exists_fn(upper_lamp, {}) is False
    assert upper.exists_fn(upper_lamp, {}) is True

    both_tokens = {"x.com.samsung.da.options": ["Lamp_Low", "UpperLamp_On"]}
    assert bare.exists_fn(both_tokens, {}) is True
    assert upper.exists_fn(both_tokens, {}) is False


def test_lamp_reads_three_brightness_levels():
    desc = _lamp(brightness=True)
    assert desc.value_fn(["Lamp_Off"]) == 0
    assert desc.value_fn(["Lamp_Low"]) == 128
    assert desc.value_fn(["Lamp_High"]) == 255
    assert desc.value_fn(["Lamp_On"]) == 255
    assert desc.value_fn(["Sound_On"]) is None


def test_lamp_brightness_writes_supported_ranges():
    desc = _lamp(brightness=True)
    rep = {"x.com.samsung.da.options": ["Lamp_Off"]}
    assert desc.write_fn is not None
    expected = {0: "Off", 1: "Low", 128: "Low", 129: "High", 255: "High"}
    for brightness, level in expected.items():
        assert desc.write_fn(brightness, rep) == (
            ["mode", "vs", "0"],
            {"x.com.samsung.da.options": [f"Lamp_{level}"]},
        )
    assert desc.write_fn("invalid", rep) is None
    assert desc.write_fn(128, {}) is None


def test_upper_lamp_reads_and_writes_on_off_values():
    desc = _lamp(brightness=False)
    assert desc.value_fn(["UpperLamp_Off"]) is False
    assert desc.value_fn(["UpperLamp_On"]) is True
    rep = {"x.com.samsung.da.options": ["UpperTimerState_Ready", "UpperLamp_Off"]}
    assert desc.write_fn is not None
    assert desc.write_fn(True, rep) == (
        ["mode", "vs", "0"],
        {"x.com.samsung.da.options": ["UpperLamp_On"]},
    )
    assert desc.write_fn(False, rep) == (
        ["mode", "vs", "0"],
        {"x.com.samsung.da.options": ["UpperLamp_Off"]},
    )
    assert desc.write_fn("On", rep) is None
    assert desc.write_fn(True, {}) is None


def test_lamp_switch_and_level_select_stay_but_are_disabled_by_default():
    """#568: the light replaces them for new installs, while existing
    entities keep their unique_ids, so the light gets its own key."""
    lamp_entities = [e for e in microwave.MICROWAVE_MODE.entities if "lamp" in e.key]
    by_type = {(type(e).__name__, e.key) for e in lamp_entities}
    assert ("SwitchDesc", "lamp") in by_type
    assert ("SelectDesc", "lamp_level") in by_type
    assert {e.key for e in lamp_entities if isinstance(e, LightDesc)} == {"lamp_light"}
    for e in lamp_entities:
        assert e.enabled_default is isinstance(e, LightDesc), e.key


def test_progress_reads_unknown_for_the_fixed_201_a_running_cook_reports():
    """#181: TP1X microwaves report progressPercentage 201 from start to end
    of a cook, which is no percentage."""
    desc = next(e for e in oven.OVEN_OPERATIONAL_STATE.entities if e.key == "progress_percentage")
    assert desc.rep_fn is not None
    running = {"x.com.samsung.da.state": "Run"}
    assert desc.rep_fn({**running, "x.com.samsung.da.progressPercentage": "201"}) is None
    assert desc.rep_fn({**running, "x.com.samsung.da.progressPercentage": "40"}) == 40
    assert desc.rep_fn({"x.com.samsung.da.state": "Ready"}) == 0


def _no_modes_spell(resources, mode_spec="[]"):
    """The LCD_R18 microwave after a Wi-Fi board restart (#600): only
    HOMECARE_WIZARD_V2 listed, and an empty modeSpec."""
    mode = {
        **resources["/mode/vs/0"],
        "x.com.samsung.da.supportedModes": ["HOMECARE_WIZARD_V2"],
        "x.com.samsung.da.modeSpec": mode_spec,
    }
    return {**resources, "/mode/vs/0": mode}


def test_microwave_keeps_its_type_from_a_remembered_mode_spec():
    """#744: without its modes the microwave resolved as an oven, and the
    Sound sweep then judged its own Sound switch by the oven's check. The
    coordinator fills in the remembered modeSpec, which still names the
    MicroWave modes."""
    from custom_components.localthings.registry.capabilities import cook
    from tests.conftest import _load_device

    resources = _load_device("microwave_mw7300b")
    spec = resources["/mode/vs/0"]["x.com.samsung.da.modeSpec"]
    oic = ("oic.wk.d", "oic.d.oven")
    spell = _no_modes_spell(resources)

    reg = resolve(spell, device_types=oic)
    assert reg is not None and reg.name != "microwave"

    remembered = cook.with_cached_specs(spell, {"/mode/vs/0": spec})
    reg = resolve(remembered, device_types=oic)
    assert reg is not None and reg.name == "microwave"


def test_an_empty_mode_list_does_not_type_from_the_mode_spec():
    """Only the #600 shape (HOMECARE flags alone) falls back to modeSpec."""
    from tests.conftest import _load_device

    resources = _load_device("microwave_mw7300b")
    spec = resources["/mode/vs/0"]["x.com.samsung.da.modeSpec"]
    mode = {
        **resources["/mode/vs/0"],
        "x.com.samsung.da.supportedModes": [],
        "x.com.samsung.da.modeSpec": spec,
    }
    reg = resolve({**resources, "/mode/vs/0": mode}, device_types=("oic.wk.d", "oic.d.oven"))
    assert reg is not None and reg.name != "microwave"


_HOOD_SPEC = {
    "fanSpeedList": ["off", "low", "medium", "high", "boost"],
    "lampStateList": ["off", "medium", "on"],
}


def test_hood_fan_writes_spec_speeds_and_off():
    desc = _hood_entity("hood_fan")
    resources = {"/hood/spec/vs/0": _HOOD_SPEC}
    assert desc.write_fn("low", {}, None, resources) == (
        ["hood", "control", "vs", "0"],
        {"fanSpeed": "low"},
    )
    assert desc.write_fn("boost", {}, None, resources)[1] == {"fanSpeed": "boost"}
    assert desc.write_fn("off", {}, None, resources)[1] == {"fanSpeed": "off"}
    assert desc.write_fn("turbo", {}, None, resources) is None


def test_hood_light_reads_status_levels_as_brightness():
    desc = _hood_entity("hood_light", LightDesc)
    assert desc.value_fn("off") == 0
    assert desc.value_fn("medium") == 128
    assert desc.value_fn("on") == 255
    assert desc.value_fn(None) is None


def test_hood_light_writes_the_control_vocabulary():
    """Writing low/high reads back as medium/on; medium and on are ignored."""
    desc = _hood_entity("hood_light", LightDesc)
    assert desc.write_fn(0, {}) == (["hood", "control", "vs", "0"], {"lamp": "off"})
    assert desc.write_fn(1, {})[1] == {"lamp": "low"}
    assert desc.write_fn(128, {})[1] == {"lamp": "low"}
    assert desc.write_fn(129, {})[1] == {"lamp": "high"}
    assert desc.write_fn(255, {})[1] == {"lamp": "high"}
    assert desc.write_fn("bright", {}) is None


def test_hood_controls_gated_on_spec_vocabulary():
    status = {"fanSpeed": "off", "lamp": "off"}
    fan = _hood_entity("hood_fan")
    light = _hood_entity("hood_light", LightDesc)
    assert fan.exists_fn(status, {}) is False
    assert light.exists_fn(status, {}) is False
    with_spec = {"/hood/spec/vs/0": _HOOD_SPEC}
    assert fan.exists_fn(status, with_spec) is True
    assert light.exists_fn(status, with_spec) is True
    # A lamp vocabulary other than the verified one has no known write mapping.
    other = {"/hood/spec/vs/0": {**_HOOD_SPEC, "lampStateList": ["off", "on"]}}
    assert light.exists_fn(status, other) is False


def test_hood_controls_gated_on_the_probed_control_href():
    """No model list: the fan, light and front vent switch need the probed
    /hood/control/vs/0, and the read-only sensor stands in where it's absent."""
    for key, cls in (("hood_fan", FanDesc), ("hood_light", LightDesc), ("front_vent", SwitchDesc)):
        desc = _hood_entity(key, cls)
        assert desc.requires_href == "/hood/control/vs/0"
        assert desc.absent_href is None
    sensor = _hood_entity("front_vent_open", BinarySensorDesc)
    assert sensor.absent_href == "/hood/control/vs/0"
    assert sensor.requires_href is None
    assert range_hood.HOOD_STATUS.write_only_hrefs == ("/hood/control/vs/0",)
