"""Samsung soundbar capabilities (oic.d.networkaudio), captured on an HW-S61B.

Polled per href (registry/flat.py). The writes were watched take effect on
an HW-S61B: bass, treble, audio sync, the EQ preset and bands, the centre,
side and rear levels, the on/off switches, the audio prompt language and
Bluetooth pairing. That unit hides the woofer level, bass boost and the
wide and top levels, so those are untested; they send the same writes as
their checked neighbours.
"""

import dataclasses
import functools
from collections.abc import Callable

from ..capability import Capability
from ..entities import (
    BinarySensorDesc,
    ButtonDesc,
    MediaModeSurface,
    MediaPlayerDesc,
    NumberDesc,
    SelectDesc,
    SensorDesc,
    SwitchDesc,
)
from . import av

HREF_SWITCH = "/sec/networkaudio/switch/binary"
HREF_AUDIO = "/sec/networkaudio/audio"
HREF_MODE = "/sec/networkaudio/mode"
HREF_SOUNDMODE = "/sec/networkaudio/soundmode"
HREF_PLAYBACK_STATUS = "/sec/networkaudio/playback"


def _write(field: str, encode=lambda p: p):
    """Write `field` on the entity's own href, `encode` turning Home
    Assistant's value into the wire's. No href, no write."""
    return lambda p, rep, href=None: (
        ([s for s in href.strip("/").split("/") if s], {field: encode(p)}) if href else None
    )


def _supported(rep: dict, resources: dict) -> bool:
    """HW-Q800A omits the flag; an explicit unsupported value still wins."""
    return rep.get("x.com.samsung.networkaudio.isSupported", 1) == 1


def _network_info(rep: dict) -> dict:
    return rep.get("x.com.samsung.networkaudio.networkInfo") or {}


def _number(p) -> int:
    return round(float(p))


def _is_on(p) -> bool:
    return p == "On"


def _int_on(p) -> int:
    return 1 if p == "On" else 0


_APD_FIELD = "x.com.samsung.networkaudio.autoPowerDown"
HREF_AV_AUTO_POWER_DOWN = "/sec/networkaudio/av/autoPowerDown"


def _has_av_auto_power_down(resources: dict) -> bool:
    return type((resources.get(HREF_AV_AUTO_POWER_DOWN) or {}).get(_APD_FIELD)) is bool


def _on_off(p) -> str:
    return "on" if p == "On" else "off"


# Controlled through the media player, so no standalone entities; bound for
# coverage and poll tier.
MEDIA_SURFACE_COVERAGE: list[Capability] = [
    Capability(href=HREF_SWITCH, rt_filter="oic.r.switch.binary", poll_tier="hot"),
    Capability(href=HREF_AUDIO, rt_filter="oic.r.audio", poll_tier="hot"),
    Capability(href=HREF_MODE, rt_filter="oic.r.mode", poll_tier="warm"),
    Capability(
        href=HREF_SOUNDMODE,
        rt_filter="x.com.samsung.networkaudio.soundmode",
        poll_tier="warm",
    ),
    Capability(
        href=HREF_PLAYBACK_STATUS,
        rt_filter="x.com.samsung.networkaudio.playback",
        poll_tier="hot",
    ),
]


HREF_AV_SOUNDSETTING = "/sec/networkaudio/av/soundsetting"


def _is_off_or_on(value) -> bool:
    """0 or 1. A bar reports -2 for a setting it doesn't have (#1380)."""
    return type(value) is int and value in (0, 1)


def _has_rear_setting(field: str) -> Callable[[dict, dict], bool]:
    """Also -2 on a bar that lists a "Rear" placement: an HW-Q990H reports it
    while its rears are set to Front, and 0 or 1 once they're back (#1380)."""

    def exists(rep: dict, resources: dict) -> bool:
        value = rep.get(field)
        placements = rep.get("x.com.samsung.networkaudio.rearPositionList")
        return _is_off_or_on(value) or (
            value == -2 and isinstance(placements, list) and "Rear" in placements
        )

    return exists


def _has_av_setting(resources: dict, field: str) -> bool:
    return _is_off_or_on((resources.get(HREF_AV_SOUNDSETTING) or {}).get(field))


def _legacy_av_setting(rep: dict, resources: dict, legacy_field: str, field: str) -> bool:
    """The older per-setting resource owns a setting only when the combined
    resource has no valid field for it. Both forms need a populated rep: a
    flat bar never serves a stub, and one that misses the combined resource
    on its first read keeps the older binding until the next start, as any
    short read does (registration.py)."""
    return not _has_av_setting(resources, field) and legacy_field in rep


