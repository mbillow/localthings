"""Tests for range/cooktop-oven combo support (issue #44)."""

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import for_device_by_model
from custom_components.localthings.registry.capabilities import range as range_caps
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import SelectDesc, SensorDesc, SwitchDesc
from tests.conftest import _load_device


def _range():
    resources = _load_device("range")
    info = resources["/information/vs/0"]
    reg = for_device_by_model(
        info["x.com.samsung.da.modelNum"],
        info["x.com.samsung.da.description"],
    )
    return reg, resources


def _state():
    reg, resources = _range()
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities)
    return flatten(bound, resources)


def test_range_model_resolves_to_range_registry():
    reg, _ = _range()
    assert reg is not None and reg.name == "range"


def test_no_unbound_hrefs():
    """Every resource in the issue #44 dump binds or is ignored -- clears the
    coverage-gap repair."""
    reg, resources = _range()
    unbound = []
    discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []


def test_expected_entities_present():
    state = _state()
    for key in (
        "power_switch",
        "oven_setpoint",
        "current_temp_c",
        "oven_mode",
        "machine_state",
        "door_open",
        "cloud_connected",
        "cooktop_state",
        "cooktop_safety_shutoff_enabled",
        "burner_0_power_level",
        "burner_0_state",
        "burner_0_hot_surface",
        "burner_3_power_level",
        "burner_3_state",
        "burner_3_hot_surface",
    ):
        assert key in state, key


def test_unreported_burners_gated_out():
    """Dump reports numberOfBurners=4 (indices 0-3) -- burner slots 4/5 of
    MAX_BURNERS must not appear as entities."""
    state = _state()
    for key in ("burner_4_power_level", "burner_5_power_level"):
        assert key not in state, key


def test_burner_power_level_write_is_read_modify_write():
    desc = next(
        e
        for e in range_caps.COOKTOP_STATUS.entities
        if e.key == "burner_1_power_level" and isinstance(e, SelectDesc)
    )
    rep = {
        "burnerList": [
            {"burnerNumber": 0, "powerLevel": "3"},
            {"burnerNumber": 1, "powerLevel": "0"},
        ]
    }
    assert desc.write_fn is not None
    result = desc.write_fn("boost", rep)
    assert result is not None
    path, body = result
    assert path == ["cooktop", "status", "vs", "0"]
    burners = {b["burnerNumber"]: b["powerLevel"] for b in body["burnerList"]}
    assert burners[1] == "boost"
    assert burners[0] == "3"  # sibling burner untouched


def test_burner_power_level_write_rejects_missing_burner():
    desc = next(
        e
        for e in range_caps.COOKTOP_STATUS.entities
        if e.key == "burner_2_power_level" and isinstance(e, SelectDesc)
    )
    rep = {"burnerList": [{"burnerNumber": 0, "powerLevel": "0"}]}
    assert desc.write_fn is not None
    assert desc.write_fn("5", rep) is None


def test_burner_hot_surface_true_when_not_normal():
    desc = next(e for e in range_caps.COOKTOP_STATUS.entities if e.key == "burner_0_hot_surface")
    assert desc.value_fn([{"burnerNumber": 0, "hotSurfaceState": "hot"}]) is True
    assert desc.value_fn([{"burnerNumber": 0, "hotSurfaceState": "normal"}]) is False


def test_burner_pan_detected():  # issue #86
    desc = next(e for e in range_caps.COOKTOP_STATUS.entities if e.key == "burner_0_pan_detected")
    assert desc.value_fn([{"burnerNumber": 0, "panDetection": True}]) is True
    assert desc.value_fn([{"burnerNumber": 0, "panDetection": False}]) is False
    assert desc.value_fn([{"burnerNumber": 1, "panDetection": True}]) is False  # different burner


def test_cooktop_power_is_read_only():  # issue #86
    desc = next(e for e in range_caps.COOKTOP_STATUS.entities if e.key == "cooktop_power")
    assert desc.value_fn("On") is True
    assert desc.value_fn("Off") is False
    assert not hasattr(desc, "write_fn")  # BinarySensorDesc has no write path at all


def test_cooktop_child_lock_write():  # issue #86
    desc = next(
        e
        for e in range_caps.COOKTOP_STATUS.entities
        if e.key == "cooktop_child_lock" and isinstance(e, SwitchDesc)
    )
    assert desc.value_fn("on") is True
    assert desc.value_fn("off") is False
    assert desc.write_fn is not None
    result = desc.write_fn("On", {})
    assert result is not None
    path, body = result
    assert path == ["cooktop", "status", "vs", "0"]
    assert body == {"childLock": "on"}
    assert desc.write_fn("Bogus", {}) is None


