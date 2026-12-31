"""The first time a TV comes on after a restart with it off."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from smartthings_local.errors import SessionTimeoutError

from custom_components.localthings.const import CONF_MAC, DOMAIN, SUMMARY_INTERVAL_S
from custom_components.localthings.registry.subdevices import MAIN
from tests.localthings.test_tv_media_player_tu7172 import _IDENTITY, MOCK_TV_DI, FakeTvSession
from tests.localthings.test_tv_turn_on_fast import SWITCH, _player_state, _transport
from tests.localthings.test_tv_wake_on_lan import TV_MAC, _load_while_off, _tv_entry

COORDINATOR = "custom_components.localthings.coordinator"
DIAGNOSE = "smartthings_local.protocol.dtls_probe.diagnose_dtls_handshake"


@pytest.fixture
async def loaded_off(hass: HomeAssistant):
    entry = _tv_entry(hass, **{CONF_MAC: TV_MAC})
    await _load_while_off(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert coordinator.rehydrated
    assert _player_state(hass) == "off"
    return coordinator


async def test_it_shows_on_from_its_switch_read(hass: HomeAssistant, loaded_off) -> None:
    session = _proving()
    lists = loaded_off.capability_canonical(MAIN)
    assert len(lists) > 1
    with _transport(session):
        await loaded_off.async_refresh()
        await hass.async_block_till_done()

        assert session.reads == ["/oic/d", SWITCH]
        assert _player_state(hass) == "on"
        assert loaded_off.rehydrated
        assert loaded_off.update_interval == timedelta(
            seconds=loaded_off.av.coming_on.FULL_READ_SOON_S
        )
        # Its lists still come from the snapshot, not from one resource.
        assert loaded_off.capability_canonical(MAIN) == lists
        # Nothing else has answered yet.
        others = [s for s in hass.states.async_all() if s.domain not in ("media_player", "remote")]
        assert {s.state for s in others} <= {"unavailable", "unknown"}

        await loaded_off.async_refresh()
        await hass.async_block_till_done()

    assert not loaded_off.rehydrated
    assert loaded_off.update_interval == timedelta(seconds=SUMMARY_INTERVAL_S)
    assert _player_state(hass) == "playing"


async def test_the_switch_read_takes_rt_and_if_from_oic_res(
    hass: HomeAssistant, loaded_off
) -> None:
    """A QE65Q6FNA names them nowhere else (#1365)."""
    session = _proving()
    links = [
        {"href": href, "rt": rep["rt"], "if": rep.get("if", ["oic.if.a"])}
        for href, rep in session.resources.items()
        if rep.get("rt") and not href.startswith("/oic/")
    ]
    session.resources = {
        href: {k: v for k, v in rep.items() if k not in ("rt", "if")}
        for href, rep in session.resources.items()
    }
    with (
        _transport(session),
        patch.object(loaded_off, "_oic_res", return_value=links),
    ):
        await loaded_off.async_refresh()
        assert loaded_off.resource(SWITCH)["rt"] == ["oic.r.switch.binary"]

        await loaded_off.async_refresh()
        await hass.async_block_till_done()

    assert not loaded_off.rehydrated
    assert loaded_off.resource(SWITCH)["rt"] == ["oic.r.switch.binary"]
    assert _player_state(hass) == "playing"


async def test_a_short_full_read_leaves_it_on(hass: HomeAssistant, loaded_off) -> None:
    session = FakeTvSession()
    full = session.resources
    session.resources = {SWITCH: full[SWITCH]}
    with _transport(session):
        await loaded_off.async_refresh()
        for _ in range(2):
            await loaded_off.async_refresh()
            assert _player_state(hass) == "on"
            assert loaded_off.rehydrated
            assert loaded_off.update_interval == timedelta(seconds=SUMMARY_INTERVAL_S)

        session.resources = full
        await loaded_off.async_refresh()

    assert not loaded_off.rehydrated


async def test_it_shows_off_again_when_it_goes_off_before_the_full_read(
    hass: HomeAssistant, loaded_off, caplog
) -> None:
    session = FakeTvSession()
    with _transport(session):
        await loaded_off.async_refresh()
        assert _player_state(hass) == "on"
        session.resources[SWITCH] = {"value": False}
        await loaded_off.async_refresh()
        await hass.async_block_till_done()
        assert _player_state(hass) == "off"
        assert "Error fetching" not in caplog.text

        session.resources[SWITCH] = {"value": True}
        session.reads.clear()
        await loaded_off.async_refresh()

    assert session.reads == [SWITCH]
    assert _player_state(hass) == "on"


async def test_in_standby_it_stays_off(hass: HomeAssistant, loaded_off) -> None:
    session = FakeTvSession()
    session.resources[SWITCH] = {"value": False}
    with _transport(session):
        await loaded_off.async_refresh()

    assert _player_state(hass) == "off"
    assert not loaded_off.awake_only


@pytest.mark.parametrize("device_id", [None, "11111111-2222-3333-4444-555555555555"])
async def test_an_unproven_device_is_read_in_full_first(
    hass: HomeAssistant, loaded_off, device_id
) -> None:
    session = FakeTvSession()
    with (
        _transport(session),
        patch(
            "custom_components.localthings.coordinator.read_identity",
            return_value=replace(_IDENTITY, device_id=device_id),
        ),
        patch.object(loaded_off, "_check_device_binding"),
    ):
        await loaded_off.async_refresh()

    assert not loaded_off.awake_only
    assert len(set(session.reads)) > 2


# --- what a TV coming on is read for first ---------------------------------


def _proving(di: str = MOCK_TV_DI) -> FakeTvSession:
    """A TV that answers /oic/d itself, not only through read_identity."""
    session = FakeTvSession()
    session.resources["/oic/d"] = {"di": di, "rt": ["oic.wk.d", "oic.d.tv"], "n": "TV"}
    return session


@pytest.mark.parametrize("answers", [True, False])
async def test_the_rest_of_its_identity_is_read_with_the_full_read(
    hass: HomeAssistant, loaded_off, answers
) -> None:
    session = _proving()
    links = [*_IDENTITY.raw["/oic/res"], {"href": "/new/vs/0"}]
    if answers:
        session.resources["/oic/p"] = {"mnmo": "NEW"}
    read = session.read

    def read_links(path, timeout=None):
        code, body = read(path, timeout)
        return (0x45, links) if answers and list(path) == ["oic", "res"] else (code, body)

    session.read = read_links
    with _transport(session):
        await loaded_off.async_refresh()
        assert _player_state(hass) == "on"
        assert not {"/oic/p", "/oic/res"} & set(session.reads)

        await loaded_off.async_refresh()
        assert {"/oic/p", "/oic/res"} <= set(session.reads)

    # Without an answer, what was held stays.
    assert loaded_off._identity.model == ("NEW" if answers else _IDENTITY.model)
    assert loaded_off._oic_res() == (links if answers else _IDENTITY.raw["/oic/res"])
    assert ("/new/vs/0" in session.reads) is answers
    assert not loaded_off.rehydrated


async def test_another_device_id_is_read_in_full_and_refused(
    hass: HomeAssistant, loaded_off
) -> None:
    other = "11111111-2222-3333-4444-555555555555"
    with (
        _transport(_proving(other)),
        patch(
            f"{COORDINATOR}.read_identity", return_value=replace(_IDENTITY, device_id=other)
        ) as full,
    ):
        await loaded_off.async_refresh()

    full.assert_called()
    assert _player_state(hass) == "off"


# --- a command during the first full read ----------------------------------


@pytest.mark.parametrize("asked_at", ["/oic/p", "/oic/res", None])
async def test_a_turn_off_during_the_first_full_read_does_not_wait_for_it(
    hass: HomeAssistant, loaded_off, asked_at
) -> None:
    session = _proving()
    advertised = len(session.resources)
    player = hass.states.async_all("media_player")[0].entity_id
    read, write = session.read, session.write
    started = asyncio.Event()
    loop = asyncio.get_running_loop()
    reading_all = threading.Event()
    asked: list[int] = []
    written: list[int] = []

    def slow_read(path, timeout=None):
        href = "/" + "/".join(path)
        if reading_all.is_set() and (
            href == asked_at or (asked_at is None and len(session.reads) == 6)
        ):
            loop.call_soon_threadsafe(started.set)
        time.sleep(0.05)
        return read(path, timeout)

    def counted_write(path, body, timeout=None):
        written.append(len(session.reads))
        return write(path, body, timeout)

    session.read, session.write = slow_read, counted_write
    with _transport(session):
        await loaded_off.async_refresh()
        session.reads.clear()
        reading_all.set()
        full = asyncio.create_task(loaded_off.async_refresh())
        async with asyncio.timeout(5):
            await started.wait()
            asked.append(len(session.reads))
            await hass.services.async_call(
                "media_player", "turn_off", {"entity_id": player}, blocking=True
            )
            await full

    assert (["sec", "tv", "switch", "binary"], {"value": False}) in session.writes
    # Only the read in flight went out between the request and the write.
    assert written[0] - asked[0] <= 1
    # The TV is going off: what was left isn't waited out.
    assert len(session.reads) < advertised
    assert _player_state(hass) == "off"
    assert loaded_off.rehydrated


# --- a TV that isn't ready for the first read of its switch ----------------


def _silent_at_first(times: int) -> FakeTvSession:
    session = _proving()
    read, left = session.read, [times]

    def late_read(path, timeout=None):
        if "/" + "/".join(path) == SWITCH and left[0]:
            left[0] -= 1
            session.reads.append(SWITCH)
            raise SessionTimeoutError()
        return read(path, timeout)

    session.read = late_read
    return session


@pytest.mark.parametrize("silent", [1, 2])
async def test_a_switch_read_that_times_out_is_asked_again_before_the_full_read(
    hass: HomeAssistant, loaded_off, silent
) -> None:
    session = _silent_at_first(silent)
    with _transport(session):
        await loaded_off.async_refresh()

    assert session.reads == ["/oic/d", *[SWITCH] * (silent + 1)]
    assert _player_state(hass) == "on"
    assert loaded_off.awake_only


async def test_a_switch_that_never_answers_leaves_it_off(hass: HomeAssistant, loaded_off) -> None:
    session = _silent_at_first(1000)
    with _transport(session):
        await loaded_off.async_refresh()

    assert set(session.reads) == {"/oic/d", SWITCH}
    assert not loaded_off.awake_only
    assert _player_state(hass) == "off"
