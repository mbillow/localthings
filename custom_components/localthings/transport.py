"""What this integration needs from a connection to an appliance (issue #168).

The coordinator, the config flow's probe, `registry.identity` and
`registry.subdevices` reach a device only through `Transport`: connect, read,
write, pace, close, and OBSERVE where the transport has it. `DtlsTransport`
is CoAP-DTLS; `legacy_http_transport.LegacyHttpTransport` is the 8888 bridge.

Decoding sits behind the seam, so nothing above it knows the wire format,
and `supports_observe` says whether `subscribe`/`refresh_observes` mean
anything.
"""

from __future__ import annotations

import ipaddress
import time
import zlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

import cbor2
from smartthings_local.errors import FragmentLimitTimeoutError
from smartthings_local.protocol.auth import AuthenticationProvider
from smartthings_local.protocol.dtls_session import (
    ConnectCancellation,
    DtlsCoapSession,
    ObserveDelivery,
)

from .const import (
    CONF_DEVICE_TOKEN,
    CONF_HOST,
    CONF_LEAF_CERT_PEM,
    CONF_LEAF_KEY_PEM,
    CONF_LEGACY_FAMILY,
    CONF_PORT,
    CONF_TRANSPORT,
    DTLS_LOCAL_PORT_BASE,
    TRANSPORT_LEGACY_HTTP,
)
from .session import authentication_provider_from_entry, entry_endpoint

if TYPE_CHECKING:
    from .registry.mfl import HrefBackoff

# Ports for a host whose last octet another entry's host shares (#918): above
# every last-octet port, up to the top of the range.
_SHARED_OCTET_BASE = DTLS_LOCAL_PORT_BASE + 256
_SHARED_OCTET_SPAN = 65536 - _SHARED_OCTET_BASE


def earlier_hosts(entries: Iterable[Any], entry: Any = None) -> list[str]:
    """The hosts of the config entries set up before `entry`, for
    local_source_port; every entry's host when `entry` is None (a new one)."""

    def _order(e: Any) -> tuple:
        return (e.created_at, e.entry_id)

    return [
        e.data["host"]
        for e in entries
        if "host" in e.data
        and (entry is None or (e.entry_id != entry.entry_id and _order(e) < _order(entry)))
    ]


def _octet_port(host: str) -> int:
    try:
        offset = int(ipaddress.IPv4Address(host)) & 0xFF
    except (ipaddress.AddressValueError, ValueError):
        offset = zlib.crc32(host.encode()) & 0xFF
    return DTLS_LOCAL_PORT_BASE + offset


def local_source_port(host: str, earlier: Iterable[str] = ()) -> int:
    """Deterministic UDP source port for this device's DTLS socket.

    This firmware's peer table has no cap, no idle timeout and no LRU, so
    reconnecting from a fresh ephemeral port each time leaves the old entry
    live and accumulates contexts. Reconnecting over an entry the device
    still holds destroys the stale peer instead, because a ClientHello is
    not application data it can read (issue #486). Shared by the coordinator
    and the config flow, so setup attempts land on the same peer entry the
    entry's session later replaces (issue #504).

    The port is DTLS_LOCAL_PORT_BASE plus the last IPv4 octet (a CRC32 fold
    for a hostname), and must be unique among this host's sessions: two
    devices on one port broke each other's sessions every reconnect (#918).
    `earlier` are the hosts of the entries set up before this one
    (earlier_hosts); when one shares this host's port, this host takes a
    CRC32-derived port above that range instead. Only the newer device of
    a colliding pair moves, so adding a device never moves an existing one.
    """
    port = _octet_port(host)
    if any(other != host and _octet_port(other) == port for other in earlier):
        return _SHARED_OCTET_BASE + zlib.crc32(host.encode()) % _SHARED_OCTET_SPAN
    return port


def spare_source_port(host: str, earlier: Iterable[str] = ()) -> int:
    """A second fixed source port, for the handshake after one that was cut.

    A TV whose handshake was abandoned after its ServerHello repeats that
    flight for up to two minutes and ignores every new ClientHello from the
    same port. Fixed, like local_source_port, so a TV holds at most two peers
    of ours.
    """
    offset = zlib.crc32(f"{host}/spare".encode()) % _SHARED_OCTET_SPAN
    if _SHARED_OCTET_BASE + offset == local_source_port(host, earlier):
        offset = (offset + 1) % _SHARED_OCTET_SPAN
    return _SHARED_OCTET_BASE + offset