def _has_rear_position(rep: dict, resources: dict) -> bool:
    current = rep.get("x.com.samsung.networkaudio.currentRearPosition")
    choices = rep.get("x.com.samsung.networkaudio.rearPositionList")
    return (
        isinstance(current, str)
        and current.lower() != "none"
        and isinstance(choices, list)
        and current in choices
    )


# ------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------

# Ranges from the SmartThings lifestyleaudio plugin; the woofer's -12..+6
# matches the unit's own option list.

TONE = Capability(
    href="/sec/networkaudio/tone",
    # Warm so changes made in the app show up.
    poll_tier="warm",
    entities=(
        NumberDesc(
            key="bass",
            field="x.com.samsung.networkaudio.bass",
            native_min=-6,
            native_max=6,
            step=1,
            entity_category="config",
            write_fn=_write("x.com.samsung.networkaudio.bass", _number),
        ),
        NumberDesc(
            key="treble",
            field="x.com.samsung.networkaudio.treble",
            native_min=-6,
            native_max=6,
            step=1,
            entity_category="config",
            write_fn=_write("x.com.samsung.networkaudio.treble", _number),
        ),
    ),
)

WOOFER = Capability(
    href="/sec/networkaudio/woofer",
    poll_tier="warm",
    entities=(
        NumberDesc(
            key="woofer_level",
            field="x.com.samsung.networkaudio.woofer",
            # Only with a paired sub, as the plugin gates its woofer page.
            # Standby drops the sub's connection, so a restart then would
            # leave the entity out for good without dynamic presence (#775).
            exists_fn=lambda rep, resources: (
                rep.get("x.com.samsung.networkaudio.connection") == "on"
            ),
            dynamic_presence=True,
            native_min=-12,
            native_max=6,
            step=1,
            entity_category="config",
            write_fn=_write("x.com.samsung.networkaudio.woofer", _number),
        ),
        BinarySensorDesc(
            key="woofer_connection",
            field="x.com.samsung.networkaudio.connection",
            value_fn=lambda v: v == "on",
            entity_category="diagnostic",
        ),
    ),
)

AUDIO_SYNC = Capability(
    href="/sec/networkaudio/audiosync",
    poll_tier="warm",
    entities=(
        NumberDesc(
            key="audio_sync",
            field="x.com.samsung.networkaudio.audiosync",
            unit="ms",
            native_min=0,
            native_max=300,
            step=1,
            entity_category="config",
            exists_fn=_supported,
            write_fn=_write("x.com.samsung.networkaudio.audiosync", _number),
        ),
    ),
)


def _eq_band_rep(band: int):
    def _rep(rep: dict):
        bands = rep.get("x.com.samsung.networkaudio.EQband") or []
        try:
            return int(bands[band])
        except (IndexError, TypeError, ValueError):
            return None

    return _rep


def _eq_band_write(band: int):
    def _write(p, rep, href=None):
        # All 7 bands with EQname 'NONE', as the plugin sends (EQBandAction.SET_VALUE).
        bands = list(rep.get("x.com.samsung.networkaudio.EQband") or ["0"] * 7)
        bands[band] = str(_number(p))
        return (
            ["sec", "networkaudio", "eq"],
            {
                "x.com.samsung.networkaudio.EQname": "NONE",
                "x.com.samsung.networkaudio.EQband": bands,
                "x.com.samsung.networkaudio.action": "setEQvalue",
            },
        )

    return _write


def _eq_band_exists(rep: dict, resources: dict) -> bool:
    bands = rep.get("x.com.samsung.networkaudio.EQband")
    return isinstance(bands, list) and len(bands) == 7


EQ = Capability(
    href="/sec/networkaudio/eq",
    # Warm like TONE.
    poll_tier="warm",
    entities=(
        SelectDesc(
            key="equalizer",
            field="x.com.samsung.networkaudio.EQname",
            options_field="x.com.samsung.networkaudio.supportedList",
            entity_category="config",
            # The plugin sends action 'setEQmode' with a preset.
            write_fn=lambda p, rep, href=None: (
                ["sec", "networkaudio", "eq"],
                {
                    "x.com.samsung.networkaudio.EQname": p,
                    "x.com.samsung.networkaudio.action": "setEQmode",
                },
            ),
        ),
        # Integer strings on the wire (plugin's EQBandRange). Frequency labels
        # are in the translation catalogs.
        *(
            NumberDesc(
                key=f"eq_band_{band + 1}",
                rep_fn=_eq_band_rep(band),
                native_min=-6,
                native_max=6,
                step=1,
                entity_category="config",
                exists_fn=_eq_band_exists,
                write_fn=_eq_band_write(band),
            )
            for band in range(7)
        ),
    ),
)


