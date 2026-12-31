"""Tests for pre-authentication host probing."""

from __future__ import annotations

import pytest


class _FakeLiveness:
    """Stands in for smartthings_local's DtlsLivenessResult. A reply is a
    HelloVerifyRequest unless a test says otherwise, and `is_dtls_server`
    keys on `response_kind`, as the real one does."""

    def __init__(
        self,
        port: int,
        responder_port: int | None,
        response_kind: str | None = None,
        alert: tuple[int, str] | None = None,
    ) -> None:
        self.port = port
        self.responder_port = responder_port
        if response_kind is None and responder_port is not None:
            response_kind = "HelloVerifyRequest"
        self.response_kind = response_kind
        self.alert = alert
        self.is_dtls_server = response_kind is not None


class _FakeProbeSet:
    """Stands in for smartthings_local's DtlsPortProbeResult."""

    def __init__(self, outcome: str, selected_port: int | None, results: tuple) -> None:
        self.outcome = outcome
        self.selected_port = selected_port
        self.results = results

    @property
    def live_ports(self) -> tuple[int, ...]:
        return tuple(r.port for r in self.results if r.is_dtls_server)

    @property
    def responder_ports(self) -> tuple[int, ...]:
        return tuple(
            dict.fromkeys(
                r.responder_port
                for r in self.results
                if r.is_dtls_server and r.responder_port is not None
            )
        )


def test_order_candidates_prefers_known_ports() -> None:
    """Live ports are ordered with the historically known DTLS ports first,
    then the rest ascending."""
    from custom_components.localthings.probing import order_candidates

    assert order_candidates([49160, 49153, 49155, 49154]) == [
        49154,
        49155,
        49153,
        49160,
    ]
    assert order_candidates([49153]) == [49153]


def test_order_candidates_puts_the_multicast_secure_port_last() -> None:
    """5684 is IoTivity classic's m4s, bound to INADDR_ANY, so it answers on
    every board in this family (issue #482). It does serve a full session
    (measured on two boards, 2026-09-21), but the advertised unicast port is
    still the device's own answer about itself, so 5684 stays a rescue, not
    a first guess."""
    from custom_components.localthings.probing import order_candidates

    assert order_candidates([5684, 46060]) == [46060, 5684]
    assert order_candidates([5684, 49155, 49152]) == [49155, 49152, 5684]


def test_find_live_ports_detects_silent_port(socket_enabled) -> None:
    """The UDP liveness sweep flags a bound-but-silent port as live and drops
    ports that refuse with ICMP port-unreachable.

    A bound, never-recv'd UDP socket stands in for a device that listens but
    stays silent (open|filtered), like the dishwasher in issue #13 on 49153.
    Two sibling ports are reserved then closed so loopback refuses datagrams
    to them, standing in for the closed ports the scan should discard.

    `socket_enabled` lifts pytest-socket's default block (the HA test harness
    disables real sockets); this test genuinely needs loopback UDP to exercise
    the ICMP-unreachable path.
    """
    import socket

    from custom_components.localthings.probing import find_live_ports

    reserve = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(3)]
    for s in reserve:
        s.bind(("127.0.0.1", 0))
    ports = [s.getsockname()[1] for s in reserve]
    live_sock, live_port = reserve[0], ports[0]
    reserve[1].close()
    reserve[2].close()
    closed_ports = ports[1:]

    try:
        result = find_live_ports(
            "127.0.0.1",
            [closed_ports[0], live_port, closed_ports[1]],
            # A silent port is only known silent once the window ends;
            # loopback refusals arrive in microseconds, so keep it short.
            0.25,
        )
    finally:
        live_sock.close()

    assert result.live == [live_port]
    # Refused, not unreachable: loopback is up and answered. That distinction
    # is what stops a wrong-but-live IP and an address with nothing on it
    # producing the same message.
    assert result.refused == sorted(closed_ports)
    assert result.unreachable == []


def test_sweep_ports_rescues_preferred_ports_the_sweep_missed(
    socket_enabled,
    monkeypatch,
) -> None:
    """Issue #192: a segregated VLAN made the ICMP-based sweep call three
    closed ports live while missing the one port (a historically confirmed
    DTLS port) that nmap showed as genuinely open|filtered. The sweep's
    verdict on a preferred port shouldn't be trusted blindly -- it must
    always come back as a candidate even if the sweep marked it dead, so the
    config flow gets a real handshake attempt against it.

    Uses an OS-assigned port monkeypatched into PREFERRED_PROBE_PORTS rather
    than the real 49154/49155, so this doesn't depend on those specific
    system ports being free on whatever machine runs the suite.
    """
    import socket

    from custom_components.localthings import probing
    from custom_components.localthings.probing import sweep_ports

    # Bind an OS-assigned port and immediately close it, same technique
    # test_find_live_ports_detects_silent_port uses for its "closed" ports --
    # once closed, loopback refuses datagrams to it, standing in for the
    # sweep wrongly ruling out a port we have strong prior evidence for.
    reserved = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    reserved.bind(("127.0.0.1", 0))
    preferred_port = reserved.getsockname()[1]
    reserved.close()
    monkeypatch.setattr(probing, "PREFERRED_PROBE_PORTS", [preferred_port])

    live_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    live_sock.bind(("127.0.0.1", 0))
    live_port = live_sock.getsockname()[1]

    try:
        sweep, candidates = sweep_ports("127.0.0.1", [preferred_port, live_port], 0.25)
    finally:
        live_sock.close()

    # The sweep's own verdict stays honest -- it really didn't see the
    # preferred port -- and the rescue shows up only in the candidate list.
    assert sweep.live == [live_port]
    assert set(candidates) == {preferred_port, live_port}


