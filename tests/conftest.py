import importlib
import sys
from importlib.util import find_spec

import pytest

from scripts.device_fixtures import FIXTURES as FIXTURES
from scripts.device_fixtures import FakeCoapSession as FakeCoapSession
from scripts.device_fixtures import fixture_names, load_fixture, run_discovery

# The oldest supported core predates pytest-homeassistant; its harness is the
# same package under its former name (the min-core group in pyproject.toml).
if find_spec("pytest_homeassistant") is None:
    for _module in ("", ".common", ".components", ".components.recorder.common"):
        sys.modules[f"pytest_homeassistant{_module}"] = importlib.import_module(
            f"pytest_homeassistant_custom_component{_module}"
        )


@pytest.fixture(autouse=True)
def _no_live_port_rediscovery(monkeypatch):
    """A failed handshake asks the device which port it moved to, over the
    real network. Tests that drive a failed connect would otherwise wait out
    that lookup against an address nothing answers on."""
    monkeypatch.setattr(
        "custom_components.localthings.probing.moved_secure_port",
        lambda host, current, device_id=None, *, probe_scan=False, include_current=False: (
            None,
            False,
        ),
    )


@pytest.fixture(autouse=True)
def _no_live_search_gate(monkeypatch):
    """The port search and its gate ask the host over the real network; tests
    that reach them get a host that answers nothing."""
    monkeypatch.setattr(
        "custom_components.localthings.port_search._refused", lambda host, ports: frozenset()
    )
    monkeypatch.setattr(
        "custom_components.localthings.port_search._answers_tcp", lambda host: False
    )
    monkeypatch.setattr(
        "custom_components.localthings.port_search.search",
        lambda host, device_id=None, cancel=None, *, slow=False: None,
    )


@pytest.fixture(autouse=True)
def _no_write_delays(monkeypatch):
    """Real-time waits around a write: the read-back of one sent with Remote
    Control off (coordinator._took_effect), and the WindFree one below."""
    monkeypatch.setattr(
        "custom_components.localthings.coordinator.LocalThingsCoordinator._CONFIRM_DELAY_S", 0.0
    )
    # The WindFree token's wait for a legacy board to settle into Cool.
    monkeypatch.setattr("custom_components.localthings.climate._NANO_AFTER_MODE_DELAY", 0)


def _load_device(name: str) -> dict[str, dict]:
    return load_fixture(name).resources


def _load_device_full(name: str):
    """`(resources, oic_res, seeds)`: what a FakeCoapSession and _discover_full
    need to run a composite device. The last two are empty for most fixtures."""
    fixture = load_fixture(name)
    return fixture.resources, fixture.oic_res, fixture.seeds


def linked_parent(hass, info) -> tuple[str, str] | None:
    """The identifier of the device `info` links under, or None if unlinked.

    device_info_for names the parent by identifier or by registry id
    depending on the core (see custom_components/localthings/devices.py);
    reading it back through the registry keeps a test asserting the link
    itself rather than which spelling the installed HA wanted.
    """
    from homeassistant.helpers import device_registry as dr

    from custom_components.localthings.devices import device_info_get

    if (parent := device_info_get(info, "via_device")) is not None:
        return parent
    if (device_id := device_info_get(info, "via_device_id")) is None:
        return None
    row = dr.async_get(hass).async_get(device_id)
    return next(iter(row.identifiers)) if row is not None else None


def _discover_full(resources, oic_res, seeds, device_types=()):
    """run_discovery as `(bound, materialized, skipped, resources, device_type)`."""
    found = run_discovery(resources, oic_res, seeds, device_types)
    return found.bound, found.materialized, found.skipped, found.resources, found.device_type


@pytest.fixture
def dishwasher_resources() -> dict[str, dict]:
    return _load_device("dishwasher")


@pytest.fixture
def fridge_resources() -> dict[str, dict]:
    return _load_device("refrigerator")


@pytest.fixture
def washer_resources() -> dict[str, dict]:
    return _load_device("washer")


@pytest.fixture
def all_device_fixtures() -> dict[str, dict[str, dict]]:
    """Every scrubbed device dump, keyed by fixture name.

    For invariants that must hold across the whole corpus rather than for one
    device -- so a newly added dump exercises them automatically.
    """
    return {name: _load_device(name) for name in fixture_names()}
