"""Tests for legacy_http -- the 8888/HTTPS envelope translation (issue #168).

Two levels. The small bodies below are hand-built from a live TP6X_WW6500
and pin down the shape of the translation -- the mechanical rule and each
of the three exceptions the table carries -- so a second appliance either
fits or shows exactly where it doesn't.

`TestAgainstTheDeviceDump` is the one that matters: it runs the real,
redacted dump in tests/fixtures/washer_tp6x_ww6500_8888.json (all nine
endpoints, captured in one pass) through the translation and then through
this repository's own `resolve()` and `discover()`, unmodified. Redacted
there: the serial, and the appliance's `uuid`, which on this board is its
MAC address in UUID form.
"""

import json
from pathlib import Path

import pytest

from custom_components.localthings.legacy_http import (
    CAVITY_LOWER,
    CAVITY_UPPER,
    COURSE_TABLE_HREF,
    DRYER_COURSE_TABLE_HREF,
    PREFIX,
    StagedKey,
    add_staged,
    batch_steps,
    cavity_role,
    course_table,
    divider_in,
    http_status_to_coap,
    is_start,
    model_settings,
    split_start_only,
    staged_current,
    table_for,
    to_resources,
    to_write,
    unwrap,
    with_staged,
)
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities.common import model_allows_power_on_off
from custom_components.localthings.registry.discovery import discover

FIXTURE = Path(__file__).parent / "fixtures" / "washer_tp6x_ww6500_8888.json"
DRYER_CAPTURE = Path(__file__).parent / "fixtures" / "dryer_tp6x_dv80m8214aw_cooling_8888.json"
DISHWASHER_CAPTURE = Path(__file__).parent / "fixtures" / "dishwasher_tp6x_dw60m9970ss_8888.json"

WASHER = table_for("Washer")
AIR_CONDITIONER = table_for("Air_Conditioner")
OVEN = table_for("Oven")

# What `GET /devices/0` reports, plus the two resources that aggregate only
# links to, merged the way a caller would hand them over.
BODIES = {
    "Operation": {
        "state": "Run",
        "progress": "Rinse",
        "progressPercentage": 84,
        "remainingTime": "00:10:00",
        "supportedProgress": ["None", "Wash", "Rinse", "Spin", "Finish"],
        "power": "On",
        "kidsLock": "Ready",
    },
    "Mode": {
        "options": ["Course_5C", "LaundryOutTime_0", "DeviceType_0167"],
        "supportedOptions": ["35B8520520A204"],
    },
    "Washer": {
        "waterTemperature": "40",
        "rinseCycles": "2",
        "spinLevel": "1400",
        "supportedWaterTemperature": ["Cold", "20", "30", "40", "60", "95"],
    },
    "Configuration": {"remoteControlEnabled": True},
    "Information": {
        "modelID": "TP6X_WW6500|FF1BE000",
        "serialNumber": "REDACTED",
        "description": "TP6X_WASHER",
    },
    "Diagnosis": {"diagnosisStart": "Ready"},
    "Alarms": [{"id": "0", "code": "DrumClean", "state": "Created"}],
}