def test_clienthello_scan_selects_the_port_that_answered(monkeypatch) -> None:
    """Issue #486: an OCF stack answers a first flight from its own ephemeral
    DTLS socket whatever port was addressed, so every port dialled looks live.
    The port to dial is the one a reply came *from*."""
    from custom_components.localthings import probing

    dialled = [49152, 49153, 49154]

    def _probe_ports(host, ports, *, preferred_port=None, **kwargs):
        # Every dialled port "answers", all from 49155 -- the shape that made
        # the old scan return the whole range.
        results = tuple(_FakeLiveness(port=p, responder_port=49155) for p in ports)
        return _FakeProbeSet(outcome="selected", selected_port=49155, results=results)

    monkeypatch.setattr("smartthings_local.protocol.dtls_probe.probe_dtls_ports", _probe_ports)
    assert probing._clienthello_scan("10.0.0.1", dialled) == [49155]


def test_clienthello_scan_logs_which_reply_each_port_drew(monkeypatch, caplog) -> None:
    """A fatal alert counts as a responder too, so the log names the reply:
    a refusal and a HelloVerifyRequest otherwise read the same (#504)."""
    from custom_components.localthings import probing

    def _probe_ports(host, ports, *, preferred_port=None, **kwargs):
        results = (
            _FakeLiveness(
                port=49154,
                responder_port=49154,
                response_kind="Alert",
                alert=(2, "handshake_failure"),
            ),
            _FakeLiveness(port=49155, responder_port=None),
        )
        return _FakeProbeSet(outcome="selected", selected_port=49154, results=results)

    monkeypatch.setattr("smartthings_local.protocol.dtls_probe.probe_dtls_ports", _probe_ports)
    caplog.set_level("DEBUG", logger="custom_components.localthings.probing")

    probing._clienthello_scan("10.0.0.1", [49154, 49155])

    assert "replies={49154: ('Alert', (2, 'handshake_failure'))}" in caplog.text


def test_clienthello_scan_returns_every_responder_when_ambiguous(monkeypatch) -> None:
    """Two distinct responder ports and no preferred port: the library declines
    to choose, and both are still proven servers worth a handshake."""
    from custom_components.localthings import probing

    def _probe_ports(host, ports, *, preferred_port=None, **kwargs):
        results = (
            _FakeLiveness(port=49152, responder_port=49155),
            _FakeLiveness(port=49153, responder_port=49154),
        )
        return _FakeProbeSet(outcome="ambiguous", selected_port=None, results=results)

    monkeypatch.setattr("smartthings_local.protocol.dtls_probe.probe_dtls_ports", _probe_ports)
    assert probing._clienthello_scan("10.0.0.1", [49152, 49153]) == [49154, 49155]


def test_clienthello_scan_passes_the_preferred_port_through(monkeypatch) -> None:
    """The advertised port is the tie-breaker the library selects on."""
    from custom_components.localthings import probing

    seen: dict = {}

    def _probe_ports(host, ports, *, preferred_port=None, **kwargs):
        seen["ports"] = list(ports)
        seen["preferred"] = preferred_port
        return _FakeProbeSet(
            outcome="selected",
            selected_port=46060,
            results=(_FakeLiveness(port=46060, responder_port=46060),),
        )

    monkeypatch.setattr("smartthings_local.protocol.dtls_probe.probe_dtls_ports", _probe_ports)
    assert probing._clienthello_scan("10.0.0.1", [46060, 49152], preferred=46060) == [46060]
    assert seen["preferred"] == 46060


def test_clienthello_scan_tries_the_real_port_before_the_multicast_one(monkeypatch) -> None:
    """Both sockets answered and neither is preferred, so the library declines
    to choose. Both are proven and both serve a full session (measured on two
    boards, 2026-09-21), but 5684 still doesn't outrank the device's own
    advertised port."""
    from custom_components.localthings import probing

    def _probe_ports(host, ports, *, preferred_port=None, **kwargs):
        results = (
            _FakeLiveness(port=5684, responder_port=5684),
            _FakeLiveness(port=46060, responder_port=46060),
        )
        return _FakeProbeSet(outcome="ambiguous", selected_port=None, results=results)

    monkeypatch.setattr("smartthings_local.protocol.dtls_probe.probe_dtls_ports", _probe_ports)
    assert probing._clienthello_scan("10.0.0.1", [46060, 5684]) == [46060, 5684]