def test_probe_status_temperature_unit_reads_live_field():  # issue #86
    desc = next(
        e
        for e in range_caps.PROBE_STATUS.entities
        if e.key == "probe_temperature" and isinstance(e, SensorDesc)
    )
    assert desc.unit_fn is not None
    assert desc.unit_fn({"temperatureUnit": "C"}) == "°C"
    assert desc.unit_fn({"temperatureUnit": "F"}) == "°F"
    assert desc.unit_fn({}) == "°C"


def test_probe_status_connected_value_fn():  # issue #86
    desc = next(e for e in range_caps.PROBE_STATUS.entities if e.key == "probe_connected")
    assert desc.value_fn("Connected") is True
    assert desc.value_fn("Disconnected") is False


def test_nx58k7850ss_has_no_unbound_hrefs():
    """Issue #624's Flex Duo range reports the oven's diagnosisStart shape
    on /diagnosis/vs/0, which raised the coverage repair until the range
    bound it the way the oven registry does."""
    from custom_components.localthings.registry.by_type import resolve

    resources = _load_device("range_nx58k7850ss")
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.range"))
    assert reg is not None and reg.name == "range"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []
    assert flatten(bound, resources)["diagnosis_status"] == "ready"


def test_a_dacor_ranges_bluetooth_hood_link_binds_the_cooktops_hood_entities():
    """#947: the DOP30T940DS reports the cooktop's /bluetooth/hood/status/vs/0."""
    reg, plain = _range()
    href = "/bluetooth/hood/status/vs/0"
    resources = {
        **plain,
        href: {
            "connectionState": "disconnected",
            "micomModelId": "",
            "firmwareVersion": "",
            "power": "off",
            "fanSpeed": 0,
            "lampState": "off",
            "timer": {},
        },
    }
    gaps = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
    assert href not in gaps
    state = flatten(bound, resources)
    assert state["paired_hood_connected"] is False
    assert state["paired_hood_fan_speed"] == 0


def _options_rep(mask=None, warming=None):
    options = ["DeviceType_NE59M6850SS/AA"]
    if mask is not None:
        options.append(f"Cooktop_{mask}")
    if warming is not None:
        options.append(f"WarmingCenter_{warming}")
    return {"x.com.samsung.da.options": options}


def _options_rep_value(desc, rep):
    assert desc.rep_fn is not None
    return desc.rep_fn(rep)


def _options_exists(desc, rep):
    assert desc.exists_fn is not None
    return desc.exists_fn(rep, {})


def test_options_cooktop_individual_burners():
    """NE59M6850SS/AA: bit 2 is not a burner; four positions are verified."""
    entities = {e.key: e for e in range_caps.OPTIONS_COOKTOP_ENTITIES}
    bits = {
        "front_left_burner": 1,
        "rear_left_burner": 2,
        "rear_right_burner": 8,
        "front_right_burner": 16,
    }
    for active_key, mask in bits.items():
        rep = _options_rep(mask, "Off")
        for key in bits:
            assert _options_rep_value(entities[key], rep) is (key == active_key)
        assert _options_rep_value(entities["cooktop_active"], rep) is True

    rep = _options_rep(27, "Off")
    assert all(_options_rep_value(entities[key], rep) is True for key in bits)
    assert _options_rep_value(entities["cooktop_active"], rep) is True


def test_options_cooktop_warming_center_and_idle():
    entities = {e.key: e for e in range_caps.OPTIONS_COOKTOP_ENTITIES}
    for level in ("Off", "Low", "Mid", "High"):
        rep = _options_rep(0, level)
        assert _options_rep_value(entities["warming_center_level"], rep) == level
        assert _options_rep_value(entities["cooktop_active"], rep) is (level != "Off")
        assert all(
            _options_rep_value(entities[key], rep) is False
            for key in (
                "front_left_burner",
                "rear_left_burner",
                "rear_right_burner",
                "front_right_burner",
            )
        )


def test_options_cooktop_invalid_and_missing_data():
    entities = {e.key: e for e in range_caps.OPTIONS_COOKTOP_ENTITIES}
    cases = (
        {},
        {"x.com.samsung.da.options": "Cooktop_1"},
        _options_rep(),
        {"x.com.samsung.da.options": ["Cooktop_1", "Cooktop_2", "WarmingCenter_Off"]},
        _options_rep("invalid", "Off"),
        _options_rep(4, "Off"),  # Unknown bit must not be mistaken for all-off.
    )
    for rep in cases:
        assert range_caps._options_cooktop_mask(rep) is None
        for key in (
            "front_left_burner",
            "rear_left_burner",
            "rear_right_burner",
            "front_right_burner",
        ):
            assert _options_rep_value(entities[key], rep) is None
            assert _options_exists(entities[key], rep) is False
        assert _options_rep_value(entities["cooktop_active"], rep) is None
        assert _options_exists(entities["cooktop_active"], rep) is False

    for rep in (_options_rep(0), _options_rep(0, "Bogus")):
        assert range_caps._options_warming_level(rep) is None
        assert _options_exists(entities["warming_center_level"], rep) is False
        assert _options_rep_value(entities["cooktop_active"], rep) is None
