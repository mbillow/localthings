"""A TV subscribes the hrefs it pushes changes of, and keeps polling as before."""

from __future__ import annotations

from unittest.mock import patch

import cbor2
from homeassistant.core import HomeAssistant

from custom_components.localthings.const import DOMAIN
from custom_components.localthings.observe import MODE_POLL
from custom_components.localthings.registry.by_type import _REGISTRY_BY_KEY
from tests.localthings.test_tv_announce import _entry
from tests.localthings.test_tv_media_player_tu7172 import _IDENTITY, FakeTvSession, _setup_tv

PUSHED = ["/sec/tv/contentinfo", "/sec/tv/inputsource"]
INPUT = "/sec/tv/inputsource"


class _Recording(FakeTvSession):
    def __init__(self) -> None:
        super().__init__()
        self.subscribed: list[str] = []

        self.refuse: set[str] = set()

    def subscribe(self, path_segs, *, query=()):
        href = "/" + "/".join(path_segs)
        if href in self.refuse:
            raise TimeoutError(href)
        self.subscribed.append(href)
        return b"\x01"


async def _setup(hass: HomeAssistant):
    entry = _entry(hass)
    first = await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    session = _Recording()
    session.resources = first.resources
    coordinator._session = session
    await coordinator.async_refresh()
    return coordinator, session


def _fresh(coordinator, session: _Recording) -> _Recording:
    fresh = _Recording()
    fresh.resources = session.resources
    coordinator._session = fresh
    return fresh


