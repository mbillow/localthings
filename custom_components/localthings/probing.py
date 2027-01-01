"""What is at this address, before we authenticate to it.

Everything here runs against a host we have no credentials for: a UDP
liveness sweep, a stateless DTLS ClientHello probe, and (later) an
unauthenticated CoAP read. It returns evidence and never decides what to
tell the user -- `config_flow` owns the exception hierarchy and the
translation keys, so this module stays usable from `coordinator` too.
"""

from __future__ import annotations

import contextlib
import errno
import ipaddress
import logging
import selectors
import socket
import threading
import time
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial

from .const import (
    CLIENTHELLO_PROBE_RETRIES,
    CLIENTHELLO_PROBE_TIMEOUT_S,
    LEGACY_HTTP_PORT,
    LEGACY_HTTP_PROBE_TIMEOUT_S,
    LIVENESS_PROBE_TIMEOUT_S,
    MULTICAST_SECURE_PORT,
    PLAINTEXT_DISCOVERY_PORTS,
    PLAINTEXT_DISCOVERY_RETRIES,
    PLAINTEXT_DISCOVERY_TIMEOUT_S,
    PLAINTEXT_READ_TIMEOUT_S,
    PREFERRED_PROBE_PORTS,
    PROBE_PORT_RANGE,
)
from .registry.identity import device_types_of, resolve_model

_LOGGER = logging.getLogger(__name__)

# The kernel's way of saying the datagram never had anywhere to go: no route,
# or the host never answered ARP. Distinct from ECONNREFUSED, which is a
# response -- the host is there and told us the port is closed. Both leave a
# port "not live", but mean opposite things about whether anything exists at
# that address.
_UNREACHABLE_ERRNOS = frozenset({errno.EHOSTUNREACH, errno.ENETUNREACH, errno.ENETDOWN})


@dataclass(frozen=True)
class SweepResult:
    """What the UDP sweep observed, kept as three separate verdicts."""

    live: list[int]  # silent -> open|filtered, worth a handshake
    refused: list[int]  # ICMP port-unreachable -> host is up, port closed
    unreachable: list[int]  # no route / no ARP -> nothing is at that address


def find_live_ports(host: str, ports: list[int], timeout: float) -> SweepResult:
    """Fast UDP liveness sweep -- the sweep's own verdict, nothing added.

    UDP is connectionless, but a connected UDP socket surfaces the ICMP
    port-unreachable a closed port returns as ECONNREFUSED on its next recv.
    So we send one probe datagram per port and watch for that error:
    ECONNREFUSED means closed; silence/data means possibly live. The
    in-process equivalent of ``nmap -sU``: takes a nine-port range down to
    the one or two worth a full DTLS handshake, bounded to ``timeout``.

    Deliberately the raw verdict, with no preferred-port rescue folded in
    (that's `sweep_ports`) -- its shape is evidence about the host, and a
    refusal vs. an unreachable are counted apart rather than both "not
    live" for that reason (see SweepResult).
    """
    sockets: dict[int, socket.socket] = {}
    sel = selectors.DefaultSelector()
    refused: list[int] = []
    unreachable: list[int] = []
    # A single byte is enough to provoke an ICMP port-unreach from a closed
    # port; a real DTLS ClientHello is unnecessary just to test for life.
    probe = b"\x00"

    def _rule_out(port: int, exc: OSError) -> None:
        (unreachable if exc.errno in _UNREACHABLE_ERRNOS else refused).append(port)

    try:
        for port in ports:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setblocking(False)
            try:
                sock.connect((host, port))
                sock.send(probe)
            except OSError as exc:
                # Failing on the way out means the kernel already knows the
                # datagram can't get there.
                _rule_out(port, exc)
                sock.close()
                continue
            sockets[port] = sock
            sel.register(sock, selectors.EVENT_READ, port)

        # Ports drop out of the selector as they refuse; whatever is still
        # registered when the deadline passes is silent-but-live (a candidate).
        deadline = time.monotonic() + timeout
        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            for key, _ in sel.select(timeout=remaining):
                sock = sockets[key.data]
                try:
                    # Data back means live; an error rules the port out.
                    sock.recv(1)
                except OSError as exc:
                    _rule_out(key.data, exc)
                    sel.unregister(sock)
        live = [key.data for key in sel.get_map().values()]
    finally:
        sel.close()
        for sock in sockets.values():
            with contextlib.suppress(OSError):
                sock.close()

    return SweepResult(order_candidates(live), sorted(refused), sorted(unreachable))


