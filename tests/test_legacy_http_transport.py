"""Tests for LegacyHttpTransport -- the 8888 bridge behind the seam (issue #168).

The fake below answers exactly what a TP6X_WW6500 answers, shapes included:
the aggregate under a `Device` wrapper with two resources it only links to,
and bare field names throughout. What these tests pin down is that the
coordinator's side of the seam sees none of that -- it asks for `/device/0`
and canonical hrefs, and gets the batch and the reps it would get from a
CoAP device.
"""

from __future__ import annotations

import http.client
import json
from pathlib import Path
from typing import ClassVar

import pytest

from custom_components.localthings import legacy_http_transport
from custom_components.localthings.legacy_http import http_status_to_coap
from custom_components.localthings.legacy_http_transport import LegacyHttpTransport
from custom_components.localthings.registry.capabilities import cook

AGGREGATE = {
    "Device": {
        "Alarms": [],
        "ConfigurationLink": {"href": "/devices/0/configuration"},
        "Diagnosis": {"diagnosisStart": "Ready"},
        "EnergyConsumption": {"saveLocation": "/files/usage.db"},
        "InformationLink": {"href": "/devices/0/information"},
        "Mode": {"options": ["Course_5B"], "supportedOptions": ["35B847E933FA53F5C841E923FA53F"]},
        "Operation": {
            "state": "Ready",
            "progress": "None",
            "progressPercentage": 1,
            "remainingTime": "04:29:00",
            "power": "On",
            "kidsLock": "Ready",
        },
        "Washer": {"waterTemperature": "60", "rinseCycles": "2", "spinLevel": "1400"},
        "connected": True,
        "description": "TP6X_WW6500(REDACTED)",
        "id": "0",
        "name": "Washer",
        "type": "Washer",
    }
}
CONFIGURATION = {"Configuration": {"remoteControlEnabled": True}}
INFORMATION = {
    "Information": {
        "description": "TP6X_WASHER",
        "modelID": "TP6X_WW6500|FF18E000|2001",
        "serialNumber": "REDACTED",
    }
}

PREFIX = "x.com.samsung.da."


