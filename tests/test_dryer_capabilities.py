"""Tests for dryer support and washer/dryer consistency (issue #14)."""

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import for_device_by_model, resolve
from custom_components.localthings.registry.capabilities import dryer, ignored
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import ButtonDesc, SelectDesc, SensorDesc
from tests.conftest import _load_device


def _dryer():
    resources = _load_device("dryer")
    info = resources["/information/vs/0"]
    reg = for_device_by_model(
        info["x.com.samsung.da.modelNum"],
        info["x.com.samsung.da.description"],
    )
    return reg, resources


def _state():
    reg, resources = _dryer()
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities)
    return flatten(bound, resources)


def test_dryer_model_resolves_to_dryer_registry():
    reg, _ = _dryer()
    assert reg is not None and reg.name == "dryer"


def test_no_unbound_hrefs():
    """Every resource in the issue #14 dump binds or is ignored -- clears the
    coverage-gap repair."""
    reg, resources = _dryer()
    unbound = []
    discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []


def test_expected_entities_present():
    state = _state()
    for key in (
        "buzzer_sound_enabled",
        "cycle",
        "power_switch",
        "child_lock",
        "remote_control",
        "dry_level",
        "wrinkle_prevent",
        "damp_alert",
        "wrinkle_prevent_active",
        "energy_kwh",
    ):
        assert key in state, key


def test_dry_level_presence_is_field_gated_not_narrowed_by_an_exists_fn():
    """dry_level must appear wherever the sensor it replaced did.

    washer.py gates its combo dry_level on supportedDryLevel to tell a combo
    from a plain washer; every dryer has a dry level, so the same gate here
    would only ever suppress the entity -- including on a rep that is merely
    a stub at discovery, which entity._is_included deliberately admits so a
    sub-poll can populate it.

    A missing entity would be permanent and silent: cleanup.RETIRED_KEYS
    removes the old sensor row on every setup, unconditionally, so there is
    nothing left to fall back to.
    """
    desc = next(e for e in dryer.DRYER_SETTINGS.entities if e.key == "dry_level")
    assert isinstance(desc, SelectDesc)
    assert desc.exists_fn is None
    assert desc.field == "x.com.samsung.da.dryLevel"


def test_job_beginning_status_reads_current_status():
    """The dump carries x.com.samsung.da.currentStatus (not the old
    jobBeginingStatus field the dryer descriptor used to read), so the sensor
    is populated instead of blank."""
    assert _state()["job_beginning_status"] == "none"  # the dump's "None", lower-cased


def test_power_watts_gated_for_dead_sentinel():
    """instantaneousPower is the dead '-500' sentinel on this dryer, so the
    misleading 0 W power sensor is suppressed; cumulative energy still shows."""
    state = _state()
    assert "power_watts" not in state
    assert "energy_kwh" in state


def test_course_bound_to_shared_course_vs_0():
    """Dryer course uses the shared /course/vs/0 cycle select, with the
    translation key built from the device's own course table (see
    laundry.cycle_select) -- confirmed dryers report Table_03, matching
    the shipped dryer_cycle_table_03 translations, consistent with
    washer/dishwasher."""
    assert dryer.DRYER_COURSE.href == "/course/vs/0"
    desc = next(
        e for e in dryer.DRYER_COURSE.entities if e.key == "cycle" and isinstance(e, SelectDesc)
    )
    assert callable(desc.translation_key)
    table_03 = {"/st/dryercourse/vs/0": {"x.com.samsung.da.st.courseTable": "Table_03"}}
    assert desc.translation_key(table_03) == "dryer_cycle_table_03"
    assert desc.translation_key({}) == "cycle"
    live = {"/wm/editcourse/vs/0": {"x.com.samsung.da.editCourseList": "EditCourseList_1620"}}
    assert desc.options(live) == ["16", "20"]
    rep = {"x.com.samsung.da.options": ["Course_16", "GMT_02"]}
    assert desc.rep_fn is not None
    assert desc.rep_fn(rep) == "16"


