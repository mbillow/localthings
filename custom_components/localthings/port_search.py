"""Searching for an appliance's endpoint, and when that is justified (#977).

Some boards bind every socket to a kernel-assigned port and answer nothing on
the conventional ones (HW-Q800C, HW-Q990B, HW-Q930D), or answer 5683 from a
stack that isn't the appliance's (#1336), so only a search of the ephemeral
range finds them. That costs thousands of datagrams, so it is justified only
while the host is up and its known endpoint is gone, and failed searches back
off. The search finds the appliance's plaintext socket, which advertises its
secure port. Everything here is blocking.
"""

from __future__ import annotations

import errno
import logging
import secrets
import select
import socket
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass

from smartthings_local.errors import MalformedMessageError
from smartthings_local.protocol.coap import (
    ACCEPT,
    CF_CBOR,
    METHOD_GET,
    TYPE_NON,
    URI_PATH,
    build_coap,
    parse_coap,
)
from smartthings_local.protocol.ocf_multicast import read_ocf_responder

from .const import (
    LIVENESS_PROBE_TIMEOUT_S,
    PLAINTEXT_DISCOVERY_RETRIES,
    PLAINTEXT_READ_TIMEOUT_S,
    SEARCH_BOOT_FALLBACK_S,
    SEARCH_GATE_ATTEMPTS,
    SEARCH_MAX_FAILURES,
    SEARCH_RANGE,
    SEARCH_RATES,
    SEARCH_REPLY_GRACE_S,
    SEARCH_RETRY_INTERVAL_S,
    SEARCH_STACK_PORT,
    SEARCH_USUAL_PASSES,
    SEARCH_USUAL_PORTS,
    SEARCH_USUAL_RATE,
)
from .probing import HostProbe, find_live_ports, is_appliance_type

_LOGGER = logging.getLogger(__name__)


def warranted_at_setup(scan: HostProbe) -> bool:
    """Whether setup should search `scan.host` for the appliance's endpoint.

    Only when nothing named it, or only a stack that isn't the appliance's
    answered (#1336), and the host is up: a mistyped or switched-off address
    costs no search. Never backed off, since a user is waiting on it.
    """
    host = scan.host
    if scan.typeless_stack:
        return _verdict(host, True, "only a stack that isn't the appliance's answered")
    if scan.legacy_http or scan.confirmed or scan.advertised or scan.plaintext_port is not None:
        return False
    swept = scan.swept
    if swept is not None and swept.refused:
        return _verdict(host, True, f"UDP {swept.refused[0]} refused, so the host is up")
    if swept is not None and swept.unreachable:
        return _verdict(host, False, "the host is unreachable")
    if _answers_tcp(host):
        return _verdict(host, True, f"TCP {SEARCH_STACK_PORT} answered, so the host is up")
    return _verdict(host, False, f"nothing answered, TCP {SEARCH_STACK_PORT} included")


