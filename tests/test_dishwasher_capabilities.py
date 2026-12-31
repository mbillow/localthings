"""Tests for dishwasher-specific capabilities.

The shared /course/vs/0 cycle-select machinery (parse_edit_course_list,
cycle_options, cycle_write) is tested in test_laundry_capabilities.py; here we
check the dishwasher wiring and its device-specific options.
"""

from typing import ClassVar

import pytest

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities import dishwasher
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import SelectDesc, SensorDesc, SwitchDesc
from tests.conftest import _load_device


class TestCycleOptions:
    def _cycle(self):
        return next(e for e in dishwasher.CYCLE_OPTIONS.entities if e.key == "cycle")

    def test_cycle_desc_uses_shared_cycle_options(self):
        desc = self._cycle()
        live = {"/wm/editcourse/vs/0": {"x.com.samsung.da.editCourseList": "EditCourseList_0E82"}}
        assert desc.options(live) == ["0E", "82"]
        assert desc.translation_key(live) == "dishwasher_cycle"

    @staticmethod
    def _described(description):
        return {"/information/vs/0": {"x.com.samsung.da.description": description}}

    def test_the_dw8700b_takes_its_own_labels(self):
        """#718: its owner reads 8A as Eco in SmartThings, where #251's
        model reads Normal."""
        desc = self._cycle()

        key = desc.translation_key(self._described("DA_DW_TP1_21_COMMON_DW8700B/DD92-0008041_0001"))

        assert key == "dishwasher_cycle_dw8700b"

    def test_the_dw8000f_takes_its_own_labels(self):
        """Its owner reads 07 as Self clean in SmartThings, where the
        shared labels read Pre blast."""
        desc = self._cycle()

        key = desc.translation_key(self._described("ADW-WW-RTL-24-AILITE_DW8000F/DD91-00003A_0003"))

        assert key == "dishwasher_cycle_dw8000f"

    def test_the_dw7700b_takes_its_own_labels(self):
        """#464: SmartThings names its 8A Eco, A7 Intensive and 0D Machine care."""
        key = self._cycle().translation_key(
            self._described("DA_DW_TP1_21_COMMON_DW7700B/DD92-00110A_0001")
        )

        assert key == "dishwasher_cycle_dw7700b"

    def test_the_dw80b7070ap_takes_its_own_labels(self):
        """Its 90 is a 10-minute, unheated Pre blast by its own time and
        temperature lists, where the shared labels read Self clean."""
        desc = self._cycle()

        key = desc.translation_key(self._described("DA_DW_TP1_21_COMMON_DW80B7070AP/DD92-00079A_1"))

        assert key == "dishwasher_cycle_dw80b7070ap"

    def test_a_model_without_its_own_labels_keeps_the_shared_ones(self):
        desc = self._cycle()

        assert (
            desc.translation_key(self._described("DA_DW_TP1_21_COMMON_DW5000C/DD92-0010741_0001"))
            == "dishwasher_cycle"
        )

    def test_exists_only_when_edit_course_list_is_live(self):
        desc = self._cycle()
        assert desc.exists_fn({}, {}) is False
        assert desc.exists_fn({}, {"/wm/editcourse/vs/0": {}}) is False
        live = {"/wm/editcourse/vs/0": {"x.com.samsung.da.editCourseList": "EditCourseList_0E"}}
        assert desc.exists_fn({}, live) is True

    def test_cycle_write_uses_raw_code_directly(self):
        desc = self._cycle()
        rep = {"x.com.samsung.da.options": ["DeviceType_0001", "Course_0E", "GMT_04"]}
        path, body = desc.write_fn("90", rep)
        assert path == ["course", "vs", "0"]
        assert body == {"x.com.samsung.da.options": ["Course_90"]}