# Per-channel trims in one list resource. The plugin posts only the changed
# row, never the whole list (ChannelLevelD2SDataSource).
_CH_LEVELS: tuple[tuple[str, str], ...] = (
    # Reported and writable on the HW-Q950T and HW-Q800T (#768).
    ("Spk_Front", "channel_level_front"),
    ("Spk_Center", "channel_level_center"),
    ("Spk_Side", "channel_level_side"),
    ("Spk_Wide", "channel_level_wide"),
    ("Spk_Front_Top", "channel_level_front_top"),
    ("Spk_Rear", "channel_level_rear"),
    ("Spk_Rear_Top", "channel_level_rear_top"),
    ("Spk_Rear_Side", "channel_level_rear_side"),
)

_CH_FIELD = "x.com.samsung.networkaudio.channelVolume"


def _ch_present(name: str):
    def _present(rep: dict, resources: dict) -> bool:
        if not _supported(rep, resources):
            return False
        # Plugin's ChannelSupport: -1 not supported, 0 disabled (e.g. a
        # sleeping rear pair), 1 enabled. Only -1 hides the entity.
        return any(
            item.get("name") == name and item.get("status") != -1
            for item in rep.get(_CH_FIELD) or []
            if isinstance(item, dict)
        )

    return _present


def _ch_value(name: str):
    def _rep(rep: dict):
        for item in rep.get(_CH_FIELD) or []:
            if isinstance(item, dict) and item.get("name") == name:
                return item.get("value")
        return None

    return _rep


def _ch_write(name: str):
    def _write(p, rep, href=None):
        return (
            ["sec", "networkaudio", "channelVolume"],
            {_CH_FIELD: [{"name": name, "value": _number(p)}]},
        )

    return _write


# A rear unit is present when its channelVolume row has status 1.
# surroundspeaker reports isSupport 0 even with a rear pair connected.
REAR_FAMILY = ("Spk_Rear", "Spk_Rear_Top", "Spk_Rear_Side")


def _rear_speakers(rep: dict) -> bool:
    rows = [item for item in rep.get(_CH_FIELD) or [] if isinstance(item, dict)]
    # Older firmware (HW-Q950T, HW-Q800T) reports no per-row status at all;
    # the SmartThings plugin then takes a listed rear row as present (#768).
    if not any("status" in item for item in rows):
        return any(item.get("name") in REAR_FAMILY for item in rows)
    return any(item.get("name") in REAR_FAMILY and item.get("status") == 1 for item in rows)


CHANNEL_LEVEL = Capability(
    href="/sec/networkaudio/channelVolume",
    rt_filter="x.com.samsung.networkaudio.channelVolume",
    poll_tier="warm",
    entities=(
        *(
            NumberDesc(
                key=key,
                rep_fn=_ch_value(name),
                # -6..+6 confirmed by the unit's own slider bounds.
                native_min=-6,
                native_max=6,
                step=1,
                entity_category="config",
                exists_fn=_ch_present(name),
                # The plugin posts only the changed channel row, so a read can
                # land on a stub that drops a static entity for good: the regrow
                # catch-up keys off field names, which a stub->full rep never
                # changes. Same reasoning as woofer_level above (#775).
                dynamic_presence=True,
                write_fn=_ch_write(name),
            )
            for name, key in _CH_LEVELS
        ),
        BinarySensorDesc(
            key="rear_speakers",
            rep_fn=_rear_speakers,
            entity_category="diagnostic",
        ),
    ),
)


def _advanced_audio_switch(key: str, field: str) -> SwitchDesc:
    """A 0/1 switch, bound only when reported. -1 means not applicable in the
    current sound mode, which can change after setup, hence dynamic presence."""
    return SwitchDesc(
        key=key,
        field=field,
        value_fn=lambda v: v == 1,
        entity_category="config",
        exists_fn=lambda rep, resources: rep.get(field) not in (None, -1),
        dynamic_presence=True,
        write_fn=_write(field, _int_on),
    )


