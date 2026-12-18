"""Issue #823: a Family Hub's screen resources are known, not coverage gaps.

Accessibility and the UDO content list now surface read-only entities;
writes to /accessibility/vs/0 timed out live on a 24K_REF_LCD_FHUB9.0.
"""

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

# Trimmed from the 25K_REF_LCD_FHUB10.0 diagnostics in #823.
_SCREEN = {
    "/accessibility/vs/0": {
        "rt": ["x.com.samsung.da.accessibility"],
        "if": ["oic.if.a"],
        "voiceguide": {"value": "off", "supportedValues": ["on", "off"]},
        "grayscale": {"value": "off", "supportedValues": ["on", "off"]},
        "fontsize": {"value": 2, "supportedValues": [0, 1, 2, 3]},
    },
    "/udo/contents/provider/vs/0": {
        "rt": ["x.com.samsung.udo.contents.provider"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.updatetime": "2026-11-11T09:47:26Z",
        "x.com.samsung.da.contents": [
            {
                "x.com.samsung.da.fileid": "00000000-0000-4000-8000-000000000000",
                "x.com.samsung.da.mimetype": "image/jpeg",
                "x.com.samsung.da.expiredtime": "2026-11-11T08:26:35Z",
            }
        ],
    },
}


def test_family_hub_screen_resources_surface_read_only_entities():
    resources = {**_load_device("refrigerator"), **_SCREEN}
    reg = resolve(resources)
    assert reg is not None and reg.name == "refrigerator"
    unbound: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert not set(_SCREEN) & set(unbound)
    state = flatten(bound, resources)
    assert state["voice_guide"] is False
    assert state["grayscale_display"] is False
    assert "color_inversion" not in state
    assert state["family_board_image_count"] == 1
    assert state["family_board_updated"] is not None


# From the 26K_REF_LCD_FHUB11.0 diagnostics in #960 and #961.
_FHUB11 = {
    "/audio/vs/0": {
        "rt": ["x.com.samsung.da.audio"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.volumeLevel": 7,
    },
    "/contents/familypost/vs/0": {
        "rt": ["x.com.samsung.contents.familypost.memo"],
        "if": ["oic.if.a"],
        "x.com.samsung.mimetype": ["application/json"],
        "x.com.samsung.familypost.supported": "true",
        "x.com.samsung.transport": ["https"],
    },
    "/foodlist/ai/vs/0": {
        "rt": ["x.com.samsung.da.foodlist.ai"],
        "if": ["oic.if.a"],
        "changed": False,
    },
}


def test_family_hub_11_resources_bind_without_entities():
    resources = {**_load_device("refrigerator"), **_FHUB11}
    reg = resolve(resources)
    assert reg is not None and reg.name == "refrigerator"
    unbound: list[str] = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert not set(_FHUB11) & set(unbound)
    assert not any(b.href in _FHUB11 for b in bound)