class TestToResources:
    def test_fields_take_the_samsung_prefix_and_keep_their_names(self):
        resources = to_resources(BODIES, WASHER)

        assert resources["/washer/vs/0"] == {
            PREFIX + "waterTemperature": "40",
            PREFIX + "rinseCycles": "2",
            PREFIX + "spinLevel": "1400",
            PREFIX + "supportedWaterTemperature": ["Cold", "20", "30", "40", "60", "95"],
        }

    def test_mode_lands_on_course_not_on_mode(self):
        """This firmware's `Mode` carries the `Course_` token array, which
        is /course/vs/0's contract on the OCF side -- /mode/vs/0 is a
        different resource, and this appliance 404s it."""
        resources = to_resources(BODIES, WASHER)

        assert "/mode/vs/0" not in resources
        assert resources["/course/vs/0"][PREFIX + "options"] == [
            "Course_5C",
            "LaundryOutTime_0",
            "DeviceType_0167",
        ]

    def test_operation_fans_out_power_and_the_child_lock(self):
        """The one structural exception: this firmware reports both inside
        `Operation`, where the OCF side has them as resources of their own
        and this repository's capabilities read them there."""
        resources = to_resources(BODIES, WASHER)

        assert resources["/power/vs/0"] == {PREFIX + "power": "On"}
        assert resources["/kidslock/vs/0"] == {PREFIX + "kidsLock": "Ready"}
        assert PREFIX + "power" not in resources["/operational/state/vs/0"]

    def test_operational_state_keeps_the_rest(self):
        resources = to_resources(BODIES, WASHER)

        assert resources["/operational/state/vs/0"] == {
            PREFIX + "state": "Run",
            PREFIX + "progress": "Rinse",
            PREFIX + "progressPercentage": 84,
            PREFIX + "remainingTime": "00:10:00",
            PREFIX + "supportedProgress": ["None", "Wash", "Rinse", "Spin", "Finish"],
        }

    def test_information_is_renamed_in_exactly_two_places(self):
        resources = to_resources(BODIES, WASHER)
        info = resources["/information/vs/0"]

        assert info[PREFIX + "modelNum"] == "TP6X_WW6500|FF1BE000"
        assert info[PREFIX + "serialNum"] == "REDACTED"
        # Everything else is mechanical, including in the same resource.
        assert info[PREFIX + "description"] == "TP6X_WASHER"

    def test_alarms_become_an_items_array_of_prefixed_maps(self):
        resources = to_resources(BODIES, WASHER)

        assert resources["/alarms/vs/0"] == {
            PREFIX + "items": [
                {
                    PREFIX + "id": "0",
                    PREFIX + "code": "DrumClean",
                    PREFIX + "state": "Created",
                }
            ]
        }

    def test_a_resource_the_appliance_did_not_report_is_absent(self):
        """Absent, not empty: an empty rep is a board's confirmed answer
        that it has none of this, which callers already read differently
        (registry.batch.is_stub_rep)."""
        resources = to_resources({k: v for k, v in BODIES.items() if k != "Diagnosis"}, WASHER)

        assert "/diagnosis/vs/0" not in resources

    def test_every_href_is_the_shape_a_device0_batch_produces(self):
        """The whole point of the translation: what comes out is keyed and
        shaped exactly like parse_device0_batch's output, so registry/ and
        discovery.py need no notion of which transport fed them."""
        resources = to_resources(BODIES, WASHER)

        assert all(href.startswith("/") for href in resources)
        assert all(isinstance(rep, dict) for rep in resources.values())
        assert all(key.startswith(PREFIX) for rep in resources.values() for key in rep)


class TestToWrite:
    def test_one_step_wraps_the_resource_the_appliance_expects(self):
        body = to_write([("/course/vs/0", {PREFIX + "options": ["LaundryOutTime_60"]})], WASHER)

        assert body == {"Device": {"Mode": {"options": ["LaundryOutTime_60"]}}}

    def test_steps_coalesce_into_a_single_aggregate_body(self):
        """The measured rule on this appliance: a cycle is accepted only in
        the same body as Operation.state, never on its own."""
        body = to_write(
            [
                ("/course/vs/0", {PREFIX + "options": ["Course_63"]}),
                ("/operational/state/vs/0", {PREFIX + "state": "Run"}),
            ],
            WASHER,
        )

        assert body == {
            "Device": {
                "Mode": {"options": ["Course_63"]},
                "Operation": {"state": "Run"},
            }
        }

    def test_a_fanned_out_field_writes_back_into_its_own_wrapper(self):
        body = to_write([("/power/vs/0", {PREFIX + "power": "Off"})], WASHER)

        assert body == {"Device": {"Operation": {"power": "Off"}}}

    def test_a_renamed_field_writes_under_its_wire_name(self):
        body = to_write([("/information/vs/0", {PREFIX + "modelNum": "X"})], WASHER)

        assert body == {"Device": {"Information": {"modelID": "X"}}}

    def test_an_href_this_table_has_no_row_for_is_dropped(self):
        """Rather than inventing a wrapper for it: a write nobody can place
        must not reach the appliance as a guess."""
        assert to_write(
            [("/energy/consumption/vs/0", {PREFIX + "cumulativePower": "1"})], WASHER
        ) == {"Device": {}}

    def test_writes_round_trip_through_the_table(self):
        resources = to_resources(BODIES, WASHER)
        body = to_write(
            [(href, rep) for href, rep in resources.items() if href == "/washer/vs/0"], WASHER
        )

        assert body["Device"]["Washer"] == BODIES["Washer"]


