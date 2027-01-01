"""Write-handler unit tests for laundry-family capabilities."""

from custom_components.localthings.registry.capabilities import laundry
from custom_components.localthings.registry.capabilities.operational import OPERATIONAL_STATE
from custom_components.localthings.registry.entities import ButtonDesc, SelectDesc, SwitchDesc


def test_start_button_writes_run():
    btn = next(
        e for e in OPERATIONAL_STATE.entities if e.key == "start" and isinstance(e, ButtonDesc)
    )
    assert btn.write_fn is not None
    assert btn.write_fn("Run", {}) == (
        ["operational", "state", "vs", "0"],
        {"x.com.samsung.da.state": "Run"},
    )


def test_start_button_restarts_a_finished_active_cycle():
    """A dryer stuck at state=Run after Finish ignores another Run (#463)."""
    btn = next(
        e for e in OPERATIONAL_STATE.entities if e.key == "start" and isinstance(e, ButtonDesc)
    )
    rep = {
        "x.com.samsung.da.state": "Run",
        "x.com.samsung.da.progress": "Finish",
    }
    assert btn.write_fn is not None
    assert btn.follow_up_fn is not None
    assert btn.write_fn("Run", rep) == (
        ["operational", "state", "vs", "0"],
        {"x.com.samsung.da.state": "Ready"},
    )
    assert btn.follow_up_fn("Run", {**rep, "x.com.samsung.da.state": "Ready"}, {}) == (
        ["operational", "state", "vs", "0"],
        {"x.com.samsung.da.state": "Run"},
    )


def test_start_button_does_not_send_extra_run_for_an_idle_cycle():
    btn = next(
        e for e in OPERATIONAL_STATE.entities if e.key == "start" and isinstance(e, ButtonDesc)
    )
    assert btn.follow_up_fn is not None
    assert (
        btn.follow_up_fn(
            "Run",
            {"x.com.samsung.da.state": "Run", "x.com.samsung.da.progress": "Finish"},
            {},
        )
        is None
    )


def test_start_button_legacy_http_keeps_plain_run_and_waits_for_stop():
    btn = next(
        e for e in OPERATIONAL_STATE.entities if e.key == "start" and isinstance(e, ButtonDesc)
    )
    rep = {
        "x.com.samsung.da.state": "Run",
        "x.com.samsung.da.progress": "Finish",
    }
    assert btn.legacy_write_fn is not None
    assert btn.legacy_write_fn("Run", rep) == (
        ["operational", "state", "vs", "0"],
        {"x.com.samsung.da.state": "Run"},
    )
    assert btn.follow_up_required is True
    assert btn.follow_up_wait_fn is not None
    assert btn.follow_up_wait_fn({"x.com.samsung.da.state": "Run"}) is False
    assert btn.follow_up_wait_fn({"x.com.samsung.da.state": "Ready"}) is True
    assert btn.follow_up_wait_fn({}) is False


def test_pause_button_writes_pause():
    btn = next(
        e for e in OPERATIONAL_STATE.entities if e.key == "pause" and isinstance(e, ButtonDesc)
    )
    assert btn.write_fn is not None
    assert btn.write_fn("Pause", {}) == (
        ["operational", "state", "vs", "0"],
        {"x.com.samsung.da.state": "Pause"},
    )


def test_stop_button_writes_ready():
    btn = next(
        e for e in OPERATIONAL_STATE.entities if e.key == "stop" and isinstance(e, ButtonDesc)
    )
    assert btn.write_fn is not None
    assert btn.write_fn("Ready", {}) == (
        ["operational", "state", "vs", "0"],
        {"x.com.samsung.da.state": "Ready"},
    )


def test_sound_mode_write_valid():
    desc = next(
        e
        for e in laundry.SOUND_MODE.entities
        if e.key == "sound_mode" and isinstance(e, SelectDesc)
    )
    assert desc.write_fn is not None
    assert desc.write_fn("mute", {}) == (
        ["settings", "sound", "mode", "vs", "0"],
        {"mode": "mute"},
    )
    assert desc.write_fn("invalid", {}) is None


def test_led_brightness_write_valid():
    desc = next(
        e
        for e in laundry.DOOR_LED.entities
        if e.key == "led_brightness" and isinstance(e, SelectDesc)
    )
    assert desc.write_fn is not None
    assert desc.write_fn("Low", {}) == (
        ["doorled", "light", "vs", "0"],
        {"setBrightness": "Low"},
    )
    assert desc.write_fn("Medium", {}) is None


def test_led_night_light_write_valid():
    desc = next(
        e
        for e in laundry.DOOR_LED.entities
        if e.key == "led_night_light" and isinstance(e, SwitchDesc)
    )
    assert desc.write_fn is not None
    assert desc.write_fn("On", {}) == (
        ["doorled", "light", "vs", "0"],
        {"setNightLight": "On"},
    )
    assert desc.write_fn("Off", {}) == (
        ["doorled", "light", "vs", "0"],
        {"setNightLight": "Off"},
    )
    assert desc.write_fn("invalid", {}) is None
