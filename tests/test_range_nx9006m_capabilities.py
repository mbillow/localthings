"""The NX9006M reports its gas burners in the second device's mode options."""

import pytest

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.capabilities.common import merge_options_field
from tests.conftest import _discover_full

_OPTIONS = "x.com.samsung.da.options"
_MODEL = "DeviceType_NX9006M-/AA0"
_MODE = "/mode/vs/1"


def _range(options, extra=()):
    main = {"/mode/vs/0": {_OPTIONS: [_MODEL], "x.com.samsung.da.modes": ["NoOperation"]}}
    seeds = {
        "/device/1": [
            {"href": _MODE, "rep": {_OPTIONS: options}},
            {"href": "/oven/vs/1", "rep": {"x.com.samsung.da.state": "Ready"}},
            *extra,
        ]
    }
    bound, devices, _, resources, name = _discover_full(
        main, [{"href": "/device/1"}], seeds, device_types=("oic.d.range",)
    )
    assert name == "range"
    assert [device.key for device in devices] == ["1"]
    return bound, resources


def test_burner_updates_on_the_indexed_device():
    bound, resources = _range([_MODEL, "WarmingDrawer_Off", "Cooktop_0"])
    mode = resources[_MODE]
    for mask, lit in [
        (0, set()),
        (16, {5}),
        (1, {1}),
        (3, {1, 2}),
        (2, {2}),
        (4, {3}),
        (8, {4}),
        (31, {1, 2, 3, 4, 5}),
        (0, set()),
    ]:
        mode[_OPTIONS] = merge_options_field(mode[_OPTIONS], [f"Cooktop_{mask}"])
        state = flatten(bound, resources)
        assert "active_burners" not in state
        assert state["subdevice1_active_burners"] == len(lit)
        assert state["subdevice1_any_burner_active"] is bool(lit)
        for n in range(1, 6):
            assert state[f"subdevice1_cooktop_burner_{n}"] is (n in lit)


@pytest.mark.parametrize(
    "tokens",
    [[], ["Cooktop_"], ["Cooktop_Off"], ["Cooktop_-1"], ["Cooktop_32"], ["Cooktop_0", "Cooktop_1"]],
)
def test_invalid_update_does_not_report_burners_off(tokens):
    bound, resources = _range([_MODEL, "Cooktop_16"])
    resources[_MODE][_OPTIONS] = [_MODEL, *tokens]
    state = flatten(bound, resources)
    assert state.get("subdevice1_active_burners") is None
    assert state.get("subdevice1_any_burner_active") is None
    assert state.get("subdevice1_cooktop_burner_5") is None


@pytest.mark.parametrize(
    "options",
    [
        [_MODEL],
        ["DeviceType_NX7000KW/AA0", "Cooktop_0"],
        [_MODEL, "Fuel_Electric", "Cooktop_1"],
        ["Cooktop_1"],
    ],
)
def test_requires_the_verified_layout_and_a_mask(options):
    bound, resources = _range(options)
    assert not any("burner" in key for key in flatten(bound, resources))


@pytest.mark.parametrize(
    ("href", "rep"),
    [
        ("/cooktop/status/vs/1", {"burnerList": [{"burnerNumber": 0}]}),
        ("/cooktopmonitoring/vs/1", {"x.com.samsung.da.cooktopMonitoring": "0"}),
    ],
)
def test_existing_cooktop_sources_take_precedence(href, rep):
    bound, resources = _range([_MODEL, "Cooktop_16"], [{"href": href, "rep": rep}])
    state = flatten(bound, resources)
    assert "subdevice1_any_burner_active" not in state
    assert "subdevice1_cooktop_burner_5" not in state
