"""RS90F64EDFEU fridge-freezer, ARF-WW-M64-25-COMMON board (issue #1220)."""

from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import SelectDesc
from tests.conftest import _load_device

TONE_HREF = "/settings/sound/tone/vs/0"


def _bound(log=None):
    resources = _load_device("refrigerator_arf_ww_m64_25")
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.refrigerator"))
    assert reg is not None and reg.name == "refrigerator"
    return discover(resources, reg.capabilities, reg.pattern_capabilities, log=log), resources


def test_no_unbound_hrefs():
    unbound: list[str] = []
    _bound(unbound.append)
    assert unbound == []


def test_sound_tone_writes_only_a_tone_the_fridge_lists():
    bound, resources = _bound()
    desc = next(b.desc for b in bound if b.href == TONE_HREF)
    assert isinstance(desc, SelectDesc) and desc.write_fn is not None
    rep = resources[TONE_HREF]

    assert desc.write_fn("11", rep) == (["settings", "sound", "tone", "vs", "0"], {"tone": "11"})
    assert desc.write_fn("12", rep) is None
