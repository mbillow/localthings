"""DeviceInfo access across cores: a TypedDict before 2026.12, a dataclass
with an `Undefined` sentinel after (#928)."""

import dataclasses
from typing import Any, cast

from homeassistant.helpers.device_registry import DeviceInfo

from custom_components.localthings import devices


@dataclasses.dataclass(slots=True)
class _DataclassInfo:
    """2026.12's DeviceInfo shape: unset fields hold the sentinel."""

    name: object = devices._UNSET
    serial_number: object = devices._UNSET
    sw_version: object = devices._UNSET


def test_typeddict_info_reads_writes_and_copies():
    info = cast("DeviceInfo", {"name": "Washer"})
    assert devices.device_info_get(info, "name") == "Washer"
    assert devices.device_info_get(info, "identifiers", set()) == set()
    devices.device_info_set(info, "sw_version", "1.0")
    assert info["sw_version"] == "1.0"
    copy = devices.device_info_with(info, name="Washer Lower")
    assert copy["name"] == "Washer Lower" and info["name"] == "Washer"


def test_dataclass_info_reads_unset_as_the_default_and_never_subscripts():
    raw = _DataclassInfo(name="Oven")
    info = cast("DeviceInfo", raw)
    assert devices.device_info_get(info, "name") == "Oven"
    assert devices.device_info_get(info, "serial_number") is None
    assert devices.device_info_get(info, "identifiers", set()) == set()
    devices.device_info_set(info, "sw_version", "2.0")
    assert raw.sw_version == "2.0"
    copy = cast("Any", devices.device_info_with(info, name="Oven Upper"))
    assert isinstance(copy, _DataclassInfo)
    assert copy.name == "Oven Upper" and copy.sw_version == "2.0" and raw.name == "Oven"
