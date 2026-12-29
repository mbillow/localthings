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