def test_probe_ports_appends_the_multicast_secure_port() -> None:
    from custom_components.localthings import probing

    ports = probing._probe_ports(())
    assert ports[-1] == 5684
    assert ports[:-1] == list(probing.PROBE_PORT_RANGE)

    advertised = probing._probe_ports((46060,))
    assert advertised[0] == 46060
    assert advertised[-1] == 5684


def test_probe_ports_does_not_duplicate_an_advertised_band_port() -> None:
    """An advertised port already inside the conventional band is dialled once,
    at the front, not twice."""
    from custom_components.localthings import probing

    ports = probing._probe_ports((49155,))
    assert ports[0] == 49155
    assert ports.count(49155) == 1
    assert len(ports) == len(set(ports))


def test_probe_ports_does_not_let_an_advertised_5684_lead_the_list() -> None:
    """A portless advertisement defaults to 5684 in the library
    (_secure_endpoint_for_source), so a board that advertises exactly that
    must not get to skip the "5684 dialled last" invariant on its own say-so
    (issue #482) -- it still goes out once, at the end."""
    from custom_components.localthings import probing

    ports = probing._probe_ports((5684,))
    assert ports[0] != 5684
    assert ports[:-1] == list(probing.PROBE_PORT_RANGE)
    assert ports[-1] == 5684
    assert ports.count(5684) == 1


def test_preferred_port_never_picks_the_multicast_secure_port() -> None:
    """5684 must never win the ClientHello tie-break: `probe_dtls_ports`
    selects on `preferred_port` unconditionally when it's among the
    responders, and 5684 answers on every board as a wildcard socket, so a
    reply from it says nothing about the device's own endpoint (issue
    #482)."""
    from custom_components.localthings import probing

    assert probing._preferred_port((5684,)) is None
    assert probing._preferred_port((5684, 46060)) == 46060
    assert probing._preferred_port((46060, 5684)) == 46060
    assert probing._preferred_port(()) is None


class _FakeDiscovery:
    """Stands in for smartthings_local's OcfSecurePortDiscoveryResult."""

    def __init__(self, ports=(), response_received=False, error_code=None) -> None:
        self.ports = ports
        self.response_received = response_received
        self.error_code = error_code
        self.attempts = 1

    @property
    def found(self) -> bool:
        return bool(self.ports)


class _FakeRead:
    """Stands in for smartthings_local's PlaintextOcfResourceResult."""

    def __init__(self, body=None) -> None:
        import cbor2

        self.payload = cbor2.dumps(body) if body is not None else b""
        self.code = 0x45 if body is not None else None
        self.error_code = None if body is not None else "no_ocf_response"

    @property
    def complete(self) -> bool:
        return self.code is not None and self.error_code is None

    @property
    def successful(self) -> bool:
        code = self.code
        return self.complete and code is not None and code >> 5 == 2


def test_discover_advertised_ports_reads_the_secure_port(monkeypatch) -> None:
    """Measured on both appliances: 5683 and 49153 answer and both name 49154."""
    from custom_components.localthings import probing

    def _discover(host, *, discovery_port, **kwargs):
        if discovery_port in (5683, 49153):
            return _FakeDiscovery(ports=(49154,), response_received=True)
        return _FakeDiscovery(error_code="no_ocf_response")

    monkeypatch.setattr(
        "smartthings_local.protocol.ocf_discovery.discover_ocf_secure_ports", _discover
    )
    assert probing._discover_advertised_ports("10.0.0.1") == ((49154,), 5683)


def test_discover_advertised_ports_falls_through_to_the_second_candidate(monkeypatch) -> None:
    """A board that does not answer 5683, for whatever reason, is still found
    on the second candidate."""
    from custom_components.localthings import probing

    def _discover(host, *, discovery_port, **kwargs):
        if discovery_port == 49153:
            return _FakeDiscovery(ports=(49155,), response_received=True)
        return _FakeDiscovery(error_code="no_ocf_response")

    monkeypatch.setattr(
        "smartthings_local.protocol.ocf_discovery.discover_ocf_secure_ports", _discover
    )
    assert probing._discover_advertised_ports("10.0.0.1") == ((49155,), 49153)


def test_discover_advertised_ports_is_silent_on_a_non_appliance(monkeypatch) -> None:
    from custom_components.localthings import probing

    monkeypatch.setattr(
        "smartthings_local.protocol.ocf_discovery.discover_ocf_secure_ports",
        lambda host, **kwargs: _FakeDiscovery(error_code="no_ocf_response"),
    )
    assert probing._discover_advertised_ports("10.0.0.1") == ((), None)


def test_discover_advertised_ports_stops_at_5683_and_never_asks_49153(monkeypatch) -> None:
    """The dishwasher measurement (issue: 10/12 parallel vs 12/12 sequential)
    is why 49153 must not be asked once 5683 has already named a port."""
    from custom_components.localthings import probing

    calls: list[int] = []

    def _discover(host, *, discovery_port, **kwargs):
        calls.append(discovery_port)
        return _FakeDiscovery(ports=(49154,), response_received=True)

    monkeypatch.setattr(
        "smartthings_local.protocol.ocf_discovery.discover_ocf_secure_ports", _discover
    )
    assert probing._discover_advertised_ports("10.0.0.1") == ((49154,), 5683)
    assert calls == [5683]


