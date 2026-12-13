"""The Premiere projector (SP-LSP9TFAX, #1054): a Tizen TV board that names
itself x.com.st.d.projector and binds the TV's media surface."""

from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.by_type import resolve
from custom_components.localthings.registry.by_type.tv import REGISTRY as TV_REGISTRY
from custom_components.localthings.registry.discovery import discover
from tests.conftest import _load_device

NAME = "projector_sp_lsp9tfax"
DEVICE_TYPES = ("oic.wk.d", "x.com.st.d.projector")


def _bound():
    resources = _load_device(NAME)
    reg = resolve(resources, device_types=DEVICE_TYPES)
    assert reg is not None and reg.name == "projector"
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    return bound, resources, unbound


def test_routes_on_oic_d_alone():
    assert resolve(_load_device(NAME)) is None
    _bound()


def test_no_unbound_hrefs():
    _, _, unbound = _bound()
    assert unbound == []


def test_reads_the_tv_media_surface():
    bound, resources, _ = _bound()
    assert flatten(bound, resources) == {
        "media_player": "on",
        "picture_mode": "modeStandardHDR",
        "now_showing": "Freebox",
        "network_connection": "wifi",
        "channel": None,
        "open_app": None,
    }


def test_reads_as_off_in_standby():
    """In standby it still answers every read, with its switch off (#1054)."""
    resources = _load_device(f"{NAME}_standby")
    reg = resolve(resources, device_types=DEVICE_TYPES)
    assert reg is not None
    unbound = []
    bound = discover(resources, reg.capabilities, reg.pattern_capabilities, log=unbound.append)
    assert unbound == []
    state = flatten(bound, resources)
    assert state["media_player"] == "off"
    # The picture mode ids drop their HDR suffix in standby; the select's
    # options come from supportedModes, so they follow.
    assert state["picture_mode"] == "modeStandard"


def test_shares_the_tv_capabilities_but_not_its_standby_handling():
    """Standby answers every read, so the TV's awake_href, which would make
    it unavailable rather than off, is left out (#1054)."""
    reg = resolve(_load_device(NAME), device_types=DEVICE_TYPES)
    assert reg is not None
    assert reg.capabilities == TV_REGISTRY.capabilities
    assert reg.awake_href is None and not reg.read_per_href_lock