ADVANCED_AUDIO = Capability(
    href="/sec/networkaudio/advancedaudio",
    poll_tier="warm",
    entities=(
        _advanced_audio_switch("night_mode", "x.com.samsung.networkaudio.nightmode"),
        _advanced_audio_switch("voice_amplifier", "x.com.samsung.networkaudio.voiceamplifier"),
        _advanced_audio_switch("bass_boost", "x.com.samsung.networkaudio.bassboost"),
        _advanced_audio_switch("virtual_sound", "x.com.samsung.networkaudio.virtual"),
        _advanced_audio_switch("moderate_bass", "x.com.samsung.networkaudio.moderatebass"),
        # A 2026 feature, reported by the Q935GH.
        _advanced_audio_switch("sound_elevation", "x.com.samsung.networkaudio.soundelevation"),
    ),
)

ACTIVE_VOICE_AMPLIFIER = Capability(
    href="/sec/networkaudio/activeVoiceAmplifier",
    poll_tier="warm",
    entities=(
        SwitchDesc(
            key="active_voice_amplifier",
            field="x.com.samsung.networkaudio.activeVoiceAmplifier",
            exists_fn=lambda rep, resources: _legacy_av_setting(
                rep,
                resources,
                "x.com.samsung.networkaudio.activeVoiceAmplifier",
                "activevoiceamplifier",
            ),
            value_fn=lambda v: v == 1,
            entity_category="config",
            write_fn=_write("x.com.samsung.networkaudio.activeVoiceAmplifier", _int_on),
        ),
    ),
)

SPACEFIT_SOUND = Capability(
    href="/sec/networkaudio/spacefitSound",
    poll_tier="warm",
    entities=(
        SwitchDesc(
            key="spacefit_sound",
            field="x.com.samsung.networkaudio.spacefitSound",
            exists_fn=lambda rep, resources: _legacy_av_setting(
                rep, resources, "x.com.samsung.networkaudio.spacefitSound", "spacefitsound"
            ),
            value_fn=lambda v: v == 1,
            entity_category="config",
            write_fn=_write("x.com.samsung.networkaudio.spacefitSound", _int_on),
        ),
    ),
)

AV_SOUND_SETTING = Capability(
    href=HREF_AV_SOUNDSETTING,
    poll_tier="warm",
    # HW-Q990H confirms these unprefixed fields; prefer them to legacy aliases.
    entities=(
        SwitchDesc(
            key="active_voice_amplifier",
            field="activevoiceamplifier",
            value_fn=lambda v: v == 1,
            entity_category="config",
            exists_fn=lambda rep, resources: _has_av_setting(resources, "activevoiceamplifier"),
            write_fn=_write("activevoiceamplifier", _int_on),
        ),
        SwitchDesc(
            key="spacefit_sound",
            field="spacefitsound",
            value_fn=lambda v: v == 1,
            entity_category="config",
            exists_fn=lambda rep, resources: _has_av_setting(resources, "spacefitsound"),
            write_fn=_write("spacefitsound", _int_on),
        ),
        # Written both ways on an HW-QS90H, which can read back the old value
        # for a few seconds (#1380).
        SwitchDesc(
            key="auto_volume",
            field="autovolume",
            value_fn=lambda v: v == 1,
            entity_category="config",
            exists_fn=lambda rep, resources: _has_av_setting(resources, "autovolume"),
            write_fn=_write("autovolume", _int_on),
        ),
    ),
)

# isSupport is ignored, as for REAR_FAMILY: the current value being one of
# the advertised options is the evidence (HW-Q990H; the S61B reports none).
_PARTY_MODE = "x.com.samsung.networkaudio.partyMode"
_PERSONAL_LISTENING = "x.com.samsung.networkaudio.personalListening"