def test_discover_advertised_ports_asks_49153_only_when_5683_is_silent(monkeypatch) -> None:
    from custom_components.localthings import probing

    calls: list[int] = []

    def _discover(host, *, discovery_port, **kwargs):
        calls.append(discovery_port)
        if discovery_port == 49153:
            return _FakeDiscovery(ports=(49155,), response_received=True)
        return _FakeDiscovery(error_code="no_ocf_response")

    monkeypatch.setattr(
        "smartthings_local.protocol.ocf_discovery.discover_ocf_secure_ports", _discover
    )
    assert probing._discover_advertised_ports("10.0.0.1") == ((49155,), 49153)
    assert calls == [5683, 49153]


def test_discover_advertised_ports_answered_stays_5683_when_only_49153_advertises(
    monkeypatch,
) -> None:
    """A device that answers 5683 with a malformed body still answered on
    5683 -- `_read_plaintext_identity` needs a port that responds, which is
    not the same question as which port advertised (see requirement 3)."""
    from custom_components.localthings import probing

    def _discover(host, *, discovery_port, **kwargs):
        if discovery_port == 5683:
            return _FakeDiscovery(response_received=True)
        return _FakeDiscovery(ports=(49155,), response_received=True)

    monkeypatch.setattr(
        "smartthings_local.protocol.ocf_discovery.discover_ocf_secure_ports", _discover
    )
    assert probing._discover_advertised_ports("10.0.0.1") == ((49155,), 5683)


def test_read_plaintext_identity_pulls_di_and_model(monkeypatch) -> None:
    """The real /oic/d and /oic/p bodies from the refrigerator at 10.0.0.254."""
    from custom_components.localthings import probing

    bodies = {
        "/oic/d": {
            "rt": ["oic.wk.d", "oic.d.refrigerator"],
            "di": "62304e1f-eb40-741d-4aee-99175ed16e81",
            "n": "Samsung-Refrigerator",
        },
        "/oic/p": {
            "vid": "DA-REF-NORMAL-01011",
            "mnfv": "A-RFWW-TP1-24-T4-COM_20260617",
            "mnmo": "TP1X_REF_21K|00176141|00000850031813294103010041030000",
            "mnmn": "Samsung Electronics",
        },
    }
    monkeypatch.setattr(
        "smartthings_local.protocol.ocf_discovery.read_plaintext_ocf_resource",
        lambda host, href, **kwargs: _FakeRead(bodies.get(href)),
    )
    identity = probing._read_plaintext_identity("10.0.0.254", 5683)
    assert identity is not None
    assert identity.device_id == "62304e1f-eb40-741d-4aee-99175ed16e81"
    assert identity.model.startswith("TP1X_REF_21K|")
    assert identity.vendor_id == "DA-REF-NORMAL-01011"
    assert identity.name == "Samsung-Refrigerator"


def test_read_plaintext_identity_is_none_when_nothing_answers(monkeypatch) -> None:
    from custom_components.localthings import probing

    monkeypatch.setattr(
        "smartthings_local.protocol.ocf_discovery.read_plaintext_ocf_resource",
        lambda host, href, **kwargs: _FakeRead(None),
    )
    assert probing._read_plaintext_identity("10.0.0.1", 5683) is None


def _patch_doxm(monkeypatch, by_port: dict[int, dict | None]) -> list[int]:
    asked: list[int] = []

    def _read(host, href, *, port, **kwargs):
        assert href == "/oic/sec/doxm"
        asked.append(port)
        return _FakeRead(by_port.get(port))

    monkeypatch.setattr(
        "smartthings_local.protocol.ocf_discovery.read_plaintext_ocf_resource", _read
    )
    return asked


def test_credential_hint_reads_sct_and_owner(monkeypatch) -> None:
    """The WD53 shape from #435: PSK bit only, and an owner UUID."""
    from custom_components.localthings import probing

    owner = "1A2B3C4D-5E6F-4A1B-8C9D-AEBFC1D2E3F4"
    _patch_doxm(monkeypatch, {5683: {"sct": 1, "oxms": [2, 65282], "devowneruuid": owner}})
    hint = probing.read_credential_hint("10.0.0.1")
    assert hint.sct == 1
    assert hint.owner_uuid == owner.lower()
    assert hint.suggests_psk


def test_credential_hint_tries_the_next_port_sequentially(monkeypatch) -> None:
    from custom_components.localthings import probing

    asked = _patch_doxm(monkeypatch, {49153: {"sct": 8}})
    hint = probing.read_credential_hint("10.0.0.1")
    assert asked == [5683, 49153]
    assert hint.sct == 8
    assert not hint.suggests_psk


def test_credential_hint_is_empty_when_doxm_is_unusable(monkeypatch) -> None:
    """Missing, malformed or nil values suggest nothing rather than fail."""
    from custom_components.localthings import probing

    _patch_doxm(
        monkeypatch,
        {5683: {"sct": True, "devowneruuid": "00000000-0000-0000-0000-000000000000"}},
    )
    hint = probing.read_credential_hint("10.0.0.1")
    assert hint == probing.CredentialHint()
    assert not hint.suggests_psk

    _patch_doxm(monkeypatch, {})
    assert probing.read_credential_hint("10.0.0.1") == probing.CredentialHint()


