"""With its option on, a TV subscribes the hrefs it pushes changes of, and keeps
polling as before."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import types
from typing import cast
from unittest.mock import patch

import cbor2
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from smartthings_local.ocf.state_cache import StateCache

from custom_components.localthings import observe
from custom_components.localthings.const import (
    CONF_CAMERA_CASTING,
    CONF_PUSH_INPUT_CHANGES,
    DOMAIN,
)
from custom_components.localthings.observe import MODE_PARTIAL, MODE_POLL, ObserveManager
from custom_components.localthings.registry.by_type import _REGISTRY_BY_KEY
from custom_components.localthings.sensor import LocalThingsConnectionModeSensor
from tests.localthings.test_observe import _NullDescriptor
from tests.localthings.test_soundbar import _mock_entry, _setup_soundbar
from tests.localthings.test_tv_announce import _entry
from tests.localthings.test_tv_media_player_tu7172 import _IDENTITY, FakeTvSession, _setup_tv

PUSHED = ["/sec/tv/contentinfo", "/sec/tv/inputsource"]
INPUT = "/sec/tv/inputsource"
CONTENT = "/sec/tv/contentinfo"
_MODE = "x.com.samsung.tv.currentMode"
HELD = {INPUT: {_MODE}}


class _Recording(FakeTvSession):
    def __init__(self) -> None:
        super().__init__()
        self.subscribed: list[str] = []
        self.unsubscribed: list[str] = []
        self.refreshed: list[list[str]] = []
        self.refuse: set[str] = set()

    def subscribe(self, path_segs, *, query=()):
        href = "/" + "/".join(path_segs)
        if href in self.refuse:
            raise TimeoutError(href)
        self.subscribed.append(href)
        return b"\x01"

    def unsubscribe(self, path_segs):
        self.unsubscribed.append("/" + "/".join(path_segs))
        return 1

    def refresh_observes(self, paths):
        self.refreshed.append(["/" + "/".join(path) for path in paths])


async def _setup(hass: HomeAssistant, *, push: bool = True):
    entry = _entry(hass)
    if push:
        hass.config_entries.async_update_entry(entry, options={CONF_PUSH_INPUT_CHANGES: True})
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
    assert coordinator._observe.mode == MODE_PARTIAL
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

    # From a worker thread, as the session's reader thread delivers it.
    await hass.async_add_executor_job(
        coordinator._observe.on_notification,
        INPUT,
        cbor2.dumps({"x.com.samsung.tv.currentMode": "HDMI1"}),
    )
    await hass.async_block_till_done()

    state = hass.states.get(player)
    assert state is not None
    assert state.attributes["source"] == "HDMI 1"


@pytest.mark.parametrize("family", ["monitor", "projector"])
async def test_another_family_subscribes_nothing(hass: HomeAssistant, family: str) -> None:
    coordinator, session = await _setup(hass)
    coordinator.device_type_name = family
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
        # Before anything else runs: a TV that came back is polled again at
        # once, and that cycle may subscribe.
        on_recovery = list(pushing.subscribed)
        await hass.async_block_till_done()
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


async def test_a_tv_session_holding_its_relations_reads_partial(hass: HomeAssistant) -> None:
    coordinator, _session = await _setup(hass)
    assert coordinator.observe_mode == MODE_PARTIAL

    await hass.async_add_executor_job(coordinator._close_session)

    assert coordinator.observe_mode == MODE_POLL


async def test_a_session_that_holds_nothing_stays_on_polling(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await hass.async_add_executor_job(coordinator._close_session)
    fresh = _fresh(coordinator, session)
    fresh.refuse = set(PUSHED)

    await coordinator.async_refresh()

    assert coordinator.observe_mode == MODE_POLL
    assert coordinator._observe.partial_hrefs == frozenset()


async def test_a_new_session_after_a_close_holds_the_relations_again(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await hass.async_add_executor_job(coordinator._close_session)
    fresh = _fresh(coordinator, session)

    await coordinator.async_refresh()

    assert fresh.subscribed == PUSHED
    assert coordinator._observe.partial_hrefs == frozenset(PUSHED)
    assert coordinator.observe_mode == MODE_PARTIAL


async def test_the_connection_mode_sensor_states_partial(hass: HomeAssistant, monkeypatch) -> None:
    monkeypatch.setattr(
        LocalThingsConnectionModeSensor, "_attr_entity_registry_enabled_default", True
    )
    await _setup(hass)

    states = [s for s in hass.states.async_all("sensor") if s.entity_id.endswith("connection_mode")]
    assert [s.state for s in states] == ["partial"]


async def test_a_partial_mode_transition_is_not_logged_at_info(hass: HomeAssistant, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.localthings")
    coordinator, _session = await _setup(hass)
    await hass.async_add_executor_job(coordinator._close_session)

    transitions = [r for r in caplog.records if "observe-mode transition" in r.getMessage()]
    assert transitions
    assert all(r.levelno == logging.DEBUG for r in transitions)


def test_a_held_href_takes_pushes_past_an_isolating_tap() -> None:
    manager = ObserveManager(StateCache(_NullDescriptor()))
    session = _Recording()
    tap = manager.reserve_tap(INPUT, limit=10, isolate=True)
    assert tap is not None
    manager.start_tap(tap)

    manager.enter_partial_mode(session, HELD)
    manager.on_notification(INPUT, cbor2.dumps({"x.com.samsung.tv.currentMode": "HDMI1"}))

    assert manager.cache.get(INPUT) == {"x.com.samsung.tv.currentMode": "HDMI1"}


def test_a_family_with_pushed_hrefs_has_no_observe_tiers() -> None:
    """Observe mode and partial mode share ObserveManager.mode."""
    assert not [
        name
        for name, registry in _REGISTRY_BY_KEY.items()
        if registry.pushed_hrefs and registry.subscribe_tiers
    ]


def test_only_the_tv_family_subscribes_pushed_hrefs() -> None:
    families = {
        name: registry.pushed_hrefs
        for name, registry in _REGISTRY_BY_KEY.items()
        if registry.pushed_hrefs
    }
    assert families == {"tv": {CONTENT: frozenset(), INPUT: frozenset({_MODE})}}


async def test_push_is_off_by_default(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass, push=False)

    await coordinator.async_refresh()

    assert session.subscribed == []
    assert coordinator.observe_mode == MODE_POLL


async def _options_menu(hass: HomeAssistant, entry) -> list[str]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    hass.config_entries.options.async_abort(result["flow_id"])
    return list(cast(list[str], result.get("menu_options")))


async def _set_push(hass: HomeAssistant, entry, enabled: bool) -> None:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "push_input_changes"}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_PUSH_INPUT_CHANGES: enabled}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


async def test_the_option_is_offered_on_a_tv_only(hass: HomeAssistant) -> None:
    coordinator, _session = await _setup(hass, push=False)
    assert "push_input_changes" in await _options_menu(hass, coordinator._entry)

    soundbar = _mock_entry(hass)
    await _setup_soundbar(hass, soundbar)
    assert "push_input_changes" not in await _options_menu(hass, soundbar)


async def test_the_option_form_shows_the_saved_value(hass: HomeAssistant) -> None:
    coordinator, _session = await _setup(hass)
    result = await hass.config_entries.options.async_init(coordinator._entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "push_input_changes"}
    )

    data_schema = result["data_schema"]
    assert data_schema is not None
    [marker] = [m for m in data_schema.schema if m == CONF_PUSH_INPUT_CHANGES]
    assert marker.default() is True
    hass.config_entries.options.async_abort(result["flow_id"])


async def test_turning_it_on_holds_the_relations_from_the_next_poll(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass, push=False)

    await _set_push(hass, coordinator._entry, True)
    assert session.subscribed == []
    await coordinator.async_refresh()

    assert session.subscribed == PUSHED
    assert coordinator.observe_mode == MODE_PARTIAL


async def test_turning_it_off_deregisters_the_relations_at_once(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    assert session.subscribed == PUSHED

    await _set_push(hass, coordinator._entry, False)

    assert session.unsubscribed == PUSHED
    assert coordinator._observe.partial_hrefs == frozenset()
    assert coordinator.observe_mode == MODE_POLL
    await coordinator.async_refresh()
    assert session.subscribed == PUSHED


async def test_turning_it_on_again_holds_them_on_the_same_session(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await _set_push(hass, coordinator._entry, False)

    await _set_push(hass, coordinator._entry, True)
    await coordinator.async_refresh()

    assert session.subscribed == PUSHED + PUSHED
    assert coordinator.observe_mode == MODE_PARTIAL


class _Held(_Recording):
    """Subscribing waits for `go`, as a poll's paced subscribes take time."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.go = threading.Event()

    def subscribe(self, path_segs, *, query=()):
        self.entered.set()
        assert self.go.wait(5)
        return super().subscribe(path_segs, query=query)