class TestDishwasherOptions:
    def test_storm_wash_read_and_write(self):
        desc = next(
            e
            for e in dishwasher.CYCLE_OPTIONS.entities
            if e.key == "storm_wash" and isinstance(e, SwitchDesc)
        )
        assert desc.rep_fn is not None
        assert desc.rep_fn({"x.com.samsung.da.options": ["StormWashZone_On"]}) is True
        assert desc.rep_fn({"x.com.samsung.da.options": ["StormWashZone_Off"]}) is False
        assert desc.write_fn is not None
        result = desc.write_fn("Off", {"x.com.samsung.da.options": ["StormWashZone_On"]})
        assert result is not None
        path, body = result
        assert path == ["course", "vs", "0"]
        assert "StormWashZone_Off" in body["x.com.samsung.da.options"]

    def test_auto_release_exists_only_when_field_present(self):
        desc = next(
            e
            for e in dishwasher.CYCLE_OPTIONS.entities
            if e.key == "auto_release_dry" and isinstance(e, SwitchDesc)
        )
        assert desc.exists_fn is not None
        assert desc.exists_fn({"x.com.samsung.da.options": []}, {}) is False
        assert desc.exists_fn({"x.com.samsung.da.options": ["AutoDoorRelease_On"]}, {}) is True

    def test_sound_read_and_write(self):
        desc = next(
            e
            for e in dishwasher.CYCLE_OPTIONS.entities
            if e.key == "sound" and isinstance(e, SwitchDesc)
        )
        assert desc.rep_fn is not None
        assert desc.rep_fn({"x.com.samsung.da.options": ["Sound_On"]}) is True
        assert desc.rep_fn({"x.com.samsung.da.options": ["Sound_Off"]}) is False
        assert desc.write_fn is not None
        result = desc.write_fn("Off", {"x.com.samsung.da.options": ["Sound_On"]})
        assert result is not None
        path, body = result
        assert path == ["course", "vs", "0"]
        assert "Sound_Off" in body["x.com.samsung.da.options"]

    def test_sound_defers_to_a_sound_mode_resource(self):
        desc = next(
            e
            for e in dishwasher.CYCLE_OPTIONS.entities
            if e.key == "sound" and isinstance(e, SwitchDesc)
        )
        assert desc.exists_fn is not None
        rep = {"x.com.samsung.da.options": ["Sound_On"]}
        assert desc.exists_fn({"x.com.samsung.da.options": []}, {}) is False
        assert desc.exists_fn(rep, {}) is True
        assert desc.exists_fn(rep, {"/settings/sound/mode/vs/0": {}}) is False


class TestDrumClean:
    """Drum Clean+ maintenance tracking shares washer.py's (issue #9) /
    dryer.py's (issue #258) options[]-array readers -- a live dishwasher
    dump confirmed the same WashingTimes_/DrumCleanProposal_/DrumCleanLog_
    trio, so drum_clean_cycles_remaining is wired the same way here.

    drum_clean_last_cleaned is deliberately not (issue #398): a live dump
    showed DrumCleanLog_'s newest entry moving every 30-90s on its own,
    including well after a cycle had finished -- unlike the washer/dryer
    reports this reader was built from (issues #9, #258), it never settles
    on a value worth showing."""

    def test_cycles_remaining(self):
        desc = next(
            e for e in dishwasher.CYCLE_OPTIONS.entities if e.key == "drum_clean_cycles_remaining"
        )
        assert desc.rep_fn is not None
        rep = {"x.com.samsung.da.options": ["WashingTimes_18", "DrumCleanProposal_20"]}
        assert desc.rep_fn(rep) == 2

    def test_cycles_remaining_exists_only_when_computable(self):
        desc = next(
            e for e in dishwasher.CYCLE_OPTIONS.entities if e.key == "drum_clean_cycles_remaining"
        )
        assert desc.exists_fn is not None
        assert desc.exists_fn({"x.com.samsung.da.options": []}, {}) is False
        rep = {"x.com.samsung.da.options": ["WashingTimes_18", "DrumCleanProposal_20"]}
        assert desc.exists_fn(rep, {}) is True

    def test_last_cleaned_is_not_wired(self):
        assert not any(
            e.key == "drum_clean_last_cleaned" for e in dishwasher.CYCLE_OPTIONS.entities
        )


def test_diagnosis_status_is_a_translatable_enum():
    desc = next(
        e
        for e in dishwasher.DIAGNOSIS.entities
        if e.key == "diagnosis_status" and isinstance(e, SensorDesc)
    )
    assert desc.device_class == "enum"
    assert desc.options == ("ready", "pause")
    assert desc.value_fn("Ready") == "ready"
    assert desc.value_fn("Pause") == "pause"