def sweep_ports(host: str, ports: list[int], timeout: float) -> tuple[SweepResult, list[int]]:
    """`(sweep, candidates)` -- what the host said, and what to actually try.

    The sweep's ICMP-based verdict isn't reliable on every network path --
    issue #192 captured a segregated-VLAN device where it called live ports
    that nmap showed closed, while the port nmap found genuinely open never
    showed up as live at all. Rather than trust a wrong "not live" verdict
    on a port with strong prior evidence, the historically-confirmed ports
    always get a real handshake attempt too (bounded cost: at most
    len(PREFERRED_PROBE_PORTS) extra handshakes, only when the sweep
    disagrees with the prior).

    Both halves are returned, not just the union, since they answer
    different questions: `candidates` is what to hand a handshake, `sweep`
    is what the host actually told us about itself.
    """
    sweep = find_live_ports(host, ports, timeout)
    rescued = [p for p in PREFERRED_PROBE_PORTS if p in ports and p not in sweep.live]
    return sweep, order_candidates(sweep.live + rescued)


def order_candidates(ports: list[int]) -> list[int]:
    """Order live ports: historically known DTLS ports first, 5684 last.

    5684 is a wildcard multicast socket that answers on every board in this
    family (issue #482) and does serve a full session (measured on two
    boards, 2026-09-21) -- but answering everywhere is not the device's own
    claim about its endpoint, so it still sorts behind everything, including
    an advertised port like 46060 that would otherwise lose to it on a
    numeric sort.
    """
    preferred = [port for port in PREFERRED_PROBE_PORTS if port in ports]
    trailing = [port for port in ports if port == MULTICAST_SECURE_PORT]
    rest = sorted(
        port
        for port in ports
        if port not in PREFERRED_PROBE_PORTS and port != MULTICAST_SECURE_PORT
    )
    return preferred + rest + trailing


@dataclass(frozen=True)
class HostProbe:
    """What one bounded look at `host` established.

    `candidates` is what gets a full DTLS handshake. The rest is evidence
    behind a failure message: `confirmed` names ports a DTLS server was
    proven on, `swept` is the UDP sweep's own verdict (None when the sweep
    never had to run), and `advertised`/`plaintext` are what the device
    said about itself before we authenticated.
    """

    host: str
    candidates: list[int]
    confirmed: list[int]
    swept: SweepResult | None = None
    advertised: tuple[int, ...] = ()
    plaintext: PlaintextIdentity | None = None
    plaintext_port: int | None = None
    legacy_http: bool = False
    # Another OCF stack may share the address (#540). `typeless_stack`: the
    # one that answered unicast declares no appliance type and multicast
    # found no appliance behind it; it is still dialled, and a failure is
    # reported as reaching the wrong stack. `appliance_responders`: how many
    # appliance-typed responders multicast found; more than one is
    # ambiguous, and then `candidates` is empty so nothing is dialled.
    typeless_stack: bool = False
    appliance_responders: int = 0