class TestCourseTable:
    """Without a course table the registry labels cycles with raw hex, and
    this family serves no `/st/washercourse/vs/0` to read one from."""

    def test_the_washer_family_is_table_00(self):
        rep = course_table("TP6X_WASHER")[COURSE_TABLE_HREF]

        assert rep[PREFIX + "st.courseTable"] == "Table_00"

    @pytest.mark.parametrize("family", ["WW9000HE", "WW9000HE(REDACTED)"])
    def test_the_ww9000he_is_table_00_whatever_its_unit_suffix(self, family):
        """#635: its description is the model plus a per-unit "(...)" suffix."""
        rep = course_table(family)[COURSE_TABLE_HREF]

        assert rep[PREFIX + "st.courseTable"] == "Table_00"

    def test_the_tp6x_dryer_is_dryer_table_00(self):
        """#888: a DV80M8214AW's 14 panel names, read against their codes."""
        assert course_table("TP6X_DRYER") == {
            DRYER_COURSE_TABLE_HREF: {PREFIX + "st.courseTable": "Table_00"}
        }

    @pytest.mark.parametrize("family", ["WW9000HEX", "WW9000", None])
    def test_a_near_miss_or_missing_family_gets_none(self, family):
        assert course_table(family) == {}

    def test_an_unknown_family_gets_none(self):
        """Rather than a guessed one: course codes are not consistent across
        board generations, so a board nobody has walked the dial on belongs
        back on raw codes."""
        assert course_table("SOME_OTHER_FAMILY") == {}
        assert course_table("") == {}


class TestModelSettings:
    """This family serves no `/wm/setinfo/vs/0`; the power on/off flag CoAP
    boards read from there rides in Information.modelID instead."""

    WW6500 = "TP6X_WW6500|FF18E000|20010102001011070000000000000000"

    @staticmethod
    def _with(model_id):
        return {"Information": {"modelID": model_id}}

    def test_a_ww6500_does_not_take_remote_power(self):
        """Its byte 26 is 00, and the washer answers a power write with
        `400 Control fail, <Operation.power=Off>`."""
        rep = model_settings("TP6X_WASHER", self._with(self.WW6500))["/wm/setinfo/vs/0"]

        assert rep == {PREFIX + "isModelSettingPowerOnOff": "false"}
        assert (
            model_allows_power_on_off(model_settings("TP6X_WASHER", self._with(self.WW6500)))
            is False
        )

    def test_bit_0_of_byte_26_allows_it(self):
        model_id = self.WW6500[: len(self.WW6500) - 6] + "01" + "0000"

        assert (
            model_allows_power_on_off(model_settings("TP6X_WASHER", self._with(model_id))) is True
        )

    def test_only_bit_0_counts(self):
        model_id = self.WW6500[: len(self.WW6500) - 6] + "FE" + "0000"

        assert (
            model_allows_power_on_off(model_settings("TP6X_WASHER", self._with(model_id))) is False
        )

    def test_no_usable_model_id_says_nothing(self):
        """Nothing to go on leaves the switch as it was."""
        for bodies in (
            {},
            {"Information": {}},
            self._with("TP6X_WW6500|FF18E000|2001"),
            self._with("TP6X_WW6500"),
            self._with("TP6X_WW6500|FF18E000|20010102001011070000000000ZZ0000"),
        ):
            assert model_settings("TP6X_WASHER", bodies) == {}


class TestHttpStatusToCoap:
    def test_success_statuses(self):
        assert http_status_to_coap(200) == 0x45  # 2.05 Content
        assert http_status_to_coap(204) == 0x44  # 2.04 Changed

    def test_client_errors(self):
        assert http_status_to_coap(403) == 0x83  # 4.03 Forbidden
        assert http_status_to_coap(404) == 0x84  # 4.04 Not Found

    def test_unmapped_statuses_fall_back_by_class(self):
        assert http_status_to_coap(418) == 0x80
        assert http_status_to_coap(503) == 0xA0

    def test_a_redirect_is_not_a_success(self):
        assert http_status_to_coap(302) == 0x80

    def test_an_unmapped_success_claims_no_content(self):
        assert http_status_to_coap(202) == 0x44


