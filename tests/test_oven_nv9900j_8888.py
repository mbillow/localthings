"""NV9900J Dual Cook Steam oven over 8888 (issue #1189): typed only by its
records' `type`, with a zone at each of /devices/1 and /devices/2."""

import json
from pathlib import Path

from custom_components.localthings.legacy_http import table_for, to_resources, with_record_type
from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import SwitchDesc
from custom_components.localthings.registry.subdevices import Subdevice
from tests.conftest import _discover_full, _load_device_full

NAME = "oven_nv9900j_8888"
FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / f"{NAME}_device.json").read_text(encoding="utf-8")
)


def _translated(bodies):
    return to_resources(with_record_type(bodies, bodies["type"]), table_for(bodies["type"]))


def test_every_record_is_an_oven_with_nothing_unbound():
    for bodies in (FIXTURE["bodies"], *FIXTURE["device_bodies"].values()):
        resources = {**_translated(bodies), "/connected/vs/0": {}}
        registry = resolve(resources)
        assert registry is not None and registry.name == "oven"
        unbound: list[str] = []
        discover(
            resources, registry.capabilities, registry.pattern_capabilities, log=unbound.append
        )
        assert unbound == []


def test_the_fixture_is_the_translation_of_its_bodies():
    device0 = {e["href"]: e["rep"] for e in FIXTURE["device0"]}
    assert device0 == _translated(FIXTURE["bodies"]) | {"/configuration/vs/0": {}}
    for index, bodies in FIXTURE["device_bodies"].items():
        zone = Subdevice(kind="indexed", key=index, seed_path=("device", index))
        seed = {
            zone.to_canonical(e["href"]): e["rep"] for e in FIXTURE["seeds"][f"/device/{index}"]
        }
        seed.pop("/connected/vs/0")
        assert seed == _translated(bodies)


def test_both_zones_are_subdevices():
    resources, oic_res, seeds = _load_device_full(NAME)

    _bound, materialized, _skipped, _full, name = _discover_full(resources, oic_res, seeds)

    assert name == "oven"
    assert [zone.key for zone in materialized] == ["1", "2"]


def test_fast_preheat_follows_the_boards_lowercase_token():
    resources, _oic_res, _seeds = _load_device_full(NAME)
    registry = resolve(resources)
    assert registry is not None
    bound = discover(resources, registry.capabilities, registry.pattern_capabilities)
    preheat = next(b.desc for b in bound if b.desc.key == "fast_preheat")
    assert isinstance(preheat, SwitchDesc)
    options = "x.com.samsung.da.options"

    assert flatten(bound, resources)["fast_preheat"] is False
    on = {**resources, "/mode/vs/0": {**resources["/mode/vs/0"], options: ["fastpreheat_on"]}}
    assert flatten(bound, on)["fast_preheat"] is True
    assert preheat.write_fn is not None
    assert preheat.write_fn("On", resources["/mode/vs/0"]) == (
        ["mode", "vs", "0"],
        {options: ["fastpreheat_on"]},
    )
