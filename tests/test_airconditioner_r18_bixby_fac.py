"""R18_BIXBY_FAC_TIME_23K floor-standing AC (#839): the
always-on display and the speaker's Bluetooth pairing."""

import datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities import airconditioner
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

DEVICE_TYPES = ("oic.wk.d", "oic.d.airconditioner")


def _bound():
    resources = _load_device("airconditioner_r18_bixby_fac_time_23k")
    reg = resolve(resources, device_types=DEVICE_TYPES)
    assert reg is not None and reg.name == "airconditioner"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    return bound, resources, unbound


def _desc(cap, key):
    return next(e for e in cap.entities if e.key == key)


def _write(cap, key, payload):
    write = _desc(cap, key).write_fn
    assert write is not None
    return write(payload, {}, cap.href)


def test_no_unbound_hrefs():
    _, _, unbound = _bound()
    assert unbound == []


def test_reads_from_the_fixture():
    bound, resources, _ = _bound()
    state = flatten(bound, resources)
    assert state["always_on_display"] is False
    assert state["always_on_display_mode"] == "Always"
    assert state["always_on_display_start"] == datetime.time(21, 0)
    assert state["always_on_display_end"] == datetime.time(14, 0)
    assert state["bluetooth_speaker"] is False
    # Writes to both do nothing on the unit, so neither is offered (#839).
    assert not {"speaker_volume", "bluetooth_discoverable"} & state.keys()


def test_always_on_display_writes():
    cap = airconditioner.ALWAYS_ON_DISPLAY
    path = ["option", "alwaysdisplay", "vs", "0"]
    assert _write(cap, "always_on_display", "On") == (path, {"status": "On"})
    assert _write(cap, "always_on_display_mode", "Scheduled") == (path, {"mode": "Scheduled"})
    assert _write(cap, "always_on_display_start", datetime.time(7, 5)) == (
        path,
        {"startTime": "0705"},
    )
    assert _write(cap, "always_on_display_end", datetime.time(23, 30)) == (
        path,
        {"endTime": "2330"},
    )


@pytest.mark.parametrize("key", ["always_on_display_start", "always_on_display_end"])
def test_display_schedule_is_kept_in_utc(key):
    """10:00 to 21:00 written as is showed as 19:00 to 06:00 in Korea (#839)."""
    desc = _desc(airconditioner.ALWAYS_ON_DISPLAY, key)
    now = datetime.datetime(2026, 11, 16, 8, 0, tzinfo=ZoneInfo("Asia/Seoul"))
    for local, stored in (((10, 0), (1, 0)), ((6, 30), (21, 30))):
        assert desc.payload_fn(datetime.time(*local), now) == datetime.time(*stored)
        assert desc.native_value_fn(datetime.time(*stored), now) == datetime.time(*local)
    assert desc.native_value_fn(None, now) is None


@pytest.mark.parametrize("raw", ["", None, "25", "2460", "ab00"])
def test_unreadable_display_times_are_unknown(raw):
    desc = _desc(airconditioner.ALWAYS_ON_DISPLAY, "always_on_display_start")
    assert desc.value_fn(raw) is None


def test_bluetooth_reads():
    cap = airconditioner.BLUETOOTH_SPEAKER
    assert _desc(cap, "bluetooth_speaker").value_fn("Connected") is True