REAR_SPEAKER_POSITION = Capability(
    href="/sec/networkaudio/surroundspeaker",
    poll_tier="warm",
    entities=(
        SelectDesc(
            key="rear_speaker_position",
            field="x.com.samsung.networkaudio.currentRearPosition",
            options_field="x.com.samsung.networkaudio.rearPositionList",
            entity_category="config",
            exists_fn=_has_rear_position,
            write_fn=_write("x.com.samsung.networkaudio.currentRearPosition", str),
        ),
        # Sound Grouping: the bar and its wireless rears play at full volume
        # as one group. 0 off, 1 on; read and written on an HW-Q990D (#1166).
        SwitchDesc(
            key="sound_grouping",
            field=_PARTY_MODE,
            entity_category="config",
            exists_fn=_has_rear_setting(_PARTY_MODE),
            stale_fn=lambda rep, resources: not _is_off_or_on(rep.get(_PARTY_MODE)),
            value_fn=lambda v: v == 1,
            write_fn=_write(_PARTY_MODE, _int_on),
        ),
        # SmartThings' Private Rear Sound. 0 off, 1 on; read and written on an
        # HW-Q935GF, which can read back the old value at first (#1262).
        SwitchDesc(
            key="private_rear_sound",
            field=_PERSONAL_LISTENING,
            entity_category="config",
            exists_fn=_has_rear_setting(_PERSONAL_LISTENING),
            stale_fn=lambda rep, resources: not _is_off_or_on(rep.get(_PERSONAL_LISTENING)),
            value_fn=lambda v: v == 1,
            write_fn=_write(_PERSONAL_LISTENING, _int_on),
        ),
    ),
)

AUTO_POWER_DOWN = Capability(
    href="/sec/networkaudio/autoPowerDown",
    # Warm, as are all writable settings: a write the bar ignores is put
    # right by the next sub-poll rather than the next full sweep.
    poll_tier="warm",
    entities=(
        SwitchDesc(
            key="auto_power_down",
            field=_APD_FIELD,
            # Same precedence as the /av/ sound settings: the older href owns
            # the switch only when the /av/ one carries no valid field.
            exists_fn=lambda rep, resources: (
                not _has_av_auto_power_down(resources) and _APD_FIELD in rep
            ),
            value_fn=lambda v: bool(v),
            entity_category="config",
            write_fn=_write(_APD_FIELD, _is_on),
        ),
    ),
)

# The HW-Q935GF (2025, #853) serves the setting under /av/ only.
AUTO_POWER_DOWN_AV = Capability(
    href=HREF_AV_AUTO_POWER_DOWN,
    poll_tier="warm",
    entities=(
        SwitchDesc(
            key="auto_power_down",
            field=_APD_FIELD,
            exists_fn=lambda rep, resources: _has_av_auto_power_down(resources),
            value_fn=lambda v: bool(v),
            entity_category="config",
            write_fn=_write(_APD_FIELD, _is_on),
        ),
    ),
)

# Which remotes the bar answers (HW-Q935GF, #853). The write is guessed from
# the rw interface and the /av/ sound settings' unprefixed fields; it needs
# live confirmation.
TV_REMOTE = Capability(
    href="/sec/networkaudio/av/tvremote",
    poll_tier="warm",
    entities=(
        SelectDesc(
            key="tv_remote",
            field="currentRemote",
            options_field="supportedRemote",
            entity_category="config",
            exists_fn=lambda rep, resources: (
                rep.get("currentRemote") in (rep.get("supportedRemote") or ())
            ),
            write_fn=_write("currentRemote"),
        ),
    ),
)

PLAYER_INFO = Capability(
    href="/sec/networkaudio/av/playerinfo",
    poll_tier="warm",
    entities=(SensorDesc(key="audio_codec", field="codecinfo", entity_category="diagnostic"),),
)

IP_CONTROL = Capability(
    href="/sec/networkaudio/ipcontrol/state",
    poll_tier="cold",
    entities=(
        BinarySensorDesc(
            key="ip_control",
            field="value",
            value_fn=bool,
            entity_category="diagnostic",
            exists_fn=lambda rep, resources: type(rep.get("value")) is bool,
        ),
    ),
)

# "on"/"off" strings, not a bool.
AUTO_UPDATE = Capability(
    href="/sec/networkaudio/autoUpdate",
    poll_tier="warm",
    entities=(
        SwitchDesc(
            key="auto_update",
            field="x.com.samsung.networkaudio.autoUpdate",
            value_fn=lambda v: v == "on",
            entity_category="config",
            write_fn=_write("x.com.samsung.networkaudio.autoUpdate", _on_off),
        ),
    ),
)

_SYMPHONY = "x.com.samsung.networkaudio.symphony"
_SYMPHONY_CONFIG = "x.com.samsung.networkaudio.symphonyConfiguration"


def _symphony_on(rep):
    if _SYMPHONY in rep:
        return rep[_SYMPHONY] == "on"
    return (rep.get(_SYMPHONY_CONFIG) or {}).get("status") == "on"


def _symphony_write(p, rep, href=None):
    value = _on_off(p)
    nested = _SYMPHONY not in rep and _SYMPHONY_CONFIG in rep
    body = {_SYMPHONY_CONFIG: {"status": value}} if nested else {_SYMPHONY: value}
    return ["sec", "networkaudio", "symphony"], body


