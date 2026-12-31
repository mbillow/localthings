"""HW-Q935GH soundbar: the 2026 successor of the Q935GF, adding Sound
Elevation. Features both bars share are tested with the Q935GF."""

from typing import Any

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

DEVICE_TYPES = ("oic.wk.d", "oic.d.networkaudio")


def _bound():
    resources = _load_device("soundbar_q935gh")
    reg = resolve(resources, device_types=DEVICE_TYPES)
    assert reg is not None and reg.name == "soundbar"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    return bound, resources, unbound


def test_no_unbound_hrefs():
    _, _, unbound = _bound()
    assert unbound == []


def test_sound_elevation_reads_and_writes():
    bound, resources, _ = _bound()
    assert flatten(bound, resources)["sound_elevation"] is True
    (switch,) = [b for b in bound if b.desc.key == "sound_elevation"]
    desc: Any = switch.desc
    field = "x.com.samsung.networkaudio.soundelevation"
    path = ["sec", "networkaudio", "advancedaudio"]
    assert desc.write_fn("On", {}, switch.href) == (path, {field: 1})
    assert desc.write_fn("Off", {}, switch.href) == (path, {field: 0})

    assert not desc.exists_fn({}, resources)
    assert not desc.exists_fn({field: -1}, resources)


def test_auto_volume_reads_and_writes():
    bound, resources, _ = _bound()
    assert flatten(bound, resources)["auto_volume"] is False
    (switch,) = [b for b in bound if b.desc.key == "auto_volume"]
    desc: Any = switch.desc
    path = ["sec", "networkaudio", "av", "soundsetting"]
    assert desc.write_fn("On", {}, switch.href) == (path, {"autovolume": 1})


def test_a_setting_the_bar_reports_as_minus_two_is_not_offered():
    """An HW-QS90H reports -2 for what it lacks (#1380)."""
    _, resources, _ = _bound()
    rears = "/sec/networkaudio/surroundspeaker"
    fields = ("partyMode", "personalListening")
    absent = {f"x.com.samsung.networkaudio.{field}": -2 for field in fields}
    resources[rears] = {**resources[rears], **absent}
    reg = resolve(resources, device_types=DEVICE_TYPES)
    assert reg is not None
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities)
    keys = flatten(bound, resources).keys()
    assert not {"sound_grouping", "private_rear_sound"} & keys


def test_q_symphony_follows_the_nested_status():
    """Bars since the Q935GF have no top-level symphony field (#1380)."""
    bound, _, _ = _bound()
    (switch,) = [b for b in bound if b.desc.key == "q_symphony"]
    desc: Any = switch.desc
    config = "x.com.samsung.networkaudio.symphonyConfiguration"
    legacy = "x.com.samsung.networkaudio.symphony"
    path = ["sec", "networkaudio", "symphony"]
    assert desc.rep_fn({config: {"FL": "none", "status": "on"}}) is True
    assert desc.rep_fn({config: {"status": "off"}}) is False
    assert desc.write_fn("On", {config: {"status": "off"}}) == (path, {config: {"status": "on"}})

    assert desc.rep_fn({legacy: "on"}) is True
    assert desc.write_fn("Off", {legacy: "on"}) == (path, {legacy: "off"})