async def test_turning_it_off_while_a_poll_subscribes_releases_them(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    await hass.async_add_executor_job(coordinator._close_session)
    held = _Held()
    held.resources = session.resources
    coordinator._session = held
    poll = asyncio.get_running_loop().create_task(coordinator.async_refresh())
    assert await hass.async_add_executor_job(held.entered.wait, 5)

    hass.config_entries.async_update_entry(
        coordinator._entry, options={CONF_PUSH_INPUT_CHANGES: False}
    )
    await asyncio.sleep(0.05)
    held.go.set()
    async with asyncio.timeout(5):
        await poll
    await hass.async_block_till_done()

    assert held.unsubscribed == PUSHED
    assert coordinator._observe.partial_hrefs == frozenset()
    assert coordinator.observe_mode == MODE_POLL


async def test_another_family_releases_without_waiting_for_the_session(
    hass: HomeAssistant,
) -> None:
    """An options save of any other device never waits for its poll."""
    soundbar = _mock_entry(hass)
    await _setup_soundbar(hass, soundbar)
    coordinator = hass.data[DOMAIN][soundbar.entry_id]

    async with coordinator._session_lock, asyncio.timeout(1):
        await coordinator.async_release_pushed_hrefs()


@pytest.mark.parametrize("family", ["monitor", "projector"])
async def test_the_option_is_not_offered_on_a_tv_board_family(
    hass: HomeAssistant, family: str
) -> None:
    coordinator, _session = await _setup(hass, push=False)
    coordinator.device_type_name = family

    assert "push_input_changes" not in await _options_menu(hass, coordinator._entry)


async def test_another_options_save_leaves_the_relations_alone(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)

    result = await hass.config_entries.options.async_init(coordinator._entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "camera_casting"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_CAMERA_CASTING: True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert session.unsubscribed == []
    assert coordinator._observe.partial_hrefs == frozenset(PUSHED)


async def _read_then_poll(coordinator, href: str = INPUT) -> None:
    """A sub-poll's read of `href`, then the summary poll that holds the relations."""
    await coordinator._async_read_per_href([href], {"timeout": 1.0, "budget": 5.0})
    await coordinator.async_refresh()


async def test_an_unpushed_change_observes_that_href_again(hass: HomeAssistant) -> None:
    """Another observer (the SmartThings cloud) took the relation over."""
    coordinator, session = await _setup(hass)
    session.resources[INPUT] = {**session.resources[INPUT], _MODE: "HDMI1"}

    await _read_then_poll(coordinator)

    assert session.refreshed == [PUSHED]
    assert session.subscribed == PUSHED


async def test_a_renamed_input_observes_nothing_again(hass: HomeAssistant) -> None:
    """The TV renames an input (an HDMI device's own name) without a push."""
    coordinator, session = await _setup(hass)
    rep = session.resources[INPUT]
    session.resources[INPUT] = {
        **rep,
        "x.com.samsung.tv.supportedModes": [
            {**mode, "x.com.samsung.tv.name": "AVR"}
            for mode in rep["x.com.samsung.tv.supportedModes"]
        ],
    }

    await _read_then_poll(coordinator)

    assert session.refreshed == []
    assert coordinator.resource(INPUT) == session.resources[INPUT]


async def test_content_info_changing_unpushed_observes_nothing_again(
    hass: HomeAssistant,
) -> None:
    coordinator, session = await _setup(hass)
    session.resources[CONTENT] = {**session.resources[CONTENT], "x.com.samsung.tv.title": "News"}

    await _read_then_poll(coordinator, CONTENT)

    assert session.refreshed == []


async def test_a_pushed_change_observes_nothing_again(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    session.resources[INPUT] = {**session.resources[INPUT], _MODE: "HDMI1"}
    await hass.async_add_executor_job(
        coordinator._observe.on_notification, INPUT, cbor2.dumps({_MODE: "HDMI1"})
    )

    await _read_then_poll(coordinator)

    assert session.refreshed == []


async def test_an_unheld_href_changing_observes_nothing_again(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)
    fresh = _fresh(coordinator, session)
    fresh.refuse = {INPUT}
    await coordinator.async_refresh()
    assert coordinator._observe.partial_hrefs == frozenset({"/sec/tv/contentinfo"})
    fresh.resources[INPUT] = {**fresh.resources[INPUT], _MODE: "HDMI1"}

    await _read_then_poll(coordinator)

    assert fresh.refreshed == []


async def test_an_href_is_observed_again_at_most_once_per_interval(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator, session = await _setup(hass)
    for mode in ("HDMI1", "dtv"):
        session.resources[INPUT] = {**session.resources[INPUT], _MODE: mode}
        await _read_then_poll(coordinator)
    assert session.refreshed == [PUSHED]

    monkeypatch.setattr(observe, "PARTIAL_REHOLD_S", 0.0)
    session.resources[INPUT] = {**session.resources[INPUT], _MODE: "HDMI1"}
    await _read_then_poll(coordinator)

    assert session.refreshed == [PUSHED, PUSHED]


async def test_a_change_is_observed_again_once(hass: HomeAssistant, monkeypatch) -> None:
    monkeypatch.setattr(observe, "PARTIAL_REHOLD_S", 0.0)
    coordinator, session = await _setup(hass)
    session.resources[INPUT] = {**session.resources[INPUT], _MODE: "HDMI1"}
    await _read_then_poll(coordinator)

    await _read_then_poll(coordinator)

    assert session.refreshed == [PUSHED]


async def test_a_new_session_observes_again_without_waiting(hass: HomeAssistant) -> None:
    """The interval counts per session: a new one starts with fresh relations."""
    coordinator, session = await _setup(hass)
    session.resources[INPUT] = {**session.resources[INPUT], _MODE: "HDMI1"}
    await _read_then_poll(coordinator)
    assert session.refreshed == [PUSHED]
    await hass.async_add_executor_job(coordinator._close_session)
    fresh = _fresh(coordinator, session)
    await coordinator.async_refresh()

    fresh.resources[INPUT] = {**fresh.resources[INPUT], _MODE: "dtv"}
    await _read_then_poll(coordinator)

    assert fresh.refreshed == [PUSHED]


async def test_a_failed_observe_again_keeps_the_poll_going(hass: HomeAssistant) -> None:
    coordinator, session = await _setup(hass)

    def refuse(paths):
        raise TimeoutError("no answer")

    session.refresh_observes = refuse
    session.resources[INPUT] = {**session.resources[INPUT], _MODE: "HDMI1"}

    await _read_then_poll(coordinator)

    assert coordinator.last_update_success
    assert coordinator._observe.partial_hrefs == frozenset(PUSHED)


def test_a_new_session_forgets_the_unpushed_changes() -> None:
    manager = ObserveManager(StateCache(_NullDescriptor()))
    first, second = _Recording(), _Recording()
    manager.enter_partial_mode(first, HELD)
    manager.apply(INPUT, {_MODE: "dtv"}, source="poll")
    manager.apply(INPUT, {_MODE: "HDMI1"}, source="poll")

    manager.enter_partial_mode(second, HELD)
    manager.enter_partial_mode(second, HELD)

    assert second.refreshed == []
    assert second.subscribed == [INPUT]


def test_an_href_is_observed_again_once_the_interval_has_passed(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(
        observe, "time", types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    )
    manager = ObserveManager(StateCache(_NullDescriptor()))
    session = _Recording()
    manager.enter_partial_mode(session, HELD)
    manager.apply(INPUT, {_MODE: "dtv"}, source="poll")
    manager.apply(INPUT, {_MODE: "HDMI1"}, source="poll")
    manager.enter_partial_mode(session, HELD)
    manager.apply(INPUT, {_MODE: "dtv"}, source="poll")

    clock[0] += observe.PARTIAL_REHOLD_S - 1
    manager.enter_partial_mode(session, HELD)
    assert session.refreshed == [[INPUT]]
    clock[0] += 1
    manager.enter_partial_mode(session, HELD)

    assert session.refreshed == [[INPUT], [INPUT]]


def test_a_push_after_the_read_cancels_observing_again() -> None:
    manager = ObserveManager(StateCache(_NullDescriptor()))
    session = _Recording()
    manager.enter_partial_mode(session, HELD)
    manager.apply(INPUT, {_MODE: "dtv"}, source="poll")
    manager.apply(INPUT, {_MODE: "HDMI1"}, source="poll")
    manager.on_notification(INPUT, cbor2.dumps({_MODE: "HDMI1"}))

    manager.enter_partial_mode(session, HELD)

    assert session.refreshed == []


def test_observing_all_again_starts_every_href_s_interval() -> None:
    """A later miss on another href within the interval waits for it."""
    manager = ObserveManager(StateCache(_NullDescriptor()))
    session = _Recording()
    title = "x.com.samsung.tv.title"
    manager.enter_partial_mode(session, {CONTENT: {title}, INPUT: {_MODE}})
    manager.apply(INPUT, {_MODE: "dtv"}, source="poll")
    manager.apply(INPUT, {_MODE: "HDMI1"}, source="poll")
    manager.enter_partial_mode(session, HELD)
    assert session.refreshed == [[CONTENT, INPUT]]

    manager.apply(CONTENT, {title: "News"}, source="poll")
    manager.apply(CONTENT, {title: "Film"}, source="poll")
    manager.enter_partial_mode(session, HELD)

    assert session.refreshed == [[CONTENT, INPUT]]


def test_a_registration_reply_leaves_a_missed_push() -> None:
    """A subscription's own reply carries the state, not a pushed change."""
    manager = ObserveManager(StateCache(_NullDescriptor()))
    session = _Recording()
    manager.enter_partial_mode(session, HELD)
    manager.apply(INPUT, {_MODE: "dtv"}, source="poll")
    manager.apply(INPUT, {_MODE: "HDMI1"}, source="poll")
    manager.on_notification(INPUT, cbor2.dumps({_MODE: "HDMI1"}), registration=True)

    manager.enter_partial_mode(session, HELD)

    assert session.refreshed == [[INPUT]]


def test_an_own_write_is_not_an_unpushed_change() -> None:
    manager = ObserveManager(StateCache(_NullDescriptor()))
    session = _Recording()
    manager.enter_partial_mode(session, HELD)
    manager.apply(INPUT, {_MODE: "dtv"}, source="poll")
    manager.apply(INPUT, {_MODE: "HDMI1"}, source="optimistic")

    manager.enter_partial_mode(session, HELD)

    assert session.refreshed == []