def test_a_personal_course_is_labelled_with_the_name_the_dryer_reports():
    """F1-FA are the owner's own courses, named on /wm/personalcourse/vs/0 --
    the same resource a washer's names come from (issue #1362). An
    unrecognized standard code still displays verbatim."""
    desc = next(
        e for e in dryer.DRYER_COURSE.entities if e.key == "cycle" and isinstance(e, SelectDesc)
    )
    encoded = "ED919CECA480"
    resources = {
        "/wm/personalcourse/vs/0": {
            "x.com.samsung.da.courses": [f"F1_0106{encoded}020003", "F2_00"],
        },
    }
    name = bytes.fromhex(encoded).decode("utf-8")
    assert desc.display_fn is not None
    label = desc.display_fn
    assert label("F1", resources) == name
    assert label("3E", resources) == "3E"
    assert label("F2", resources) == "F2"


def test_awm_m64_dryer_reads_its_course_table_from_st_washercourse():
    """The DV90F53AESAC (AWM-US-M64-25-DV90) capture reports only
    AutoLinkCycle_<code> on /st/dryercourse and its Table_03 on
    /st/washercourse, as does a DV90F09F4SU2 (AWM-EU-M64-24-DV94), so the
    cycle select falls back to that href."""
    from custom_components.localthings.catalog import translated_states

    desc = next(
        e for e in dryer.DRYER_COURSE.entities if e.key == "cycle" and isinstance(e, SelectDesc)
    )
    resources = _load_device("dryer_dv90f53aesac")
    assert desc.translation_key(resources) == "dryer_cycle_table_03"
    codes = {code.lower() for code in desc.options(resources)}
    assert len(codes) == 20
    named = translated_states("select", "dryer_cycle_table_03")
    # No capture or device names these three codes yet; drop them from here once one does.
    unnamed = {"52", "31", "0d"}
    assert codes - unnamed <= named
    assert unnamed.isdisjoint(named)


def test_dv8000ck_dryer_uses_model_variant_catalog():
    """0d Rack Dry / 48 Room Care+ were confirmed on a DV22DB8790BE
    (DV8000CK) only, so they live in a model variant of Table_03 rather
    than the shared catalog other Table_03 dryers read."""
    from custom_components.localthings.catalog import translated_states

    desc = next(
        e for e in dryer.DRYER_COURSE.entities if e.key == "cycle" and isinstance(e, SelectDesc)
    )
    resources = {
        "/st/dryercourse/vs/0": {"x.com.samsung.da.st.courseTable": "Table_03"},
        "/information/vs/0": {
            "x.com.samsung.da.description": "DA_WM_TP1_21_COMMON_DV8000CK/DD00-0000000_0001"
        },
    }
    assert desc.translation_key(resources) == "dryer_cycle_table_03_dv8000ck"
    variant = translated_states("select", "dryer_cycle_table_03_dv8000ck")
    assert {"0d", "48"} <= variant
    shared = translated_states("select", "dryer_cycle_table_03")
    assert not {"0d", "48"} & shared


def test_st_dryercourse_table_wins_over_st_washercourse():
    desc = next(
        e for e in dryer.DRYER_COURSE.entities if e.key == "cycle" and isinstance(e, SelectDesc)
    )
    resources = {
        "/st/dryercourse/vs/0": {"x.com.samsung.da.st.courseTable": "Table_00"},
        "/st/washercourse/vs/0": {"x.com.samsung.da.st.courseTable": "Table_03"},
    }
    assert desc.translation_key(resources) == "dryer_cycle_table_00"


