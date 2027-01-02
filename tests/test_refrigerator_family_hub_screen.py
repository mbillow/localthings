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


# Live-verified per-href /oic/res resources on 25K_REF_LCD_FHUB10.0 (#1092, #1137).
_FHUB10_PER_HREF = {
    "/WiFiConfResURI": {
        "rt": ["oic.r.wificonf"],
        "if": ["oic.if.baseline"],
        "swmt": [1, 2, 3],
        "swa": [0, 1, 2, 3, 5],
        "swf": 2,
        "tnn": "wifi",
        "swb": ["2.4G", "5G"],
    },
    "/calmconnection/command": {
        "rt": ["x.com.samsung.calmconnection.command"],
        "if": ["oic.if.a"],
    },
    "/capability/bixby/main/0": {
        "rt": ["x.com.st.bixby"],
        "if": ["oic.if.baseline", "oic.if.a"],
    },
    "/capability/bixbyCommand/main/0": {
        "rt": ["x.com.st.bixbycommand"],
        "if": ["oic.if.baseline", "oic.if.a"],
    },
    "/contents/renderer/vs/0": {
        "rt": [
            "x.com.samsung.contents.renderer",
            "x.com.samsung.contents.renderer.image",
            "x.com.samsung.contents.renderer.memo",
        ],
        "if": ["oic.if.a"],
        "x.com.samsung.mimetype": ["image/*", "video/*"],
        "x.com.samsung.transport": ["http", "https"],
    },
    "/devicelog/connectioninfo": {
        "rt": ["x.com.samsung.devicelog"],
        "if": ["oic.if.a"],
        "x.com.samsung.devicelog.version": "1.0",
        "x.com.samsung.devicelog.connectioninfo": "**REDACTED**",
    },
    "/devicelog/file": {
        "rt": ["x.com.samsung.devicelog.file"],
        "if": ["oic.if.a"],
        "x.com.samsung.devicelog.file.extension": "zip",
        "x.com.samsung.devicelog.file.data": "**REDACTED**",
    },
    "/hass/command/vs/0": {
        "rt": ["x.com.samsung.da.hass.command"],
        "if": ["oic.if.a"],
    },
    "/hass/state/vs/0": {
        "rt": ["x.com.samsung.da.hass.state"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.hassState": "00000000",
        "x.com.samsung.da.hassencryptversion": "1.0|00000000",
    },
    "/mot/setting/vs/0": {
        "rt": ["x.com.samsung.da.mot.setting"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.pincode": "**REDACTED**",
    },
    "/noise/diagnosis/vs/0": {
        "rt": ["noise.diagnosis"],
        "if": ["oic.if.a"],
        "currentStatus": "idle",
    },
    "/rm/eventupdate/vs/0": {
        "rt": ["eventupdate"],
        "if": ["oic.if.a"],
    },
    "/rm/micomdata/vs/0": {
        "rt": ["x.com.samsung.da.rm.micomdata"],
        "if": ["oic.if.a"],
    },
    "/rm/screen/vs/0": {
        "rt": ["x.com.samsung.da.rm.screen"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.rm.image": {
            "x.com.samsung.width": 540,
            "x.com.samsung.height": 960,
        },
        "x.com.samsung.da.rm.capture": {"x.com.samsung.status": "disable"},
        "x.com.samsung.da.rm.touch": {
            "x.com.samsung.support": [
                "click",
                "swipe",
                "voicewakeup",
                "menu",
                "home",
                "back",
                "quickpanel",
                "engineer_mode",
            ]
        },
    },
    "/rm/state/vs/0": {
        "rt": ["x.com.samsung.da.rm.state"],
        "if": ["oic.if.a"],
        "x.com.samsung.da.rmState": "disable",
    },
    "/rm/wifi/vs/0": {
        "rt": ["x.com.samsung.da.rm.wifi"],
        "if": ["oic.if.s"],
        "x.com.samsung.rm.rssi": -62,
    },
    "/sec/mde": {
        "rt": ["x.com.samsung.mde"],
        "if": ["oic.if.baseline", "oic.if.a"],
        "x.com.samsung.mde.devicetypeinfo": {"type": 9, "icon": 2},
    },
    "/sec/mde/mirroring": {
        "rt": ["x.com.samsung.mde.mirroring"],
        "if": ["oic.if.baseline", "oic.if.a"],
    },
    "/selfhealing/session": {
        "rt": ["x.com.samsung.selfhealing.session"],
        "if": ["oic.if.baseline", "oic.if.a"],
        "x.com.samsung.selfhealing.session.expirytime": 0,
    },
}


def test_family_hub_per_href_resources_bind_unpolled_without_entities():
    resources = {**_load_device("refrigerator_25k_ref_lcd_fhub"), **_FHUB10_PER_HREF}
    reg = resolve(resources, device_types=("oic.wk.d", "oic.d.refrigerator"))
    assert reg is not None and reg.name == "refrigerator"
    unbound: list[str] = []
    tiers: dict[str, str] = {}
    bound = discover(
        resources,
        reg.capabilities,
        reg.pattern_capabilities,
        log=unbound.append,
        tier_log=tiers.__setitem__,
    )
    assert not set(_FHUB10_PER_HREF) & set(unbound)
    assert not any(b.href in _FHUB10_PER_HREF for b in bound)
    assert all(tiers[href] == "never" for href in _FHUB10_PER_HREF)