def test_mixed_credential_bits_suggest_nothing() -> None:
    from custom_components.localthings.probing import CredentialHint

    for sct in (None, 0, 9):
        assert not CredentialHint(sct=sct).suggests_psk
        assert not CredentialHint(sct=sct).suggests_certificate
    assert CredentialHint(sct=3).suggests_psk
    assert CredentialHint(sct=8).suggests_certificate
    assert not CredentialHint(sct=8).suggests_psk
    assert not CredentialHint(sct=1).suggests_certificate


def _patch_tier(
    monkeypatch, *, advertised=(), plaintext_port=None, identity=None, legacy_http=False
):
    """Stand in for the whole plaintext tier, plus the concurrent legacy-bridge check."""
    from custom_components.localthings import probing

    monkeypatch.setattr(
        probing, "_discover_advertised_ports", lambda host: (advertised, plaintext_port)
    )
    monkeypatch.setattr(probing, "_read_plaintext_identity", lambda host, port: identity)
    monkeypatch.setattr(probing, "_legacy_http_open", lambda host: legacy_http)


def test_look_dials_an_advertised_port_outside_the_range(monkeypatch) -> None:
    """Issue #435: a Family Hub was seen at 46060, then 39181. No sweep of
    49152-49160 reaches either; the device's own advertisement does."""
    from custom_components.localthings import probing

    identity = probing.PlaintextIdentity(
        device_id="abc", model="TP1X_REF_21K|x", vendor_id="", firmware="", name=""
    )
    _patch_tier(monkeypatch, advertised=(46060,), plaintext_port=5683, identity=identity)

    seen: dict = {}

    def _scan(host, ports, preferred=None):
        seen["ports"], seen["preferred"] = list(ports), preferred
        return [46060]

    monkeypatch.setattr(probing, "_clienthello_scan", _scan)

    probe = probing.look("10.0.0.1")
    assert seen["ports"][0] == 46060
    assert seen["preferred"] == 46060
    assert probe.candidates == [46060]
    assert probe.advertised == (46060,)
    assert probe.plaintext is identity
    assert probe.plaintext_port == 5683


def test_look_dials_a_5684_only_advertisement_last_and_never_prefers_it(monkeypatch) -> None:
    """A board whose portless advertisement defaults to 5684 in the library
    must still get a real handshake attempt at that port (it's dialled, just
    last) but must not skip the queue or win the ClientHello tie-break on
    the strength of its own advertisement (issue #482). HostProbe.advertised
    still records what the device actually said."""
    from custom_components.localthings import probing

    _patch_tier(monkeypatch, advertised=(5684,), plaintext_port=5683)

    seen: dict = {}

    def _scan(host, ports, preferred=None):
        seen["ports"], seen["preferred"] = list(ports), preferred
        return [5684]

    monkeypatch.setattr(probing, "_clienthello_scan", _scan)

    probe = probing.look("10.0.0.1")
    assert seen["ports"][0] != 5684
    assert seen["ports"][-1] == 5684
    assert seen["preferred"] is None
    assert probe.advertised == (5684,)


def test_look_falls_back_to_the_range_when_nothing_is_advertised(monkeypatch) -> None:
    from custom_components.localthings import probing

    _patch_tier(monkeypatch)

    seen: dict = {}

    def _scan(host, ports, preferred=None):
        seen["ports"], seen["preferred"] = list(ports), preferred
        return [49154]

    monkeypatch.setattr(probing, "_clienthello_scan", _scan)

    probe = probing.look("10.0.0.1")
    assert seen["ports"] == [*probing.PROBE_PORT_RANGE, 5684]
    assert seen["preferred"] is None
    assert probe.advertised == ()
    assert probe.plaintext is None


def test_look_skips_the_identity_read_when_no_plaintext_port_answered(monkeypatch) -> None:
    from custom_components.localthings import probing

    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: ((), None))
    monkeypatch.setattr(probing, "_legacy_http_open", lambda host: False)

    def _never(host, port):
        raise AssertionError("no plaintext port answered; nothing to read")

    monkeypatch.setattr(probing, "_read_plaintext_identity", _never)
    monkeypatch.setattr(probing, "_clienthello_scan", lambda host, ports, preferred=None: [])
    monkeypatch.setattr(
        probing, "sweep_ports", lambda host, ports, timeout: (probing.SweepResult([], [], []), [])
    )

    assert probing.look("10.0.0.1").plaintext is None


