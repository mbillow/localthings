"""Issue #1089: an HW-Q950A serves no mediaPlayback resource in either layout."""

from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

DEVICE_TYPES = ("oic.wk.d", "oic.d.networkaudio")

# The media surfaces from the HW-Q950A's diagnostics, trimmed to rt and state.
_Q950A = {
    "/sec/networkaudio/switch/binary": {"rt": ["oic.r.switch.binary"], "value": True},
    "/sec/networkaudio/audio": {"rt": ["oic.r.audio"], "mute": False, "volume": 8},
    "/sec/networkaudio/mode": {
        "rt": ["oic.r.mode"],
        "supportedModes": ["optical", "hdmi1", "bt", "hdmi2", "wifiidle"],
        "mode": "",
    },
    "/sec/networkaudio/soundmode": {
        "rt": ["x.com.samsung.networkaudio.soundmode"],
        "x.com.samsung.networkaudio.soundmode": "game",
        "x.com.samsung.networkaudio.supportedSoundmode": [
            "standard",
            "surround",
            "game",
            "adaptive sound",
        ],
    },
    "/sec/networkaudio/playback": {
        "rt": ["x.com.samsung.networkaudio.playback"],
        "x.com.samsung.networkaudio.status": "PLAYING",
    },
    "/capability/mediaTrackControl/main/0": {
        "rt": ["x.com.st.mediatrackcontrol"],
        "supportedModes": ["next", "previous"],
    },
    "/capability/mediaPlaybackShuffle/main/0": {
        "rt": ["x.com.st.mediashuffle"],
        "mode": "disabled",
        "supportedModes": ["enabled", "disabled"],
    },
}


def _media_players(resources):
    registry = resolve(resources, device_types=DEVICE_TYPES)
    assert registry is not None and registry.name == "soundbar"
    unbound: list[str] = []
    bound = discover(
        resources, registry.capabilities, registry.pattern_capabilities, log=unbound.append
    )
    assert unbound == []
    return [b for b in bound if b.desc.key == "media_player"]


def test_the_media_player_anchors_on_the_power_switch():
    (player,) = _media_players(_Q950A)
    assert player.href == "/sec/networkaudio/switch/binary"
    desc = player.desc
    assert desc.write_fn(("volume", 12), {}) == (
        ["sec", "networkaudio", "audio"],
        {"volume": 12},
    )
    assert desc.write_fn(("source", "hdmi1"), {}, resources=_Q950A) == (
        ["sec", "networkaudio", "mode"],
        {"mode": "hdmi1"},
    )
    commands = desc.supported_commands_fn(_Q950A)
    assert "playback" not in commands
    assert {"power_off", "volume", "mute", "source", "sound_mode"} <= commands


def test_a_bar_with_a_playback_resource_keeps_its_own_media_player():
    resources = _load_device("soundbar_s61b")
    (player,) = _media_players(resources)
    assert player.href != "/sec/networkaudio/switch/binary"
    assert player.desc.supported_commands_fn is None