class TestAgainstTheDeviceDump:
    """The real appliance, through this repository's own detection.

    Deliberately asserts properties rather than counts: how many entities
    the washer registry binds is yours to change, and a test that pins the
    number would break on every capability you add. What must hold is that
    the translation leaves nothing unaccounted for and that the entities
    this family actually has still resolve.
    """

    @staticmethod
    def _resources():
        dump = json.loads(FIXTURE.read_text(encoding="utf-8"))
        return to_resources(
            unwrap(
                dump["/devices/0"],
                dump["/devices/0/configuration"],
                dump["/devices/0/information"],
            ),
            WASHER,
        )

    def test_the_dump_produces_the_canonical_resource_set(self):
        assert set(self._resources()) == {
            "/alarms/vs/0",
            "/course/vs/0",
            "/diagnosis/vs/0",
            "/information/vs/0",
            "/kidslock/vs/0",
            "/operational/state/vs/0",
            "/power/vs/0",
            "/remotectrl/vs/0",
            "/washer/vs/0",
        }

    def test_the_device_types_as_a_washer(self):
        """Through the `deviceSubType` its record reports ('Washer')."""
        registry = resolve(self._resources())

        assert registry is not None
        assert registry.name == "washer"

    @staticmethod
    def _registry(resources):
        registry = resolve(resources)
        assert registry is not None
        return registry

    def test_nothing_is_left_unbound(self):
        resources = self._resources()
        registry = self._registry(resources)
        unbound: list[str] = []

        discover(
            resources,
            registry.capabilities,
            registry.pattern_capabilities,
            log=unbound.append,
        )

        assert unbound == []

    def test_the_entities_this_appliance_has_are_bound(self):
        """Not an exhaustive list -- the ones whose absence would mean the
        translation lost something, each on a different canonical href."""
        resources = self._resources()
        registry = self._registry(resources)

        bound = discover(resources, registry.capabilities, registry.pattern_capabilities)
        keys = {b.key_override or b.desc.key for b in bound}

        assert {
            "cycle",  # /course/vs/0
            "machine_state",  # /operational/state/vs/0
            "progress_percentage",
            "wash_temperature",  # /washer/vs/0
            "spin_speed",
            "rinse_cycles",
            "power_switch",  # /power/vs/0 -- fanned out of Operation
            "child_lock",  # /kidslock/vs/0 -- likewise
            "remote_control",  # /remotectrl/vs/0
            "alarm_code",  # /alarms/vs/0
            "diagnosis_status",  # /diagnosis/vs/0
        } <= keys

    def test_the_cycle_select_offers_this_appliance_own_courses(self):
        """The supportedOptions blob decodes through your own decoder, on a
        board that publishes no editCourseList: 14 courses, which is what
        the dial has."""
        from custom_components.localthings.registry.capabilities.laundry import cycle_options

        assert len(cycle_options(self._resources())) == 14


class TestAgainstTheDryerCapture:
    """The DV80M8214AW mid-cycle (#646), through the washer's shared table and
    the CoAP dryer registry. Its record names no board token; its
    `deviceSubType` ('Dryer') types it."""

    @staticmethod
    def _resources():
        bodies = json.loads(DRYER_CAPTURE.read_text(encoding="utf-8"))["bodies"]
        return to_resources(bodies, table_for(bodies["type"]))

    def test_it_types_as_a_dryer(self):
        registry = resolve(self._resources())

        assert registry is not None
        assert registry.name == "dryer"

    def test_nothing_is_left_unbound(self):
        resources = self._resources()
        registry = resolve(resources)
        assert registry is not None
        unbound: list[str] = []

        discover(
            resources, registry.capabilities, registry.pattern_capabilities, log=unbound.append
        )

        assert unbound == []

    def test_the_cooling_phase_and_course_read_through(self):
        """Cooling is reported although `supportedProgress` omits it."""
        from custom_components.localthings.registry.adapter import flatten

        resources = self._resources()
        registry = resolve(resources)
        assert registry is not None
        state = flatten(discover(resources, registry.capabilities), resources)

        assert state["progress"] == "cooling"
        assert state["progress_percentage"] == 82
        assert state["cycle"] == "96"