def test_reported_table_00_course_codes_are_translated():
    """The DVE45R6300W/A3 reporter confirmed these codes by selecting each
    cycle and reading back the raw course code (issue #357). A DV6800N --
    same DA_WM_A51_20_COMMON board, also Table_00 -- later confirmed 14 more
    (issue #394): a different subset of the same table, not a conflicting
    code family (its one code in common with #357, 'a5', means Bedding on
    both), so both sets share the one dryer_cycle_table_00 catalog entry."""
    from custom_components.localthings.catalog import translated_states

    desc = next(
        e for e in dryer.DRYER_COURSE.entities if e.key == "cycle" and isinstance(e, SelectDesc)
    )
    table_00 = {"/st/dryercourse/vs/0": {"x.com.samsung.da.st.courseTable": "Table_00"}}
    assert desc.translation_key(table_00) == "dryer_cycle_table_00"
    confirmed = {
        "01",
        "9c",
        "a5",
        "9e",
        "9b",
        "27",
        "a0",
        "a4",
        "a6",
        "a3",
        "a2",  # issue #357
        "9a",
        "ca",
        "db",
        "99",
        "93",
        "b5",
        "d7",
        "96",
        "97",
        "7f",
        "98",
        "eb",
        "b6",  # issue #394
    }
    assert confirmed <= translated_states("select", "dryer_cycle_table_00")


def test_dv22n6850hx_table_00_course_codes_are_translated():
    """All 14 Table_00 courses advertised by DV22N6850HX (DA_WM_A51_20_COMMON)
    have labels matching documented panel labels and per-course masks (#464)."""
    from custom_components.localthings.catalog import translated_states

    confirmed = {
        "01",
        "0e",
        "15",
        "23",
        "56",
        "65",
        "74",
        "7d",
        "7e",
        "82",
        "83",
        "95",
        "99",
        "ec",
    }
    assert confirmed <= translated_states("select", "dryer_cycle_table_00")


def test_st_dryercourse_is_ignored():
    """/st/dryercourse/vs/0 re-encodes the course exposed via /course/vs/0 and
    is globally ignored -- the mirror of /st/washercourse/vs/0."""
    ignored_hrefs = {c.href for c in ignored.IGNORED}
    assert "/st/dryercourse/vs/0" in ignored_hrefs
    assert "/st/washercourse/vs/0" in ignored_hrefs


class TestDampAlert:
    """Damp Alert switch over /course/vs/0's options[] array."""

    @staticmethod
    def _desc():
        return next(e for e in dryer.DRYER_COURSE.entities if e.key == "damp_alert")

    def test_exists_only_when_token_present(self):
        assert self._desc().exists_fn({"x.com.samsung.da.options": []}, {}) is False
        rep = {"x.com.samsung.da.options": ["MixedLoadBell_Disable"]}
        assert self._desc().exists_fn(rep, {}) is True

    def test_reads_enable_and_disable(self):
        rep = lambda token: {"x.com.samsung.da.options": [token]}  # noqa: E731
        assert self._desc().rep_fn(rep("MixedLoadBell_Enable")) is True
        assert self._desc().rep_fn(rep("MixedLoadBell_Disable")) is False

    def test_write_maps_on_off_to_enable_disable(self):
        rep = {"x.com.samsung.da.options": ["MixedLoadBell_Disable", "GMT_F2"]}
        path, body = self._desc().write_fn("On", rep)
        assert path == ["course", "vs", "0"]
        assert body == {"x.com.samsung.da.options": ["MixedLoadBell_Enable"]}

        rep = {"x.com.samsung.da.options": ["MixedLoadBell_Enable"]}
        path, body = self._desc().write_fn("Off", rep)
        assert body == {"x.com.samsung.da.options": ["MixedLoadBell_Disable"]}

    def test_write_rejects_non_on_off_payload(self):
        rep = {"x.com.samsung.da.options": ["MixedLoadBell_Disable"]}
        assert self._desc().write_fn("bogus", rep) is None

    def test_write_needs_a_populated_options_array(self):
        assert self._desc().write_fn("On", {}) is None

    def test_reads_the_setting_beside_a_shared_prefix_status(self):
        """See common._SHARED_PREFIX_SETTINGS."""
        rep = {"x.com.samsung.da.options": ["MixedLoadBell_Nothing", "MixedLoadBell_Enable"]}
        assert self._desc().rep_fn(rep) is True
        rep = {"x.com.samsung.da.options": ["MixedLoadBell_Detected", "MixedLoadBell_Disable"]}
        assert self._desc().rep_fn(rep) is False

    def test_only_a_status_reads_unknown(self):
        rep = {"x.com.samsung.da.options": ["MixedLoadBell_Nothing", "Course_01"]}
        assert self._desc().rep_fn(rep) is None


