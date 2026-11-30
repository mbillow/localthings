"""A TP1X_DA-AC-RAC-01011's fixed vane angles on /wind/oscillation/vs/0 (#929)."""

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities import airconditioner
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import SelectDesc
from tests.conftest import _load_device

HREF = "/wind/oscillation/vs/0"
REP = {
    "vertical": "Fix",
    "supportedVertical": ["Swing", "Fix"],
    "verticalAngle": "6",
    "supportedVerticalAngle": ["1", "2", "3", "4", "5", "6"],
    "horizontal": "Swing",
    "supportedHorizontal": ["Swing", "Fix"],
    "horizontalAngle": "3",
    "supportedHorizontalAngle": ["1", "2", "3", "4", "5"],
}


def _desc(axis) -> SelectDesc:
    desc = next(d for d in airconditioner.WIND_OSCILLATION.entities if d.key == f"{axis}_angle")
    assert isinstance(desc, SelectDesc)
    return desc


def _bound(rep):
    resources = {**_load_device("airconditioner_windfree_oscillation"), HREF: rep}
    reg = resolve(resources)
    assert reg is not None and reg.name == "airconditioner"
    return discover(resources, reg.capabilities, reg.pattern_capabilities), resources


def test_each_axis_reads_its_own_angle():
    bound, resources = _bound(REP)
    state = flatten(bound, resources)
    assert state["vertical_angle"] == "6"
    assert state["horizontal_angle"] == "3"


def test_an_angle_write_fixes_its_axis():
    write = _desc("horizontal").write_fn
    assert write is not None
    assert write("2", REP) == (
        ["wind", "oscillation", "vs", "0"],
        {"horizontal": "Fix", "horizontalAngle": "2"},
    )
    assert write("6", REP) is None


def test_no_select_without_a_supported_angle_list():
    rep = {"vertical": "Swing", "horizontal": "Fix"}
    bound, resources = _bound(rep)
    assert not set(flatten(bound, resources)) & {"vertical_angle", "horizontal_angle"}