# Q-Symphony: play the paired TV's speakers together with the bar. Newer bars
# (HW-Q935GF, HW-QS90H) report it only as symphonyConfiguration.status. The
# QS90H accepted a write in that shape but stayed off, with Q-Symphony inactive
# on the TV; nobody has tried it with the TV active (#1380).
SYMPHONY = Capability(
    href="/sec/networkaudio/symphony",
    poll_tier="warm",
    entities=(
        SwitchDesc(
            key="q_symphony",
            entity_category="config",
            exists_fn=_supported,
            rep_fn=_symphony_on,
            write_fn=_symphony_write,
        ),
    ),
)

AUDIOPROMPT = Capability(
    href="/sec/networkaudio/audioPrompt",
    poll_tier="warm",
    entities=(
        SwitchDesc(
            key="audio_prompt",
            field="x.com.samsung.networkaudio.audioPrompt",
            value_fn=lambda v: bool(v),
            entity_category="config",
            write_fn=_write("x.com.samsung.networkaudio.audioPrompt", _is_on),
        ),
        SelectDesc(
            key="audio_prompt_language",
            field="x.com.samsung.networkaudio.language",
            options_field="x.com.samsung.networkaudio.supportedList",
            entity_category="config",
            write_fn=_write("x.com.samsung.networkaudio.language"),
        ),
    ),
)

PASS_THROUGH = Capability(
    href="/sec/networkaudio/passThrough",
    poll_tier="warm",
    entities=(
        SwitchDesc(
            key="pass_through",
            field="x.com.samsung.networkaudio.passThruEnable",
            value_fn=lambda v: bool(v),
            entity_category="config",
            exists_fn=_supported,
            write_fn=_write("x.com.samsung.networkaudio.passThruEnable", _is_on),
        ),
    ),
)

# ------------------------------------------------------------------
# Diagnostics
# ------------------------------------------------------------------

# The button starts pairing as the plugin's setBTPairingMode does; the
# binary sensor shows the state.
BT_PAIRING = Capability(
    href="/sec/networkaudio/btPairingMode",
    # Warm so pairing state shows up promptly.
    poll_tier="warm",
    entities=(
        BinarySensorDesc(
            key="bluetooth_pairing",
            field="x.com.samsung.networkaudio.pairingMode",
            value_fn=lambda v: bool(v),
            entity_category="diagnostic",
        ),
        ButtonDesc(
            key="pair_bluetooth",
            payload=True,
            entity_category="config",
            write_fn=_write("x.com.samsung.networkaudio.pairingMode"),
        ),
    ),
)

# A bare code (only "none" seen, on the HW-Q850A and HW-Q950A, #867/#877) and
# no supported list to bound a write, so it is shown, not set.
BT_CONNECTION_TYPE = Capability(
    href="/sec/networkaudio/btConnectionType",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="bluetooth_connection_type",
            field="x.com.samsung.networkaudio.btConnType",
            icon="mdi:bluetooth",
            entity_category="diagnostic",
        ),
    ),
)

CURRENT_EQ_MODE = Capability(
    href="/sec/networkaudio/currentEQMode",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="current_eq_mode",
            field="x.com.samsung.networkaudio.currentEQMode",
            entity_category="diagnostic",
        ),
    ),
)

INSTALLATION_TYPE = Capability(
    href="/sec/networkaudio/installationType",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="installation_type",
            field="x.com.samsung.networkaudio.installationType",
            entity_category="diagnostic",
        ),
    ),
)

SOUND_FROM = Capability(
    href="/sec/networkaudio/soundFrom",
    poll_tier="hot",
    entities=(
        SensorDesc(
            key="sound_from",
            field="x.com.samsung.networkaudio.name",
            entity_category="diagnostic",
            extra_state_attributes_fn=lambda rep, resources: {
                "connection_type": (rep.get("x.com.samsung.networkaudio.soundFrom") or {}).get(
                    "connectionType"
                )
            },
        ),
    ),
)

SPEAKER_STATUS = Capability(
    href="/sec/networkaudio/speakerStatus",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="speaker_status",
            field="x.com.samsung.networkaudio.speakerStatus",
            entity_category="diagnostic",
        ),
    ),
)