class DecodeError(ValueError):
    """A success response arrived, but its body could not be decoded.

    Distinct from a transport failure: the device answered. Carries the
    response code and the raw payload so a debug read can still report what
    arrived.
    """

    def __init__(self, message: str, *, code: int, payload: bytes) -> None:
        super().__init__(message)
        self.code = code
        self.payload = payload


class AuthRejected(Exception):
    """The device refused this entry's credentials outright -- the 8888
    bridge's 401 for a device token it no longer accepts. Only new
    credentials help, so the coordinator raises Home Assistant's reauth
    rather than retrying."""


class OvenStartUnconfirmed(Exception):
    """A staged legacy oven start lost its response and must not be replayed."""


def _is_success(code: int) -> bool:
    """A 2.xx response class -- the only one whose body is CBOR by contract.
    An error response often carries a plain diagnostic string instead."""
    return code >> 5 == 2


def _decode_read(code: int, payload: bytes) -> tuple[int, Any]:
    if not payload:
        return code, None
    if not _is_success(code):
        return code, payload
    try:
        return code, cbor2.loads(payload)
    except Exception as err:
        raise DecodeError(str(err), code=code, payload=payload) from err


class Transport(Protocol):
    """The operations every transport must provide.

    `read` returns `(code, body)` with a CoAP response code -- an HTTP
    transport maps its statuses onto the same codes (see
    `legacy_http.http_status_to_coap`), so `_coap_accepted`,
    `_coap_code_str`, diagnostics and the debug services stay transport-
    agnostic. `body` is whatever the payload decoded to: a Property map for
    a Resource, a list for a Collection, `None` for an empty payload. An
    error response's body is left undecoded.

    `write` returns the same pair. Most boards answer a write with an empty
    payload, but the laundry firmware puts its reason for refusing one in
    the response body (`"Control fail, <...>"`), so a transport that dropped
    it would throw away the only account the device gives of its own refusal.
    """

    @property
    def supports_observe(self) -> bool: ...

    def connect(self) -> None: ...

    def close(self) -> None: ...

    def pace(self) -> None: ...

    def read(
        self,
        path_segs: Sequence[str],
        timeout: float,
        query: Sequence[str] = (),
        *,
        max_payload_bytes: int | None = None,
        max_blocks: int | None = None,
    ) -> tuple[int, Any]: ...

    def write(
        self, path_segs: Sequence[str], body: dict | list, timeout: float
    ) -> tuple[int, Any]: ...

    def subscribe(self, path_segs: Sequence[str], *, query: Sequence[str] = ()) -> Any: ...

    def unsubscribe(self, path_segs: Sequence[str]) -> Any: ...

    def refresh_observes(self, paths: Sequence[Sequence[str]]) -> None: ...

    def diagnostics(self) -> dict[str, Any]: ...


_BATCH_QUERY = ("if=oic.if.b",)
_LIVENESS_PATH = ["oic", "d"]
_LIVENESS_TIMEOUT_S = 5.0


def _is_index(segment: str) -> bool:
    return segment.isascii() and segment.isdigit()


def _is_device_collection(path: Sequence[str]) -> bool:
    if len(path) == 3:
        try:
            prefix = UUID(path[0])
        except ValueError:
            return False
        if str(prefix) != path[0].lower():
            return False
        path = path[1:]
    return len(path) == 2 and path[0] == "device" and _is_index(path[1])


