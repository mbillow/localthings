"""NI9100DW/AA (TP1X_DA-KS-RANGE-0102X): ambient lighting, its color and its
link to the range's power, all carried as /mode/vs/0 options tokens."""

import copy

import pytest

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities import oven
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

DEVICE_TYPES = ("oic.wk.d", "oic.d.range")
FIXTURE = "range_ni9100dw"
OPTIONS = "x.com.samsung.da.options"

_AMBIENT_KEYS = ("ambient_light", "ambient_light_color", "ambient_light_follows_power")


def _desc(key):
    return next(d for d in oven.OVEN_MODE.entities if d.key == key)


def _resources(transform=None):
    resources = copy.deepcopy(_load_device(FIXTURE))
    if transform is not None:
        mode = resources["/mode/vs/0"]
        mode[OPTIONS] = transform(mode[OPTIONS])
    return resources


def _discover(resources):
    reg = resolve(resources, device_types=DEVICE_TYPES)
    assert reg is not None and reg.name == "range"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    return flatten(bound, resources), unbound


def _mode_rep():
    return _load_device(FIXTURE)["/mode/vs/0"]


def test_fixture_binds_everything():
    _, unbound = _discover(_resources())
    assert unbound == []


def test_fixture_reads_all_three():
    state, _ = _discover(_resources())
    # The capture was taken with the light on, Natural, and the link off.
    assert state["ambient_light"] is True
    assert state["ambient_light_color"] == "Natural"
    assert state["ambient_light_follows_power"] is False


def test_flipped_tokens_read_back():
    def flip(options):
        swap = {
            "AmbientLighting_On": "AmbientLighting_Off",
            "AmbientLightingColor_Natural": "AmbientLightingColor_Warm",
            "LinkToPowerAndAmbientLighting_Off": "LinkToPowerAndAmbientLighting_On",
        }
        return [swap.get(o, o) for o in options]

    state, _ = _discover(_resources(flip))
    assert state["ambient_light"] is False
    assert state["ambient_light_color"] == "Warm"
    assert state["ambient_light_follows_power"] is True


def test_range_without_the_tokens_gets_no_ambient_entities():
    """The NY9100DW's options (issue #767) carry none of these tokens."""
    state, unbound = _discover(
        _resources(lambda options: [o for o in options if "AmbientLighting" not in o])
    )
    assert unbound == []
    assert not any(key in state for key in _AMBIENT_KEYS)
    assert "lamp" in state


@pytest.mark.parametrize(("on", "token"), [(True, "On"), (False, "Off")])
def test_ambient_light_write(on, token):
    assert _desc("ambient_light").write_fn(on, _mode_rep()) == (
        ["mode", "vs", "0"],
        {OPTIONS: [f"AmbientLighting_{token}"]},
    )


@pytest.mark.parametrize("color", ["Natural", "Cool", "Warm"])
def test_ambient_light_color_write(color):
    desc = _desc("ambient_light_color")
    assert color in desc.options
    assert desc.write_fn(color, _mode_rep()) == (
        ["mode", "vs", "0"],
        {OPTIONS: [f"AmbientLightingColor_{color}"]},
    )


@pytest.mark.parametrize("token", ["On", "Off"])
def test_follows_power_write(token):
    assert _desc("ambient_light_follows_power").write_fn(token, _mode_rep()) == (
        ["mode", "vs", "0"],
        {OPTIONS: [f"LinkToPowerAndAmbientLighting_{token}"]},
    )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ambient_light", "On"),
        ("ambient_light_color", "Blue"),
        ("ambient_light_follows_power", True),
    ],
)
def test_writes_refuse_values_outside_the_contract(key, value):
    assert _desc(key).write_fn(value, _mode_rep()) is None


@pytest.mark.parametrize("key", _AMBIENT_KEYS)
def test_writes_refuse_a_rep_without_options(key):
    value = {"ambient_light": True, "ambient_light_color": "Cool"}.get(key, "On")
    assert _desc(key).write_fn(value, {}) is None