def test_look_degrades_to_sweep_when_advertised_port_lookup_raises(monkeypatch) -> None:
    """Reproduces the review finding: on a wheel older than 0.1.18,
    _discover_advertised_ports' lazy `ocf_discovery` import raises before
    tier 2 is ever reached (`look() RAISED: ImportError no module named
    ocf_discovery`). look() must degrade to advertised=(), plaintext_port=
    None and keep going into tier 2/3, not propagate the exception."""
    from custom_components.localthings import probing

    def _raise(host):
        raise ImportError("No module named 'smartthings_local.protocol.ocf_discovery'")

    monkeypatch.setattr(probing, "_discover_advertised_ports", _raise)
    monkeypatch.setattr(probing, "_legacy_http_open", lambda host: False)
    monkeypatch.setattr(probing, "_clienthello_scan", lambda host, ports, preferred=None: [])
    monkeypatch.setattr(
        probing,
        "sweep_ports",
        lambda host, ports, timeout: (probing.SweepResult([49154], [], []), [49154]),
    )

    probe = probing.look("10.0.0.1")
    assert probe.candidates == [49154]
    assert probe.advertised == ()
    assert probe.plaintext is None
    assert probe.plaintext_port is None


def test_look_degrades_when_plaintext_identity_read_raises(monkeypatch) -> None:
    """_read_plaintext_identity carries the same lazy `ocf_discovery` import
    as _discover_advertised_ports and is guarded independently at its own
    call site -- an install where that read fails must not crash look()
    even though the port advertisement itself succeeded."""
    from custom_components.localthings import probing

    def _raise(host, port):
        raise ImportError("No module named 'smartthings_local.protocol.ocf_discovery'")

    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: ((49154,), 5683))
    monkeypatch.setattr(probing, "_read_plaintext_identity", _raise)
    monkeypatch.setattr(probing, "_legacy_http_open", lambda host: False)
    monkeypatch.setattr(probing, "_clienthello_scan", lambda host, ports, preferred=None: [49154])

    probe = probing.look("10.0.0.1")
    assert probe.plaintext is None
    assert probe.plaintext_port == 5683
    assert probe.candidates == [49154]


def test_look_reports_the_legacy_bridge_and_skips_the_dtls_scan(monkeypatch) -> None:
    """8888 open and nothing on CoAP: the families are mutually exclusive, so
    scanning for DTLS is a guaranteed-empty wait (issue #168, PR #467)."""
    from custom_components.localthings import probing

    _patch_tier(monkeypatch)
    monkeypatch.setattr(probing, "_legacy_http_open", lambda host: True)

    def _never(*args, **kwargs):
        raise AssertionError("no DTLS scan when the legacy bridge answered")

    monkeypatch.setattr(probing, "_clienthello_scan", _never)
    monkeypatch.setattr(probing, "sweep_ports", _never)

    probe = probing.look("10.0.0.1")
    assert probe.legacy_http is True
    assert probe.candidates == []


def test_coap_wins_when_both_answer(monkeypatch, caplog) -> None:
    """PR #467 measured the families to be mutually exclusive; if both ever
    answer, the CoAP path is the one this integration can actually use --
    and the conflict is unusual enough to be worth a log line about it."""
    import logging

    from custom_components.localthings import probing

    _patch_tier(monkeypatch, advertised=(49154,), plaintext_port=5683)
    monkeypatch.setattr(probing, "_legacy_http_open", lambda host: True)
    monkeypatch.setattr(probing, "_clienthello_scan", lambda host, ports, preferred=None: [49154])

    with caplog.at_level(logging.DEBUG, logger="custom_components.localthings.probing"):
        probe = probing.look("10.0.0.1")
    assert probe.legacy_http is True
    assert probe.candidates == [49154]
    assert "legacy 8888" in caplog.text and "CoAP wins" in caplog.text


def test_legacy_http_open_is_false_for_a_closed_port(monkeypatch, socket_enabled) -> None:
    from custom_components.localthings import probing

    # Port 1 on loopback: nothing listens, and the connect is refused at once.
    monkeypatch.setattr(probing, "LEGACY_HTTP_PORT", 1)
    assert probing._legacy_http_open("127.0.0.1") is False


# --- Several OCF stacks at one address (#540, #520) -------------------------

# The conftest stub replaces moved_secure_port for every test; keep the real one.
from custom_components.localthings.probing import (  # noqa: E402
    moved_secure_port as _real_moved_secure_port,
)


def _moved_port(*args, **kwargs) -> int | None:
    """The port half of a lookup; what it says about the device answering
    at all has its own tests (test_port_rediscovery)."""
    return _real_moved_secure_port(*args, **kwargs)[0]


_AC_DI = "e5e61a70-4d70-be3c-6864-0df78cc1d1eb"


def _responder(port, rt, secure_ports, di=None):
    from smartthings_local.protocol.ocf_multicast import OcfResponder

    return OcfResponder(plaintext_port=port, rt=rt, di=di, name=None, secure_ports=secure_ports)


# #520's floor unit: a typeless stack on 5683, the air conditioner behind it.
_TYPELESS = _responder(47616, ("oic.wk.d",), (41000,), di="fbd2e7f4-99b7-3823-7eb3-67159c27daf5")
_AC = _responder(60137, ("oic.wk.d", "oic.d.airconditioner"), (60912,), di=_AC_DI)


def _identity(device_types, model=""):
    from custom_components.localthings import probing

    return probing.PlaintextIdentity(
        device_id=None,
        model=model,
        vendor_id="",
        firmware="",
        name="",
        device_types=device_types,
    )


