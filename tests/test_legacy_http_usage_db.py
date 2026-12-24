"""8888 energy, from the usage log a dishwasher's or washer's record names
(#1085, #1249).

`EnergyConsumption` carries no reading, only `saveLocation`. The bridge
serves that file as base64 text: a SQLite database whose `power_usage_table`
holds a lifetime counter in tenths of a kWh, one row per hour of use.
"""

from __future__ import annotations

import base64
import sqlite3

import pytest

from custom_components.localthings import legacy_http, legacy_http_transport
from custom_components.localthings.legacy_http import usage_db_cumulative_wh
from custom_components.localthings.legacy_http_transport import LegacyHttpTransport
from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.batch import parse_device0_batch
from custom_components.localthings.registry.by_type import washer
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.registry import CAPABILITIES
from tests.test_legacy_http_transport import _FakeConnection

ENERGY = "/energy/consumption/vs/0"
# What the DW60M9970SS's record carries around it (#1085), trimmed.
CAPTURE = {
    "type": "Dishwasher",
    "Information": {"description": "TP6X_DISHWASHER", "deviceSubType": "Dishwasher"},
    "Operation": {"power": "On", "state": "Ready"},
    "Configuration": {"remoteControlEnabled": True},
    "EnergyConsumption": {"saveLocation": "/files/usage.db"},
}


def _usage_log(rows) -> str:
    """A usage log as the bridge serves it: the file's bytes, base64."""
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE power_usage_table (date NUMERIC(12) PRIMARY KEY,"
        " power_usage NUMERIC(14), running_time NUMERIC(14))"
    )
    db.executemany("INSERT INTO power_usage_table VALUES (?, ?, 0)", rows)
    db.commit()
    raw = db.serialize()
    db.close()
    return base64.b64encode(raw).decode()


# The last three hours of the capture's own log, in the order the file keeps them.
LOG = _usage_log([(2026121613, 20431), (2026121614, 20444), (2026121522, 20420)])