VERSION_INFO = Capability(
    href="/sec/networkaudio/versionInfo",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="micom_version",
            field="x.com.samsung.networkaudio.micomVersion",
            entity_category="diagnostic",
            extra_state_attributes_fn=lambda rep, resources: {
                "dial_version": rep.get("x.com.samsung.networkaudio.dialVersion")
            },
        ),
    ),
)


_SOURCE = MediaModeSurface(
    href=HREF_MODE,
    field="mode",
    options_field="supportedModes",
    # The network input with nothing streaming; selecting it works (HW-Q950T).
    labels={"wifiidle": "Wi-Fi"},
)
_SOUND_MODE = MediaModeSurface(
    href=HREF_SOUNDMODE,
    field="x.com.samsung.networkaudio.soundmode",
    options_field="x.com.samsung.networkaudio.supportedSoundmode",
)
# Inputs that never carry a network stream. The source goes empty while one
# plays (HW-Q950T, S61B over BT).
_WIRED_INPUTS = ("hdmi", "optical", "d.in", "aux", "arc")


def _playback_status(resources: dict) -> str | None:
    status = (resources.get(HREF_PLAYBACK_STATUS) or {}).get("x.com.samsung.networkaudio.status")
    return status if isinstance(status, str) else None


def _stream_active(resources: dict) -> bool:
    """False on a wired input. The bar keeps the last stream's status, track
    and next/previous after switching to HDMI, unchanged for over a minute
    (HW-Q950T, #719)."""
    source = (resources.get(HREF_MODE) or {}).get("mode")
    return not (isinstance(source, str) and source.lower().startswith(_WIRED_INPUTS))


def _advertised(surface: MediaModeSurface, value, resources) -> bool:
    options = (resources or {}).get(surface.href, {}).get(surface.options_field)
    return not isinstance(options, list) or value in options


def _validate_media(payload, rep, resources) -> str | None:
    kind, value = payload
    surface = {"source": _SOURCE, "sound_mode": _SOUND_MODE}.get(kind)
    if surface is not None and not _advertised(surface, value, resources):
        return "media_option_not_supported"
    return None


def _media_player_write(payload, rep, href=None, resources=None, media=av.CAPABILITY_MEDIA):
    """(kind, value) pairs from the media_player platform -> (path, body).

    Each pair writes one field on the href that owns it. Sources and sound
    modes must be ones the bar advertises.
    """
    kind, value = payload
    if kind == "power":
        return av.path_of(HREF_SWITCH), {"value": bool(value)}
    if kind == "volume":
        return av.path_of(HREF_AUDIO), {"volume": _number(value)}
    if kind == "mute":
        return av.path_of(HREF_AUDIO), {"mute": bool(value)}
    if kind == "source":
        if not _advertised(_SOURCE, value, resources):
            return None
        return av.path_of(HREF_MODE), {_SOURCE.field: value}
    if kind == "sound_mode":
        if not _advertised(_SOUND_MODE, value, resources):
            return None
        return av.path_of(HREF_SOUNDMODE), {_SOUND_MODE.field: value}
    return av.media_write(kind, value, media)


def _media_player(media: av.MediaHrefs) -> Capability:
    """The media player reads its siblings from the snapshot, like climate.py."""
    return Capability(
        href=media.playback,
        rt_filter="x.com.st.mediaplayer",
        poll_tier="hot",
        entities=(
            MediaPlayerDesc(
                key="media_player",
                rep_fn=av.first_mode,
                device_class="speaker",
                power_href=HREF_SWITCH,
                audio_href=HREF_AUDIO,
                source=_SOURCE,
                sound_mode=_SOUND_MODE,
                track_href=media.track_data,
                shuffle_href=media.shuffle,
                track_control_href=media.track_control,
                status_fn=_playback_status,
                stream_active_fn=_stream_active,
                # A paused HW-Q950T answers stop with controlResponse.result=false
                # though it lists stop in supportedModes (#775).
                stop_when_paused=False,
                write_fn=functools.partial(_media_player_write, media=media),
                validate_fn=_validate_media,
                resend_unsafe_fn=av.resend_unsafe,
                cache_after_ack_fn=av.cache_after_ack,
                command_fn=av.is_skip,
                control_response=True,
            ),
        ),
    )


# One per layout; a bar serves only one, so only one binds.
MEDIA_PLAYERS = [_media_player(media) for media in av.MEDIA_LAYOUTS]
MEDIA_PLAYER = MEDIA_PLAYERS[0]


def _serves_no_playback(rep: dict, resources: dict) -> bool:
    return not any(media.playback in resources for media in av.MEDIA_LAYOUTS)


