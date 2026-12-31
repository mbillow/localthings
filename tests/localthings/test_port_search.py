"""The gate in front of a port search (#977): only while the host is up and its
known endpoint is gone, and failed searches back off."""

from __future__ import annotations

import select
import socket
import threading
import time
from dataclasses import replace

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry
from smartthings_local.protocol.coap import TYPE_NON, build_coap, parse_coap
from smartthings_local.protocol.ocf_multicast import OcfResponder

from custom_components.localthings import port_search, probing
from custom_components.localthings.const import (
    AUTH_PSK,
    CONF_AUTH_CARRIER,
    CONF_HOST,
    CONF_PORT,
    CONF_PORT_SEARCH,
    CONF_PSK_IDENTITY,
    CONF_PSK_KEY,
    DOMAIN,
    PORT_SEARCH_OFF,
    PORT_SEARCH_SLOW,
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


async def test_closing_stops_a_search(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)
    await coordinator.async_close()
    assert coordinator._search_cancel.is_set()
    coordinator._start_search(STORED_PORT)
    assert coordinator._search_task is None


MOVED_PORT = 46924
PLAINTEXT_PORT = 41353


@pytest.fixture
def power_cycled(hass: HomeAssistant, monkeypatch):
    """The stored port is refused and the OCF stack is up; a session opens only
    on `live`, and each search finds the appliance advertising MOVED_PORT."""
    coordinator = _coordinator(hass)
    live: list[int] = []
    dialled: list[int] = []
    searches: list[str] = []

    def _open(port: int, *, prove_device: bool = False) -> None:
        dialled.append(port)
        if port not in live:
            raise TimeoutError("handshake timed out")

    def _search(host, device_id=None, cancel=None, *, slow=False):
        searches.append("slow" if slow else host)
        return port_search.Found(PLAINTEXT_PORT, (MOVED_PORT,))

    async def _refresh() -> None:
        pass

    _host(monkeypatch, {STORED_PORT})
    monkeypatch.setattr(coordinator, "_open_session_retrying_collision", _open)
    monkeypatch.setattr(coordinator, "async_request_refresh", _refresh)
    monkeypatch.setattr(port_search, "search", _search)
    monkeypatch.setattr(probing, "answering_secure_ports", lambda host, skip: [])
    return coordinator, live, dialled, searches


async def test_a_find_is_followed_on_the_next_connect(hass: HomeAssistant, power_cycled) -> None:
    coordinator, live, dialled, searches = power_cycled
    live.append(MOVED_PORT)

    await coordinator._async_search(STORED_PORT)
    await hass.async_add_executor_job(coordinator._connect_session)

    assert searches == [HOST]
    # The stored port was proven gone before the search, so it isn't dialled.
    assert dialled == [MOVED_PORT]
    assert coordinator._moved_port == MOVED_PORT
    # The session proved the find, so the back-off is clear.
    assert not coordinator._search_unproven
    assert coordinator._search_gate.warranted(HOST, STORED_PORT, 0.0)


async def test_a_find_that_opens_no_session_backs_off(hass: HomeAssistant, power_cycled) -> None:
    """The plaintext stack answers but the secure side doesn't serve (a
    HW-Q990B cut off from the internet), so searching again on every lookup
    would find the same port forever."""
    coordinator, _live, _dialled, searches = power_cycled

    await coordinator._async_search(STORED_PORT)
    with pytest.raises(TimeoutError):
        await hass.async_add_executor_job(coordinator._connect_session)
    await coordinator._async_search(STORED_PORT)

    assert searches == [HOST]


@pytest.mark.parametrize(
    ("mode", "started", "searches"),
    [(PORT_SEARCH_OFF, False, []), (PORT_SEARCH_SLOW, True, ["slow"])],
)
async def test_the_port_search_option_slows_or_stops_a_search(
    hass: HomeAssistant, power_cycled, mode, started, searches
) -> None:
    coordinator, _live, _dialled, searched = power_cycled
    hass.config_entries.async_update_entry(coordinator._entry, options={CONF_PORT_SEARCH: mode})

    coordinator._start_search(STORED_PORT)
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (coordinator._search_task is not None) is started
    assert searched == searches


def test_setup_looks_again_at_the_port_a_search_found(monkeypatch) -> None:
    from custom_components.localthings import config_flow

    nothing = _scan(swept=_silent_sweep(refused=[49152]))
    looked_at: list[tuple[str, int]] = []
    monkeypatch.setattr(probing, "look", lambda host: nothing)
    monkeypatch.setattr(
        port_search,
        "search",
        lambda host, cancel=None: port_search.Found(PLAINTEXT_PORT, (MOVED_PORT,)),
    )
    monkeypatch.setattr(
        probing,
        "look_at",
        lambda host, port: looked_at.append((host, port)) or _scan(confirmed=[MOVED_PORT]),
    )

    assert config_flow._look(HOST).confirmed == [MOVED_PORT]
    assert looked_at == [(HOST, PLAINTEXT_PORT)]

    monkeypatch.setattr(port_search, "search", lambda host, cancel=None: None)
    assert config_flow._look(HOST) is nothing


def test_a_setup_closed_during_its_search_stops_there(monkeypatch, socket_enabled) -> None:
    """Closing the dialog sets the flow's event: the real search gives up
    the host at once, and the probe handshakes with nothing."""
    from custom_components.localthings import config_flow

    monkeypatch.setattr(probing, "look", lambda host: _scan(swept=_silent_sweep(refused=[49152])))
    monkeypatch.setattr(port_search, "search", _REAL_SEARCH)
    monkeypatch.setattr(port_search, "_FOUND", {})
    closed = threading.Event()
    threading.Timer(0.2, closed.set).start()
    started = time.monotonic()

    with pytest.raises(config_flow.CannotConnect, match="closed during a port search"):
        config_flow._look("127.0.0.1", closed)
    # Uncancelled, the usual ports alone take about 3 s and the range minutes.
    assert time.monotonic() - started < 1.5


def test_look_at_asks_only_the_found_port(monkeypatch) -> None:
    asked: list[int] = []

    class _Discovery:
        def __init__(self, port: int) -> None:
            self.response_received = port == PLAINTEXT_PORT
            self.ports = (MOVED_PORT,) if port == PLAINTEXT_PORT else ()

    def _discover(host, *, discovery_port, **kwargs):
        asked.append(discovery_port)
        return _Discovery(discovery_port)

    monkeypatch.setattr(
        "smartthings_local.protocol.ocf_discovery.discover_ocf_secure_ports", _discover
    )
    monkeypatch.setattr(probing, "_read_plaintext_identity", lambda host, port: None)
    monkeypatch.setattr(
        probing, "_clienthello_scan", lambda host, ports, preferred=None: [MOVED_PORT]
    )

    scan = probing.look_at(HOST, PLAINTEXT_PORT)

    assert asked == [PLAINTEXT_PORT]
    assert scan.plaintext_port == PLAINTEXT_PORT
    assert scan.advertised == (MOVED_PORT,)
    assert scan.candidates == [MOVED_PORT]


# The conftest stub replaces the search per test; these drive the real one.
_REAL_SEARCH = port_search.search
DEVICE_ID = "915bca03-9f6b-8f4f-1d74-40e81ffac92b"


class _Stacks:
    """CoAP responders on loopback: each answers any datagram with a 2.05 that
    echoes its token, except an impostor that answers with a token of its own."""

    def __init__(self, count: int) -> None:
        self.socks = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(count)]
        for sock in self.socks:
            sock.bind(("127.0.0.1", 0))
        self.ports = [sock.getsockname()[1] for sock in self.socks]
        self.impostors: set[int] = set()
        # Requests a port drops before it answers, as a busy appliance does.
        self.deaf: dict[int, int] = {}
        self.asked: list[int] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _Stacks:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()
        for sock in self.socks:
            sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            for sock in select.select(self.socks, [], [], 0.05)[0]:
                data, peer = sock.recvfrom(2048)
                port = sock.getsockname()[1]
                self.asked.append(port)
                if self.deaf.get(port, 0) > 0:
                    self.deaf[port] -= 1
                    continue
                _kind, _code, mid, token, _options, _payload = parse_coap(data)
                if port in self.impostors:
                    token = bytes(8)
                sock.sendto(build_coap(TYPE_NON, 0x45, mid, token, []), peer)