class TestWrinklePreventActive:
    """Wrinkle-prevent running indicator over /course/vs/0's options[] array."""

    @staticmethod
    def _desc():
        return next(e for e in dryer.DRYER_COURSE.entities if e.key == "wrinkle_prevent_active")

    def test_exists_only_when_token_present(self):
        assert self._desc().exists_fn({"x.com.samsung.da.options": []}, {}) is False
        rep = {"x.com.samsung.da.options": ["WrinklePreventRunning_Off"]}
        assert self._desc().exists_fn(rep, {}) is True

    def test_reads_on_and_off(self):
        rep = lambda token: {"x.com.samsung.da.options": [token]}  # noqa: E731
        assert self._desc().rep_fn(rep("WrinklePreventRunning_On")) is True
        assert self._desc().rep_fn(rep("WrinklePreventRunning_Off")) is False


def _dv6800n():
    resources = _load_device("dryer_dv6800n")
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.dryer"))
    return reg, resources


def test_dv6800n_no_unbound_hrefs():
    """Every resource in the issue #394 dump binds or is ignored."""
    reg, resources = _dv6800n()
    unbound = []
    discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []


def test_dv6800n_course_codes_read_from_dump():
    """A DV6800N (DA_WM_A51_20_COMMON, issue #394) reports 'Table_00' same
    as #357's DVE45R6300W/A3, so it resolves to the same catalog entry --
    its /course/vs/0 supportedOptions just advertises a different subset of
    the same table (see test_reported_table_00_course_codes_are_translated)."""
    _, resources = _dv6800n()
    desc = next(
        e for e in dryer.DRYER_COURSE.entities if e.key == "cycle" and isinstance(e, SelectDesc)
    )
    assert desc.translation_key(resources) == "dryer_cycle_table_00"
    confirmed = ["9A", "CA", "DB", "99", "93", "B5", "D7", "A5", "96", "97", "7F", "98", "EB", "B6"]
    assert desc.options(resources) == confirmed


def _settings_desc(key):
    return next(e for e in dryer.DRYER_SETTINGS.entities if e.key == key)


def _on_course(resources, code):
    """The same dump with a different course selected."""
    rep = dict(resources["/course/vs/0"])
    rep["x.com.samsung.da.options"] = [
        f"Course_{code}" if o.startswith("Course_") else o for o in rep["x.com.samsung.da.options"]
    ]
    return {**resources, "/course/vs/0": rep}


def test_dv6800n_dry_time_and_dry_level_narrow_to_complementary_courses():
    """The two dials are mutually exclusive per course on this board (see
    test_dv6800n_dry_policy_agrees_with_the_other_board_family), so narrowing
    both collapses whichever one the selected course does not use down to its
    live value -- rather than offering a dial the appliance will ignore.

    Course 9A (Cotton) is a dry-level course and 7F (Time Dry) a timed one.
    The live dryTime is 00:00:00 throughout this dump, which is why it
    survives on 7F despite sitting outside that course's mask: the union
    that keeps a live value addressable is what stops the entity reading as
    unknown mid-course-change.
    """
    _, resources = _dv6800n()
    level, timed = _settings_desc("dry_level"), _settings_desc("dry_time")

    cotton = _on_course(resources, "9A")
    assert level.options(cotton) == ["1", "2", "3"]
    assert timed.options(cotton) == ["00:00:00"]

    time_dry = _on_course(resources, "7F")
    assert level.options(time_dry) == ["2"]
    assert timed.options(time_dry) == [
        "00:00:00",
        "00:30:00",
        "01:00:00",
        "01:30:00",
        "02:00:00",
        "02:30:00",
    ]


