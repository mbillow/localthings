"""A washer's AI Energy Mode, set through a DRLC event (#946)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from homeassistant.core import HomeAssistant

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities import washer
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device
from tests.test_subdevice_discovery import _coordinator, _discover

COURSE = "/course/vs/0"
DRLC = "/drlc/vs/0"
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
# Reports SavingMode and /drlc/vs/0, and no /energy/ailevel/vs/0.
FIXTURE = "washer_ww5000c_cloud"


def _with(resources, saving: str, drlc: dict | None = None) -> dict:
    course = dict(resources[COURSE])
    course["x.com.samsung.da.options"] = [
        o for o in course["x.com.samsung.da.options"] if not o.startswith("SavingMode_")
    ] + [f"SavingMode_{saving}"]
    out = {**resources, COURSE: course}
    if drlc is not None:
        out[DRLC] = {**resources[DRLC], **drlc}
    return out


def _state(resources):
    reg = resolve(resources)
    assert reg is not None and reg.name == "washer"
    return flatten(discover(resources, reg.capabilities, reg.pattern_capabilities), resources)


def test_the_switch_reads_the_course_saving_mode_token():
    resources = _load_device(FIXTURE)
    assert _state(resources)["ai_energy_mode"] is False
    assert _state(_with(resources, "On"))["ai_energy_mode"] is True


def test_real_saving_is_its_own_sensor():
    resources = _load_device(FIXTURE)
    assert _state(resources)["energy_saving_active"] is False
    on = {**resources, DRLC: {**resources[DRLC], "x.com.samsung.da.realSaving": "On"}}
    assert _state(on)["energy_saving_active"] is True


def test_a_board_with_an_ai_level_resource_keeps_only_that_control():
    """/energy/ailevel/vs/0's switch is confirmed on washers (#40); the DRLC
    one would be a second, unconfirmed control for the same thing."""
    resources = _load_device("washer")
    assert "/energy/ailevel/vs/0" in resources
    state = _state(_with(resources, "On"))
    assert "ai_energy_mode" not in state
    assert "ai_energy_level" in state
    lapsing = {
        "x.com.samsung.da.start": "2026-11-29T00:00:00Z",
        "x.com.samsung.da.durationminutes": "1440",
    }
    assert not washer.ai_energy_renewal_due(_with(resources, "On", lapsing), NOW)


def test_the_switch_writes_without_smart_control():
    """#946: the DRLC write held with Smart Control off."""
    assert washer.AI_ENERGY_MODE.needs_remote_control is False


def test_turning_on_writes_a_day_long_event_started_an_hour_ago():
    assert washer._drlc_body(True, NOW) == {
        "x.com.samsung.da.drlcLevel": "2",
        "x.com.samsung.da.durationminutes": "1440",
        "x.com.samsung.da.start": "2026-11-30T11:00:00Z",
        "x.com.samsung.da.override": "Off",
    }
    segs, body = washer._ai_energy_write("Off", {})
    assert segs == ["drlc", "vs", "0"]
    assert body == {
        "x.com.samsung.da.drlcLevel": "0",
        "x.com.samsung.da.durationminutes": "0",
        "x.com.samsung.da.start": "0000-00-00T00:00:00Z",
        "x.com.samsung.da.override": "Off",
    }
    assert washer._ai_energy_write("maybe", {}) is None


def test_renewal_is_due_only_while_on_and_within_twelve_hours_of_the_end():
    resources = _load_device(FIXTURE)

    def event(hours_ago: float) -> dict:
        return {
            "x.com.samsung.da.start": (NOW - timedelta(hours=hours_ago)).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "x.com.samsung.da.durationminutes": "1440",
        }

    assert not washer.ai_energy_renewal_due(_with(resources, "On", event(1)), NOW)
    assert washer.ai_energy_renewal_due(_with(resources, "On", event(13)), NOW)
    assert not washer.ai_energy_renewal_due(_with(resources, "Off", event(13)), NOW)
    # The fixture's inactive event: no readable start, nothing to renew.
    assert not washer.ai_energy_renewal_due(_with(resources, "On"), NOW)


async def test_the_coordinator_renews_a_lapsing_event_once(hass: HomeAssistant, monkeypatch):
    coordinator = _coordinator(hass)
    await _discover(coordinator, FIXTURE)
    start = (datetime.now(UTC) - timedelta(hours=13)).strftime("%Y-%m-%dT%H:%M:%SZ")
    resources = _with(
        coordinator.canonical_resources(washer_main(coordinator)),
        "On",
        {"x.com.samsung.da.start": start, "x.com.samsung.da.durationminutes": "1440"},
    )
    for href in (COURSE, DRLC):
        coordinator._observe.apply(href, resources[href], source="poll")

    sent: list = []

    async def _record(bound, payload, **_kwargs):
        sent.append((bound.desc.key, payload))

    monkeypatch.setattr(coordinator, "async_send_command", _record)
    coordinator._maybe_renew_ai_energy()
    coordinator._maybe_renew_ai_energy()
    await hass.async_block_till_done()

    assert sent == [("ai_energy_mode", "On")]


def washer_main(coordinator):
    return next(b for b in coordinator.bound if b.desc.key == "ai_energy_mode").subdevice
