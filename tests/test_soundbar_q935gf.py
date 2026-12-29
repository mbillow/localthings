"""HW-Q935GF soundbar (#853): a 2025 bar that serves auto power down, the TV
remote setting and the player info under /sec/networkaudio/av/."""

from typing import Any

import pytest

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import SelectDesc
from tests.conftest import _load_device

DEVICE_TYPES = ("oic.wk.d", "oic.d.networkaudio")


def _bound():
    resources = _load_device("soundbar_q935gf")
    reg = resolve(resources, device_types=DEVICE_TYPES)
    assert reg is not None and reg.name == "soundbar"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    return bound, resources, unbound


def test_no_unbound_hrefs():
    _, _, unbound = _bound()
    assert unbound == []


def test_av_settings_read_back():
    bound, resources, _ = _bound()
    state = flatten(bound, resources)
    assert state["auto_power_down"] is True
    assert state["tv_remote"] == "TV_REMOTE_OFF"
    assert state["audio_codec"] == "WIFI"
    assert state["ip_control"] is True


def test_tv_remote_writes_the_raw_code_to_its_own_href():
    bound, _, _ = _bound()
    (tv_remote,) = [b for b in bound if b.desc.key == "tv_remote"]
    desc = tv_remote.desc
    assert isinstance(desc, SelectDesc) and desc.write_fn is not None
    assert desc.write_fn("TV_REMOTE_SAMSUNG", {}, tv_remote.href) == (
        ["sec", "networkaudio", "av", "tvremote"],
        {"currentRemote": "TV_REMOTE_SAMSUNG"},
    )


def test_tv_remote_hidden_when_the_current_value_is_not_advertised():
    bound, resources, _ = _bound()
    (tv_remote,) = [b for b in bound if b.desc.key == "tv_remote"]
    exists = tv_remote.desc.exists_fn
    assert exists is not None
    assert exists(resources[tv_remote.href], resources)
    assert not exists({"currentRemote": "TV_REMOTE_OFF", "supportedRemote": []}, resources)


def test_private_rear_sound_reads_and_writes_personal_listening():
    """Issue #1262: personalListening is Private Rear Sound, 0 off and 1 on."""
    bound, resources, _ = _bound()
    assert flatten(bound, resources)["private_rear_sound"] is False
    (private,) = [b for b in bound if b.desc.key == "private_rear_sound"]
    write = private.desc.write_fn
    assert write is not None
    field = "x.com.samsung.networkaudio.personalListening"
    path = ["sec", "networkaudio", "surroundspeaker"]
    assert write("On", {}, private.href) == (path, {field: 1})
    assert write("Off", {}, private.href) == (path, {field: 0})


@pytest.mark.parametrize(
    ("key", "name"),
    [
        ("night_mode", "nightmode"),
        ("voice_amplifier", "voiceamplifier"),
        ("bass_boost", "bassboost"),
        ("virtual_sound", "virtual"),
        ("moderate_bass", "moderatebass"),
    ],
)
def test_advanced_audio_switch_reads_and_writes(key, name):
    """The dump has them all off, so turn each on to read it."""
    bound, resources, _ = _bound()
    href = "/sec/networkaudio/advancedaudio"
    field = f"x.com.samsung.networkaudio.{name}"
    assert flatten(bound, resources)[key] is False
    resources[href] = {**resources[href], field: 1}
    assert flatten(bound, resources)[key] is True
    (switch,) = [b for b in bound if b.desc.key == key]
    desc: Any = switch.desc
    write = desc.write_fn
    path = ["sec", "networkaudio", "advancedaudio"]
    assert write("On", {}, switch.href) == (path, {field: 1})
    assert write("Off", {}, switch.href) == (path, {field: 0})

    exists = desc.exists_fn
    assert not exists({}, resources)
    assert not exists({field: -1}, resources)


def test_sound_grouping_reads_and_writes_party_mode():
    """Issue #1166: partyMode is Sound Grouping, 0 off and 1 on."""
    bound, resources, _ = _bound()
    assert flatten(bound, resources)["sound_grouping"] is False
    (grouping,) = [b for b in bound if b.desc.key == "sound_grouping"]
    write = grouping.desc.write_fn
    assert write is not None
    assert write("On", {}, grouping.href) == (
        ["sec", "networkaudio", "surroundspeaker"],
        {"x.com.samsung.networkaudio.partyMode": 1},
    )
    assert write("Off", {}, grouping.href)[1] == {"x.com.samsung.networkaudio.partyMode": 0}
