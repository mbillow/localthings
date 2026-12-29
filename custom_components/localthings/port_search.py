"""When a search for an appliance's endpoint is justified (#977).

Some boards bind every socket to a kernel-assigned port and answer nothing on
the conventional ones (HW-Q800C, HW-Q990B, HW-Q930D), or answer 5683 from a
stack that isn't the appliance's (#1336), so only a search of the ephemeral
range finds them. That costs thousands of datagrams, so it is justified only
while the host is up and its known endpoint is gone, and failed searches back
off. The checks here are blocking.
"""

from __future__ import annotations

import errno
import logging
import socket

from .const import (
    LIVENESS_PROBE_TIMEOUT_S,
    SEARCH_BOOT_FALLBACK_S,
    SEARCH_GATE_ATTEMPTS,
    SEARCH_MAX_FAILURES,
    SEARCH_RETRY_INTERVAL_S,
    SEARCH_STACK_PORT,
)
from .probing import HostProbe, find_live_ports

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
