"""A setpoint changed on an air conditioner's own remote soon after a Home
Assistant write shows at once, instead of after the settle window (#1230)."""

import time
from unittest.mock import AsyncMock, Mock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.by_type import airconditioner
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.entities import ClimateDesc
from tests.conftest import _load_device
from tests.localthings.test_soundbar import ENTRY_DATA

DESIRED = "x.com.samsung.da.desired"
CURRENT = "x.com.samsung.da.current"
ITEMS = "x.com.samsung.da.items"
INDOOR = "/temperatures/indoor/vs/0"
VENDOR = "/temperatures/vs/0"
WIND = "/wind/strength/vs/0"
MODES = "x.com.samsung.da.modes"


def _indoor(value):
    return {DESIRED: value, CURRENT: "25"}


def _vendor(value):
    return {ITEMS: [{"x.com.samsung.da.id": "0", DESIRED: value, CURRENT: "25"}]}


@pytest.fixture
def coordinator(hass, monkeypatch):
    coordinator = LocalThingsCoordinator(
        hass, MockConfigEntry(domain="localthings", data=ENTRY_DATA)
    )
    monkeypatch.setattr(coordinator, "async_request_refresh", AsyncMock())
    coordinator._session = Mock(write=Mock(return_value=(0x44, None)))
    for href, rep in ((INDOOR, _indoor("24")), (VENDOR, _vendor("24")), (WIND, {MODES: "Auto"})):
        coordinator._observe.apply(href, rep, source="poll")
    return coordinator


@pytest.fixture
def climate():
    registry = airconditioner.REGISTRY
    bound = discover(
        _load_device("airconditioner_aim_h04n_system_ac"),
        registry.capabilities,
        registry.pattern_capabilities,
    )
    return next(b for b in bound if isinstance(b.desc, ClimateDesc))


SURFACES = pytest.mark.parametrize(
    ("kind", "href", "rep"),
    [("temperature_indoor", INDOOR, _indoor), ("temperature", VENDOR, _vendor)],
)


@SURFACES
@pytest.mark.parametrize("source", ["observe", "sweep"])
async def test_a_third_value_is_the_remotes(coordinator, climate, kind, href, rep, source) -> None:
    await coordinator.async_send_command(climate, (kind, 22))

    assert coordinator._observe.apply(href, rep("20"), source=source)
    assert coordinator.resource(href) == rep("20")
    # The window is over, so the remote can set either earlier value too.
    assert coordinator._observe.apply(href, rep("22.0"), source=source)


@SURFACES
async def test_an_echo_of_any_settling_write_is_still_dropped(
    coordinator, climate, kind, href, rep
) -> None:
    await coordinator.async_send_command(climate, (kind, 22))
    await coordinator.async_send_command(climate, (kind, 21))

    for stale in ("24", "24.0", "22", "21", ""):
        assert not coordinator._observe.apply(href, rep(stale), source="poll")
    assert coordinator.write_settling(href)


async def test_a_fan_speed_set_on_the_remote_shows(coordinator, climate) -> None:
    await coordinator.async_send_command(climate, ("fan", "High"))

    assert not coordinator._observe.apply(WIND, {MODES: "Auto"}, source="observe")
    assert coordinator._observe.apply(WIND, {MODES: "Low"}, source="observe")


async def test_a_write_that_does_not_opt_in_keeps_its_whole_window(coordinator, climate) -> None:
    """Even one the climate entity follows on the same href."""
    coordinator._observe.mark_write_pending(INDOOR, settle_s=30.0)
    await coordinator.async_send_command(climate, ("temperature_indoor", 22))

    assert not coordinator._observe.apply(INDOOR, _indoor("20"), source="observe")


async def test_an_expired_windows_values_are_forgotten(coordinator, climate, monkeypatch) -> None:
    await coordinator.async_send_command(climate, ("temperature_indoor", 22))
    later = time.monotonic() + 60
    monkeypatch.setattr("custom_components.localthings.observe.time.monotonic", lambda: later)
    await coordinator.async_send_command(climate, ("temperature_indoor", 21))

    assert coordinator._observe.apply(INDOOR, _indoor("24"), source="observe")


@SURFACES
@pytest.mark.parametrize("source", ["observe", "poll"])
async def test_a_value_from_before_the_acknowledgement_is_an_echo(
    coordinator, climate, kind, href, rep, source
) -> None:
    """The remote set 23 before Home Assistant's 22, but no poll had read it."""

    def _write(*args, **kwargs):
        assert not coordinator._observe.apply(href, rep("23"), source=source)
        return 0x44, None

    coordinator._session = Mock(write=_write)
    before = time.monotonic()
    await coordinator.async_send_command(climate, (kind, 22))

    assert not coordinator._observe.apply(href, rep("23"), source=source)
    # A sweep that began before the write and is applied after it.
    assert not coordinator._observe.apply(href, rep("23.5"), source="sweep", read_since=before)
    assert coordinator._observe.apply(href, rep("20"), source=source)


async def test_a_retried_write_shows_its_value_again(coordinator, climate, monkeypatch) -> None:
    """The window ran out during the reconnect and a poll put 24 back."""
    attempts = []

    def _write(*args, **kwargs):
        attempts.append(args)
        if len(attempts) == 1:
            with coordinator._observe._settle_lock:
                coordinator._observe._settle_until[INDOOR] = 0.0
            assert coordinator._observe.apply(INDOOR, _indoor("24"), source="poll")
            raise RuntimeError("session is closed")
        return 0x44, None

    coordinator._session = Mock(write=_write)
    monkeypatch.setattr(coordinator, "_close_session", lambda: None)
    monkeypatch.setattr(coordinator, "_RECONNECT_PAUSE_S", 0)
    await coordinator.async_send_command(climate, ("temperature_indoor", 22))

    assert len(attempts) == 2
    assert coordinator.resource(INDOOR)[DESIRED] == "22"


async def test_an_acknowledgement_does_not_cover_a_newer_write(coordinator) -> None:
    observe = coordinator._observe
    first = observe.mark_write_pending(
        INDOOR, settle_s=30, prior=_indoor("24"), written={DESIRED: "22"}
    )
    second = observe.mark_write_pending(
        INDOOR, settle_s=31, prior=_indoor("22"), written={DESIRED: "21"}
    )

    observe.write_acknowledged(INDOOR, first)
    assert not observe.apply(INDOOR, _indoor("20"), source="observe")
    observe.write_acknowledged(INDOOR, second)
    assert observe.apply(INDOOR, _indoor("19"), source="observe")