class TestAgainstTheDishwasherCapture:
    """The DW60M9970SS idle with Remote Control on (#1085), through the CoAP
    dishwasher registry. Before its `deviceSubType` ('Dishwasher') had a row it
    fell back to common capabilities: no course, settings or Drum Clean."""

    @staticmethod
    def _resources():
        bodies = json.loads(DISHWASHER_CAPTURE.read_text(encoding="utf-8"))["bodies"]
        return to_resources(bodies, table_for(bodies["type"]))

    def _state(self):
        from custom_components.localthings.registry.adapter import flatten

        resources = self._resources()
        registry = resolve(resources)
        assert registry is not None
        return flatten(discover(resources, registry.capabilities), resources)

    def test_it_types_as_a_dishwasher(self):
        registry = resolve(self._resources())

        assert registry is not None
        assert registry.name == "dishwasher"

    def test_nothing_is_left_unbound(self):
        """An unbound href raises the incomplete-coverage repair."""
        resources = self._resources()
        registry = resolve(resources)
        assert registry is not None
        unbound: list[str] = []

        discover(
            resources, registry.capabilities, registry.pattern_capabilities, log=unbound.append
        )

        assert unbound == []

    def test_its_washer_settings_read_as_the_dishwashers(self):
        """The Washer wrapper carries what CoAP dishwashers keep on /dishwasher/vs/0."""
        state = self._state()

        assert state["wash_zone"] == "ON_ON"
        assert state["zone_booster"] is False
        assert state["sanitize"] is False
        assert state["speed_booster"] is False
        assert state["hi_temp_wash"] is False

    def test_the_course_and_its_options_read_through(self):
        """Course, the panel's own course list and the Mode-token settings."""
        from custom_components.localthings.registry.capabilities.laundry import cycle_options

        state = self._state()

        assert state["cycle"] == "8A"
        assert len(cycle_options(self._resources())) == 7
        assert state["auto_release_dry"] is True
        assert state["sound"] is False

    def test_drum_clean_is_due(self):
        """WashingTimes_39 against DrumCleanProposal_20: past the proposal."""
        assert self._state()["drum_clean_cycles_remaining"] == 0


class TestDeviceTypes:
    @pytest.mark.parametrize("device_type", ["Washer", "Dryer", "Dishwasher"])
    def test_laundrys_mode_is_its_course(self, device_type):
        resources = to_resources({"Mode": {"options": ["Course_1C"]}}, table_for(device_type))

        assert resources == {"/course/vs/0": {PREFIX + "options": ["Course_1C"]}}

    def test_a_dishwashers_washer_is_its_dishwasher_settings(self):
        resources = to_resources({"Washer": {"sanitize": "Off"}}, table_for("Dishwasher"))

        assert resources == {"/dishwasher/vs/0": {PREFIX + "sanitize": "Off"}}

    def test_any_other_types_mode_is_its_mode(self):
        for device_type in ("Oven", "Cooktop", "Air_Conditioner", "Unmapped", None):
            resources = to_resources({"Mode": {"options": ["X_1"]}}, table_for(device_type))

            assert resources == {"/mode/vs/0": {PREFIX + "options": ["X_1"]}}

    def test_an_unmapped_type_reads_whole(self):
        """Not identity alone: what it reports lands where the CoAP boards
        keep it, so discovery can route it and show what it doesn't bind."""
        resources = to_resources(
            {
                "Operation": {"power": "On", "state": "Ready"},
                "Configuration": {"remoteControlEnabled": True},
            },
            table_for("Unmapped"),
        )

        assert resources == {
            "/power/vs/0": {PREFIX + "power": "On"},
            "/operational/state/vs/0": {PREFIX + "state": "Ready"},
            "/remotectrl/vs/0": {PREFIX + "remoteControlEnabled": True},
        }


class TestCavities:
    """A divided oven's cavities, from what each slot reports for itself."""

    @staticmethod
    def _record(description, modes):
        return {"description": description, "Mode": {"supportedModes": [modes]}}

    def test_a_div_slot_with_modes_is_the_lower_cavity(self):
        """The NV51K777OS's lower slot reports the upper's list; the suffix
        decides."""
        record = self._record("LCD_OV_WALL_16K_DIV", "UpperBake,Bake,NoOperation")

        assert cavity_role(record) == CAVITY_LOWER

    def test_a_slot_offering_upper_modes_is_the_upper_cavity(self):
        """Whatever its description: the NW9300MD's oven is `_LOWER`."""
        for description in ("LCD_OV_WALL_16K", "LCD_OV_WALL_16K_LOWER", None):
            record = self._record(description, "UpperConvectionBake,Bake,NoOperation")

            assert cavity_role(record) == CAVITY_UPPER

    def test_an_empty_div_slot_is_no_cavity(self):
        """The NW9300MD's slot 1 (#681)."""
        assert cavity_role(self._record("LCD_OV_WALL_16K_DIV", "")) is None

    def test_an_undivided_appliance_has_no_cavities(self):
        for modes in ("MicroWave,SpeedBroil,NoOperation", "Bake,Broil,NoOperation"):
            assert cavity_role(self._record("TP6X_OV_17K", modes)) is None
        assert cavity_role({"description": "TP6X_WW6500"}) is None

    def test_the_divider_is_in_while_devices_lists_a_lower_cavity(self):
        upper = self._record("LCD_OV_WALL_16K", "UpperBake,Bake")
        lower = self._record("LCD_OV_WALL_16K_DIV", "LowerBake")

        assert divider_in([upper, lower])
        assert not divider_in([upper])
        assert not divider_in([upper, self._record("LCD_OV_WALL_16K_DIV", "")])


