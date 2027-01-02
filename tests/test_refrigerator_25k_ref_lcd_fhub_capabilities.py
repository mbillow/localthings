"""25K_REF_LCD_FHUB10.0 Family Hub side-by-side fridge (RS6HA8880S9/EG, Tizen 7).

Read per-href over OwnerPSK: its /device/0 Collection answers with links only
and silently drops if=oic.if.b. Locks in full registry coverage (zero unbound
hrefs) and key live readings from the redacted diagnostics capture.
"""

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.capabilities import fridge
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import NumberDesc
from tests.conftest import _load_device

FIXTURE = "refrigerator_25k_ref_lcd_fhub"


def _fridge():
    resources = _load_device(FIXTURE)
    return resolve(resources, device_types=("oic.wk.d", "oic.d.refrigerator")), resources


def _state():
    reg, resources = _fridge()
    assert reg is not None
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities)
    return flatten(bound, resources)


def test_resolves_to_refrigerator_registry():
    reg, _ = _fridge()
    assert reg is not None and reg.name == "refrigerator"


def test_resolves_to_refrigerator_registry_by_board_token_alone():
    resources = _load_device(FIXTURE)
    reg = resolve(resources)
    assert reg is not None and reg.name == "refrigerator"


def test_no_unbound_hrefs():
    reg, resources = _fridge()
    assert reg is not None
    unbound: list[str] = []
    discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []


def test_key_fridge_readings():
    state = _state()
    assert state["cooler_temperature"] == 3.0
    assert state["cooler_setpoint"] == 3.0
    assert state["freezer_temperature"] == -19.0
    assert state["freezer_setpoint"] == -19.0
    assert state["door_cooler_open"] is True
    assert state["door_freezer_open"] is False
    assert state["rapid_fridge"] is False
    assert state["rapid_freezing"] is False
    assert state["vacation_mode"] is False
    assert state["icemaker_one_enabled"] is True
    assert state["icemaker_one_making_status"] == "icestatus_stop"
    assert state["filter_usage"] == "100"
    assert state["filter_status"] == "replace"
    assert state["ai_energy_level"] == "1"
    assert state["energy_this_month_kwh"] == 11.062


def test_family_hub_screen_readings():
    # Accessibility nests {value, supportedValues}; writes timed out live
    # on a 24K_REF_LCD_FHUB9.0, so these are read-only. The UDO capture
    # carries no contents list, only the update time.
    state = _state()
    assert state["voice_guide"] is False
    assert state["grayscale_display"] is False
    assert state["color_inversion"] is False
    assert state["family_board_image_count"] is None
    assert state["family_board_updated"] is not None


def test_family_board_image_count_handles_missing_and_empty_contents():
    desc = next(
        e for e in fridge.FAMILY_HUB_UDO_CONTENTS.entities if e.key == "family_board_image_count"
    )
    rep_fn = desc.rep_fn
    assert rep_fn is not None
    assert rep_fn({"x.com.samsung.da.contents": []}) == 0
    assert rep_fn({"x.com.samsung.da.contents": "not-a-list"}) is None
    assert desc.extra_state_attributes_fn is None


def _setpoint_write():
    desc = next(e for e in fridge.TEMP_SETPOINT.entities if isinstance(e, NumberDesc))
    assert desc.write_fn is not None
    return desc.write_fn


def test_setpoint_write_sends_complete_matching_item():
    """Issue #1113: a one-item partial write gets 4.00 on this Family Hub;
    one complete matching item is accepted and omits the other compartment."""
    _, resources = _fridge()
    result = _setpoint_write()(
        4,
        resources["/temperature/desired/cooler/0"],
        href="/temperature/desired/cooler/0",
        resources=resources,
    )
    assert result is not None
    path, body = result
    assert path == ["temperatures", "vs", "0"]
    assert body == {
        "x.com.samsung.da.items": [
            {
                "x.com.samsung.da.id": "1",
                "x.com.samsung.da.current": "3",
                "x.com.samsung.da.desired": "4",
                "x.com.samsung.da.minimum": "1",
                "x.com.samsung.da.maximum": "7",
                "x.com.samsung.da.unit": "Celsius",
            }
        ]
    }
    assert (
        resources["/temperatures/vs/0"]["x.com.samsung.da.items"][1]["x.com.samsung.da.desired"]
        == "3"
    )


def test_setpoint_write_updates_freezer_item_and_rounds():
    _, resources = _fridge()
    result = _setpoint_write()(
        -17.6,
        resources["/temperature/desired/freezer/0"],
        href="/temperature/desired/freezer/0",
        resources=resources,
    )
    assert result is not None
    _, body = result
    assert body == {
        "x.com.samsung.da.items": [
            {
                "x.com.samsung.da.id": "0",
                "x.com.samsung.da.current": "-19",
                "x.com.samsung.da.desired": "-18",
                "x.com.samsung.da.minimum": "-23",
                "x.com.samsung.da.maximum": "-15",
                "x.com.samsung.da.unit": "Celsius",
            }
        ]
    }