def _legacy_http_open(host: str, timeout: float = LEGACY_HTTP_PROBE_TIMEOUT_S) -> bool:
    """True if this host serves the legacy HTTPS bridge (issue #168).

    A board with the bridge has no CoAP server at all -- proven on a
    TP6X_WW6500 in PR #467 -- so one TCP connect tells the two lineages
    apart and the user only ever types an address.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(timeout)
        try:
            return probe.connect_ex((host, LEGACY_HTTP_PORT)) == 0
        except OSError:
            return False


def _clienthello_scan(host: str, ports: list[int], preferred: int | None = None) -> list[int]:
    """Ports on `host` a DTLS server is proven to be listening on (issues #211, #486).

    Selection is on the port a reply came *from*, not the port dialled: an
    OCF stack binds its DTLS socket to port 0 and answers a first flight
    from that ephemeral port whatever port was addressed, so "a reply
    arrived after dialling N" says nothing about N. `probe_dtls_ports` does
    that selection; `preferred` is the device's own advertisement, which is
    what breaks a tie when several ports answer.

    Imported lazily so an install on a wheel older than 0.1.18 degrades to
    the UDP sweep at scan time rather than failing to load the config flow.
    """
    from smartthings_local.protocol.dtls_probe import probe_dtls_ports

    # probe_dtls_ports refuses more than 32 ports; the caller's list is far
    # under that, but the cap is the library's to set, not ours to assume.
    result = probe_dtls_ports(
        host,
        ports[:32],
        preferred_port=preferred,
        timeout=CLIENTHELLO_PROBE_TIMEOUT_S,
        retries=CLIENTHELLO_PROBE_RETRIES,
    )
    # Which reply each port drew, since a fatal alert also counts as a
    # responder: a refusal and a HelloVerifyRequest otherwise read the same
    # here (#504).
    replies = {
        r.port: (r.response_kind, r.alert) for r in result.results if r.response_kind is not None
    }
    _LOGGER.debug(
        "DTLS probe of %s: outcome=%s selected=%s responders=%s dialled_live=%s replies=%s",
        host,
        result.outcome,
        result.selected_port,
        result.responder_ports,
        result.live_ports,
        replies,
    )
    if result.selected_port is not None:
        return [result.selected_port]
    # Ambiguous: several distinct responders, all proven servers. Handing
    # back every one keeps the try-each-in-turn behaviour the candidate
    # list has always had.
    return order_candidates(list(result.responder_ports))


def _probe_ports(advertised: tuple[int, ...]) -> list[int]:
    """Advertised ports first, then the conventional range, then 5684.

    Not order_candidates: that sorts by the historical priors, which would
    bury an advertised 46060 behind 49154 (issue #435). The device's own
    answer about itself outranks a prior. 5684 goes last for the opposite
    reason -- it's a wildcard socket that answers everywhere, so a reply
    from it proves nothing about the device's own endpoint (issue #482),
    even though it does serve a full session (measured on two boards,
    2026-09-21). A board that advertises exactly 5684 (a portless endpoint
    defaults to it in the library, see _secure_endpoint_for_source) must not
    get to skip the queue on its own advertisement.
    """
    ports = [port for port in advertised if port != MULTICAST_SECURE_PORT]
    ports += [port for port in PROBE_PORT_RANGE if port not in ports]
    if MULTICAST_SECURE_PORT not in ports:
        ports.append(MULTICAST_SECURE_PORT)
    return ports


def _preferred_port(advertised: tuple[int, ...]) -> int | None:
    """The advertised port to break a tie with, never 5684 (issue #482).

    A portless advertisement defaults to 5684 in the library, so trusting
    `advertised[0]` unconditionally would hand the tie-break -- and thus
    `probe_dtls_ports`'s unconditional selection -- to the one port whose
    reply proves nothing about the device's own endpoint, even though it
    does serve a full session (measured on two boards, 2026-09-21).
    """
    return next((port for port in advertised if port != MULTICAST_SECURE_PORT), None)


def look(host: str) -> HostProbe:
    """Find the device's DTLS port, preferring proof over absence of evidence.

    Tiered, cheapest and most authoritative first: the device's own
    plaintext advertisement, then a stateless ClientHello that proves it,
    then the ICMP-based UDP sweep for a device neither reached. The sweep
    keeps its preferred-port rescue -- issue #192's segregated-VLAN device
    is why it exists.
    """
    with ThreadPoolExecutor(max_workers=2) as ex:
        advertised_future = ex.submit(_discover_advertised_ports, host)
        legacy_future = ex.submit(_legacy_http_open, host)
        try:
            advertised, plaintext_port = advertised_future.result()
        except Exception as exc:  # an older wheel lacks ocf_discovery entirely
            _LOGGER.debug(
                "Plaintext CoAP discovery unavailable on %s (%s); degrading to tier 2/3",
                host,
                exc,
            )
            advertised, plaintext_port = (), None
        legacy_http = legacy_future.result()
    return _look_from(host, advertised, plaintext_port, legacy_http)


def look_at(host: str, plaintext_port: int) -> HostProbe:
    """`look`, asking the plaintext port a search found (port_search.search)
    instead of the conventional ones."""
    advertised, answered = _discover_advertised_ports(host, (plaintext_port,))
    return _look_from(host, advertised, answered, legacy_http=False)


def _look_from(
    host: str, advertised: tuple[int, ...], plaintext_port: int | None, legacy_http: bool
) -> HostProbe:
    """The rest of `look`, from what the plaintext tier and 8888 said."""
    plaintext = None
    if plaintext_port is not None:
        try:
            plaintext = _read_plaintext_identity(host, plaintext_port)
        except Exception as exc:  # same lazy import as above, guarded independently
            _LOGGER.debug(
                "Plaintext identity read unavailable on %s (%s); degrading to tier 2/3",
                host,
                exc,
            )
            plaintext = None

    typeless_stack = False
    appliance_responders = 0
    if plaintext is not None and declares_no_appliance(plaintext.device_types):
        responders = _appliance_responders(host)
        appliance_responders = len(responders)
        if appliance_responders == 1:
            advertised = responders[0].secure_ports
            plaintext_port = responders[0].plaintext_port
            with contextlib.suppress(Exception):  # guarded like the first read
                plaintext = _read_plaintext_identity(host, plaintext_port) or plaintext
        elif appliance_responders > 1:
            return HostProbe(
                host=host,
                candidates=[],
                confirmed=[],
                advertised=advertised,
                plaintext=plaintext,
                plaintext_port=plaintext_port,
                appliance_responders=appliance_responders,
            )
        else:
            # Still dialled: an appliance that declares no type of its own
            # would otherwise never be reached. Only a failure is reported
            # as the other stack's.
            typeless_stack = True

    if legacy_http and plaintext_port is None and not advertised:
        # Nothing to scan for: this lineage serves no CoAP at all.
        return HostProbe(host=host, candidates=[], confirmed=[], legacy_http=True)
    if legacy_http and (plaintext_port is not None or advertised):
        # Both answered: CoAP wins and the flow proceeds as an ordinary
        # device, but the 8888 answer is unusual enough to want in the log.
        _LOGGER.debug("%s answered both legacy 8888 and plaintext CoAP; CoAP wins", host)

    try:
        confirmed = _clienthello_scan(host, _probe_ports(advertised), _preferred_port(advertised))
    except Exception as exc:  # an older wheel degrades to the sweep
        _LOGGER.debug("ClientHello probe unavailable (%s); falling back to UDP sweep", exc)
        confirmed = []
    if confirmed:
        _LOGGER.debug("DTLS port(s) confirmed on %s: %s", host, confirmed)
        return HostProbe(
            host=host,
            candidates=confirmed,
            confirmed=confirmed,
            advertised=advertised,
            plaintext=plaintext,
            plaintext_port=plaintext_port,
            legacy_http=legacy_http,
            typeless_stack=typeless_stack,
        )

    sweep, candidates = sweep_ports(host, PROBE_PORT_RANGE, LIVENESS_PROBE_TIMEOUT_S)
    # No early "nothing here" fast-fail on an empty sweep: the rescue always
    # keeps PREFERRED_PROBE_PORTS as candidates (issue #192), so a real
    # handshake attempt still happens. What the sweep saw is carried along
    # instead, and _classify_handshake_failure turns it into a message once
    # those attempts have actually failed.
    _LOGGER.debug(
        "No DTLS server confirmed on %s; sweep saw live=%s refused=%s unreachable=%s, trying %s",
        host,
        sweep.live,
        sweep.refused,
        sweep.unreachable,
        candidates,
    )
    return HostProbe(
        host=host,
        candidates=candidates,
        confirmed=[],
        swept=sweep,
        advertised=advertised,
        plaintext=plaintext,
        plaintext_port=plaintext_port,
        legacy_http=legacy_http,
        typeless_stack=typeless_stack,
    )


def answered(scan: HostProbe) -> bool:
    """True if anything LocalThings can talk to answered the look."""
    return bool(scan.confirmed or scan.plaintext_port is not None or scan.legacy_http)


def answers(host: str) -> bool:
    """True if anything LocalThings can talk to answered at `host`."""
    return answered(look(host))


@dataclass(frozen=True)
class PlaintextIdentity:
    """What the device said about itself before we authenticated to it.

    Unauthenticated, so it is good for naming a port and quoting a board
    string in a failure message -- never for keying an entry, which needs
    the identity a handshake proved.
    """

    device_id: str | None
    model: str
    vendor_id: str
    firmware: str
    name: str
    device_types: tuple[str, ...] = ()


def is_appliance_type(device_type: str) -> bool:
    """A functional OCF device type, beyond the mandatory 'oic.wk.d'."""
    return device_type.startswith(("oic.d.", "x.com.st.d."))


def declares_no_appliance(device_types: tuple[str, ...]) -> bool:
    """`/oic/d` lists its types and none is an appliance's (#540's
    'oic.wk.d'-only stack). Every captured appliance declares one; an empty
    `rt` says nothing either way."""
    return bool(device_types) and not any(is_appliance_type(t) for t in device_types)


def _source_ip(host: str) -> str | None:
    """The local address the OS would route to `host` from. A UDP connect
    sends nothing; it only picks the route."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect((host, 5683))
            return sock.getsockname()[0]
        except OSError:
            return None


def _ipv4(host: str) -> str | None:
    """`host` as an IPv4 literal: multicast discovery takes no hostname (#902)."""
    try:
        return str(socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0])
    except (OSError, IndexError) as exc:
        _LOGGER.debug("No IPv4 address for %s; skipping multicast discovery: %s", host, exc)
        return None


def _ocf_responders(host: str) -> tuple:
    """Every OCF responder at `host`, found over multicast (#540).

    Only for an address whose unicast 5683 answer is a non-appliance stack:
    multicast is TTL 1, so it finds nothing across a router or VLAN, and on
    every other device unicast already reaches the appliance. Empty when it
    finds nothing or can't run.
    """
    from smartthings_local.protocol.ocf_multicast import discover_ocf_responders

    address = _ipv4(host)
    interface = _source_ip(address) if address is not None else None
    if address is None or interface is None:
        return ()
    try:
        found = discover_ocf_responders(
            address,
            interface_address=interface,
            per_read_timeout=PLAINTEXT_READ_TIMEOUT_S,
            retries=PLAINTEXT_DISCOVERY_RETRIES,
        )
    except (OSError, ValueError) as exc:
        _LOGGER.debug("Multicast responder discovery on %s failed: %s", host, exc)
        return ()
    _LOGGER.debug("OCF responders at %s: %s (%s)", host, found.responders, found.error_code)
    return found.responders


def _appliance_responders(host: str) -> list:
    """The responders at `host` that declare an appliance type and advertise
    a secure port."""
    return [
        r
        for r in _ocf_responders(host)
        if any(is_appliance_type(t) for t in r.rt) and r.secure_ports
    ]


def _discover_advertised_ports(
    host: str, candidates: Sequence[int] = PLAINTEXT_DISCOVERY_PORTS
) -> tuple[tuple[int, ...], int | None]:
    """Secure ports the device advertises, and the plaintext port that answered.

    Candidates go out one at a time, stopping at the first port that
    advertises something: two concurrent blockwise reads against one device
    corrupt each other -- IoTivity classic appears to key transfer state per
    peer address, not per port -- which measured as 10/12 malformed
    responses in parallel vs 12/12 clean sequentially on a real dishwasher.
    Multicast would find the same socket and is deliberately not used -- it
    is TTL 1, so it finds nothing on the routed or VLAN'd install this
    integration keeps meeting (issues #192, #321), and since 5683 is bound
    to INADDR_ANY there is nothing it would add (issue #482).
    """
    from smartthings_local.protocol.ocf_discovery import discover_ocf_secure_ports

    ports: list[int] = []
    answered: int | None = None
    for port in candidates:
        result = discover_ocf_secure_ports(
            host,
            discovery_port=port,
            timeout=PLAINTEXT_DISCOVERY_TIMEOUT_S,
            retries=PLAINTEXT_DISCOVERY_RETRIES,
        )
        if result.response_received and answered is None:
            answered = port
        for advertised in result.ports:
            if advertised not in ports:
                ports.append(advertised)
        if ports:
            break
    _LOGGER.debug("Plaintext CoAP on %s: answered on %s, advertised %s", host, answered, ports)
    return tuple(ports), answered


def moved_secure_port(
    host: str,
    current: int,
    device_id: str | None = None,
    *,
    probe_scan: bool = False,
    include_current: bool = False,
) -> tuple[int | None, bool]:
    """A different secure port the device now answers on, if there is one,
    and whether the device advertised its ports at all.

    For a reconnect whose handshake failed: ports are kernel-assigned and
    move across a power cycle (WD86 58227 -> 41820, #435), so the stored
    one can go stale while the device is fine. The plaintext advertisement
    is tried first, then, with `probe_scan`, the slower ClientHello probe
    (AV boards advertise nothing in plaintext). 5684 is never returned: it
    answers on any board, and on the S61B it served no PSK session at all
    (#435). With `include_current`, `current` is returned when it is the
    port found: a device that came up during the failed handshake.

    An advertisement also says the appliance is on the network, whatever
    its secure port does with a handshake, which is the one thing a failed
    reconnect otherwise can't tell (issue #1298).

    When 5683 is answered by a non-appliance stack (#540), its ports are
    not the device's: the responder whose `di` is the entry's `device_id`
    is found over multicast instead.
    """
    advertised, plaintext_port = _discover_advertised_ports(host)
    if device_id and plaintext_port is not None:
        identity = _read_plaintext_identity(host, plaintext_port)
        if identity is not None and declares_no_appliance(identity.device_types):
            from smartthings_local.protocol.ocf_multicast import secure_ports_for_di

            advertised = secure_ports_for_di(_ocf_responders(host), device_id)
    awake = bool(advertised)
    skip = (current, MULTICAST_SECURE_PORT)
    moved = next((port for port in advertised if port not in skip), None)
    if moved is not None:
        return moved, awake
    if include_current and current in advertised:
        return current, awake
    if not probe_scan:
        return None, awake
    try:
        live = _clienthello_scan(host, _probe_ports(advertised), _preferred_port(advertised))
        for port in live:
            if port not in skip:
                _LOGGER.debug("port on %s moved via ClientHello probe: %s", host, port)
                return port, awake
        if include_current and current in live:
            return current, awake
    except Exception as exc:
        _LOGGER.debug("ClientHello probe during port rediscovery on %s failed: %s", host, exc)
    return None, awake


def answering_secure_ports(host: str, skip: tuple[int, ...]) -> list[int]:
    """The DTLS ports on `host` that answer a ClientHello, outside `skip`.

    For a device whose advertised port is dead (#1218). A board may answer
    from its live port whichever one was dialled, so this can find one that
    isn't probed itself. Takes seconds."""
    try:
        live = _clienthello_scan(host, _probe_ports(()))
    except Exception as exc:
        _LOGGER.debug("ClientHello probe on %s failed: %s", host, exc)
        return []
    return [p for p in live if p not in skip and p != MULTICAST_SECURE_PORT]


def _read_plaintext_identity(host: str, port: int) -> PlaintextIdentity | None:
    """/oic/d and /oic/p, unauthenticated, on the port that just answered."""
    import cbor2
    from smartthings_local.protocol.ocf_discovery import read_plaintext_ocf_resource

    def _read(href: str) -> dict:
        result = read_plaintext_ocf_resource(
            host,
            href,
            port=port,
            timeout=PLAINTEXT_READ_TIMEOUT_S,
            retries=PLAINTEXT_DISCOVERY_RETRIES,
        )
        if not result.successful or not result.payload:
            return {}
        try:
            body = cbor2.loads(result.payload)
        except Exception:  # a malformed rep is just no answer, not an error
            return {}
        return body if isinstance(body, dict) else {}

    with ThreadPoolExecutor(max_workers=2) as ex:
        device, platform = list(ex.map(_read, ["/oic/d", "/oic/p"]))

    if not device and not platform:
        return None
    return PlaintextIdentity(
        device_id=device.get("di"),
        model=platform.get("mnmo", ""),
        vendor_id=platform.get("vid", ""),
        firmware=platform.get("mnfv", ""),
        name=device.get("n", ""),
        device_types=device_types_of(device),
    )


# Credential-type bits of doxm's `sct` (OCF oic.sec.credtype).
_SCT_PSK = 0x1
_SCT_CERTIFICATE = 0x8


@dataclass(frozen=True)
class CredentialHint:
    """What plaintext `/oic/sec/doxm` says about the credential a device takes.

    A hint for which setup step to show first, never proof: it is read
    unauthenticated, and only a completed handshake settles the carrier.
    """

    sct: int | None = None
    owner_uuid: str | None = None

    @property
    def suggests_psk(self) -> bool:
        """PSK bit set and certificate bit clear: the device needs a PSK.

        Every `sct: 1` unit reported so far refused every certificate.
        """
        return self._only(_SCT_PSK, _SCT_CERTIFICATE)

    @property
    def suggests_certificate(self) -> bool:
        """Certificate bit set and PSK bit clear: self-signed, then AC14K_M.

        `sct: 8` units take the self-signed leaf, and the ones that refuse it
        want a leaf chained to AC14K_M rather than a PSK.
        """
        return self._only(_SCT_CERTIFICATE, _SCT_PSK)

    def _only(self, wanted: int, excluded: int) -> bool:
        # Unknown or mixed bits suggest nothing, so every credential stays offered.
        return self.sct is not None and bool(self.sct & wanted) and not self.sct & excluded


def read_credential_hint(host: str, port: int | None = None) -> CredentialHint:
    """`sct` and `devowneruuid` from plaintext doxm, or an empty hint.

    `port` is the appliance's own plaintext port when setup found one, which
    is not 5683 where another stack shares the address (#540). Otherwise
    one port at a time, for the same Block2 reason as
    `_discover_advertised_ports`. A missing or malformed answer is an empty
    hint rather than an error: this only orders a menu.
    """
    import cbor2
    from smartthings_local.protocol.ocf_discovery import read_plaintext_ocf_resource

    from .credentials import InvalidCredentialConfig, normalize_psk_identity

    for candidate in [port] if port is not None else PLAINTEXT_DISCOVERY_PORTS:
        try:
            result = read_plaintext_ocf_resource(
                host,
                "/oic/sec/doxm",
                port=candidate,
                timeout=PLAINTEXT_READ_TIMEOUT_S,
                retries=PLAINTEXT_DISCOVERY_RETRIES,
            )
            body = cbor2.loads(result.payload) if result.successful and result.payload else None
        except Exception as exc:
            _LOGGER.debug("Plaintext doxm read on %s:%d failed: %s", host, candidate, exc)
            continue
        if not isinstance(body, dict):
            continue
        sct = body.get("sct")
        if isinstance(sct, bool) or not isinstance(sct, int):
            sct = None
        try:
            # An unowned device reports the nil UUID, which this rejects.
            owner_uuid = normalize_psk_identity(body.get("devowneruuid"))
        except InvalidCredentialConfig:
            owner_uuid = None
        _LOGGER.debug("Plaintext doxm on %s:%d: sct=%s", host, candidate, sct)
        return CredentialHint(sct=sct, owner_uuid=owner_uuid)
    return CredentialHint()


# A network scan looks at every address once, so it asks less of each than
# `look` does: one ClientHello round over the conventional ports, no sweep.
SCAN_PROBE_TIMEOUT_S = 1.0
SCAN_PROBE_RETRIES = 1
# Each probe dials every port from its own thread, so the host count in
# flight is kept low.
SCAN_WORKERS = 16
# A /22. A wider subnet is cut to the /24 around the address (`scan_targets`).
SCAN_MAX_HOSTS = 1022


@dataclass(frozen=True)
class ScanHit:
    """An address that answered like an appliance, and what it called itself.

    `identified` is whether it said what it is: a model or name in plaintext,
    or the legacy 8888 bridge. A bare DTLS reply is not proof, since other
    devices answer a ClientHello with an alert (#1406).
    """

    host: str
    label: str = ""
    identified: bool = True


# The only ranges a scan will walk: anyone who can type a range into the setup
# dialog could otherwise point it at a public network.
_PRIVATE_RANGES = tuple(
    ipaddress.IPv4Network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def is_private_range(network: ipaddress.IPv4Network) -> bool:
    """Whether the whole of `network` lies in private address space."""
    return any(network.subnet_of(private) for private in _PRIVATE_RANGES)


def scan_targets(address: str, prefix: int, skip: Iterable[str] = ()) -> list[str]:
    """The other hosts of the subnet `address`/`prefix` is on, for a scan.

    A subnet wider than SCAN_MAX_HOSTS is cut to the /24 around `address`;
    a /32 has nobody else to find. An address outside private space has no
    subnet worth scanning.
    """
    network = ipaddress.IPv4Interface(f"{address}/{prefix}").network
    if network.num_addresses - 2 > SCAN_MAX_HOSTS:
        network = ipaddress.IPv4Interface(f"{address}/24").network
    if not is_private_range(network):
        return []
    return range_targets(network, {address, *skip})


def range_targets(network: ipaddress.IPv4Network, skip: Iterable[str] = ()) -> list[str]:
    """The hosts of `network` except `skip`, for a scan of a range the user gave."""
    skipped = set(skip)
    return [str(host) for host in network.hosts() if str(host) not in skipped]


def _scan_one(host: str, cancel: threading.Event | None = None) -> ScanHit | None:
    """`host` if it answers a DTLS ClientHello on the conventional ports or
    serves the legacy 8888 bridge, with the model it reports when it will say.
    Nothing once `cancel` is set."""
    if cancel is not None and cancel.is_set():
        return None
    answered = False
    try:
        from smartthings_local.protocol.dtls_probe import probe_dtls_ports

        result = probe_dtls_ports(
            host,
            PROBE_PORT_RANGE,
            timeout=SCAN_PROBE_TIMEOUT_S,
            retries=SCAN_PROBE_RETRIES,
        )
        answered = bool(result.responder_ports)
    except Exception as exc:  # an older wheel has no probe: only 8888 is checked
        _LOGGER.debug("ClientHello scan of %s unavailable: %s", host, exc)
    legacy = _legacy_http_open(host, SCAN_PROBE_TIMEOUT_S)
    if not (answered or legacy):
        return None
    label = ""
    said_what_it_is = legacy
    with contextlib.suppress(Exception):
        _advertised, port = _discover_advertised_ports(host)
        if port is not None and (identity := _read_plaintext_identity(host, port)):
            # `mnmo` is `<model>|<board>|...`; only the part before the pipe
            # reads as a model (resolve_model).
            label = resolve_model(identity.model, None) or identity.name
            said_what_it_is = True
    return ScanHit(host, label, said_what_it_is)


def scan(hosts: Iterable[str], cancel: threading.Event | None = None) -> list[ScanHit]:
    """Every address of `hosts` that answers like an appliance, in address
    order. Blocking: one probe per host, SCAN_WORKERS at a time. Setting
    `cancel` (the flow closed) ends it at the next address."""
    with ThreadPoolExecutor(max_workers=SCAN_WORKERS, thread_name_prefix="localthings-scan") as ex:
        hits = [hit for hit in ex.map(partial(_scan_one, cancel=cancel), hosts) if hit is not None]
    return sorted(hits, key=lambda hit: ipaddress.ip_address(hit.host))