class TestDishwasherSettings:
    """/dishwasher/vs/0 on the DW60BG750 (issue #538)."""

    @staticmethod
    def _desc(key):
        return next(e for e in dishwasher.DISHWASHER_SETTINGS.entities if e.key == key)

    def test_sanitize_reads_and_writes_sanitizingwash_field(self):
        """DW8000F boards name the field sanitizingwash, not sanitize."""
        desc = self._desc("sanitize")
        rep = {"x.com.samsung.da.sanitizingwash": "On"}
        assert desc.exists_fn(rep, {}) is True
        assert desc.rep_fn(rep) is True
        assert desc.rep_fn({"x.com.samsung.da.sanitizingwash": "Off"}) is False
        assert desc.write_fn("Off", rep) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.sanitizingwash": "Off"},
        )

    def test_sanitize_keeps_the_sanitize_field(self):
        desc = self._desc("sanitize")
        rep = {"x.com.samsung.da.sanitize": "On"}
        assert desc.exists_fn(rep, {}) is True
        assert desc.rep_fn(rep) is True
        assert desc.write_fn("Off", rep) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.sanitize": "Off"},
        )

    def test_add_rinse_reads_and_writes(self):
        desc = self._desc("add_rinse")
        assert desc.value_fn("1") is True
        assert desc.value_fn("0") is False
        assert desc.write_fn("On", {}) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.addRinse": "1"},
        )
        assert desc.write_fn("Off", {}) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.addRinse": "0"},
        )

    def test_speed_booster_reads_and_writes(self):
        desc = self._desc("speed_booster")
        assert desc.value_fn("On") is True
        assert desc.value_fn("Off") is False
        assert desc.write_fn("On", {}) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.speedBooster": "On"},
        )

    def test_wash_zone_writes_the_raw_code(self):
        assert self._desc("wash_zone").write_fn("OFF_ON", {}) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.selectedZone": "OFF_ON"},
        )

    def test_hi_temp_wash_reads_and_writes(self):
        desc = self._desc("hi_temp_wash")
        assert desc.value_fn("On") is True
        assert desc.value_fn("Off") is False
        assert desc.write_fn("On", {}) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.highTemperatureDry": "On"},
        )
        assert desc.write_fn("Off", {}) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.highTemperatureDry": "Off"},
        )

    def test_zone_booster_reads_and_writes(self):
        desc = self._desc("zone_booster")
        assert desc.value_fn("ON_OFF") is True
        assert desc.value_fn("OFF_OFF") is False
        assert desc.write_fn("On", {}) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.zoneBooster": "ON_OFF"},
        )
        assert desc.write_fn("Off", {}) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.zoneBooster": "OFF_OFF"},
        )

    @pytest.mark.parametrize(
        ("key", "field", "supported"),
        [
            ("speed_booster", "speedBooster", "supportedSpeedBooster"),
            ("zone_booster", "zoneBooster", "supportedZoneBooster"),
        ],
    )
    def test_a_booster_without_its_value_list_is_not_offered(self, key, field, supported):
        """#1317: the board reports both fields but answers 4.00 to a write."""
        desc = self._desc(key)
        rep = {f"x.com.samsung.da.{field}": "Off"}
        assert desc.exists_fn(rep, {}) is False
        assert desc.exists_fn({**rep, f"x.com.samsung.da.{supported}": []}, {}) is False
        assert desc.exists_fn({**rep, f"x.com.samsung.da.{supported}": ["Off", "On"]}, {}) is True

    def test_rinse_aid_dose_reads_and_writes_the_reported_levels(self):
        """A DW90F89P0USRAA reads 4 of 0 to 6, which the app shows as the fifth
        of its seven doses."""
        desc = self._desc("rinse_aid_dose")
        assert desc.field == "x.com.samsung.da.rinseLevel"
        assert desc.options_field == "x.com.samsung.da.supportedRinseLevel"
        assert desc.write_fn("5", {}) == (
            ["dishwasher", "vs", "0"],
            {"x.com.samsung.da.rinseLevel": "5"},
        )

    @pytest.mark.parametrize(
        "key",
        [
            "sanitize",
            "add_rinse",
            "speed_booster",
            "hi_temp_wash",
            "heated_dry",
            "rinse_aid_dose",
            "wash_zone",
            "zone_booster",
        ],
    )
    def test_absent_field_binds_nothing(self, key):
        assert self._desc(key).exists_fn({}, {}) is False

    @pytest.mark.parametrize(
        "key",
        [
            "sanitize",
            "add_rinse",
            "speed_booster",
            "hi_temp_wash",
            "heated_dry",
            "rinse_aid_dose",
            "wash_zone",
            "zone_booster",
        ],
    )
    def test_not_yet_fetched_stub_still_binds(self, key):
        assert self._desc(key).exists_fn({"href": "/dishwasher/vs/0"}, {}) is True


class TestRinseAidEmpty:
    """A DW8000F reports RinseA_Empty in /alarms/vs/0 when the rinse aid
    runs out, alongside other firing codes such as DoorA_Opened."""

    @staticmethod
    def _desc():
        return next(e for e in dishwasher.ALARMS.entities if e.key == "rinse_aid_empty")

    @staticmethod
    def _rep(*codes, state="Created"):
        return {
            "x.com.samsung.da.items": [
                {"x.com.samsung.da.code": code, "x.com.samsung.da.state": state} for code in codes
            ]
        }

    def test_rinse_aid_empty_alone(self):
        assert self._desc().rep_fn(self._rep("RinseA_Empty")) is True

    def test_rinse_aid_empty_alongside_other_codes(self):
        assert self._desc().rep_fn(self._rep("DoorA_Opened", "RinseA_Empty")) is True

    def test_no_rinse_aid_alarm(self):
        assert self._desc().rep_fn(self._rep("DoorA_Opened")) is False
        assert self._desc().rep_fn({}) is False
        assert self._desc().rep_fn({"x.com.samsung.da.items": []}) is False

    def test_cleared_rinse_aid_alarm_reads_off(self):
        # Same Deleted-row retention alarm_code already skips.
        assert self._desc().rep_fn(self._rep("RinseA_Empty", state="Deleted")) is False

    def test_alarm_code_sensor_is_kept(self):
        keys = [e.key for e in dishwasher.ALARMS.entities]
        assert keys == ["alarm_code", "rinse_aid_empty", "salt_empty"]

    def test_dw90f79f1u01_capture_reads_on(self):
        # Captured with RinseA_Empty firing alongside DoorA_Opened.
        from tests.conftest import _load_device

        resources = _load_device("dishwasher_dw90f79f1u01")
        assert self._desc().rep_fn(resources["/alarms/vs/0"]) is True