def test_dry_time_keeps_its_full_list_where_the_board_carries_no_0xe_group():
    """Every board here but the DV6800N reports a supportedDryTime with no
    0xE group anywhere in supportedOptions. Absence there is not a refusal --
    course_option_mask returns None and the full list stands, so naming 0xE
    narrows nothing on a board that never spoke about it.

    All four are checked rather than one, because they are also the boards
    whose lists run past the eight entries a one-byte mask can address: if a
    later dump pairs a long list with a 0xE group, this is where it surfaces.
    """
    desc = _settings_desc("dry_time")
    for name in ("dryer", "dryer_dv80h", "dryer_tp1_21_drum_clean", "washer_dryer_onebody_awm"):
        resources = _load_device(name)
        supported = resources["/washer/vs/0"]["x.com.samsung.da.supportedDryTime"]
        assert len(supported) >= 11, name
        assert desc.options(resources) == supported, name


def test_dv8900b_course_list_is_fully_translated():
    """A DV8900B reporting Table_03 (issue #464): every course its
    editCourseList advertises has a name. The owner confirmed 2F, 30, 32, 33,
    34, 35, 36 and 3E by selecting each cycle on the panel."""
    from custom_components.localthings.catalog import translated_states

    desc = next(
        e for e in dryer.DRYER_COURSE.entities if e.key == "cycle" and isinstance(e, SelectDesc)
    )
    live = {
        "/wm/editcourse/vs/0": {
            "x.com.samsung.da.editCourseList": "EditCourseList_01360605022F173E073335340E3032"
        }
    }
    codes = {code.lower() for code in desc.options(live)}
    assert {"2f", "30", "32", "33", "34", "35", "36", "3e"} <= codes
    assert codes <= translated_states("select", "dryer_cycle_table_03")


def test_gas_dryer_type_is_named():
    """A DV8900B reports dryerType 'Gas' (issue #464)."""
    from custom_components.localthings.catalog import translated_states

    desc = next(
        e
        for e in dryer.DRYER_SETTINGS.entities
        if e.key == "dryer_type" and isinstance(e, SensorDesc)
    )
    assert desc.value_fn("Gas") == "gas"
    assert "gas" in desc.options
    assert "gas" in translated_states("sensor", "dryer_type")


def test_the_tp6x_dryer_labels_its_cycles_from_dryer_table_00():
    """#888: the DV80M8214AW serves no course table, so its cycle select
    showed raw codes such as 93 (Iron Dry) until the family declared one."""
    from custom_components.localthings.registry.by_type import resolve
    from custom_components.localthings.registry.discovery import discover
    from tests.conftest import _load_device

    resources = _load_device("dryer_tp6x_8888")
    registry = resolve(resources)
    assert registry is not None and registry.name == "dryer"
    bound = discover(resources, registry.capabilities, registry.pattern_capabilities)
    cycle = next(b.desc for b in bound if b.href == "/course/vs/0" and b.desc.key == "cycle")
    assert callable(cycle.translation_key)
    assert cycle.translation_key(resources) == "dryer_cycle_table_00"


def _course_entity(key):
    return next(e for e in dryer.DRYER_COURSE.entities if e.key == key)


class TestStayConnect:
    """#889: SeamlessControl_Enable/Disable on the dryer's course options."""

    def test_reads_enable_as_on(self):
        desc = _course_entity("stay_connect")
        rep = {"x.com.samsung.da.options": ["Course_96", "SeamlessControl_Enable"]}

        assert desc.exists_fn is not None and desc.exists_fn(rep, {})
        assert desc.rep_fn is not None and desc.rep_fn(rep) is True

    def test_writes_only_its_own_token(self):
        desc = _course_entity("stay_connect")
        rep = {"x.com.samsung.da.options": ["Course_96", "SeamlessControl_Disable"]}

        assert desc.write_fn is not None
        assert desc.write_fn("On", rep) == (
            ["course", "vs", "0"],
            {"x.com.samsung.da.options": ["SeamlessControl_Enable"]},
        )
        assert desc.write_fn("Maybe", rep) is None

    def test_absent_without_the_token(self):
        desc = _course_entity("stay_connect")
        assert desc.exists_fn is not None
        assert not desc.exists_fn({"x.com.samsung.da.options": ["Course_96"]}, {})