class _FakeConnection:
    """Stand-in for http.client.HTTPSConnection, recording every request."""

    log: ClassVar[list[tuple[str, str, dict | None, dict]]] = []
    # Keyed by path, or by (method, path) where a GET and a PUT to the same
    # path must answer differently.
    routes: ClassVar[dict] = {}

    def __init__(self, host, port, context=None, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self._status = 200
        self._body: dict | None = None

    def request(self, method, path, body=None, headers=None):
        payload = json.loads(body) if body else None
        _FakeConnection.log.append((method, path, payload, dict(headers or {})))
        routes = _FakeConnection.routes
        route = routes.get((method, path), routes.get(path, (404, None)))
        if isinstance(route, Exception):
            raise route
        self._status, self._body = route

    def getresponse(self):
        status, body = self._status, self._body
        raw = b"" if body is None else json.dumps(body).encode()

        class _Response:
            def __init__(self):
                self.status = status

            def read(self, amt=None):
                return raw if amt is None else raw[:amt]

        return _Response()

    def close(self):
        pass


@pytest.fixture(autouse=True)
def _fresh_appliance_state(monkeypatch):
    """Held values outlive a transport object by design, so each test starts
    from none."""
    monkeypatch.setattr("custom_components.localthings.legacy_http_transport._STATE", {})


def _swept_as(device: LegacyHttpTransport, device_type: str, index: int = 0) -> None:
    """What a sweep of `index` would have learned of its type, for a test
    whose write needs no sweep of its own."""
    state = device._state_at(index)
    state.device_type, state.typed = device_type, True


@pytest.fixture
def transport(monkeypatch):
    _FakeConnection.log = []
    _FakeConnection.routes = {
        "/devices/0": (200, AGGREGATE),
        "/devices/0/configuration": (200, CONFIGURATION),
        "/devices/0/information": (200, INFORMATION),
        "/devices/0/washer": (200, {"Washer": AGGREGATE["Device"]["Washer"]}),
        "/devices/0/operation": (200, {"Operation": AGGREGATE["Device"]["Operation"]}),
    }
    monkeypatch.setattr(
        "custom_components.localthings.legacy_http_transport.http.client.HTTPSConnection",
        _FakeConnection,
    )
    monkeypatch.setattr(
        "custom_components.localthings.legacy_http_transport.client_context",
        lambda cert_pem, key_pem: object(),
    )
    device = LegacyHttpTransport(
        "10.0.0.7", 8888, cert_pem="CERT", key_pem="KEY", token="tok123456", family="TP6X_WASHER"
    )
    device.connect()
    # What its record says, as a sweep would have learned before any write.
    _swept_as(device, "Washer")
    return device


class TestSeed:
    def test_the_seed_read_returns_a_device0_batch(self, transport):
        """`/device/0` is what the coordinator polls. This firmware has no
        such resource, so the transport assembles one."""
        code, body = transport.read(["device", "0"], timeout=10.0)

        assert code == 0x45
        assert isinstance(body, list)
        assert {entry["href"] for entry in body} == {
            "/alarms/vs/0",
            "/course/vs/0",
            "/diagnosis/vs/0",
            "/information/vs/0",
            "/kidslock/vs/0",
            "/operational/state/vs/0",
            "/power/vs/0",
            "/remotectrl/vs/0",
            "/st/washercourse/vs/0",
            "/washer/vs/0",
        }

    def test_the_seed_carries_the_course_table(self, transport):
        """Not served by the appliance, but the registry needs it to label a
        cycle by name instead of by its raw code -- so the sweep carries it
        for the family, and it costs no request."""
        before = len(_FakeConnection.log)
        code, body = transport.read(["device", "0"], timeout=10.0)
        reps = {entry["href"]: entry["rep"] for entry in body}

        assert code == 0x45
        assert reps["/st/washercourse/vs/0"] == {PREFIX + "st.courseTable": "Table_00"}
        assert len(_FakeConnection.log) - before == 5  # with the clock probe and usage log

    def test_indexed_dryer_seed_carries_its_course_table(self, transport, monkeypatch):
        transport._family = "TP6X_DRYER_DRUM"
        course_table_calls: list[str | None] = []
        actual_course_table = legacy_http_transport.course_table

        def capture_course_table(family: str | None) -> dict[str, dict]:
            course_table_calls.append(family)
            return actual_course_table(family)

        monkeypatch.setattr(legacy_http_transport, "course_table", capture_course_table)
        record = {
            "id": "1",
            "description": "TP6X_DRYER_TOPLOAD",
            "Mode": {"options": ["Course_AD"], "supportedOptions": ["0ADAEAFB0"]},
            "Washer": {"dryerType": "Electricity"},
        }
        monkeypatch.setattr(
            transport,
            "_sibling_record",
            lambda index, deadline: (0x45, record, [{"id": "1"}]),
        )

        code, body = transport.read(["device", "1"], timeout=10.0)
        reps = {entry["href"]: entry["rep"] for entry in body}

        assert code == 0x45
        assert reps["/st/dryercourse/vs/1"] == {PREFIX + "st.courseTable": "Table_00"}
        assert course_table_calls == ["TP6X_DRYER_TOPLOAD"]

    def test_indexed_dryer_uses_information_family_not_record_description(
        self, transport, monkeypatch
    ):
        transport._family = "TP6X_DRYER_DRUM"
        record = {
            "id": "1",
            "description": "TP6X_DRYER_TOPLOAD(REDACTED)",
            "Mode": {"options": ["Course_AD"], "supportedOptions": ["0ADAEAFB0"]},
        }
        monkeypatch.setattr(
            transport,
            "_sibling_record",
            lambda index, deadline: (0x45, record, [{"id": "1"}]),
        )
        _FakeConnection.routes["/devices/1/information"] = (
            200,
            {"Information": {"description": "TP6X_DRYER_TOPLOAD"}},
        )

        code, body = transport.read(["device", "1"], timeout=10.0)
        reps = {entry["href"]: entry["rep"] for entry in body}

        assert code == 0x45
        assert reps["/st/dryercourse/vs/1"] == {PREFIX + "st.courseTable": "Table_00"}

    def test_indexed_washer_seed_does_not_gain_a_course_table(self, transport, monkeypatch):
        transport._family = "TP6X_WASHER"
        record = {
            "id": "1",
            "description": "TP6X_WASHER",
            "Mode": {
                "options": ["Course_5B"],
                "supportedOptions": ["35B847E933FA53F5C841E923FA53F"],
            },
            "Washer": {"waterTemperature": "60"},
        }
        monkeypatch.setattr(
            transport,
            "_sibling_record",
            lambda index, deadline: (0x45, record, [{"id": "1"}]),
        )

        code, body = transport.read(["device", "1"], timeout=10.0)
        reps = {entry["href"]: entry["rep"] for entry in body}

        assert code == 0x45
        assert not any(PREFIX + "st.courseTable" in rep for rep in reps.values())

    def test_primary_flexdry_dry_level_write_is_allowed(self, transport, monkeypatch):
        transport._family = "TP6X_DRYER_DRUM"
        _swept_as(transport, "Dryer")
        transport._state_at(0).last_bodies = {"Washer": {"supportedDryLevel": ["Normal", "More"]}}
        requests = []

        def request(method, path, body=None, timeout=None):
            requests.append((method, path, body))
            return 200, {"ok": True}

        monkeypatch.setattr(transport, "_request", request)

        code, response = transport.write(
            ["washer", "vs", "0"],
            {PREFIX + "dryLevel": "More"},
            timeout=1.0,
        )

        assert code == 0x45
        assert response == {"ok": True}
        assert requests == [("PUT", "/devices/0", {"Device": {"Washer": {"dryLevel": "More"}}})]

    @pytest.mark.parametrize(
        "index,path,body,expected",
        [
            (0, "course", {"options": ["Course_01"]}, {"Mode": {"options": ["Course_01"]}}),
            (1, "course", {"options": ["Course_AD"]}, {"Mode": {"options": ["Course_AD"]}}),
            (0, "washer", {"dryTime": "00:20:00"}, {"Washer": {"dryTime": "00:20:00"}}),
            (
                0,
                "washer",
                {"waterTemperature": "Medium"},
                {"Washer": {"waterTemperature": "Medium"}},
            ),
            (0, "washer", {"wrinklePrevent": "On"}, {"Washer": {"wrinklePrevent": "On"}}),
            (
                0,
                "course",
                {"options": ["MixedLoadBell_Enable"]},
                {"Mode": {"options": ["MixedLoadBell_Enable"]}},
            ),
        ],
    )
    def test_flexdry_supported_settings_are_sent(
        self, transport, monkeypatch, index, path, body, expected
    ):
        transport._family = "TP6X_DRYER_DRUM"
        _swept_as(transport, "Dryer", index)
        state = transport._state_at(index)
        state.listed = True
        state.last_bodies = {
            "Mode": {
                "options": ["MixedLoadBell_Disable"],
                "supportedOptions": [
                    "3018410D33EE0009C8520D33EE000" if index == 0 else "0ADAEAFB0"
                ],
            },
            "Washer": {
                "supportedDryTime": ["00:20:00"],
                "supportedWaterTemperature": ["Medium", "High"],
                "wrinklePrevent": "Off",
            },
        }
        calls = []
        monkeypatch.setattr(
            transport,
            "_request",
            lambda method, path, body, timeout: calls.append((method, path, body)) or (204, None),
        )
        code, _ = transport.write(
            [path, "vs", str(index)], {PREFIX + k: v for k, v in body.items()}, 1
        )
        assert code == 0x44
        assert calls == [("PUT", f"/devices/{index}", {"Device": expected})]

    @pytest.mark.parametrize("operation", ["Run", "Pause", "Ready"])
    @pytest.mark.parametrize("index", [0, 1])
    def test_flexdry_operation_is_sent(self, transport, monkeypatch, operation, index):
        transport._family = "TP6X_DRYER_DRUM"
        _swept_as(transport, "Dryer", index)
        transport._state_at(index).listed = True
        requests = []

        def request(method, path, body=None, timeout=None):
            requests.append((method, path, body))
            return (200, {"Operation": {"state": "Run"}}) if method == "GET" else (204, None)

        monkeypatch.setattr(transport, "_request", request)

        code, _ = transport.write(
            ["operational", "state", "vs", str(index)], {PREFIX + "state": operation}, 1
        )

        assert code == 0x44
        assert [request for request in requests if request[0] == "PUT"] == [
            ("PUT", f"/devices/{index}", {"Device": {"Operation": {"state": operation}}})
        ]

    @pytest.mark.parametrize("operation", ["Run", "Pause", "Ready"])
    def test_unlisted_upper_flexdry_operation_is_refused(self, transport, monkeypatch, operation):
        transport._family = "TP6X_DRYER_DRUM"
        _swept_as(transport, "Dryer", 1)
        transport._state_at(1).listed = False
        monkeypatch.setattr(
            transport,
            "_request",
            lambda *args, **kwargs: pytest.fail("unlisted section must not send HTTP"),
        )
        code, _ = transport.write(
            ["operational", "state", "vs", "1"], {PREFIX + "state": operation}, 1
        )
        assert code == 0x83

    def test_unlisted_upper_flexdry_cycle_is_refused(self, transport, monkeypatch):
        transport._family = "TP6X_DRYER_DRUM"
        _swept_as(transport, "Dryer", 1)
        state = transport._state_at(1)
        state.listed = False
        state.last_bodies = {"Mode": {"supportedOptions": ["0ADAEAFB0"]}}
        monkeypatch.setattr(
            transport,
            "_request",
            lambda *args, **kwargs: pytest.fail("unlisted section must not send HTTP"),
        )
        code, _ = transport.write(["course", "vs", "1"], {PREFIX + "options": ["Course_AD"]}, 1)
        assert code == 0x83

    def test_the_seed_carries_the_power_flag_from_the_model_id(self, transport, monkeypatch):
        """A WW6500 refuses remote power, and says so in its modelID, so the
        sweep carries the setinfo flag the power switch is gated on."""
        info = {
            "Information": {
                **INFORMATION["Information"],
                "modelID": "TP6X_WW6500|FF18E000|20010102001011070000000000000000",
            }
        }
        _FakeConnection.routes["/devices/0/information"] = (200, info)

        _, body = transport.read(["device", "0"], timeout=10.0)
        reps = {entry["href"]: entry["rep"] for entry in body}

        assert reps["/wm/setinfo/vs/0"] == {PREFIX + "isModelSettingPowerOnOff": "false"}

    def test_a_short_model_id_adds_no_power_flag(self, transport):
        _, body = transport.read(["device", "0"], timeout=10.0)

        assert "/wm/setinfo/vs/0" not in {entry["href"] for entry in body}

    def test_the_seed_costs_three_requests(self, transport):
        """The aggregate carries five resources; only the two it links to
        need fetching, and the clock is probed on the first sweep alone."""
        transport.read(["device", "0"], timeout=10.0)
        _FakeConnection.log.clear()

        transport.read(["device", "0"], timeout=10.0)

        assert [path for _, path, _, _ in _FakeConnection.log] == [
            "/devices/0",
            "/devices/0/configuration",
            "/devices/0/information",
        ]

    def test_a_linked_resource_that_fails_does_not_fail_the_sweep(self, transport):
        """Same posture the CoAP path takes for a resource that goes quiet:
        the rest of the device is still worth having."""
        _FakeConnection.routes["/devices/0/information"] = (503, None)

        code, body = transport.read(["device", "0"], timeout=10.0)

        assert code == 0x45
        assert "/information/vs/0" not in {entry["href"] for entry in body}
        assert "/washer/vs/0" in {entry["href"] for entry in body}

    @pytest.mark.parametrize(
        "error", [TimeoutError("timed out"), http.client.RemoteDisconnected("closed")]
    )
    def test_a_linked_resource_that_does_not_answer_does_not_fail_the_sweep(self, transport, error):
        """A dropped or timed-out linked read is skipped like a failed status,
        and the next linked resource is still read."""
        _FakeConnection.routes["/devices/0/configuration"] = error

        code, body = transport.read(["device", "0"], timeout=10.0)

        assert code == 0x45
        hrefs = {entry["href"] for entry in body}
        assert "/information/vs/0" in hrefs
        assert "/washer/vs/0" in hrefs

    def test_remote_control_off_reads_as_a_failed_poll_with_its_reason(self, transport):
        """403 SHE-001 is what every request gets while Remote Control is off
        at the panel -- the everyday case, so it carries a reason, not a code."""
        _FakeConnection.routes["/devices/0"] = (403, {"errorCode": "SHE-001"})

        assert transport.read(["device", "0"], timeout=10.0) == (
            0x83,
            "Remote Control is off at the appliance",
        )

    def test_a_rejected_token_raises_rather_than_reading_as_an_outage(self, transport):
        """Only a new token helps, so this is the coordinator's cue to ask
        for one rather than to keep retrying."""
        from custom_components.localthings.transport import AuthRejected

        _FakeConnection.routes["/devices/0"] = (401, {"errorDescription": "Token is not valid"})

        with pytest.raises(AuthRejected):
            transport.read(["device", "0"], timeout=10.0)


class TestResourceReads:
    def test_a_canonical_href_reads_its_own_endpoint(self, transport):
        code, rep = transport.read(["washer", "vs", "0"], timeout=10.0)

        assert code == 0x45
        assert rep[PREFIX + "spinLevel"] == "1400"
        assert _FakeConnection.log[-1][1] == "/devices/0/washer"

    def test_a_fanned_out_href_reads_the_endpoint_that_carries_it(self, transport):
        """/power/vs/0 is served inside Operation on this firmware."""
        code, rep = transport.read(["power", "vs", "0"], timeout=10.0)

        assert (code, rep) == (0x45, {PREFIX + "power": "On"})
        assert _FakeConnection.log[-1][1] == "/devices/0/operation"

    def test_an_href_this_firmware_does_not_serve_is_a_404(self, transport):
        """Including /oic/p and /oic/d, which read_identity tries first:
        nginx answers its own HTML for those, and nothing is asked of it."""
        assert transport.read(["oic", "p"], timeout=10.0) == (0x84, None)
        assert _FakeConnection.log == []

    def test_a_query_is_refused_rather_than_dropped(self, transport):
        """These endpoints have no interface query, so a read under one is a
        4.02 Bad Option and nothing goes out."""
        assert transport.read(["washer", "vs", "0"], timeout=10.0, query=["if=oic.if.b"]) == (
            0x82,
            None,
        )
        assert _FakeConnection.log == []


class TestWrites:
    def test_a_write_goes_to_the_aggregate_in_the_appliance_envelope(self, transport):
        _FakeConnection.routes["/devices/0"] = (204, None)

        code, _ = transport.write(
            ["operational", "state", "vs", "0"], {PREFIX + "state": "Pause"}, timeout=8.0
        )

        assert code == 0x44  # 2.04 Changed
        method, path, body, _ = _FakeConnection.log[-1]
        assert (method, path) == ("PUT", "/devices/0")
        assert body == {"Device": {"Operation": {"state": "Pause"}}}

    def test_the_appliances_reason_for_refusing_comes_back(self, transport):
        """This firmware puts its own account of a rejected write in the
        body -- `Control fail, <...>` -- which is the only explanation the
        device ever gives. A transport handing back the code alone would
        drop it, so the pair travels together.
        """
        _FakeConnection.routes["/devices/0"] = (
            400,
            {"errorCode": "0", "errorDescription": "Control fail, <Mode.options=Course_63>"},
        )

        code, response = transport.write(
            ["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, timeout=8.0
        )

        assert code == http_status_to_coap(400)
        assert response == "Control fail, <Mode.options=Course_63>"

    def test_the_other_tokens_in_that_same_array_still_write(self, transport):
        """The rule is about the field, not the resource: LaundryOutTime
        goes to the same options array and holds."""
        _FakeConnection.routes["/devices/0"] = (204, None)

        code, _ = transport.write(
            ["course", "vs", "0"], {PREFIX + "options": ["LaundryOutTime_60"]}, timeout=8.0
        )

        assert code == 0x44
        assert _FakeConnection.log[-1][2] == {
            "Device": {"Mode": {"options": ["LaundryOutTime_60"]}}
        }

    def test_a_write_with_nowhere_to_land_is_refused_rather_than_guessed(self, transport):
        code, _ = transport.write(
            ["energy", "consumption", "vs", "0"], {PREFIX + "cumulativePower": "1"}, timeout=8.0
        )

        assert code == 0x84
        assert _FakeConnection.log == []

    def test_stop_on_an_idle_appliance_sends_nothing(self, transport):
        """`Ready` on an idle WW6500 is not a no-op: it moves the appliance
        to `Pause` and resets the dialled-in settings to the course's
        defaults. The fixture's operation reads `Ready`."""
        code, _ = transport.write(
            ["operational", "state", "vs", "0"], {PREFIX + "state": "Ready"}, timeout=8.0
        )

        assert code == 0x44
        assert [method for method, *_ in _FakeConnection.log] == ["GET"]

    def test_stop_on_a_running_cycle_is_sent(self, transport):
        _FakeConnection.routes["/devices/0/operation"] = (200, {"Operation": {"state": "Run"}})
        _FakeConnection.routes[("PUT", "/devices/0")] = (204, None)

        code, _ = transport.write(
            ["operational", "state", "vs", "0"], {PREFIX + "state": "Ready"}, timeout=8.0
        )

        assert code == 0x44
        assert _FakeConnection.log[-1][:3] == (
            "PUT",
            "/devices/0",
            {"Device": {"Operation": {"state": "Ready"}}},
        )

    def test_stop_is_sent_when_the_state_cannot_be_read(self, transport):
        """No fresh read, no reason to withhold it -- same as before."""
        _FakeConnection.routes["/devices/0/operation"] = (500, None)
        _FakeConnection.routes[("PUT", "/devices/0")] = (204, None)

        transport.write(
            ["operational", "state", "vs", "0"], {PREFIX + "state": "Ready"}, timeout=8.0
        )

        assert _FakeConnection.log[-1][0] == "PUT"


class TestStartOnlyWrites:
    """A cycle and the washer's settings are taken by this firmware only in
    the same body as a start. Sent alone they are answered 204 and dropped,
    so the transport holds them for the Start button instead."""

    @pytest.fixture
    def idle(self, transport, monkeypatch):
        monkeypatch.setattr(
            "custom_components.localthings.legacy_http_transport.time.sleep", lambda s: None
        )
        _FakeConnection.routes[("PUT", "/devices/0")] = (204, None)
        transport.read(["device", "0"], timeout=10.0)
        _FakeConnection.log.clear()
        return transport

    @staticmethod
    def _puts():
        return [body for method, _, body, _ in _FakeConnection.log if method == "PUT"]

    def test_choosing_a_cycle_sends_nothing(self, idle):
        code, _ = idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)

        assert code == 0x44
        assert self._puts() == []

    def test_the_held_cycle_is_what_the_select_reads(self, idle):
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)

        _, body = idle.read(["device", "0"], timeout=10.0)
        course = next(e["rep"] for e in body if e["href"] == "/course/vs/0")

        assert "Course_63" in course[PREFIX + "options"]
        assert "Course_5B" not in course[PREFIX + "options"]

    def test_a_held_setting_is_what_a_single_read_returns(self, idle):
        idle.write(["washer", "vs", "0"], {PREFIX + "waterTemperature": "40"}, 8.0)

        _, rep = idle.read(["washer", "vs", "0"], timeout=10.0)

        assert rep[PREFIX + "waterTemperature"] == "40"

    def test_turning_the_dial_drops_the_held_cycle(self, idle):
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)
        turned = json.loads(json.dumps(AGGREGATE))
        turned["Device"]["Mode"]["options"] = ["Course_5C"]
        _FakeConnection.routes["/devices/0"] = (200, turned)

        _, body = idle.read(["device", "0"], timeout=10.0)
        course = next(e["rep"] for e in body if e["href"] == "/course/vs/0")

        assert course[PREFIX + "options"] == ["Course_5C"]

    def test_start_carries_everything_held_in_one_body(self, idle):
        _FakeConnection.routes["/devices/0/operation"] = (200, {"Operation": {"state": "Run"}})
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)
        idle.write(["washer", "vs", "0"], {PREFIX + "spinLevel": "800"}, 8.0)

        code, _ = idle.write(["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, 8.0)

        assert code == 0x44
        assert self._puts() == [
            {
                "Device": {
                    "Operation": {"state": "Run"},
                    "Mode": {"options": ["Course_63"]},
                    "Washer": {"spinLevel": "800"},
                }
            }
        ]

    def test_a_programme_loaded_but_not_running_gets_a_plain_run(self, idle):
        """Measured: the composed body loads the programme and leaves the
        appliance in Ready; a Run on its own then starts it."""
        _FakeConnection.routes["/devices/0/operation"] = (200, {"Operation": {"state": "Ready"}})
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)

        idle.write(["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, 8.0)

        assert self._puts()[-1] == {"Device": {"Operation": {"state": "Run"}}}
        assert len(self._puts()) == 2

    def test_a_refused_run_on_a_cycle_that_started_anyway_is_no_refusal(self, idle):
        """The cycle got to Run by itself between the read and the plain Run,
        which the appliance then refuses."""

        class _Starts(dict):
            def get(self, key, default=None):
                puts = sum(1 for method, *_ in _FakeConnection.log if method == "PUT")
                if key == ("PUT", "/devices/0") and puts > 1:
                    return (400, {"errorCode": "0", "errorDescription": "Control fail, <Run>"})
                if key == "/devices/0/operation":
                    state = "Run" if puts > 1 else "Ready"
                    return (200, {"Operation": {"state": state}})
                return super().get(key, default)

        _FakeConnection.routes = _Starts(_FakeConnection.routes)
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)

        code, _ = idle.write(["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, 8.0)

        assert code == 0x44
        assert len(self._puts()) == 2

    def test_start_with_nothing_held_is_a_plain_run(self, idle):
        idle.write(["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, 8.0)

        assert self._puts() == [{"Device": {"Operation": {"state": "Run"}}}]

    def test_a_started_programme_clears_what_was_held(self, idle):
        _FakeConnection.routes["/devices/0/operation"] = (200, {"Operation": {"state": "Run"}})
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)
        idle.write(["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, 8.0)
        _FakeConnection.log.clear()

        idle.write(["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, 8.0)

        assert self._puts() == [{"Device": {"Operation": {"state": "Run"}}}]

    def test_a_held_cycle_survives_a_reconnect(self, idle):
        """The coordinator builds a new transport after a failed poll; the
        cycle chosen before it must still go out with Start."""
        _FakeConnection.routes["/devices/0/operation"] = (200, {"Operation": {"state": "Run"}})
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)
        reconnected = LegacyHttpTransport(
            "10.0.0.7", 8888, cert_pem="C", key_pem="K", token="t", family="TP6X_WASHER"
        )
        reconnected.connect()

        reconnected.write(["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, 8.0)

        assert self._puts()[0] == {
            "Device": {"Operation": {"state": "Run"}, "Mode": {"options": ["Course_63"]}}
        }

    def test_a_running_appliance_drops_what_was_held(self, idle):
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)
        running = json.loads(json.dumps(AGGREGATE))
        running["Device"]["Operation"]["state"] = "Run"
        _FakeConnection.routes["/devices/0"] = (200, running)

        _, body = idle.read(["device", "0"], timeout=10.0)
        course = next(e["rep"] for e in body if e["href"] == "/course/vs/0")

        assert course[PREFIX + "options"] == ["Course_5B"]

    def test_choosing_another_cycle_drops_the_settings_held_for_the_last(self, idle):
        """Cotton at 95C, then Extra Speed, which tops out at 40C: the 95 must
        not go out with the new course."""
        _FakeConnection.routes["/devices/0/operation"] = (200, {"Operation": {"state": "Run"}})
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_5B"]}, 8.0)
        idle.write(["washer", "vs", "0"], {PREFIX + "waterTemperature": "95"}, 8.0)
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_5C"]}, 8.0)

        idle.write(["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, 8.0)

        assert self._puts() == [
            {"Device": {"Operation": {"state": "Run"}, "Mode": {"options": ["Course_5C"]}}}
        ]

    def test_a_setting_chosen_after_the_cycle_is_kept(self, idle):
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_5C"]}, 8.0)
        idle.write(["washer", "vs", "0"], {PREFIX + "waterTemperature": "30"}, 8.0)

        _, rep = idle.read(["washer", "vs", "0"], timeout=10.0)

        assert rep[PREFIX + "waterTemperature"] == "30"

    def test_the_laundry_out_reminder_is_written_at_once(self, idle):
        """Measured on a WW6500: LaundryOutTime applies on its own, unlike
        the cycle beside it in the same options array."""
        code, _ = idle.write(
            ["course", "vs", "0"], {PREFIX + "options": ["LaundryOutTime_60"]}, 8.0
        )

        assert code == 0x44
        assert self._puts() == [{"Device": {"Mode": {"options": ["LaundryOutTime_60"]}}}]


class TestTp6xDryerStart:
    """#890: a TP6X_DRYER DV80M8214AW took a lone dry level or time without
    applying it, and ran with both in the start body, settings first."""

    DRYER: ClassVar[dict] = {
        "Device": {
            "InformationLink": {"href": "/devices/0/information"},
            "Mode": {"options": ["Course_9A", "SeamlessControl_Disable"]},
            "Operation": {"state": "Ready", "power": "On", "kidsLock": "Ready"},
            "Washer": {
                "dryLevel": "2",
                "dryTime": "00:00:00",
                "supportedDryLevel": ["None", "1", "2", "3"],
                "supportedDryTime": ["00:00:00", "00:30:00", "01:00:00"],
            },
            "description": "TP6X_DRYER",
            "id": "0",
            "type": "Dryer",
        }
    }

    def _dryer(self, transport, monkeypatch, family):
        monkeypatch.setattr(
            "custom_components.localthings.legacy_http_transport.time.sleep", lambda s: None
        )
        _FakeConnection.routes = {
            "/devices/0": (200, self.DRYER),
            ("PUT", "/devices/0"): (204, None),
            "/devices/0/information": (200, {"Information": {"description": family}}),
            "/devices/0/operation": (200, {"Operation": {"state": "Run"}}),
            "/devices/0/washer": (200, {"Washer": self.DRYER["Device"]["Washer"]}),
        }
        transport._family = family
        _swept_as(transport, "Dryer")
        transport.read(["device", "0"], timeout=10.0)
        _FakeConnection.log.clear()
        return transport

    @staticmethod
    def _puts():
        return [body for method, _, body, _ in _FakeConnection.log if method == "PUT"]

    def test_a_dry_level_is_held_and_read_back(self, transport, monkeypatch):
        dryer = self._dryer(transport, monkeypatch, "TP6X_DRYER")

        code, _ = dryer.write(["washer", "vs", "0"], {PREFIX + "dryLevel": "3"}, 8.0)
        _, rep = dryer.read(["washer", "vs", "0"], timeout=10.0)

        assert code == 0x44
        assert self._puts() == []
        assert rep[PREFIX + "dryLevel"] == "3"

    @pytest.mark.parametrize("family", ["TP6X_DRYER", "TP6X_DRYER_9K"])
    def test_start_sends_the_settings_ahead_of_operation(self, transport, monkeypatch, family):
        """A capacity suffix is the same family, as it is for the course table."""
        dryer = self._dryer(transport, monkeypatch, family)
        dryer.write(["course", "vs", "0"], {PREFIX + "options": ["Course_95"]}, 8.0)
        dryer.write(["washer", "vs", "0"], {PREFIX + "dryTime": "01:00:00"}, 8.0)
        dryer.write(["washer", "vs", "0"], {PREFIX + "dryLevel": "3"}, 8.0)

        dryer.write(["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, 8.0)

        (body,) = self._puts()
        assert body == {
            "Device": {
                "Mode": {"options": ["Course_95"]},
                "Washer": {"dryTime": "01:00:00", "dryLevel": "3"},
                "Operation": {"state": "Run"},
            }
        }
        assert list(body["Device"]) == ["Mode", "Washer", "Operation"]

    def test_an_unrelated_option_still_writes_at_once(self, transport, monkeypatch):
        dryer = self._dryer(transport, monkeypatch, "TP6X_DRYER")

        dryer.write(["course", "vs", "0"], {PREFIX + "options": ["SeamlessControl_Enable"]}, 8.0)

        assert self._puts() == [{"Device": {"Mode": {"options": ["SeamlessControl_Enable"]}}}]

    def test_flexdry_keeps_writing_dry_settings_at_once(self, transport, monkeypatch):
        dryer = self._dryer(transport, monkeypatch, "TP6X_DRYER_DRUM")

        dryer.write(["washer", "vs", "0"], {PREFIX + "dryLevel": "3"}, 8.0)

        assert self._puts() == [{"Device": {"Washer": {"dryLevel": "3"}}}]


class TestCapabilities:
    def test_this_transport_has_no_push(self):
        assert LegacyHttpTransport.supports_observe is False

    def test_the_observe_operations_say_so_rather_than_pretending(self, transport):
        with pytest.raises(NotImplementedError):
            transport.subscribe(["power", "vs", "0"])
        with pytest.raises(NotImplementedError):
            transport.refresh_observes([("power", "vs", "0")])

    def test_use_before_connect_is_an_error_not_a_crash(self, monkeypatch):
        monkeypatch.setattr(
            "custom_components.localthings.legacy_http_transport.http.client.HTTPSConnection",
            _FakeConnection,
        )
        never = LegacyHttpTransport(
            "10.0.0.7", 8888, cert_pem="C", key_pem="K", token="t", family="TP6X_WASHER"
        )

        with pytest.raises(RuntimeError, match="no session"):
            never.read(["washer", "vs", "0"], timeout=1.0)

    def test_every_request_carries_the_device_token(self, transport):
        """Without it the appliance answers 401, and the flow's own probe
        would be the first thing to hit it."""
        transport.read(["washer", "vs", "0"], timeout=10.0)

        assert _FakeConnection.log[-1][3]["Authorization"] == "Bearer tok123456"


class TestUnmappedFamily:
    """A family nobody has mapped reads through the shared table by the type
    it reports, so discovery can route it like any other device."""

    @pytest.fixture
    def unmapped(self, transport):
        device = LegacyHttpTransport(
            "10.0.0.7", 8888, cert_pem="C", key_pem="K", token="t", family="TP6X_DRYER"
        )
        device.connect()
        return device

    def test_the_seed_carries_every_mapped_resource(self, unmapped):
        code, body = unmapped.read(["device", "0"], timeout=10.0)

        assert code == 0x45
        assert {entry["href"] for entry in body} >= {
            "/information/vs/0",
            "/course/vs/0",
            "/washer/vs/0",
            "/power/vs/0",
        }

    def test_a_washer_href_is_served(self, unmapped):
        unmapped.read(["device", "0"], timeout=10.0)

        code, rep = unmapped.read(["washer", "vs", "0"], timeout=10.0)

        assert code == 0x45
        assert rep[PREFIX + "spinLevel"] == "1400"

    def test_diagnostics_carry_the_untranslated_bodies(self, unmapped):
        unmapped.read(["device", "0"], timeout=10.0)

        diag = unmapped.diagnostics()

        assert diag["family"] == "TP6X_DRYER"
        assert diag["unmapped_resources"] == ["EnergyConsumption"]
        assert diag["bodies"]["Washer"] == AGGREGATE["Device"]["Washer"]
        # The aggregate's description can carry the serial; name is user-set.
        assert "description" not in diag["bodies"]
        assert "name" not in diag["bodies"]


def test_diagnostics_name_what_a_mapped_family_does_not_read(transport):
    """The washer's table reads everything but the usage-file pointer."""
    transport.read(["device", "0"], timeout=10.0)

    assert transport.diagnostics()["unmapped_resources"] == ["EnergyConsumption"]


# The WW6500's own supportedOptions and supported lists, so a held course
# has a record to take its defaults from.
_WW6500_BLOB = (
    "35B847E933FA53F5C841E923FA53F5D8102923FA43F66841E930FA30F5E831E920FA207"
    "5F867E943FA53F60831E930FA43F61841E943FA43F6385209204A204648000913FA53F"
    "6C831E933FA30F65841E920FA30F67843E923FA43F688430923FA53F"
)


class TestHeldCourseDefaults:
    """A held course reads with the defaults its record states, as the dial
    does, and the start still leaves them to the appliance."""

    @pytest.fixture
    def idle(self, transport, monkeypatch):
        monkeypatch.setattr(
            "custom_components.localthings.legacy_http_transport.time.sleep", lambda s: None
        )
        aggregate = json.loads(json.dumps(AGGREGATE))
        aggregate["Device"]["Mode"]["supportedOptions"] = [_WW6500_BLOB]
        aggregate["Device"]["Washer"] = {
            "waterTemperature": "40",
            "supportedWaterTemperature": ["None", "Cold", "20", "30", "40", "60", "95"],
            "rinseCycles": "3",
            "supportedRinseCycles": ["0", "1", "2", "3", "4", "5"],
            "spinLevel": "1400",
            "supportedSpinLevel": ["RinseHold", "NoSpin", "400", "800", "1200", "1400"],
        }
        _FakeConnection.routes["/devices/0"] = (200, aggregate)
        _FakeConnection.routes["/devices/0/washer"] = (
            200,
            {"Washer": aggregate["Device"]["Washer"]},
        )
        _FakeConnection.routes[("PUT", "/devices/0")] = (204, None)
        _FakeConnection.routes["/devices/0/operation"] = (200, {"Operation": {"state": "Run"}})
        transport.read(["device", "0"], timeout=10.0)
        _FakeConnection.log.clear()
        return transport

    @staticmethod
    def _washer(body):
        return next(e["rep"] for e in body if e["href"] == "/washer/vs/0")

    def test_drum_clean_reads_60c_two_rinses_400rpm(self, idle):
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)

        _, body = idle.read(["device", "0"], timeout=10.0)
        washer = self._washer(body)

        assert washer[PREFIX + "waterTemperature"] == "60"
        assert washer[PREFIX + "rinseCycles"] == "2"
        assert washer[PREFIX + "spinLevel"] == "400"

    def test_a_single_washer_read_shows_them_too(self, idle):
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)

        _, rep = idle.read(["washer", "vs", "0"], timeout=10.0)

        assert rep[PREFIX + "spinLevel"] == "400"

    def test_a_setting_held_after_the_course_wins(self, idle):
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_5B"]}, 8.0)
        idle.write(["washer", "vs", "0"], {PREFIX + "waterTemperature": "95"}, 8.0)

        _, body = idle.read(["device", "0"], timeout=10.0)
        washer = self._washer(body)

        assert washer[PREFIX + "waterTemperature"] == "95"
        assert washer[PREFIX + "rinseCycles"] == "3"  # Cotton's own default

    def test_the_defaults_are_not_sent(self, idle):
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_63"]}, 8.0)
        idle.read(["device", "0"], timeout=10.0)

        idle.write(["operational", "state", "vs", "0"], {PREFIX + "state": "Run"}, 8.0)

        puts = [body for method, _, body, _ in _FakeConnection.log if method == "PUT"]
        assert puts == [
            {"Device": {"Operation": {"state": "Run"}, "Mode": {"options": ["Course_63"]}}}
        ]

    def test_rinse_and_spin_reads_no_temperature(self, idle):
        """Rinse+Spin has no temperature: its record allows none and points
        the default at "None", which is what the appliance reports once the
        course runs. Not the previous course's 40C."""
        idle.write(["course", "vs", "0"], {PREFIX + "options": ["Course_64"]}, 8.0)

        _, body = idle.read(["device", "0"], timeout=10.0)
        washer = self._washer(body)

        assert washer[PREFIX + "waterTemperature"] == "None"
        assert washer[PREFIX + "rinseCycles"] == "1"
        assert washer[PREFIX + "spinLevel"] == "1400"

    def test_nothing_held_reads_as_reported(self, idle):
        _, body = idle.read(["device", "0"], timeout=10.0)

        assert self._washer(body)[PREFIX + "waterTemperature"] == "40"


class TestClockSync:
    """The clock (#674): served unlisted at its own endpoint on the TP6X_OV
    combo, found by a probe, and taken by the panel from a plain PUT."""

    FIXTURE = Path(__file__).parent / "fixtures" / "microwave_tp6x_ov_17k_8888_device.json"
    SYNC: ClassVar[dict] = {PREFIX + "currentTime": "2026-10-29T12:49:24"}
    ENDPOINT = "/devices/0/configuration/time"

    @pytest.fixture
    def combo(self, transport):
        bodies = json.loads(self.FIXTURE.read_text(encoding="utf-8"))["bodies"]
        _FakeConnection.routes["/devices/0"] = (200, {"Device": bodies})
        _FakeConnection.routes[("GET", self.ENDPOINT)] = (200, {})
        _FakeConnection.routes[("PUT", self.ENDPOINT)] = (204, None)
        device = LegacyHttpTransport(
            "10.0.0.10", 8888, cert_pem="CERT", key_pem="KEY", token="tok", family="TP6X_OV_17K"
        )
        device.connect()
        return device

    def test_the_seed_offers_the_clock(self, combo):
        _, seed = combo.read(["device", "0"], timeout=10.0)

        assert {"href": "/configuration/vs/0", "rep": {}} in seed

    def test_the_clock_is_probed_once(self, combo):
        combo.read(["device", "0"], timeout=10.0)
        _, seed = combo.read(["device", "0"], timeout=10.0)

        probes = [e for e in _FakeConnection.log if e[:2] == ("GET", self.ENDPOINT)]
        assert len(probes) == 1
        assert {"href": "/configuration/vs/0", "rep": {}} in seed

    def test_a_failed_probe_is_asked_again(self, combo):
        _FakeConnection.routes[("GET", self.ENDPOINT)] = (503, None)
        _, seed = combo.read(["device", "0"], timeout=10.0)
        _FakeConnection.routes[("GET", self.ENDPOINT)] = (200, {})

        _, again = combo.read(["device", "0"], timeout=10.0)

        assert "/configuration/vs/0" not in {e["href"] for e in seed}
        assert {"href": "/configuration/vs/0", "rep": {}} in again

    def test_a_refused_probe_is_not_asked_again(self, combo):
        _FakeConnection.routes[("GET", self.ENDPOINT)] = (400, None)
        combo.read(["device", "0"], timeout=10.0)
        _, seed = combo.read(["device", "0"], timeout=10.0)

        probes = [e for e in _FakeConnection.log if e[:2] == ("GET", self.ENDPOINT)]
        assert len(probes) == 1
        assert "/configuration/vs/0" not in {e["href"] for e in seed}

    def test_a_sync_before_any_sweep_probes_first(self, combo):
        code, _ = combo.write(["configuration", "vs", "0"], self.SYNC, timeout=8.0)

        assert code == 0x44
        assert [entry[:2] for entry in _FakeConnection.log] == [
            ("GET", self.ENDPOINT),
            ("PUT", self.ENDPOINT),
        ]

    def test_a_sync_goes_to_the_clock_endpoint(self, combo):
        combo.read(["device", "0"], timeout=10.0)
        _FakeConnection.log.clear()

        code, _ = combo.write(["configuration", "vs", "0"], self.SYNC, timeout=8.0)

        assert code == 0x44
        assert [entry[:3] for entry in _FakeConnection.log] == [
            ("PUT", self.ENDPOINT, {"Time": {"currentTime": "2026-10-29T12:49:24"}})
        ]

    def test_a_board_without_the_endpoint_has_no_clock(self, transport):
        _, seed = transport.read(["device", "0"], timeout=10.0)
        _FakeConnection.log.clear()

        code, _ = transport.write(["configuration", "vs", "0"], self.SYNC, timeout=8.0)

        assert "/configuration/vs/0" not in {e["href"] for e in seed}
        assert code == 0x84
        assert _FakeConnection.log == []

    def test_an_air_conditioner_keeps_its_region(self, transport):
        fixture = Path(__file__).parent / "fixtures" / "airconditioner_tp6x_rac_17k_8888.json"
        bodies = json.loads(fixture.read_text(encoding="utf-8"))["bodies"]
        _FakeConnection.routes["/devices/0"] = (200, {"Device": bodies})
        _FakeConnection.routes["/devices/0/configuration"] = (
            200,
            {"Configuration": bodies["Configuration"]},
        )
        _FakeConnection.routes[("GET", self.ENDPOINT)] = (200, {})
        rac = LegacyHttpTransport(
            "10.0.0.9", 8888, cert_pem="CERT", key_pem="KEY", token="tok", family="TP6X_RAC_17K"
        )
        rac.connect()

        _, seed = rac.read(["device", "0"], timeout=10.0)

        region = [e["rep"] for e in seed if e["href"] == "/configuration/vs/0"]
        assert region == [{PREFIX + "region": "105"}]
        assert ("GET", self.ENDPOINT) not in [e[:2] for e in _FakeConnection.log]


class TestWallOvenStart:
    """NV51K7770S requires settings and Run in separate aggregate writes (#572)."""

    FIXTURE = Path(__file__).parent / "fixtures" / "oven_lcd_ov_wall_16k_8888.json"

    @pytest.fixture
    def oven(self, transport, monkeypatch):
        monkeypatch.setattr(
            "custom_components.localthings.legacy_http_transport.time.sleep", lambda _: None
        )
        bodies = json.loads(self.FIXTURE.read_text(encoding="utf-8"))["bodies"]
        _FakeConnection.routes["/devices/0"] = (200, {"Device": bodies})
        for wrapper in ("Information", "Configuration"):
            _FakeConnection.routes[f"/devices/0/{wrapper.lower()}"] = (
                200,
                {wrapper: bodies[wrapper]},
            )
        _FakeConnection.routes[("PUT", "/devices/0")] = (204, None)
        device = LegacyHttpTransport(
            "10.0.0.8", 8888, cert_pem="CERT", key_pem="KEY", token="tok", family="LCD_OV_WALL_16K"
        )
        device.connect()
        _swept_as(device, "Oven")
        return device

    def test_a_start_loads_settings_before_run(self, oven):
        _, seed = oven.read(["device", "0"], timeout=10.0)
        resources = {e["href"]: e["rep"] for e in seed}
        batch = cook.plan_start(resources, "UpperConvectionBake", 350, 5400).batch()
        _FakeConnection.log.clear()

        code, _ = oven.write(["device", "0"], batch, timeout=8.0)

        assert code == 0x44
        assert [entry[:3] for entry in _FakeConnection.log] == [
            (
                "PUT",
                "/devices/0",
                {
                    "Device": {
                        "Mode": {"modes": ["UpperConvectionBake"]},
                        "Temperatures": [{"id": "0", "desired": 350, "unit": "Fahrenheit"}],
                        "Operation": {"operationTime": "01:30:00"},
                    }
                },
            ),
            ("PUT", "/devices/0", {"Device": {"Operation": {"state": "Run"}}}),
        ]

    def test_a_batch_anywhere_else_is_refused(self, oven):
        code, _ = oven.write(
            ["mode", "vs", "0"], [{"href": "/mode/vs/0", "rep": {PREFIX + "modes": ["Bake"]}}], 8.0
        )

        assert code == 0x85
        assert _FakeConnection.log == []

    def test_a_batch_that_would_lose_an_element_sends_nothing(self, oven):
        batch = [
            {"href": "/energy/consumption/vs/0", "rep": {PREFIX + "cumulativePower": "1"}},
            {"href": "/operational/state/vs/0", "rep": {PREFIX + "state": "Run"}},
        ]

        code, _ = oven.write(["device", "0"], batch, timeout=8.0)

        assert code == 0x84
        assert _FakeConnection.log == []

    def test_the_rac_takes_no_batch(self, transport):
        rac = LegacyHttpTransport(
            "10.0.0.9", 8888, cert_pem="CERT", key_pem="KEY", token="tok", family="TP6X_RAC_16K"
        )
        rac.connect()
        _swept_as(rac, "Air_Conditioner")
        batch = [{"href": "/operational/state/vs/0", "rep": {PREFIX + "state": "Run"}}]

        code, _ = rac.write(["device", "0"], batch, timeout=8.0)

        assert code == 0x85
        assert _FakeConnection.log == []


class TestRecordType:
    """The DONGLE_0281 fridge bridge (#698) names its type only in its
    record's `type`; both read paths carry it as the subtype routing reads."""

    FRIDGE: ClassVar[dict] = {
        "Device": {
            "Fridge": {"rapidFridge": "Off"},
            "InformationLink": {"href": "/devices/0/information"},
            "id": "0",
            "type": "Refrigerator",
        }
    }
    INFORMATION: ClassVar[dict] = {
        "Information": {"description": "DONGLE_0281", "modelID": "DONGLE_0281|0"}
    }

    @pytest.fixture
    def fridge(self, transport):
        _FakeConnection.routes = {
            "/devices/0": (200, self.FRIDGE),
            "/devices/0/information": (200, self.INFORMATION),
        }
        transport._state_at(0).typed = False
        return transport

    def test_the_seed_names_the_subtype(self, fridge):
        _, body = fridge.read(["device", "0"], timeout=10.0)
        reps = {entry["href"]: entry["rep"] for entry in body}

        assert reps["/information/vs/0"][PREFIX + "deviceSubType"] == "Refrigerator"
        assert reps["/refrigeration/vs/0"] == {PREFIX + "rapidFridge": "Off"}

    def test_a_single_read_names_the_subtype(self, fridge):
        fridge.read(["device", "0"], timeout=10.0)

        code, rep = fridge.read(["information", "vs", "0"], timeout=10.0)

        assert code == 0x45
        assert rep[PREFIX + "deviceSubType"] == "Refrigerator"