class TestWaterSoftener:
    """A DW60DG790I00U1 lists its hardness settings and fires SaltA_Empty (#1382)."""

    HREF = "/wm/submode/vs/0"
    SOFTENER: ClassVar[dict] = {
        "supportedWaterHardness": ["0", "1", "2", "3", "4", "5"],
        "setWaterHardness": "4",
    }

    @classmethod
    def _state(cls, submode, *codes):
        resources = {**_load_device("dishwasher_dw60bg750"), cls.HREF: submode}
        resources["/alarms/vs/0"] = {
            "x.com.samsung.da.items": [
                {"x.com.samsung.da.code": code, "x.com.samsung.da.state": "Created"}
                for code in codes
            ]
        }
        reg = resolve(resources)
        assert reg is not None
        return flatten(discover(resources, reg.capabilities, reg.pattern_capabilities), resources)

    def test_a_softener_gets_the_setting_and_the_salt_warning(self):
        state = self._state(self.SOFTENER, "SaltA_Empty")
        assert state["water_hardness"] == "4"
        assert state["salt_empty"] is True
        assert self._state(self.SOFTENER, "RinseA_Empty")["salt_empty"] is False

    def test_a_board_with_only_a_temperature_unit_gets_neither(self):
        state = self._state({"setTemperatureUnit": "F"}, "SaltA_Empty")
        assert not {"water_hardness", "salt_empty"} & state.keys()

    def test_the_setting_writes_its_own_field(self):
        (desc,) = dishwasher.WATER_HARDNESS.entities
        assert isinstance(desc, SelectDesc) and desc.write_fn is not None
        assert desc.write_fn("5", self.SOFTENER) == (
            ["wm", "submode", "vs", "0"],
            {"setWaterHardness": "5"},
        )


def test_an_empty_filter_and_a_missing_storm_wash_get_no_entities():
    resources = _load_device("dishwasher_dw60bg750")
    assert resources["/filter/waterfilter/vs/0"] == {}
    reg = resolve(resources)
    assert reg is not None
    state = flatten(discover(resources, reg.capabilities, reg.pattern_capabilities), resources)
    assert not {"filter_usage", "filter_status", "filter_reset", "storm_wash"} & state.keys()


def test_a_first_read_that_is_only_a_stub_decides_nothing():
    storm = next(e for e in dishwasher.CYCLE_OPTIONS.entities if e.key == "storm_wash")
    assert storm.exists_fn is not None
    assert storm.exists_fn({"href": "/course/vs/0"}, {}) is True
    (hardness,) = dishwasher.WATER_HARDNESS.entities
    salt = next(e for e in dishwasher.ALARMS.entities if e.key == "salt_empty")
    assert hardness.late_evidence and salt.late_evidence


class TestDownloadCycle:
    """The slot takes only the extra cycles the board lists for it (#1382)."""

    REP = _load_device("dishwasher_dw60bg750")["/course/vs/0"]

    def test_it_offers_the_listed_cycles_and_reads_the_current_one(self):
        desc = dishwasher.DOWNLOAD_CYCLE
        assert desc.rep_fn is not None and callable(desc.options)
        assert desc.options({"/course/vs/0": self.REP}) == ["8E", "8F", "8D", "13"]
        assert desc.rep_fn(self.REP) == "8E"

    def test_it_writes_only_its_token(self):
        write = dishwasher.DOWNLOAD_CYCLE.write_fn
        assert write is not None
        assert write("13", self.REP) == (
            ["course", "vs", "0"],
            {"x.com.samsung.da.options": ["DownloadCourseList_13"]},
        )
        assert write("84", self.REP) is None

    def test_a_first_read_that_is_only_a_stub_is_not_final(self):
        assert dishwasher.DOWNLOAD_CYCLE.late_evidence

    def test_a_dishwasher_without_the_slot_gets_none(self):
        exists = dishwasher.DOWNLOAD_CYCLE.exists_fn
        assert exists is not None
        resources = _load_device("dishwasher")
        assert not exists(resources["/course/vs/0"], resources)