# A HW-Q950A serves the media surfaces but no mediaPlayback in either layout
# (issue #1089), so its media player anchors on the power switch instead. Play,
# pause and seek have nothing to write to; the rest goes where it always does.
_NO_PLAYBACK_COMMANDS = frozenset(
    {
        "power_on",
        "power_off",
        "volume",
        "mute",
        "source",
        "sound_mode",
        "shuffle",
        "next_track",
        "previous_track",
    }
)
MEDIA_PLAYER_WITHOUT_PLAYBACK = dataclasses.replace(
    MEDIA_PLAYER,
    href=HREF_SWITCH,
    rt_filter="oic.r.switch.binary",
    match_fn=_serves_no_playback,
    entities=(
        dataclasses.replace(
            MEDIA_PLAYER.entities[0],
            rep_fn=lambda rep: rep.get("value"),
            playback_href=av.CAPABILITY_MEDIA.playback,
            supported_commands_fn=lambda resources: _NO_PLAYBACK_COMMANDS,
        ),
    ),
)


def _wifi_signal_pct(rep: dict):
    rssi = _network_info(rep).get("rssi")
    if not isinstance(rssi, (int, float)) or rssi < 0:
        return None
    return round(min(rssi, 4) / 4 * 100)


NETWORK_INFO = Capability(
    href="/sec/networkaudio/networkInfo",
    poll_tier="cold",
    entities=(
        SensorDesc(
            key="wifi_signal",
            # The 0..4 bar index as a percent; the raw index is an attribute.
            unit="%",
            rep_fn=_wifi_signal_pct,
            entity_category="diagnostic",
            extra_state_attributes_fn=lambda rep, resources: {
                "raw_index": _network_info(rep).get("rssi"),
                "channel": _network_info(rep).get("ch"),
                "ip_address": _network_info(rep).get("ip"),
            },
        ),
    ),
)


# Nothing worth an entity; bound to keep the coverage repair quiet.
COVERAGE: list[Capability] = [
    # Firmware update status; only "noupdate" has been seen.
    Capability(href="/sec/networkaudio/swUpdate"),
    # Empty on every capture so far; its control flags don't follow the
    # bar's real shuffle or seek support (HW-Q950T).
    Capability(href="/sec/networkaudio/musicinfo"),
    # AutoEQ calibration counters with no known vocabulary.
    Capability(href="/sec/networkaudio/autoeq"),
    # Static identity strings (MACs) -- HA connections carry the same.
    Capability(href="/sec/networkaudio/deviceinfo"),
    # Static capability bitmap per input type, not state.
    Capability(href="/sec/networkaudio/feature"),
    # Connection history, not state.
    Capability(href="/sec/networkaudio/lastConnections"),
    # Static "has a mic" flag.
    Capability(href="/sec/networkaudio/mic"),
    # Static "has a VFD" flag.
    Capability(href="/sec/networkaudio/vfd"),
    # Relative volume steps, command-only.
    Capability(href="/sec/networkaudio/volumeUpDown"),
    # Cloud, voice-assistant and log plumbing on the HW-Q935GF (#853), the
    # same set the TVs carry (capabilities/tv.py).
    Capability(href="/capability/sec.calmConnectionCare/main/0"),
    Capability(href="/capability/sec.diagnosticsInformation/main/0"),
    Capability(href="/capability/sec.wifiConfiguration/main/0"),
    Capability(href="/devicelog/dump"),
    Capability(href="/edgeclient/info/vs/0"),
    Capability(href="/sec/networkaudio/av/logTrigger"),
    Capability(href="/sec/networkaudio/av/remotecontrol"),
    Capability(href="/sec/networkaudio/av/support"),
    Capability(href="/sec/networkaudio/bixbyonboarding"),
    Capability(href="/sec/networkaudio/bixbysettings"),
    # Multiroom grouping state and nearby speakers (HW-Q700C, #796).
    Capability(href="/sec/networkaudio/av/groupconf"),
    Capability(href="/sec/networkaudio/av/groupdiscovery"),
    Capability(href="/sec/networkaudio/av/groupinfo"),
    # Installed app versions, info-link server, SES updater state and the
    # built-in SmartThings hub's onboarding: cloud plumbing.
    Capability(href="/sec/networkaudio/downloadableApp"),
    Capability(href="/sec/networkaudio/infoLink"),
    Capability(href="/sec/networkaudio/sesInfo"),
    Capability(href="/sec/networkaudio/smartThingsHub"),
]
