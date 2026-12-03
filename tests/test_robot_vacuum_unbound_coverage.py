"""Issues #954 and #968: robot vacuum resources that bind no entity."""

from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

_DEVICE_TYPES = ("oic.wk.d", "oic.d.robotcleaner")


def _gaps_and_bound(extra):
    resources = {**_load_device("robot_vacuum_jetbot_combo"), **extra}
    reg = resolve(resources, device_types=_DEVICE_TYPES)
    assert reg is not None and reg.name == "robot_vacuum"
    gaps: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=gaps.append)
    return gaps, bound


def test_the_smartthings_token_resource_is_covered():
    # The diagnostics redact the rep whole, so the fields here are a stand-in.
    extra = {"/smartthings/token/vs/0": {"if": ["oic.if.a"]}}
    gaps, bound = _gaps_and_bound(extra)
    assert not set(extra) & set(gaps)
    assert not any(b.href in extra for b in bound)