class ReconnectGate:
    """Whether a reconnect search is justified, kept per entry.

    Only when the stored secure port is refused, which proves the host is up
    and that socket gone, as after a power cycle. A port still bound (standby,
    a transient) and a host that is off are both silent, so they cost the
    check's datagrams and no search.
    """

    def __init__(self) -> None:
        self._failures = 0
        self._last_failure = 0.0
        # When the host was first seen up with its stored port gone.
        self._up_since: float | None = None

    def warranted(self, host: str, stored_port: int, now: float) -> bool:
        if self._failures >= SEARCH_MAX_FAILURES:
            return _verdict(host, False, f"{self._failures} searches failed in a row")
        if self._failures and now < self._retry_at:
            return _verdict(host, False, f"backing off for {self._retry_at - now:.0f} s")
        refused = _refused(host, [stored_port, SEARCH_STACK_PORT])
        if stored_port not in refused:
            self._up_since = None
            return _verdict(host, False, f"stored port {stored_port} wasn't refused")
        if self._up_since is None:
            self._up_since = now
        if SEARCH_STACK_PORT not in refused:
            return _verdict(
                host, True, f"stored port {stored_port} refused, {SEARCH_STACK_PORT} bound"
            )
        waited = now - self._up_since
        return _verdict(
            host,
            waited >= SEARCH_BOOT_FALLBACK_S,
            f"stored port {stored_port} refused, {SEARCH_STACK_PORT} not bound "
            f"after {waited:.0f} of {SEARCH_BOOT_FALLBACK_S:.0f} s",
        )

    def record(self, host: str, found: bool, now: float) -> None:
        """A search's outcome: a find clears the back-off, a miss extends it."""
        if found:
            self._failures = 0
            self._up_since = None
            return
        self._failures += 1
        self._last_failure = now
        if self._failures >= SEARCH_MAX_FAILURES:
            _LOGGER.warning(
                "Port search of %s found nothing (%d/%d); not searching again until "
                "it is set up anew or Home Assistant restarts",
                host,
                self._failures,
                SEARCH_MAX_FAILURES,
            )
        else:
            _LOGGER.warning(
                "Port search of %s found nothing (%d/%d); next search in %.0f s at the earliest",
                host,
                self._failures,
                SEARCH_MAX_FAILURES,
                self._retry_at - now,
            )

    @property
    def _retry_at(self) -> float:
        return self._last_failure + SEARCH_RETRY_INTERVAL_S * 2 ** (self._failures - 1)


@dataclass(frozen=True)
class Found:
    """The appliance's plaintext port, and the secure ports it advertises."""

    plaintext_port: int
    secure_ports: tuple[int, ...]


_HOST_LOCKS: dict[str, threading.Lock] = {}
_HOST_LOCKS_GUARD = threading.Lock()
# The last plaintext port found per address. Setup looks at a host more than
# once (a certificate probe, then the PSK one), and a stale port costs one read.
_FOUND: dict[str, int] = {}


def search(
    host: str,
    device_id: str | None = None,
    cancel: threading.Event | None = None,
    *,
    slow: bool = False,
) -> Found | None:
    """Ask every port at `host` for /oic/res until the appliance answers.

    Only a responder that declares an appliance type and advertises a secure
    port counts, so a helper stack sharing the address is passed over (#1336);
    with `device_id`, its unauthenticated `di` must match too. One search per
    host at a time, since a setup and a reconnect can both be warranted at
    once. The last port found is asked first. The range goes at each of
    SEARCH_RATES in turn until a pass finds the appliance, or only at the
    slowest with `slow`. Takes up to about 270 s; `cancel` ends it early.
    """
    rates = SEARCH_RATES[-1:] if slow else SEARCH_RATES
    try:
        address = socket.gethostbyname(host)
    except OSError:
        return None
    with _HOST_LOCKS_GUARD:
        lock = _HOST_LOCKS.setdefault(address, threading.Lock())
    while not lock.acquire(timeout=1.0):
        if cancel is not None and cancel.is_set():
            return None
    started = time.monotonic()
    try:
        with _Search(address, device_id, cancel) as asker:
            remembered = _FOUND.get(address)
            found = asker.appliance_at(remembered) if remembered is not None else None
            found = found or asker.ask(
                [port for _ in range(SEARCH_USUAL_PASSES) for port in SEARCH_USUAL_PORTS],
                SEARCH_USUAL_RATE,
            )
            for rate in rates:
                found = found or asker.ask(SEARCH_RANGE, rate)
            sent = asker.sent
        if found:
            _FOUND[address] = found.plaintext_port
    finally:
        lock.release()
    _LOGGER.debug(
        "Port search of %s: %s after %d requests in %.0f s",
        host,
        found,
        sent,
        time.monotonic() - started,
    )
    return found


