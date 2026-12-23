"""Issues #954 and #968: robot vacuum resources that bind no entity."""

from datetime import UTC, datetime

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities.common import epoch_to_utc
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

_DEVICE_TYPES = ("oic.wk.d", "oic.d.robotcleaner")


def _gaps_and_bound(extra):
    resources = {**_load_device("robot_vacuum_jetbot_combo"), **extra}
    reg = resolve(resources, device_types=_DEVICE_TYPES)
    assert reg is not None and reg.name == "robot_vacuum"
    gaps: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
    return gaps, bound


def test_the_smartthings_token_resource_is_covered():
    # The diagnostics redact the rep whole, so the fields here are a stand-in.
    extra = {"/smartthings/token/vs/0": {"if": ["oic.if.a"]}}
    gaps, bound = _gaps_and_bound(extra)
    assert not set(extra) & set(gaps)
    assert not any(b.href in extra for b in bound)


# From the POWERBOT_9500_19P diagnostics in #954; the PIN values are redacted.
_POWERBOT_9500 = {
    "/location/vs/0": {"rt": ["x.com.samsung.da.location"], "if": ["oic.if.a"]},
    "/map/areamove/vs/0": {
        "rt": ["x.com.samsung.da.areamove"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.mapId": "0",
        "x.com.samsung.da.supportedAreaName": ["Kitchen", "Hall"],
    },
    "/map/update/vs/0": {
        "rt": ["x.com.samsung.da.mapupdate"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.mapId": "0",
    },
    "/pet/report/vs/0": {
        "rt": ["x.com.samsung.da.petReport"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.isReportCompleted": "False",
    },
    "/rm/micomdata/vs/0": {
        "rt": ["x.com.samsung.da.rm.micomdata"],
        "if": ["oic.if.a"],
        "x.com.samsung.rm.micomdataLength": 0,
    },
    "/rm/pincode/vs/0": {
        "rt": ["x.com.samsung.da.rmpincode"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.pincode": "<REDACTED_KEY>",
    },
    "/rm/state/vs/0": {
        "rt": ["x.com.samsung.da.rm.state"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.rmState": "disable",
        "x.com.samsung.da.rmPincode": "<REDACTED_KEY>",
        "x.com.samsung.da.rmfileTransResult": 1,
    },
    "/history/vs/0": {
        "rt": ["x.com.samsung.da.history"],
        "if": ["oic.if.s"],
        "x.com.samsung.da.items": [
            {
                "x.com.samsung.da.startTime": "1796015349",
                "x.com.samsung.da.cleanBase": "Cleaning_Area",
                "x.com.samsung.da.suction": "Turbo_Off",
                "x.com.samsung.da.cleanedCell": "67",
                "x.com.samsung.da.elapsedTime": "76",
                "x.com.samsung.da.error": "ErrorCode_None",
            }
        ],
    },
}

_CLEAN_REPORT = {
    "rt": ["x.com.samsung.da.cleanreport"],
    "if": ["oic.if.s"],
    "x.com.samsung.da.cleanBase": "Cleaning_Area",
    "x.com.samsung.da.error": "ErrorCode_None",
    "x.com.samsung.da.startTime": "1796015349",
    "x.com.samsung.da.elapsedTime": "76",
    "x.com.samsung.da.cleanedCell": "67",
    "x.com.samsung.da.selectedAreaCount": "1/2",
    "x.com.samsung.da.suction": "Turbo_Off",
    "x.com.samsung.da.areaCleanStatus": ["1 0 0", "2 4 0"],
    "x.com.samsung.da.drivingPattern": "Option_Intensive3",
}
_VOICE = {
    "rt": ["x.com.samsung.da.voicefeedback"],
    "if": ["oic.if.a"],
    "x.com.samsung.da.locale": "en_US_W",
    "x.com.samsung.da.supportedLocales": ["ko_KR_W", "en_US_W", "de_DE"],
}
_SPEAKER = {
    "rt": ["x.com.samsung.da.speakerLevel"],
    "if": ["oic.if.a"],
    "x.com.samsung.da.speakerLevel": "mute",
}


def test_the_powerbot_9500_plumbing_pin_and_history_resources_are_covered():
    gaps, bound = _gaps_and_bound(_POWERBOT_9500)
    assert not set(_POWERBOT_9500) & set(gaps)
    assert not any(b.href in _POWERBOT_9500 for b in bound)


def test_the_powerbot_9500_last_clean_report_becomes_sensors():
    extra = {
        "/map/cleanreport/vs/0": _CLEAN_REPORT,
        "/voicefeedback/vs/0": _VOICE,
        "/speaker/level/vs/0": _SPEAKER,
    }
    resources = {**_load_device("robot_vacuum_jetbot_combo"), **extra}
    reg = resolve(resources, device_types=_DEVICE_TYPES)
    assert reg is not None
    gaps: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
    assert not set(extra) & set(gaps)
    state = flatten(bound, resources)
    assert state["robot_last_clean_start"] == datetime.fromtimestamp(1796015349, tz=UTC)
    assert state["robot_last_clean_elapsed"] == 76
    assert state["robot_last_clean_cells"] == 67
    assert state["robot_last_clean_type"] == "area"
    assert state["robot_last_clean_suction"] == "normal"
    assert state["robot_last_clean_error"] == "none"
    assert state["robot_voice_feedback_language"] == "en_US_W"
    assert state["robot_speaker_level"] == "mute"


def _clean_report_state(**fields):
    base = {"rt": ["x.com.samsung.da.cleanreport"], "if": ["oic.if.s"]}
    resources = {
        **_load_device("robot_vacuum_jetbot_combo"),
        "/map/cleanreport/vs/0": {
            **base,
            **{f"x.com.samsung.da.{k}": v for k, v in fields.items()},
        },
    }
    reg = resolve(resources, device_types=_DEVICE_TYPES)
    assert reg is not None
    return flatten(discover(resources, reg.capabilities, reg.pattern_capabilities), resources)


def test_a_clean_report_with_no_run_yet_reads_unknown_not_1970():
    state = _clean_report_state(startTime="0", suction="Turbo_On", error="NoPrefix", cleanBase="")
    assert state.get("robot_last_clean_start") is None
    assert state["robot_last_clean_suction"] == "turbo"
    assert state["robot_last_clean_error"] == "noprefix"
    assert state.get("robot_last_clean_type") is None


def test_an_out_of_range_epoch_does_not_raise():
    assert epoch_to_utc("1e20") is None
    assert epoch_to_utc("inf") is None
    assert _clean_report_state(startTime="inf").get("robot_last_clean_start") is None


def test_the_voice_and_speaker_sensors_are_diagnostic():
    from custom_components.localthings.registry.capabilities import robot_vacuum as rv

    for cap in (rv.VOICE_FEEDBACK, rv.SPEAKER_LEVEL):
        assert [d.entity_category for d in cap.entities] == ["diagnostic"]


def test_the_powerbot_7000_schedule_slots_are_covered():
    # Issue #1084: the two cleaning-schedule slots, trimmed to one.
    extra = {
        "/actions/vs/0": {
            "x.com.samsung.da.items": [
                {
                    "x.com.samsung.da.id": "0",
                    "x.com.samsung.da.enabled": "false",
                    "x.com.samsung.da.startTime": "0000-00-00T00:00:00",
                    "x.com.samsung.da.repeatPeriod": "Daily",
                    "x.com.samsung.da.disposable": "true",
                    "x.com.samsung.da.dayofWeek": ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
                    "x.com.samsung.da.actuators": [
                        {
                            "x.com.samsung.da.href": "/mode/vs/0",
                            "x.com.samsung.da.attribute": "x.com.samsung.da.modes",
                            "x.com.samsung.da.value": "Cleaning_Auto",
                        }
                    ],
                }
            ]
        }
    }
    gaps, bound = _gaps_and_bound(extra)
    assert not set(extra) & set(gaps)
    assert not any(b.href in extra for b in bound)


def test_the_resources_only_a_per_href_read_returns_are_covered_and_not_polled():
    # Issue #1117's gap list is a superset of what the bulk read of the same
    # firmware shows (#1127); one href from each group.
    extra = {
        href: {"if": ["oic.if.a"]}
        for href in (
            "/WiFiConfResURI",
            "/calmconnection/command",
            "/capability/mediaPlayback/main/0",
            "/capability/mediaPlayback/main/vs/0",
            "/da/voice/languageAndVoiceStyle/vs/0",
            "/map/previousmap/list/vs/0",
            "/monitoring/patrol/vs/0",
            "/refilldrain/vs/0",
            "/sec/networkaudio/queueItemList",
            "/sec/networkaudio/queueItemList/vs/0",
            "/selfhealing/session",
        )
    }
    gaps, bound = _gaps_and_bound(extra)
    assert not set(extra) & set(gaps)
    assert not any(b.href in extra for b in bound)
    reg = resolve(_load_device("robot_vacuum_jetbot_combo"), device_types=_DEVICE_TYPES)
    assert reg is not None
    assert {cap.poll_tier for href in extra for cap in reg.capabilities[href]} == {"never"}
