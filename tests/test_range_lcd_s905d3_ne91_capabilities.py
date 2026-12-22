"""Samsung NSI6DG9900SR: an induction range on the LCD_S905D3_RANGE_NE91_US_24K board."""

import json

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import NumberDesc, SelectDesc
from tests.conftest import FIXTURES, _load_device

NAME = "range_lcd_s905d3_ne91"

# Reported by this board and bound with no entity.
_COVERED = {
    "/camera/streaming/vs/0",
    "/cooktop/control/vs/0",
    "/settings/sound/output/vs/0",
    "/settings/sound/voice/vs/0",
    "/webrtc/vs/0",
}


def _discovered():
    resources = _load_device(NAME)
    dump = json.loads((FIXTURES / f"{NAME}_device.json").read_text())
    identity = dump["identity"]
    device_types = tuple(identity["device_types"])
    assert device_types == tuple(identity["resources"]["/oic/d"]["rt"])
    reg = resolve(resources, device_types=device_types)
    assert reg is not None
    assert reg.name == "range"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    return resources, bound, unbound


def test_every_resource_is_covered():
    resources, bound, unbound = _discovered()
    assert len(resources) == 30
    assert set(resources) >= _COVERED
    assert unbound == []
    assert not any(b.href in _COVERED for b in bound)


def test_range_readings():
    resources, bound, _ = _discovered()
    state = flatten(bound, resources)
    assert state["oven_mode"] == "NoOperation"
    assert state["machine_state"] == "idle"
    assert state["door_open"] is False
    assert state["energy_saving"] is True
    assert state["ambient_light_color"] == "Natural"
    assert state["cooktop_state"] == "ready"
    for burner in range(4):
        assert state[f"burner_{burner}_power_level"] == "0"
        assert state[f"burner_{burner}_pan_detected"] is True
    assert "burner_4_power_level" not in state
    # No Sound_ token in /mode/vs/0's options, so no oven Sound switch.
    assert "sound" not in state
    assert state["sound_mode"] == "mute"
    assert state["sound_tone"] == "5"
    assert state["sound_volume"] == 0


def test_sound_writes_follow_what_the_range_reports():
    """All three writes were accepted and held on the appliance."""
    resources, bound, _ = _discovered()
    mode = next(b.desc for b in bound if b.desc.key == "sound_mode")
    assert isinstance(mode, SelectDesc)
    rep = resources["/settings/sound/mode/vs/0"]
    assert mode.write_fn("tone", rep) == (
        ["settings", "sound", "mode", "vs", "0"],
        {"mode": "tone"},
    )
    assert mode.write_fn("buzzer", rep) is None

    tone = next(b.desc for b in bound if b.desc.key == "sound_tone")
    assert isinstance(tone, SelectDesc)
    rep = resources["/settings/sound/tone/vs/0"]
    assert tone.write_fn("6", rep) == (["settings", "sound", "tone", "vs", "0"], {"tone": "6"})
    assert tone.write_fn("12", rep) is None

    volume = next(b.desc for b in bound if b.desc.key == "sound_volume")
    assert isinstance(volume, NumberDesc)
    rep = resources["/settings/sound/volume/vs/0"]
    assert volume.native_min_fn and volume.native_max_fn and volume.step_fn
    assert (volume.native_min_fn(rep), volume.native_max_fn(rep), volume.step_fn(rep)) == (0, 15, 1)
    assert volume.write_fn(3, rep) == (["settings", "sound", "volume", "vs", "0"], {"level": "3"})


def test_the_lock_is_read_only():
    """Locking is done at the panel: no lock write was answered, so the
    cooktop switch stays off this board and the child lock sensor reads it."""
    resources, bound, _ = _discovered()
    state = flatten(bound, resources)
    assert "cooktop_child_lock" not in state
    assert state["child_lock"] is True  # unlocked, as a lock sensor reads it

    other = _load_device("range_ni9100dw")
    reg = resolve(other, device_types=("oic.wk.d", "oic.d.range"))
    assert reg is not None
    kept = flatten(discover(other, reg.capabilities, reg.pattern_capabilities), other)
    assert "cooktop_child_lock" in kept