def test_the_tp6x_dryer_exposes_both_course_controls():
    """#889: the DV80M8214AW reports SeamlessControl_Disable and
    LaundryOutTime_0; the reminder is the washer's own select."""
    resources = _load_device("dryer_tp6x_8888")
    registry = resolve(resources)
    assert registry is not None
    bound = discover(resources, registry.capabilities, registry.pattern_capabilities)
    state = flatten(bound, resources)
    assert state["stay_connect"] is False
    assert state["laundry_out_time"] == "0"
    reminder = _course_entity("laundry_out_time")
    assert reminder.write_fn is not None
    assert reminder.write_fn("30", resources["/course/vs/0"]) == (
        ["course", "vs", "0"],
        {"x.com.samsung.da.options": ["LaundryOutTime_30"]},
    )
    assert reminder.exists_fn is not None
    assert not reminder.exists_fn({"x.com.samsung.da.options": ["LaundryOutTime_45"]}, {})


def test_a_dryers_reminder_leaves_stay_connected_alone():
    """Only washers are known to keep the two exclusive (#1359)."""
    options = ["LaundryManageFinish_Custom", "LaundryOutTime_0", "SeamlessControl_Enable"]
    reminder = _course_entity("laundry_out_time")
    assert reminder.write_fn is not None
    assert reminder.write_fn("30", {"x.com.samsung.da.options": options}) == (
        ["course", "vs", "0"],
        {"x.com.samsung.da.options": ["LaundryOutTime_30"]},
    )


def test_awm_m64_dryer_binds_its_sound_and_panel_resources():
    """The AWM-M64 dryers (DV90F53AESAC here; a DV90F09F4SU3 reports the
    same hrefs) bind the sound settings the washer-dryer binds and leave no
    href unbound, which clears the coverage-gap repair."""
    resources = _load_device("dryer_dv90f53aesac")
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.dryer"))
    assert reg is not None and reg.name == "dryer"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []
    state = flatten(bound, resources)
    assert state["sound_tone"] == "1"
    assert state["sound_volume"] == 7
    assert state["sound_output"] == "speaker"


def test_a_dryer_gets_the_washers_diagnosis_button():
    """The DV90DB7845GEU4 serves the washer's /diagnosis/vs/0 (#1017): the
    button is added and the sensor keeps its key."""
    resources = _load_device("dryer_dv90db7845geu4")
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.dryer"))
    assert reg is not None
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities)
    keys = {b.desc.key for b in bound if b.href == "/diagnosis/vs/0"}
    assert keys == {"diagnosis", "diagnosis_start"}
    button = next(b.desc for b in bound if b.desc.key == "diagnosis_start")
    assert isinstance(button, ButtonDesc) and button.write_fn is not None
    assert button.write_fn("Start", {}) == (
        ["diagnosis", "vs", "0"],
        {"x.com.samsung.da.diagnosisStart": "Start"},
    )


def test_the_diagnosis_button_stays_off_unconfirmed_dryer_boards():
    """Only the DA_WM_TP1_21 board's start write is matched to the washer's (#1017)."""
    resources = _load_device("dryer_tp6x_8888")
    reg = resolve(resources)
    assert reg is not None
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities)
    keys = {b.desc.key for b in bound if b.href == "/diagnosis/vs/0"}
    assert "diagnosis" in keys
    assert any(
        b.desc.key == "diagnosis_start" and b.desc.exists_fn and not b.desc.exists_fn({}, resources)
        for b in bound
    )
