"""The gate in front of a port search (#977): only while the host is up and its
known endpoint is gone, and failed searches back off."""

from __future__ import annotations

from dataclasses import replace

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings import port_search, probing
from custom_components.localthings.const import (
    AUTH_PSK,
    CONF_AUTH_CARRIER,
    CONF_HOST,
    CONF_PORT,
    CONF_PSK_IDENTITY,
    CONF_PSK_KEY,
    DOMAIN,
)
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.probing import HostProbe, PlaintextIdentity, SweepResult

HOST = "192.0.2.10"
STORED_PORT = 54786


def _scan(**fields) -> HostProbe:
    return replace(HostProbe(host=HOST, candidates=[], confirmed=[]), **fields)


def _silent_sweep(**verdicts) -> SweepResult:
    return SweepResult(
        live=verdicts.get("live", [49154, 49155]),
        refused=verdicts.get("refused", []),
        unreachable=verdicts.get("unreachable", []),
    )


_HELPER = PlaintextIdentity(
    device_id=None, model="", vendor_id="", firmware="", name="", device_types=("oic.wk.d",)
)


@pytest.mark.parametrize(
    ("scan", "tcp_answers", "warranted"),
    [
        # HW-Q800C: nothing answers in plaintext or DTLS, but the host refuses
        # the conventional range.
        (_scan(swept=_silent_sweep(refused=[49152])), False, True),
        # HW-Q990B: the conventional range is silent, TCP 5683 sends a RST.
        (_scan(swept=_silent_sweep()), True, True),
        # A mistyped or switched-off address.
        (_scan(swept=_silent_sweep()), False, False),
        (_scan(swept=_silent_sweep(live=[], unreachable=[49152])), True, False),
        # #1336: 5683 answered from a helper stack, and multicast found no
        # appliance behind it.
        (
            _scan(
                confirmed=[54552],
                advertised=(54552,),
                plaintext=_HELPER,
                plaintext_port=5683,
                typeless_stack=True,
            ),
            False,
            True,
        ),
        # The device named its port: nothing to search for.
        (_scan(confirmed=[49154], advertised=(49154,), plaintext_port=5683), True, False),
        # A flat AV board that advertises nothing but answers a ClientHello.
        (_scan(confirmed=[49155]), True, False),
        (_scan(legacy_http=True), True, False),
    ],
)
def test_setup_searches_only_a_live_host_nothing_named_a_port_for(
    monkeypatch, scan, tcp_answers, warranted
) -> None:
    monkeypatch.setattr(port_search, "_answers_tcp", lambda host: tcp_answers)
    assert port_search.warranted_at_setup(scan) is warranted


def _host(monkeypatch, refused: set[int]) -> None:
    monkeypatch.setattr(port_search, "_refused", lambda host, ports: frozenset(refused & {*ports}))


@pytest.mark.parametrize(
    ("refused", "warranted"),
    [
        # Power cycle: the stored socket is gone and the OCF stack is up.
        ({STORED_PORT}, True),
        # Standby, a transient, or off: the stored port is silent.
        (set(), False),
        # Up, but the OCF stack isn't yet.
        ({STORED_PORT, 5683}, False),
    ],
)
def test_reconnect_searches_only_when_the_stored_port_is_gone(
    monkeypatch, refused, warranted
) -> None:
    _host(monkeypatch, refused)
    assert port_search.ReconnectGate().warranted(HOST, STORED_PORT, 0.0) is warranted


def test_reconnect_waits_for_the_ocf_stack_then_falls_back_to_a_fixed_wait(monkeypatch) -> None:
    gate = port_search.ReconnectGate()
    _host(monkeypatch, {STORED_PORT, 5683})
    assert not gate.warranted(HOST, STORED_PORT, 0.0)
    assert not gate.warranted(HOST, STORED_PORT, 299.0)
    assert gate.warranted(HOST, STORED_PORT, 300.0)