class TestStaging:
    """The pure half of holding start-only values for the Start button; the
    transport tests cover when it happens."""

    def test_a_cycle_token_is_split_off_and_other_tokens_stay(self):
        body = to_write(
            [("/course/vs/0", {PREFIX + "options": ["Course_63", "LaundryOutTime_60"]})],
            WASHER,
        )

        sendable, staged = split_start_only(body, WASHER)

        assert sendable == {"Device": {"Mode": {"options": ["LaundryOutTime_60"]}}}
        assert staged == {("Mode", "options", "Course"): "Course_63"}

    def test_a_setting_is_split_off_whole(self):
        body = to_write([("/washer/vs/0", {PREFIX + "spinLevel": "800"})], WASHER)

        sendable, staged = split_start_only(body, WASHER)

        assert sendable == {"Device": {}}
        assert staged == {("Washer", "spinLevel", None): "800"}

    def test_held_values_replace_what_the_appliance_reports(self):
        bodies = {
            "Mode": {"options": ["Course_5B", "QuickWash_Off"]},
            "Washer": {"spinLevel": "1400"},
        }
        staged: dict[StagedKey, str] = {
            ("Mode", "options", "Course"): "Course_63",
            ("Washer", "spinLevel", None): "800",
        }

        out = with_staged(bodies, staged)

        assert out["Mode"]["options"] == ["QuickWash_Off", "Course_63"]
        assert out["Washer"]["spinLevel"] == "800"
        assert bodies["Mode"]["options"] == ["Course_5B", "QuickWash_Off"]

    def test_what_the_appliance_reports_for_a_key(self):
        bodies = {"Mode": {"options": ["Course_5B"]}, "Washer": {"spinLevel": "1400"}}

        assert staged_current(bodies, ("Mode", "options", "Course")) == "Course_5B"
        assert staged_current(bodies, ("Washer", "spinLevel", None)) == "1400"
        assert staged_current(bodies, ("Diagnosis", "x", None)) is None

    def test_a_start_body_carries_the_held_values(self):
        start = {"Device": {"Operation": {"state": "Run"}}}

        body = add_staged(start, {("Mode", "options", "Course"): "Course_63"})

        assert body == {
            "Device": {"Operation": {"state": "Run"}, "Mode": {"options": ["Course_63"]}}
        }
        assert is_start(body)
        assert not is_start({"Device": {"Operation": {"state": "Pause"}}})