async def test_a_tv_session_subscribes_its_pushed_hrefs_once(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    assert session.subscribed == PUSHED

    await coordinator.async_refresh()

    assert session.subscribed == PUSHED
    assert coordinator._observe.mode == MODE_POLL
    assert INPUT in coordinator._warm_hrefs


async def test_a_new_session_subscribes_again(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    fresh = _fresh(coordinator, session)

    await coordinator.async_refresh()

    assert fresh.subscribed == PUSHED


class _Dropped(_Recording):
    def read(self, path, timeout=None):
        raise ConnectionError("session closed")


async def test_a_reconnect_within_a_cycle_subscribes_the_new_session(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _setup(hass)
    coordinator._session = _Dropped()
    reopened = _Recording()
    reopened.resources = session.resources
    monkeypatch.setattr(coordinator, "_RECONNECT_PAUSE_S", 0)
    monkeypatch.setattr(
        coordinator, "_connect_session", lambda: setattr(coordinator, "_session", reopened)
    )

    await coordinator.async_refresh()

    assert coordinator._session is reopened
    assert reopened.subscribed == PUSHED


async def test_a_session_that_reads_standby_subscribes_nothing(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    standby = _fresh(coordinator, session)
    standby.resources["/sec/tv/switch/binary"] = {"value": False}

    await coordinator.async_refresh()

    assert standby.subscribed == []


async def test_a_pushed_input_shows_at_once(hass: HomeAssistant) -> None:
    coordinator, _session = await _setup(hass)
    player = hass.states.async_all("media_player")[0].entity_id
    state = hass.states.get(player)
    assert state is not None
    assert state.attributes["source"] == "TV"

    coordinator._observe.on_notification(
        INPUT, cbor2.dumps({"x.com.samsung.tv.currentMode": "HDMI1"})
    )
    await hass.async_block_till_done()

    state = hass.states.get(player)
    assert state is not None
    assert state.attributes["source"] == "HDMI 1"


async def test_another_family_subscribes_nothing(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    coordinator.device_type_name = "monitor"
    fresh = _fresh(coordinator, session)

    await coordinator.async_refresh()

    assert fresh.subscribed == []


async def test_a_session_without_observe_subscribes_nothing(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    fresh = _fresh(coordinator, session)
    fresh.supports_observe = False

    await coordinator.async_refresh()

    assert fresh.subscribed == []


async def test_an_href_the_tv_lacks_is_not_subscribed(hass: HomeAssistant, monkeypatch) -> None:
    coordinator, session = await _setup(hass)
    monkeypatch.setattr(coordinator, "has_href", lambda href: href != INPUT)
    fresh = _fresh(coordinator, session)

    await coordinator.async_refresh()

    assert fresh.subscribed == ["/sec/tv/contentinfo"]


async def test_a_refused_subscription_leaves_the_next_one(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    fresh = _fresh(coordinator, session)
    fresh.refuse = {"/sec/tv/contentinfo"}

    await coordinator.async_refresh()

    assert fresh.subscribed == [INPUT]
    assert coordinator.last_update_success


class _Pushing(_Recording):
    """Pushes each subscribed href's state at once, as the TV does."""

    def __init__(self, coordinator) -> None:
        super().__init__()
        self._coordinator = coordinator

    def subscribe(self, path_segs, *, query=()):
        token = super().subscribe(path_segs, query=query)
        href = "/" + "/".join(path_segs)
        rep = dict(self.resources[href])
        if href == INPUT:
            rep["x.com.samsung.tv.currentMode"] = "HDMI1"
        self._coordinator._observe.on_notification(href, cbor2.dumps(rep))
        return token


async def test_a_tv_coming_back_never_reads_unavailable(hass: HomeAssistant, monkeypatch) -> None:
    """A push in the cycle that ends a failed update would show the TV
    unavailable until the cycle ends, as after a load with the TV off."""
    coordinator, session = await _setup(hass)
    player = hass.states.async_all("media_player")[0].entity_id
    pushing = _Pushing(coordinator)
    pushing.resources = session.resources
    seen: list[str] = []
    hass.bus.async_listen(
        "state_changed",
        lambda event: (
            seen.append(event.data["new_state"].state)
            if event.data["entity_id"] == player
            else None
        ),
    )

    def dark():
        raise RuntimeError("session is closed")

    poll_once = coordinator._poll_once
    with (
        patch("custom_components.localthings.coordinator.create_transport", return_value=pushing),
        patch("custom_components.localthings.coordinator.read_identity", return_value=_IDENTITY),
    ):
        monkeypatch.setattr(coordinator, "_poll_once", dark)
        for _ in range(3):
            await coordinator.async_refresh()
        dark_state = hass.states.get(player)
        assert dark_state is not None
        assert dark_state.state == "off"
        monkeypatch.setattr(coordinator, "_poll_once", poll_once)
        coordinator.last_update_success = False  # as a load with the TV off starts
        coordinator._session = pushing
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        on_recovery = list(pushing.subscribed)
        await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert "unavailable" not in seen
    state = hass.states.get(player)
    assert state is not None
    assert state.state not in ("off", "unavailable")
    assert on_recovery == []
    assert pushing.subscribed == PUSHED


class _Unsubscribing(_Recording):
    """unsubscribe() retires every relation on the path, as the library does."""

    def __init__(self) -> None:
        super().__init__()
        self.unsubscribed: list[str] = []

    def read(self, path, timeout=None, query=(), **_kw):
        return super().read(path, timeout)

    def unsubscribe(self, path_segs):
        href = "/" + "/".join(path_segs)
        self.unsubscribed.append(href)
        self.subscribed = [h for h in self.subscribed if h != href]
        return 1


async def test_observing_a_pushed_href_leaves_its_relation_alone(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    held = _fresh(coordinator, session)
    unsubscribing = _Unsubscribing()
    unsubscribing.resources = held.resources
    coordinator._session = unsubscribing
    await coordinator.async_refresh()
    assert unsubscribing.subscribed == PUSHED

    result = await coordinator.async_observe_resource(INPUT, duration=0.05)

    assert result["already_observed"]
    assert unsubscribing.unsubscribed == []
    assert unsubscribing.subscribed == PUSHED


async def test_a_refused_subscription_is_not_held(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    fresh = _fresh(coordinator, session)
    fresh.refuse = {"/sec/tv/contentinfo"}

    await coordinator.async_refresh()

    assert coordinator._observe.coordinator_observes(INPUT)
    assert not coordinator._observe.coordinator_observes("/sec/tv/contentinfo")


async def test_closing_the_session_drops_the_held_relations(hass: HomeAssistant) -> None:
    coordinator, _session = await _setup(hass)
    assert coordinator._observe.coordinator_observes(INPUT)

    await hass.async_add_executor_job(coordinator._close_session)

    assert not coordinator._observe.coordinator_observes(INPUT)


def test_only_the_tv_family_subscribes_pushed_hrefs() -> None:
    families = {
        name: registry.pushed_hrefs
        for name, registry in _REGISTRY_BY_KEY.items()
        if registry.pushed_hrefs
    }
    assert families == {"tv": frozenset(PUSHED)}
