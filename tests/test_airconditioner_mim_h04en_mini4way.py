"""The SAC_GLOBAL_MINI4WAY indoor unit behind a MIM-H04EN kit (issue #1201)."""

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

NAME = "airconditioner_mim_h04en_mini4way"
HREF = "/option/motiondetectwind/vs/0"


def _discover(resources, log=None):
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.airconditioner"))
    assert reg is not None and reg.name == "airconditioner"
    return discover(resources, reg.capabilities, reg.pattern_capabilities, log=log)


def test_binds_everything():
    unbound: list[str] = []
    _discover(_load_device(NAME), log=unbound.append)
    assert unbound == []


def test_motion_detect_wind_reads_and_writes_the_units_own_modes():
    resources = _load_device(NAME)
    bound = _discover(resources)
    select = next(b for b in bound if b.desc.key == "motion_detect_wind")

    assert flatten(bound, resources)["motion_detect_wind"] == "Off"
    assert resources[HREF][select.desc.options_field] == ["Off", "Direct", "Indirect"]
    assert select.desc.write_fn("Indirect", resources[HREF]) == (
        ["option", "motiondetectwind", "vs", "0"],
        {"x.com.samsung.da.modes": "Indirect"},
    )