class TestTp6xRac:
    """TP6X_RAC_16K (issues #563, #589) and TP6X_RAC_17K (issue #524), from
    the bodies their diagnostics recorded.

    Their fields are the ARTIK051 boards' CoAP vocabulary, so the table only
    has to put each resource on that generation's href and the existing
    air-conditioner registry does the rest.
    """

    FIXTURES = tuple(
        Path(__file__).parent / "fixtures" / f"airconditioner_tp6x_rac_{size}_8888.json"
        for size in ("16k", "17k", "16k_heat")
    )

    @staticmethod
    def _bodies(fixture):
        return json.loads(fixture.read_text(encoding="utf-8"))["bodies"]

    def _resources(self, fixture=None):
        return to_resources(self._bodies(fixture or self.FIXTURES[0]), AIR_CONDITIONER)

    @pytest.mark.parametrize("fixture", FIXTURES, ids=lambda p: p.stem)
    def test_the_dump_produces_the_legacy_board_hrefs(self, fixture):
        assert set(self._resources(fixture)) == {
            "/airflow/vs/0",
            "/alarms/vs/0",
            "/configuration/vs/0",
            "/diagnosis/vs/0",
            "/information/vs/0",
            "/mode/vs/0",
            "/power/vs/0",
            "/temperatures/vs/0",
        }

    @pytest.mark.parametrize("fixture", FIXTURES, ids=lambda p: p.stem)
    def test_it_types_as_an_air_conditioner_with_nothing_unbound(self, fixture):
        resources = self._resources(fixture)
        registry = resolve(resources)
        assert registry is not None
        assert registry.name == "airconditioner"
        unbound: list[str] = []

        bound = discover(
            resources, registry.capabilities, registry.pattern_capabilities, log=unbound.append
        )

        assert unbound == []
        keys = {b.key_override or b.desc.key for b in bound}
        assert {"climate", "beep", "alarm_code", "diagnosis_status"} <= keys

    def test_climate_writes_reach_the_wrappers_the_appliance_reports(self):
        """Through the climate entity's own write function. Number-valued
        fields go back as numbers, the way the appliance reports them, and
        the temperature list is the wrapper's whole body."""
        from custom_components.localthings.registry.capabilities.airconditioner import (
            _climate_write,
        )

        rep = self._resources()["/mode/vs/0"]

        def wire(payload):
            segs, body = _climate_write(payload, rep, resources={})
            return to_write([("/" + "/".join(segs), body)], AIR_CONDITIONER)["Device"]

        assert wire(("power", False)) == {"Operation": {"power": "Off"}}
        assert wire(("mode", "Cool")) == {"Mode": {"modes": ["Cool"]}}
        assert wire(("temperature", 23)) == {"Temperatures": [{"id": "0", "desired": 23}]}
        assert wire(("fan_legacy", "3")) == {"Wind": {"speedLevel": 3}}
        assert wire(("swing_legacy", "Fix")) == {"Wind": {"direction": "Fix"}}
        assert wire(("preset_legacy", "Nano")) == {"Mode": {"options": ["Comode_Nano"]}}

    def test_the_washer_power_flag_is_not_read_off_an_ac(self):
        """The 17K's modelID carries a feature string too, but byte 26 is
        the washer plugin's reading, and /wm/setinfo/vs/0 a laundry resource."""
        bodies = self._bodies(self.FIXTURES[1])
        assert bodies["Information"]["modelID"].count("|") == 2

        assert model_settings("TP6X_RAC_17K", bodies) == {}

    def test_a_list_body_passes_the_start_split_untouched(self):
        aggregate = {"Device": {"Temperatures": [{"id": "0", "desired": 23}]}}

        sendable, staged = split_start_only(aggregate, AIR_CONDITIONER)

        assert sendable == aggregate
        assert staged == {}


