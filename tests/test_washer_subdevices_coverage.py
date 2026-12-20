"""Issue #952: an AWM-EU-M64-24-WD80 reports an empty /subdevices/vs/0."""

from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

_HREF = "/subdevices/vs/0"


def test_an_empty_subdevices_resource_is_covered_on_a_washer():
    resources = {
        **_load_device("washer_dryer_awm_m64"),
        _HREF: {"rt": ["x.com.samsung.subdevices"], "if": ["oic.if.s"]},
    }
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.washer"))
    assert reg is not None and reg.name == "washer"
    gaps: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
    assert _HREF not in gaps
    assert not any(b.href == _HREF for b in bound)


def test_the_sibling_pointer_to_its_master_is_covered_on_both_halves():
    """Issue #1152: the AWM-KR-M64-25-ONEB's sibling serves /subdevice/vs/0,
    holding only masterdeviceId."""
    pointer = {"rt": ["x.com.samsung.da.subdevice"], "if": ["oic.if.s"]}
    for device_type in ("oic.d.washer", "oic.d.dryer"):
        resources = {**_load_device("washer_dryer_awm_m64"), "/subdevice/vs/0": pointer}
        reg = resolve(resources, device_types=("oic.wk.d", device_type))
        assert reg is not None
        gaps: list[str] = []
        discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
        assert "/subdevice/vs/0" not in gaps
