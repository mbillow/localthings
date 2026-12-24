"""The RF28HMELBSR/AA (2015 SHP/1.0) over TCP 8888: name-only Doors and
Temperatures items without min/max bounds, Fridge.filterState, confirmed
rapidFridge/rapidFreezing writes, and rejection of the empty /devices/1 echo."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from custom_components.localthings.entity import _instance_display_name
from custom_components.localthings.legacy_http import (
    PREFIX,
    table_for,
    to_resources,
    to_write,
    with_record_type,
)
from custom_components.localthings.legacy_http_transport import LegacyHttpTransport
from custom_components.localthings.registry.adapter import _key, flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities import fridge
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import SensorDesc, SwitchDesc
from tests.test_legacy_http_transport import _FakeConnection

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "refrigerator_rf28hmelbsr_8888_device.json"
TABLE = table_for("Refrigerator")


def _fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _bodies() -> dict:
    return copy.deepcopy(_fixture()["bodies"])


def _resources(bodies: dict | None = None) -> dict[str, dict]:
    bodies = bodies if bodies is not None else _bodies()
    return to_resources(with_record_type(bodies, bodies["type"]), TABLE)


def _bound(resources: dict[str, dict]):
    registry = resolve(resources)
    assert registry is not None
    assert registry.name == "refrigerator"
    return discover(resources, registry.capabilities, registry.pattern_capabilities)


def _state(bodies: dict | None = None) -> dict:
    resources = _resources(bodies)
    return flatten(_bound(resources), resources)


def _with_door(name: str, **fields) -> dict:
    bodies = _bodies()
    for item in bodies["Doors"]:
        if item.get("name") == name:
            item.update(fields)
    return bodies


def test_the_fixture_is_the_translation_of_its_bodies():
    fixture = _fixture()
    device0 = {e["href"]: e["rep"] for e in fixture["device0"]}
    assert device0 == _resources(fixture["bodies"])


def test_nothing_is_left_unbound():
    resources = _resources()
    registry = resolve(resources)
    assert registry is not None
    unbound: list[str] = []

    discover(resources, registry.capabilities, registry.pattern_capabilities, log=unbound.append)

    assert unbound == []


class TestDoors:
    def test_name_only_doors_bind_named_sensors(self):
        state = _state()

        assert state["door_freezer_open"] is False
        assert state["door_fridge_open"] is False
        assert state["door_midroom_open"] is False
        assert state["door_open"] is False
        assert not any(f"door_{n}_open" in state for n in range(1, 5))

    @pytest.mark.parametrize("name", ["Freezer", "Fridge", "Midroom"])
    def test_each_named_door_reads_its_own_item(self, name: str):
        state = _state(_with_door(name, openState="Open"))
        key = f"door_{name.lower()}_open"

        assert {k for k, v in state.items() if k.startswith("door_") and v} == {"door_open", key}

    def test_instance_names_come_from_door_name(self):
        names = {
            _key(b): _instance_display_name(b, _key(b))
            for b in _bound(_resources())
            if b.desc.use_instance_name and b.href == "/doors/vs/0"
        }

        assert names == {
            "door_freezer_open": "Door Freezer",
            "door_fridge_open": "Door Fridge",
            "door_midroom_open": "Door Midroom",
        }

    def test_description_wins_over_name_when_both_are_present(self):
        bodies = _with_door("Midroom", description="CVRoom")
        state = _state(bodies)

        assert state["door_cvroom_open"] is False
        assert "door_midroom_open" not in state


class TestTemperatures:
    def test_name_only_items_bind_current_and_read_only_target_sensors(self):
        state = _state()

        assert state["freezer_temperature"] == -3
        assert state["fridge_temperature"] == 36
        assert state["freezer_target_temperature"] == -3
        assert state["fridge_target_temperature"] == 36
        assert "freezer_setpoint" not in state
        assert "fridge_setpoint" not in state

    def test_target_sensors_carry_the_items_unit(self):
        rep = _resources()["/temperatures/vs/0"]
        for key in ("fridge_target_temperature", "freezer_target_temperature"):
            desc = next(d for d in fridge.TEMPERATURES_FALLBACK.entities if d.key == key)
            assert isinstance(desc, SensorDesc)
            assert desc.unit_fn is not None and desc.unit_fn(rep) == "°F"

    def test_bounded_items_bind_setpoints_instead_of_read_only_targets(self):
        bodies = _bodies()
        bodies["Temperatures"][0].update(minimum=-8, maximum=5)
        bodies["Temperatures"][1].update(minimum=34, maximum=44)
        state = _state(bodies)

        assert state["freezer_setpoint"] == -3
        assert state["fridge_setpoint"] == 36
        assert "freezer_target_temperature" not in state
        assert "fridge_target_temperature" not in state

    def test_float_string_temperatures_parse_cleanly(self):
        bodies = _bodies()
        bodies["Temperatures"][1].update(current="36.0", desired="37.5")
        state = _state(bodies)

        assert state["fridge_temperature"] == 36
        assert state["fridge_target_temperature"] == 37.5


class TestWaterFilterState:
    @staticmethod
    def _desc() -> SensorDesc:
        desc = next(d for d in fridge.REFRIGERATION.entities if d.key == "water_filter_state")
        assert isinstance(desc, SensorDesc)
        return desc

    def test_filter_state_reads_raw_value(self):
        assert _state()["water_filter_state"] == "2"

    def test_dedicated_water_filter_resource_wins_when_present(self):
        resources = _resources()
        resources["/filter/waterfilter/vs/0"] = {"x.com.samsung.da.filterStatus": "normal"}
        exists = self._desc().exists_fn
        assert exists is not None

        assert not exists(resources["/refrigeration/vs/0"], resources)


class TestRefrigerationWrites:
    @pytest.mark.parametrize(
        ("key", "wire"),
        [("rapid_fridge", "rapidFridge"), ("rapid_freezing", "rapidFreezing")],
    )
    @pytest.mark.parametrize("payload", ["On", "Off"])
    def test_rapid_cooling_switches_write_the_fridge_wrapper(
        self, key: str, wire: str, payload: str
    ):
        desc = next(d for d in fridge.REFRIGERATION.entities if d.key == key)
        assert isinstance(desc, SwitchDesc) and desc.write_fn is not None

        result = desc.write_fn(payload, {})
        assert result is not None
        path, body = result

        assert path == ["refrigeration", "vs", "0"]
        assert to_write([("/refrigeration/vs/0", body)], TABLE) == {
            "Device": {"Fridge": {wire: payload}}
        }


class TestPhantomSibling:
    """RF28HMELBSR lists only device 0 in /devices, but answers GET /devices/1
    with id "1", type "", resources [], and a copy of device 0's bodies."""

    @pytest.fixture
    def bridge(self, monkeypatch):
        monkeypatch.setattr("custom_components.localthings.legacy_http_transport._STATE", {})
        monkeypatch.setattr(
            "custom_components.localthings.legacy_http_transport.http.client.HTTPSConnection",
            _FakeConnection,
        )
        monkeypatch.setattr(
            "custom_components.localthings.legacy_http_transport.client_context",
            lambda cert_pem, key_pem: object(),
        )
        bodies = _bodies()
        device0 = {
            **{k: v for k, v in bodies.items() if k not in ("Configuration", "Information")},
            "id": "0",
        }
        phantom1 = {
            **{
                k: v
                for k, v in bodies.items()
                if k not in ("Configuration", "ConfigurationLink", "Information")
            },
            "InformationLink": {"href": "/devices/1/information"},
            "id": "1",
            "type": "",
            "resources": [],
        }
        _FakeConnection.log = []
        _FakeConnection.routes = {
            "/devices": (200, {"Devices": [device0]}),
            "/devices/0": (200, {"Device": device0}),
            "/devices/0/configuration": (200, {"Configuration": bodies["Configuration"]}),
            "/devices/0/information": (200, {"Information": bodies["Information"]}),
            "/devices/1": (200, {"Device": phantom1}),
            "/devices/1/information": (200, {"Information": bodies["Information"]}),
        }
        transport = LegacyHttpTransport(
            "192.0.2.1",
            8888,
            cert_pem="CERT",
            key_pem="KEY",
            token="tok",
            family="Refrigerator",
        )
        transport.connect()
        return transport

    def test_empty_unlisted_sibling_read_is_refused_as_404(self, bridge):
        assert bridge.read(["device", "1"], timeout=10.0) == (0x84, None)
        assert ("GET", "/devices/1/information") not in [e[:2] for e in _FakeConnection.log]

    def test_empty_unlisted_sibling_write_is_refused_as_404(self, bridge):
        code, _ = bridge.write(
            ["refrigeration", "vs", "1"], {PREFIX + "rapidFridge": "On"}, timeout=8.0
        )

        assert code == 0x84
        assert not any(method == "PUT" for method, *_ in _FakeConnection.log)