class TestLcdOvWall:
    """LCD_OV_WALL_16K, the NV51K777OS Flex Duo wall oven (issue #572), from
    the bodies its diagnostics recorded idle.

    Its fields are the TP2X_DA-KS-WALLOVEN's CoAP vocabulary, so the existing
    oven registry binds everything once each resource is on that board's href.
    """

    FIXTURE = Path(__file__).parent / "fixtures" / "oven_lcd_ov_wall_16k_8888.json"

    def _bodies(self):
        return json.loads(self.FIXTURE.read_text(encoding="utf-8"))["bodies"]

    def _resources(self, bodies=None):
        return to_resources(bodies or self._bodies(), OVEN)

    def _state(self, resources):
        from custom_components.localthings.registry.adapter import flatten

        registry = resolve(resources)
        assert registry is not None
        return flatten(
            discover(resources, registry.capabilities, registry.pattern_capabilities), resources
        )

    def test_the_dump_produces_the_wall_oven_hrefs(self):
        assert set(self._resources()) == {
            "/alarms/vs/0",
            "/diagnosis/vs/0",
            "/doors/vs/0",
            "/information/vs/0",
            "/kidslock/vs/0",
            "/mode/vs/0",
            "/operational/state/vs/0",
            "/oven/vs/0",
            "/power/vs/0",
            "/remotectrl/vs/0",
            "/temperatures/vs/0",
        }

    def test_supported_modes_are_split_out_of_one_string(self):
        """The appliance packs all its modes, duplicates included, into a
        single comma-joined list entry."""
        raw = self._bodies()["Mode"]["supportedModes"]
        assert len(raw) == 1 and raw[0].count("NoOperation") == 2

        modes = self._resources()["/mode/vs/0"][PREFIX + "supportedModes"]

        assert modes[:2] == ["UpperHealthycook4", "UpperHealthycook3"]
        assert modes[-1] == "ConvectionBake"
        assert {"Bake", "UpperConvectionBake", "SelfClean"} <= set(modes)
        assert len(modes) == len(set(modes)) == 27

    def test_it_types_as_an_oven_with_nothing_unbound(self):
        resources = self._resources()
        registry = resolve(resources)
        assert registry is not None
        assert registry.name == "oven"
        unbound: list[str] = []

        bound = discover(
            resources, registry.capabilities, registry.pattern_capabilities, log=unbound.append
        )

        assert unbound == []
        keys = {b.key_override or b.desc.key for b in bound}
        assert {
            "oven_mode",
            "oven_setpoint",
            "current_temp_c",
            "machine_state",
            "door_open",
            "remote_control",
            "power_switch",
        } <= keys

    def test_a_cook_reads_through_the_float_temperatures(self):
        """Idle, the cavity sits at the 175 F floor and reads unknown; this
        firmware reports temperatures as floats, which must still read."""
        bodies = self._bodies()
        bodies["Temperatures"] = [{**bodies["Temperatures"][0], "desired": 350.0, "current": 220.0}]
        bodies["Mode"] = {**bodies["Mode"], "modes": ["Bake"]}

        state = self._state(self._resources(bodies))

        assert state["oven_setpoint"] == 350
        assert state["current_temp_c"] == 220
        assert state["oven_mode"] == "Bake"

    def test_oven_writes_reach_the_wrappers_the_appliance_reports(self):
        from custom_components.localthings.registry.capabilities.oven import (
            _cook_time_write,
            _oven_mode_write,
            _oven_setpoint_write,
        )

        resources = self._resources()

        def wire(write, value, href):
            segs, body = write(value, resources[href])
            return to_write([("/" + "/".join(segs), body)], OVEN)["Device"]

        assert wire(_oven_mode_write, "UpperConvectionBake", "/mode/vs/0") == {
            "Mode": {"modes": ["UpperConvectionBake"]}
        }
        temperatures = wire(_oven_setpoint_write, 350, "/temperatures/vs/0")["Temperatures"]
        assert temperatures[0]["id"] == "0"
        assert temperatures[0]["desired"] == 350
        assert wire(_cook_time_write, 90, "/operational/state/vs/0") == {
            "Operation": {"operationTime": "01:30:00", "remainingTime": "01:30:00"}
        }

    def test_the_washer_power_flag_is_not_read_off_an_oven(self):
        bodies = self._bodies()
        # The wall oven uses measured behavior, not the washer's feature byte.
        for feature_byte in ("00", "01"):
            model_id = bodies["Information"]["modelID"].split("|")
            model_id[2] = model_id[2][:26] + feature_byte + model_id[2][28:]
            bodies["Information"]["modelID"] = "|".join(model_id)
            assert model_settings("LCD_OV_WALL_16K", bodies) == {
                "/wm/setinfo/vs/0": {PREFIX + "isModelSettingPowerOnOff": "false"}
            }


_MODE = {"href": "/mode/vs/0", "rep": {PREFIX + "modes": ["Bake"]}}
_RUN = {"href": "/operational/state/vs/0", "rep": {PREFIX + "state": "Run"}}


class TestBatchSteps:
    """A cook start's batch over 8888 (#572): translated whole or not at all,
    since a start that lost its mode would still carry its Run."""

    def test_the_marker_is_skipped_and_the_rest_kept_in_order(self):
        steps = batch_steps([{"href": "/devices/0"}, _MODE, _RUN], OVEN)

        assert steps == [(_MODE["href"], _MODE["rep"]), (_RUN["href"], _RUN["rep"])]

    def test_an_element_this_family_has_no_row_for_refuses_the_batch(self):
        """The washer's mode is /course/vs/0, so a /mode/vs/0 element would
        drop and leave a bare Run."""
        assert batch_steps([_MODE, _RUN], WASHER) is None

    @pytest.mark.parametrize(
        "element",
        [
            "Bake",
            {"rep": {PREFIX + "modes": ["Bake"]}},
            {"href": "/mode/vs/0", "rep": ["Bake"]},
        ],
    )
    def test_a_malformed_element_refuses_the_batch(self, element):
        assert batch_steps([element, _RUN], OVEN) is None