@pytest.fixture
def stacks(monkeypatch, socket_enabled):
    """Three responders, swept fast; `rt` and `di` per port are set by the test."""
    identities: dict[int, tuple[tuple[str, ...], str | None]] = {}
    read: list[int] = []

    def _read(host, port, *, timeout, retries):
        read.append(port)
        rt, di = identities.get(port, ((), None))
        return OcfResponder(
            plaintext_port=port,
            rt=rt,
            di=di,
            name=None,
            secure_ports=(MOVED_PORT,) if rt else (),
        )

    monkeypatch.setattr(port_search, "read_ocf_responder", _read)
    monkeypatch.setattr(port_search, "_FOUND", {})
    monkeypatch.setattr(port_search, "SEARCH_USUAL_RATE", 1000.0)
    monkeypatch.setattr(port_search, "SEARCH_RATES", (1000.0, 1000.0))
    monkeypatch.setattr(port_search, "SEARCH_REPLY_GRACE_S", 0.3)
    with _Stacks(3) as running:
        monkeypatch.setattr(port_search, "SEARCH_USUAL_PORTS", [])
        monkeypatch.setattr(port_search, "SEARCH_RANGE", running.ports)
        yield running, identities, read


def test_the_search_passes_over_a_helper_stack_and_an_impostor(stacks, monkeypatch) -> None:
    """#1336: a helper stack declaring no appliance type shares the address.
    Both answer in the slow pass, which ends before the appliance is asked."""
    running, identities, read = stacks
    impostor, helper, appliance = running.ports
    monkeypatch.setattr(port_search, "SEARCH_USUAL_PORTS", [impostor, helper])
    monkeypatch.setattr(port_search, "SEARCH_RANGE", [appliance])
    running.impostors.add(impostor)
    identities[helper] = (("oic.wk.d",), "helper")
    identities[appliance] = (("oic.wk.d", "oic.d.networkaudio"), DEVICE_ID)

    found = _REAL_SEARCH("127.0.0.1", DEVICE_ID)

    assert found == port_search.Found(appliance, (MOVED_PORT,))
    assert read == [helper, appliance]