def _patch_stacks(monkeypatch, identities: dict, responders=None):
    """5683 answers with `identities[5683]` and advertises 41000; a
    multicast enumeration returns `responders` (None: must not run)."""
    from custom_components.localthings import probing

    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: ((41000,), 5683))
    monkeypatch.setattr(probing, "_read_plaintext_identity", lambda host, port: identities[port])
    monkeypatch.setattr(probing, "_legacy_http_open", lambda host: False)

    def _multicast(host):
        if responders is None:
            raise AssertionError("multicast must not run for this stack")
        return responders

    monkeypatch.setattr(probing, "_ocf_responders", _multicast)


def test_look_dials_the_appliance_behind_a_typeless_stack(monkeypatch) -> None:
    from custom_components.localthings import probing

    ac = _identity(("oic.wk.d", "oic.d.airconditioner"), model="R18_BIXBY_FAC_TIME_23K|x")
    _patch_stacks(
        monkeypatch, {5683: _identity(("oic.wk.d",)), 60137: ac}, responders=(_TYPELESS, _AC)
    )
    seen: dict = {}

    def _scan(host, ports, preferred=None):
        seen["ports"], seen["preferred"] = list(ports), preferred
        return [60912]

    monkeypatch.setattr(probing, "_clienthello_scan", _scan)

    probe = probing.look("10.0.0.1")

    assert seen["ports"][0] == 60912
    assert seen["preferred"] == 60912
    assert probe.candidates == [60912]
    assert probe.advertised == (60912,)
    assert probe.plaintext_port == 60137
    assert probe.plaintext is ac
    assert not probe.typeless_stack


def test_look_still_dials_a_typeless_stack_when_no_appliance_is_found(monkeypatch) -> None:
    """Multicast stops at a router, so an off-segment Home Assistant finds
    no appliance behind the typeless stack. It is still dialled, in case it
    is an appliance that declares no type, and flagged so a failure there
    is reported as reaching the wrong stack."""
    from custom_components.localthings import probing

    _patch_stacks(monkeypatch, {5683: _identity(("oic.wk.d",))}, responders=(_TYPELESS,))
    monkeypatch.setattr(probing, "_clienthello_scan", lambda host, ports, preferred=None: [41000])

    probe = probing.look("10.0.0.1")

    assert probe.typeless_stack
    assert probe.candidates == [41000]
    assert probe.appliance_responders == 0


def test_look_dials_nothing_when_several_appliances_answer(monkeypatch) -> None:
    from custom_components.localthings import probing

    other = _responder(50000, ("oic.wk.d", "oic.d.airconditioner"), (50001,), di="other")
    _patch_stacks(monkeypatch, {5683: _identity(("oic.wk.d",))}, responders=(_AC, other))
    monkeypatch.setattr(
        probing, "_clienthello_scan", lambda *a, **k: pytest.fail("nothing should be dialled")
    )

    probe = probing.look("10.0.0.1")

    assert probe.appliance_responders == 2
    assert not probe.typeless_stack
    assert probe.candidates == []


@pytest.mark.parametrize(
    "device_types",
    [("oic.wk.d", "oic.d.washer"), ("oic.wk.d", "x.com.st.d.winecellar"), ()],
)
def test_look_never_multicasts_for_an_appliance_or_an_unread_type(
    monkeypatch, device_types
) -> None:
    """Every captured appliance declares its type; an empty `rt` says
    nothing. Both keep today's unicast path."""
    from custom_components.localthings import probing

    _patch_stacks(monkeypatch, {5683: _identity(device_types)})
    monkeypatch.setattr(probing, "_clienthello_scan", lambda host, ports, preferred=None: [41000])

    assert probing.look("10.0.0.1").candidates == [41000]


def test_moved_secure_port_follows_the_stored_di_past_a_typeless_stack(monkeypatch) -> None:

    _patch_stacks(monkeypatch, {5683: _identity(("oic.wk.d",))}, responders=(_TYPELESS, _AC))

    assert _moved_port("10.0.0.1", 59999, _AC_DI) == 60912
    assert _moved_port("10.0.0.1", 60912, _AC_DI) is None


def test_moved_secure_port_keeps_an_appliance_stacks_own_advertisement(monkeypatch) -> None:

    _patch_stacks(monkeypatch, {5683: _identity(("oic.wk.d", "oic.d.washer"))})

    assert _moved_port("10.0.0.1", 59999, _AC_DI) == 41000


def _routed_helper(monkeypatch, response):
    from smartthings_local.protocol import ocf_multicast

    _patch_stacks(monkeypatch, {5683: _identity(("oic.wk.d",))}, responders=())
    calls = []

    def _read(host, port, **kwargs):
        calls.append((host, port))
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(ocf_multicast, "read_ocf_responder", _read)
    return calls


def test_reconnect_retries_a_shared_address_when_multicast_cannot_reach_it(monkeypatch) -> None:
    """The Family Hub and its helper can take turns answering the same request (#1336)."""
    appliance = _responder(5683, ("oic.d.refrigerator",), (60912,), di=_AC_DI)
    calls = _routed_helper(monkeypatch, appliance)

    assert _real_moved_secure_port("192.0.2.1", 59999, _AC_DI) == (60912, True)
    assert calls == [("192.0.2.1", 5683)]