def test_a_device_going_silent_again_restarts_the_wait(monkeypatch) -> None:
    gate = port_search.ReconnectGate()
    _host(monkeypatch, {STORED_PORT, 5683})
    assert not gate.warranted(HOST, STORED_PORT, 0.0)
    _host(monkeypatch, set())
    assert not gate.warranted(HOST, STORED_PORT, 200.0)
    _host(monkeypatch, {STORED_PORT, 5683})
    # Seen up again at 300 s: the wait counts from there.
    assert not gate.warranted(HOST, STORED_PORT, 300.0)
    assert not gate.warranted(HOST, STORED_PORT, 599.0)
    assert gate.warranted(HOST, STORED_PORT, 600.0)


def test_failed_searches_back_off_doubling_then_stop(monkeypatch, caplog) -> None:
    _host(monkeypatch, {STORED_PORT})
    asked: list[int] = []
    real = port_search._refused

    def _counting(host, ports):
        asked.append(1)
        return real(host, ports)

    monkeypatch.setattr(port_search, "_refused", _counting)
    gate = port_search.ReconnectGate()

    now = 0.0
    for wait in (300.0, 600.0, 1200.0, 2400.0):
        gate.record(HOST, False, now)
        before = len(asked)
        assert not gate.warranted(HOST, STORED_PORT, now + wait - 1)
        assert len(asked) == before  # backing off costs no datagrams
        now += wait
        assert gate.warranted(HOST, STORED_PORT, now)

    gate.record(HOST, False, now)
    assert not gate.warranted(HOST, STORED_PORT, now + 1e9)

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 5
    assert "(1/5); next search in 300 s" in warnings[0]
    assert "(4/5); next search in 2400 s" in warnings[3]
    assert "(5/5); not searching again" in warnings[4]


def test_a_find_clears_the_back_off(monkeypatch) -> None:
    _host(monkeypatch, {STORED_PORT})
    gate = port_search.ReconnectGate()
    for _ in range(4):
        gate.record(HOST, False, 0.0)
    gate.record(HOST, True, 0.0)
    assert gate.warranted(HOST, STORED_PORT, 1.0)


def _coordinator(hass: HomeAssistant) -> LocalThingsCoordinator:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: HOST,
            CONF_PORT: STORED_PORT,
            CONF_AUTH_CARRIER: AUTH_PSK,
            CONF_PSK_IDENTITY: "1a2b3c4d-5e6f-4a1b-8c9d-aebfc1d2e3f4",
            CONF_PSK_KEY: "00112233445566778899aabbccddeeff",
        },
        version=4,
    )
    entry.add_to_hass(hass)
    return LocalThingsCoordinator(hass, entry)


@pytest.mark.parametrize(
    ("lookup", "checked"),
    [
        # Nothing advertised and nothing found: the gate is asked.
        ((None, False), True),
        # The device advertised its ports, so it is on the network.
        ((None, True), False),
        ((41820, True), False),
    ],
)
async def test_a_lookup_that_found_nothing_asks_the_gate_off_the_session_lock(
    hass: HomeAssistant, monkeypatch, lookup, checked
) -> None:
    coordinator = _coordinator(hass)
    monkeypatch.setattr(probing, "moved_secure_port", lambda *args, **kwargs: lookup)
    asked: list[tuple] = []
    monkeypatch.setattr(
        coordinator._search_gate, "warranted", lambda *args: asked.append(args) or False
    )

    async with coordinator._session_lock:
        await hass.async_add_executor_job(coordinator._rediscover_port, STORED_PORT)
        await hass.async_block_till_done(wait_background_tasks=True)
        # Ran while the lock was held elsewhere.
        assert [args[:2] for args in asked] == ([(HOST, STORED_PORT)] if checked else [])


async def test_closing_stops_a_gate_check(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)
    await coordinator.async_close()
    coordinator._start_search_gate(STORED_PORT)
    assert coordinator._search_gate_task is None