@pytest.mark.parametrize(("slow", "finds"), [(False, True), (True, False)])
def test_a_slower_pass_asks_again_what_the_fast_one_missed(stacks, slow, finds) -> None:
    """#1336: a refrigerator missed most requests at 400/s and answered at
    150/s, so a pass that finds nothing is followed by a slower one; `slow`
    runs only that one."""
    running, identities, _read = stacks
    appliance = running.ports[2]
    identities[appliance] = (("oic.d.refrigerator",), None)
    running.deaf[appliance] = 1

    found = _REAL_SEARCH("127.0.0.1", slow=slow)

    assert (found == port_search.Found(appliance, (MOVED_PORT,))) is finds
    assert running.asked.count(appliance) == (1 if slow else 2)


def test_the_search_wants_the_entrys_own_device(stacks) -> None:
    running, identities, _read = stacks
    for port in running.ports:
        identities[port] = (("oic.d.networkaudio",), "another-soundbar")
    assert _REAL_SEARCH("127.0.0.1", DEVICE_ID) is None


def test_the_usual_ports_spare_the_full_range(stacks, monkeypatch) -> None:
    running, identities, _read = stacks
    usual = running.ports[0]
    identities[usual] = (("oic.d.refrigerator",), None)
    monkeypatch.setattr(port_search, "SEARCH_USUAL_PORTS", [usual])

    assert _REAL_SEARCH("127.0.0.1") == port_search.Found(usual, (MOVED_PORT,))
    assert set(running.asked) == {usual}


def test_the_last_find_is_asked_before_any_search(stacks, monkeypatch) -> None:
    running, identities, read = stacks
    appliance = running.ports[2]
    identities[appliance] = (("oic.d.networkaudio",), None)
    monkeypatch.setattr(port_search, "SEARCH_RANGE", [appliance])
    assert _REAL_SEARCH("127.0.0.1") is not None
    running.asked.clear()
    read.clear()

    assert _REAL_SEARCH("127.0.0.1") == port_search.Found(appliance, (MOVED_PORT,))
    assert running.asked == []
    assert read == [appliance]