class TestDecoder:
    def test_the_largest_reading_is_the_reading(self):
        """2044.4 kWh, whatever order the file keeps the rows in."""
        assert usage_db_cumulative_wh(LOG) == 2_044_400

    def test_a_wrong_clock_does_not_pick_a_stale_row(self):
        """An appliance kept off the internet can date a row years ahead; the
        lifetime counter, not the date, says which reading is current."""
        log = _usage_log([(2026121614, 20444), (2030010100, 20300)])

        assert usage_db_cumulative_wh(log) == 2_044_400

    def test_the_log_is_opened_in_defensive_mode_before_it_is_loaded(self, monkeypatch):
        """The file comes over TLS nothing verifies: SQLite's own guidance for
        an untrusted database is defensive mode, set before the bytes load."""
        calls: list[str] = []

        class Spy(sqlite3.Connection):
            def setconfig(self, op, enable=True, /):
                if op == sqlite3.SQLITE_DBCONFIG_DEFENSIVE and enable:
                    calls.append("defensive")
                return super().setconfig(op, enable)

            def deserialize(self, data, /, *, name="main"):
                calls.append("deserialize")
                return super().deserialize(data, name=name)

        connect = sqlite3.connect
        monkeypatch.setattr(
            legacy_http.sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Spy, **kw)
        )

        assert usage_db_cumulative_wh(LOG) == 2_044_400
        assert calls == ["defensive", "deserialize"]

    def test_a_log_over_the_cap_is_no_reading(self):
        """~50 kB is a year of hours; a megabyte is not a usage log."""
        db = sqlite3.connect(":memory:")
        db.execute(
            "CREATE TABLE power_usage_table (date NUMERIC(12) PRIMARY KEY,"
            " power_usage NUMERIC(14), running_time NUMERIC(14))"
        )
        db.execute("INSERT INTO power_usage_table VALUES (2026121614, 20444, 0)")
        db.execute("CREATE TABLE padding (x BLOB)")
        db.execute("INSERT INTO padding VALUES (zeroblob(1100000))")
        db.commit()
        raw = db.serialize()
        db.close()
        assert len(raw) > legacy_http._USAGE_LOG_MAX_BYTES

        assert usage_db_cumulative_wh(base64.b64encode(raw).decode()) is None

    def test_text_over_the_cap_is_refused_before_decoding(self):
        assert usage_db_cumulative_wh("A" * (legacy_http.USAGE_LOG_MAX_TEXT + 4)) is None

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            {"saveLocation": "/files/usage.db"},
            "not base64 at all!",
            base64.b64encode(b"SQLite format 2\x00 but no").decode(),
            _usage_log([]),
            _usage_log([(2026121614, 0)]),
        ],
    )
    def test_anything_else_is_no_reading(self, payload):
        """An unreadable log, an empty one or a counter at 0 gives no entity
        rather than a value a total_increasing sensor would book as a reset."""
        assert usage_db_cumulative_wh(payload) is None

    def test_a_log_without_the_table_is_no_reading(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE other (x)")
        db.commit()
        payload = base64.b64encode(db.serialize()).decode()
        db.close()

        assert usage_db_cumulative_wh(payload) is None

    @pytest.mark.parametrize(
        "view",
        [
            "SELECT 2026121614 AS date, 20444 AS power_usage, 0 AS running_time",
            # Never ends: defensive mode doesn't bound CPU.
            "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n)"
            " SELECT x AS date, x AS power_usage, 0 AS running_time FROM n",
        ],
    )
    def test_a_view_in_place_of_the_table_is_no_reading(self, view):
        db = sqlite3.connect(":memory:")
        db.execute(f"CREATE VIEW power_usage_table AS {view}")
        db.commit()
        payload = base64.b64encode(db.serialize()).decode()
        db.close()

        assert usage_db_cumulative_wh(payload) is None

    def test_a_query_over_its_step_budget_is_no_reading(self, monkeypatch):
        monkeypatch.setattr(legacy_http, "_USAGE_QUERY_STEPS", 1)

        assert usage_db_cumulative_wh(LOG) is None


def _routes(record: dict, log: object = LOG) -> dict:
    routes = {
        "/devices/0": (200, {"Device": record}),
        "/devices/0/information": (200, {"Information": CAPTURE["Information"]}),
        "/devices/0/configuration": (200, {"Configuration": CAPTURE["Configuration"]}),
    }
    if log is not None:
        routes["/files/usage.db"] = (200, log)
    return routes


def _record(device_type: str = "Dishwasher") -> dict:
    record = {k: v for k, v in CAPTURE.items() if k not in ("Information", "Configuration")}
    return {**record, "type": device_type}


@pytest.fixture
def dishwasher(monkeypatch):
    monkeypatch.setattr(legacy_http_transport, "_STATE", {})
    monkeypatch.setattr(legacy_http_transport.http.client, "HTTPSConnection", _FakeConnection)
    monkeypatch.setattr(legacy_http_transport, "client_context", lambda cert_pem, key_pem: object())
    _FakeConnection.log = []
    _FakeConnection.routes = _routes(_record())
    device = LegacyHttpTransport(
        "10.0.0.8", 8888, cert_pem="CERT", key_pem="KEY", token="tok", family="TP6X_DISHWASHER"
    )
    device.connect()
    return device


def _sweep(device) -> dict[str, dict]:
    code, body = device.read(["device", "0"], timeout=10.0)
    assert code == 0x45
    return parse_device0_batch(body)


def _usage_reads() -> int:
    return sum(1 for _, path, _, _ in _FakeConnection.log if path == "/files/usage.db")


class TestTheSweep:
    def test_the_log_becomes_the_energy_meter(self, dishwasher):
        """ENERGY_METER's own href and field, so the dishwasher gets the
        same `energy_kwh` entity, in kWh, as any CoAP appliance."""
        resources = _sweep(dishwasher)
        state = flatten(discover(resources, CAPABILITIES), resources)

        assert resources[ENERGY] == {"x.com.samsung.da.cumulativePower": 2_044_400}
        assert state["energy_kwh"] == 2044.4

    def test_the_log_is_read_at_most_every_ten_minutes(self, dishwasher, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(legacy_http_transport.time, "monotonic", lambda: clock[0])

        _sweep(dishwasher)
        clock[0] += 599
        resources = _sweep(dishwasher)

        assert _usage_reads() == 1
        assert ENERGY in resources

        clock[0] += 1
        _sweep(dishwasher)
        assert _usage_reads() == 2

    def test_a_failed_read_keeps_the_last_reading(self, dishwasher, monkeypatch):
        """A slow or refused file must not make the meter blink unavailable."""
        clock = [1000.0]
        monkeypatch.setattr(legacy_http_transport.time, "monotonic", lambda: clock[0])
        _sweep(dishwasher)

        _FakeConnection.routes["/files/usage.db"] = (500, None)
        clock[0] += 600
        resources = _sweep(dishwasher)

        assert _usage_reads() == 2
        assert resources[ENERGY] == {"x.com.samsung.da.cumulativePower": 2_044_400}

    def test_a_401_on_the_log_is_no_reading_not_reauth(self, dishwasher, monkeypatch):
        """The record reads in the same sweep have just used the token, so a
        401 on the log alone must not send the entry into reauthentication."""
        clock = [1000.0]
        monkeypatch.setattr(legacy_http_transport.time, "monotonic", lambda: clock[0])
        _sweep(dishwasher)

        _FakeConnection.routes["/files/usage.db"] = (401, None)
        clock[0] += 600
        resources = _sweep(dishwasher)

        assert _usage_reads() == 2
        assert resources[ENERGY] == {"x.com.samsung.da.cumulativePower": 2_044_400}

    def test_a_single_read_of_the_meter_answers_from_the_last_sweep(self, dishwasher):
        """The bridge has no endpoint for it, so a sub-poll can't ask the appliance."""
        _sweep(dishwasher)

        code, rep = dishwasher.read(["energy", "consumption", "vs", "0"], timeout=10.0)

        assert (code, rep) == (0x45, {"x.com.samsung.da.cumulativePower": 2_044_400})
        assert _usage_reads() == 1

    def test_an_unreadable_log_gives_no_meter(self, dishwasher):
        _FakeConnection.routes["/files/usage.db"] = (200, "garbage")

        assert ENERGY not in _sweep(dishwasher)

    def test_a_body_over_the_cap_is_refused_before_it_is_parsed(self, dishwasher, monkeypatch):
        monkeypatch.setattr(legacy_http_transport, "USAGE_LOG_MAX_TEXT", 64)

        assert ENERGY not in _sweep(dishwasher)
        assert _usage_reads() == 1

    def test_a_washer_reads_its_log_too(self, dishwasher):
        """#1249: a TP6X_WW6500 names the same file."""
        _FakeConnection.routes = _routes(_record("Washer"))

        resources = _sweep(dishwasher)
        state = flatten(discover(resources, washer.REGISTRY.capabilities), resources)

        assert state["energy_kwh"] == 2044.4
        assert "EnergyConsumption" not in dishwasher.diagnostics()["unmapped_resources"]

    @pytest.mark.parametrize("device_type", ["Dryer", "Refrigerator"])
    def test_an_unmeasured_type_never_reads_its_log(self, dishwasher, device_type):
        """Another type's log may count in another unit, and a wrong scale in
        a lifetime total is never corrected."""
        _FakeConnection.routes = _routes(_record(device_type))

        assert ENERGY not in _sweep(dishwasher)
        assert _usage_reads() == 0