@pytest.mark.parametrize(
    "response",
    [
        _TYPELESS,
        _responder(5683, ("oic.d.refrigerator",), (60912,), di="other"),
        _responder(5683, ("oic.d.refrigerator",), (60912,)),
        _responder(5683, ("oic.d.refrigerator",), (41000,), di=_AC_DI),
        _responder(5683, ("oic.d.refrigerator",), (), di=_AC_DI),
        OSError("no reply"),
    ],
)
def test_routed_retry_never_follows_the_helper_or_another_device(monkeypatch, response) -> None:
    calls = _routed_helper(monkeypatch, response)

    assert _real_moved_secure_port("192.0.2.1", 59999, _AC_DI) == (None, False)
    assert calls == [("192.0.2.1", 5683)]


@pytest.mark.parametrize("port, advertised", [(49153, (41000,)), (5683, ())])
def test_routed_retry_requires_a_helper_advertisement_on_the_shared_address(
    monkeypatch, port, advertised
) -> None:
    from custom_components.localthings import probing

    calls = _routed_helper(monkeypatch, _AC)
    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: (advertised, port))
    monkeypatch.setattr(probing, "_read_plaintext_identity", lambda *args: _identity(("oic.wk.d",)))

    assert _real_moved_secure_port("192.0.2.1", 59999, _AC_DI) == (None, False)
    assert calls == []


def test_credential_hint_reads_only_the_given_port(monkeypatch) -> None:
    from custom_components.localthings import probing

    asked = _patch_doxm(monkeypatch, {60137: {"sct": 1}, 5683: {"sct": 8}})

    assert probing.read_credential_hint("10.0.0.1", 60137) == probing.CredentialHint(sct=1)
    assert asked == [60137]


def _patch_scan(monkeypatch, selected: int | None) -> None:
    """ClientHello scan yielding the given selected port (or none)."""

    def _probe_ports(host, ports, *, preferred_port=None, **kwargs):
        results = (
            tuple(_FakeLiveness(port=p, responder_port=selected) for p in ports[:1])
            if selected is not None
            else ()
        )
        return _FakeProbeSet(
            outcome="selected" if selected is not None else "no_response",
            selected_port=selected,
            results=results,
        )

    monkeypatch.setattr("smartthings_local.protocol.dtls_probe.probe_dtls_ports", _probe_ports)


def test_moved_secure_port_prefers_the_advertised_answer(monkeypatch) -> None:
    from custom_components.localthings import probing

    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: ((49160,), 49160))
    _patch_scan(monkeypatch, 49154)
    assert _moved_port("10.0.0.1", 40294, probe_scan=True) == 49160


def test_moved_secure_port_falls_back_to_the_clienthello_probe(monkeypatch) -> None:
    """AV boards advertise nothing in plaintext, so only the probe finds a move."""
    from custom_components.localthings import probing

    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: ((), None))
    _patch_scan(monkeypatch, 48729)
    assert _moved_port("10.0.0.1", 40294, probe_scan=True) == 48729


def test_moved_secure_port_never_returns_the_wildcard_multicast_port(
    monkeypatch,
) -> None:
    """5684 answers on any board (#482), so it never counts as a move."""
    from custom_components.localthings import probing

    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: ((), None))
    _patch_scan(monkeypatch, 5684)
    assert _moved_port("10.0.0.1", 40294, probe_scan=True) is None


def test_moved_secure_port_reports_no_move_on_same_port_or_no_answer(
    monkeypatch,
) -> None:
    from custom_components.localthings import probing

    monkeypatch.setattr(probing, "_discover_advertised_ports", lambda host: ((), None))
    _patch_scan(monkeypatch, 40294)
    assert _moved_port("10.0.0.1", 40294, probe_scan=True) is None
    _patch_scan(monkeypatch, None)
    assert _moved_port("10.0.0.1", 40294, probe_scan=True) is None


def test_ocf_responders_resolves_a_hostname_first(monkeypatch) -> None:
    """Multicast discovery takes an IPv4 literal, so a host entered by name
    is resolved before it runs (#902)."""
    import socket

    from smartthings_local.protocol import ocf_multicast

    from custom_components.localthings import probing

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, family: [(family, 0, 0, "", ("10.0.0.7", 0))],
    )
    monkeypatch.setattr(probing, "_source_ip", lambda host: "10.0.0.2")
    seen = {}

    def _discover(target, **kwargs):
        seen["target"], seen["interface"] = target, kwargs["interface_address"]
        return type("Found", (), {"responders": (_AC,), "error_code": None})()

    monkeypatch.setattr(ocf_multicast, "discover_ocf_responders", _discover)

    assert probing._ocf_responders("soundbar.lan") == (_AC,)
    assert seen == {"target": "10.0.0.7", "interface": "10.0.0.2"}


def test_ocf_responders_is_empty_for_an_unresolvable_host(monkeypatch) -> None:
    import socket

    from custom_components.localthings import probing

    def _fail(*_args):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(socket, "getaddrinfo", _fail)

    assert probing._ocf_responders("nowhere.lan") == ()