class DtlsTransport:
    """CoAP over DTLS -- the transport every supported device speaks.

    A thin wrapper over `DtlsCoapSession`: it owns the session's lifetime
    and the CBOR codec, and forwards everything else. Blocking throughout,
    exactly as the session it wraps is -- callers run it in an executor.
    """

    def __init__(
        self,
        host: str,
        port: int,
        *,
        cert_pem: str | None = None,
        key_pem: str | None = None,
        auth: AuthenticationProvider | None = None,
        on_observe_delivery: Callable[[ObserveDelivery], None] | None = None,
        local_port: int | None = None,
        href_backoff: HrefBackoff | None = None,
        handshake_timeout: float | None = None,
    ) -> None:
        """`auth` is what an entry's session uses (session.py picks it);
        `cert_pem`/`key_pem` are the config flow's probe, which has no entry
        yet. One or the other, as the library itself requires.

        `href_backoff` is the coordinator's, for an entry on a fragment
        length: an href in it answers 4.04 here without being asked."""
        self._host = host
        self._port = port
        self._cert_pem = cert_pem
        self._key_pem = key_pem
        self._auth = auth
        self._on_observe_delivery = on_observe_delivery
        self._local_port = local_port
        # None: the library's own handshake timeout.
        self._handshake_timeout = handshake_timeout
        self._session: DtlsCoapSession | None = None
        self._connect_cancel = ConnectCancellation()
        # /device/<n> paths that answered links and then a batch: asked for
        # the batch straight away from then on, one GET instead of two.
        self._batch_paths: set[tuple[str, ...]] = set()
        self._href_backoff = href_backoff
        # Set when a reply didn't fit the negotiated fragment length and the
        # session stopped answering with it, as on the boards in #504. Later
        # reads then fail at once instead of each waiting out its timeout.
        self.fragment_limit_hit = False
        self.last_fragment_limit_href: str | None = None

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._port

    def connect(self) -> None:
        kwargs: dict[str, Any] = (
            {"auth": self._auth}
            if self._auth is not None
            else {"cert_pem": self._cert_pem, "key_pem": self._key_pem}
        )
        if self._on_observe_delivery is not None:
            kwargs["on_observe_delivery"] = self._on_observe_delivery
        if self._local_port is not None:
            kwargs["local_port"] = self._local_port
        session = DtlsCoapSession(self._host, self._port, **kwargs)
        connect_kwargs: dict[str, Any] = {"cancel": self._connect_cancel}
        if self._handshake_timeout is not None:
            connect_kwargs["timeout"] = self._handshake_timeout
        session.connect(**connect_kwargs)
        session.start_reader()
        self._session = session
        self.fragment_limit_hit = False

    @property
    def negotiated_fragment_length(self) -> int | None:
        """The fragment length in force on this session, or None."""
        return self._session.negotiated_fragment_length if self._session is not None else None

    @property
    def supports_observe(self) -> bool:
        """OBSERVE only without a negotiated fragment length. A notification
        larger than the fragment never arrives, and on a DA_WM_TP1_21_COMMON
        washer the session died with it (#1154). smartthings-local 0.1.28
        primes the subscribe, but no such notification has been tested yet."""
        return self.negotiated_fragment_length is None

    def cancel_connect(self) -> None:
        """End a handshake in progress at once; it raises SessionClosedError.
        Safe from any thread."""
        self._connect_cancel.set()

    def close(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            session.close()

    def _live(self) -> DtlsCoapSession:
        if self._session is None:
            raise RuntimeError("no session")
        return self._session

    def pace(self) -> None:
        self._live().pace()

    def read(
        self,
        path_segs: Sequence[str],
        timeout: float,
        query: Sequence[str] = (),
        *,
        max_payload_bytes: int | None = None,
        max_blocks: int | None = None,
    ) -> tuple[int, Any]:
        """`max_payload_bytes` and `max_blocks` lift the library's Block2
        caps for this one read; only a user-run large read sets them."""
        session = self._live()
        href = "/" + "/".join(path_segs)
        if self.fragment_limit_hit:
            raise TimeoutError("session lost to a reply over the fragment length")
        # A Collection is left to the coordinator, which moves the entry to
        # per-href reads when it keeps not fitting. /oic/* is identity and the
        # liveness probe: a made-up answer there would pass a board that's off.
        backoff = (
            self._href_backoff
            if not query
            and not _is_device_collection(list(path_segs))
            and list(path_segs[:1]) != ["oic"]
            else None
        )
        if backoff is not None and backoff.blocked(href):
            return 0x84, None
        try:
            code, body = self._read(
                session,
                path_segs,
                timeout,
                query,
                max_payload_bytes=max_payload_bytes,
                max_blocks=max_blocks,
            )
        except FragmentLimitTimeoutError:
            self.fragment_limit_hit = not self._still_answers(session, path_segs)
            self.last_fragment_limit_href = href
            if backoff is not None:
                backoff.failed(href)
            raise
        if backoff is not None:
            if _is_success(code):
                backoff.answered(href)
            elif code == 0x84 and self.negotiated_fragment_length is not None:
                # The library waits out the read before it returns this 4.04.
                backoff.failed(href)
        return code, body

    @staticmethod
    def _still_answers(session: DtlsCoapSession, failed: Sequence[str]) -> bool:
        """Whether `session` survived a read the fragment length left
        unanswered. A DA_WM_TP2_20_COMMON dryer's did (#1269)."""
        if list(failed) == _LIVENESS_PATH:
            return False
        try:
            session.pace()
            session.get(_LIVENESS_PATH, timeout=_LIVENESS_TIMEOUT_S)
        except Exception:
            return False
        return True

    def _read(
        self,
        session: DtlsCoapSession,
        path_segs: Sequence[str],
        timeout: float,
        query: Sequence[str],
        *,
        max_payload_bytes: int | None,
        max_blocks: int | None,
    ) -> tuple[int, Any]:
        path = list(path_segs)
        caps = {
            name: value
            for name, value in (
                ("max_payload_bytes", max_payload_bytes),
                ("max_blocks", max_blocks),
            )
            if value is not None
        }
        # LCD_R18 collections (#597) and the R18_BIXBY wall unit's
        # UUID-prefixed collection return links unless asked for the batch.
        seed = not query and _is_device_collection(path)
        if seed and tuple(path) in self._batch_paths:
            return _decode_read(
                *session.get(path, query=list(_BATCH_QUERY), timeout=timeout, **caps)
            )
        deadline = time.monotonic() + timeout
        code, body = _decode_read(*session.get(path, query=tuple(query), timeout=timeout, **caps))
        if seed and code == 0x45 and isinstance(body, dict) and isinstance(body.get("links"), list):
            session.pace()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("device batch read exhausted its timeout")
            code, body = _decode_read(
                *session.get(path, query=list(_BATCH_QUERY), timeout=remaining, **caps)
            )
            if code == 0x45 and isinstance(body, list):
                self._batch_paths.add(tuple(path))
        return code, body

    def write(self, path_segs: Sequence[str], body: dict | list, timeout: float) -> tuple[int, Any]:
        code, payload = self._live().post(list(path_segs), cbor2.dumps(body), timeout=timeout)
        if not payload:
            return code, None
        # Never raised: the write has already been sent, and an exception
        # here would reach the caller's reconnect-and-retry and send it twice.
        try:
            return code, cbor2.loads(payload)
        except Exception:
            return code, payload

    def subscribe(self, path_segs: Sequence[str], *, query: Sequence[str] = ()) -> Any:
        # Also guards the paths that open a session after checking
        # supports_observe, and the observe_resource action.
        if not self.supports_observe:
            raise NotImplementedError("no OBSERVE under a negotiated fragment length")
        return self._live().subscribe(list(path_segs), query=tuple(query))

    def unsubscribe(self, path_segs: Sequence[str]) -> Any:
        return self._live().unsubscribe(list(path_segs))

    def refresh_observes(self, paths: Sequence[Sequence[str]]) -> None:
        self._live().refresh_observes(paths)

    def diagnostics(self) -> dict[str, Any]:
        # Everything this transport sees is already in the resource dump.
        return {}


def create_transport(
    data: Mapping[str, Any],
    *,
    on_observe_delivery: Callable[[ObserveDelivery], None] | None = None,
    local_port: int | None = None,
    href_backoff: HrefBackoff | None = None,
    handshake_timeout: float | None = None,
) -> Transport:
    """The transport an entry's appliance speaks.

    Keyed on what the config flow recorded rather than sniffed here: an
    entry that predates a second transport carries no marker at all, and
    the DTLS default is what it has always been. `legacy_http` is imported
    lazily so an install with no such device never loads it.
    """
    if data.get(CONF_TRANSPORT) == TRANSPORT_LEGACY_HTTP:
        from .legacy_http_transport import LegacyHttpTransport

        return LegacyHttpTransport(
            data[CONF_HOST],
            data[CONF_PORT],
            cert_pem=data[CONF_LEAF_CERT_PEM],
            key_pem=data[CONF_LEAF_KEY_PEM],
            token=data[CONF_DEVICE_TOKEN],
            family=data.get(CONF_LEGACY_FAMILY),
        )
    host, port = entry_endpoint(data)
    return DtlsTransport(
        host,
        port,
        auth=authentication_provider_from_entry(data),
        on_observe_delivery=on_observe_delivery,
        local_port=local_port,
        href_backoff=href_backoff,
        handshake_timeout=handshake_timeout,
    )