class _Search:
    """Sends GET /oic/res to chosen ports and reads who answers."""

    def __init__(self, address: str, device_id: str | None, cancel: threading.Event | None) -> None:
        self._address = address
        self._device_id = device_id
        self._cancel = cancel
        self._secret = secrets.token_bytes(6)
        self._answered: set[int] = set()
        self.sent = 0
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setblocking(False)

    def __enter__(self) -> _Search:
        return self

    def __exit__(self, *exc: object) -> None:
        self._sock.close()

    def ask(self, ports: Iterable[int], rate: float) -> Found | None:
        """Ask each port once, evenly spaced; never in a burst after falling
        behind, such as while a responder's identity is read. Each call reads
        a responder again, since a read a busy appliance dropped looks the
        same as a helper's."""
        self._answered.clear()
        due = time.monotonic()
        for port in ports:
            if self._cancel is not None and self._cancel.is_set():
                return None
            self._send(port)
            due = max(due + 1 / rate, time.monotonic())
            if (found := self._collect(due)) is not None:
                return found
        return self._collect(time.monotonic() + SEARCH_REPLY_GRACE_S)

    def _send(self, port: int) -> None:
        # The port asked rides in the token, so a reply names its request.
        token = self._secret + port.to_bytes(2, "big")
        options = [(URI_PATH, b"oic"), (URI_PATH, b"res"), (ACCEPT, CF_CBOR)]
        try:
            self._sock.sendto(
                build_coap(TYPE_NON, METHOD_GET, secrets.randbits(16), token, options),
                (self._address, port),
            )
        except OSError:
            return  # a full send buffer: the port goes unasked this pass
        self.sent += 1

    def _collect(self, until: float) -> Found | None:
        while (left := until - time.monotonic()) > 0:
            if not select.select([self._sock], [], [], left)[0]:
                return None
            try:
                data, (ip, port) = self._sock.recvfrom(2048)
            except OSError:
                continue
            if ip != self._address or port in self._answered or not self._answers_us(data):
                continue
            self._answered.add(port)
            if (found := self.appliance_at(port)) is not None:
                return found
        return None

    def _answers_us(self, data: bytes) -> bool:
        try:
            _kind, code, _mid, token, _options, _payload = parse_coap(data)
        except (MalformedMessageError, ValueError, IndexError):
            return False
        return code == _CONTENT and len(token) == 8 and token[:6] == self._secret

    def appliance_at(self, port: int) -> Found | None:
        responder = read_ocf_responder(
            self._address,
            port,
            timeout=PLAINTEXT_READ_TIMEOUT_S,
            retries=PLAINTEXT_DISCOVERY_RETRIES,
        )
        appliance = any(is_appliance_type(t) for t in responder.rt)
        _LOGGER.debug(
            "Port search of %s: %d answered, types %s, secure ports %s",
            self._address,
            port,
            responder.rt,
            responder.secure_ports,
        )
        if not appliance or not responder.secure_ports:
            return None
        if self._device_id and responder.di != self._device_id:
            return None
        return Found(port, responder.secure_ports)


_CONTENT = 0x45  # 2.05


def _verdict(host: str, warranted: bool, why: str) -> bool:
    _LOGGER.debug("Port search of %s %s: %s", host, "warranted" if warranted else "skipped", why)
    return warranted


def _refused(host: str, ports: list[int]) -> frozenset[int]:
    """Which of `ports` answer a datagram with ICMP port-unreachable, asking a
    silent one again in case its reply was lost."""
    refused: set[int] = set()
    for _ in range(SEARCH_GATE_ATTEMPTS):
        pending = [port for port in ports if port not in refused]
        swept = find_live_ports(host, pending, LIVENESS_PROBE_TIMEOUT_S)
        refused.update(swept.refused)
        if swept.unreachable or len(refused) == len(ports):
            break
    return frozenset(refused)


def _answers_tcp(host: str) -> bool:
    """A RST or a SYN-ACK from TCP SEARCH_STACK_PORT: something is at `host`."""
    for _ in range(SEARCH_GATE_ATTEMPTS):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(LIVENESS_PROBE_TIMEOUT_S)
            try:
                if sock.connect_ex((host, SEARCH_STACK_PORT)) in (0, errno.ECONNREFUSED):
                    return True
            except OSError:
                continue
    return False
