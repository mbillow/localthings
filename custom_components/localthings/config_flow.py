"""Config flow for Local Things integration."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping
from functools import partial
from typing import TYPE_CHECKING, Any, cast

from homeassistant import config_entries
from homeassistant.components import network
from homeassistant.config_entries import (
    SOURCE_DHCP,
    SOURCE_IGNORE,
    SOURCE_INTEGRATION_DISCOVERY,
    SOURCE_REAUTH,
    ConfigFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    ObjectSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from smartthings_local.errors import FragmentLimitTimeoutError, PeerInitiatedHandshakeError
from smartthings_local.protocol.auth import AuthenticationProvider, PskAuth

from . import cloudcourse, port_search, probing
from .const import (
    AUTH_CERTIFICATE,
    AUTH_PSK,
    CLIENTHELLO_PROBE_RETRIES,
    CLIENTHELLO_PROBE_TIMEOUT_S,
    CONF_AUTH_CARRIER,
    CONF_BYPASS_REMOTE_CONTROL,
    CONF_CA_CERT_PEM,
    CONF_CA_KEY_PEM,
    CONF_CAMERA_CASTING,
    CONF_CLOUD_COURSES_ENABLED,
    CONF_DEVICE_KEY,
    CONF_DEVICE_TOKEN,
    CONF_DEVICE_TYPE,
    CONF_DISABLED_SUBDEVICES,
    CONF_DTLS_ENGINE,
    CONF_EPHEMERAL_SOURCE_PORT,
    CONF_FINISH_TIME_HYSTERESIS_MINUTES,
    CONF_FREEZER_DOOR_XOR,
    CONF_HOST,
    CONF_LEAF_CERT_PEM,
    CONF_LEAF_KEY_PEM,
    CONF_LEARN_MODES,
    CONF_LEGACY_FAMILY,
    CONF_MAC,
    CONF_MANUFACTURER,
    CONF_MFL_HREFS,
    CONF_MODEL,
    CONF_OCF_DEVICE_ID,
    CONF_PORT,
    CONF_PORT_SEARCH,
    CONF_POWER_CORRECTION,
    CONF_PSK_IDENTITY,
    CONF_PSK_KEY,
    CONF_PSK_PROFILE,
    CONF_PUSH_INPUT_CHANGES,
    CONF_READ_MODE,
    CONF_SECOND_INTERFACE,
    CONF_SERIAL,
    CONF_SIMPLE_POPUPS,
    CONF_TRANSPORT,
    CONF_USE_MFL,
    CONF_WAKE_MAC,
    CREDENTIAL_GUIDE_URL,
    DEFAULT_CAMERA_CASTING,
    DEFAULT_CLOUD_COURSES_ENABLED,
    DEFAULT_FINISH_TIME_HYSTERESIS_MINUTES,
    DEFAULT_LEARN_MODES,
    DEFAULT_PORT_SEARCH,
    DEFAULT_PUSH_INPUT_CHANGES,
    DEFAULT_SIMPLE_POPUPS,
    DOMAIN,
    DTLS_ENGINE_MFL,
    ISSUES_URL,
    LEGACY_HTTP_PORT,
    PORT_SEARCH_AUTO,
    PORT_SEARCH_OFF,
    PORT_SEARCH_SLOW,
    PROBE_GET_TIMEOUT_S,
    PROBE_PORT_RANGE,
    PSK_PROFILE_OWNER,
    PSK_PROFILE_PEER,
    READ_MODE_MFL_PER_HREF,
    READ_MODE_PER_HREF,
    SERVICE_WRITE_RESOURCE,
    SMARTTHINGS_ADVANCED_URL,
    TRANSPORT_LEGACY_HTTP,
    TROUBLESHOOTING_URL,
    WAKE_FAMILIES,
)
from .credentials import (
    DeviceBinding,
    InvalidCredentialConfig,
    PskIdentityZeroByte,
    authentication_carrier,
    check_device_binding,
    identity_may_be_suggested_from_doxm,
    normalize_psk_identity,
    normalize_psk_key,
    psk_credentials,
)
from .devices import device_info_get, find_entry_device
from .learned import persist as learned_persist
from .learned import stored as learned_stored
from .legacy_http_token import (
    CallbackCertRejected,
    CallbackPortUnavailable,
    obtain_device_token,
)
from .registry.by_type import registry_for
from .registry.capabilities.laundry import cycle_options, personal_course_labels
from .registry.subdevices import MAIN
from .session import certificate_provider, psk_provider, uses_mfl
from .transport import AuthRejected, DtlsTransport, earlier_hosts, local_source_port

# Newer cores type their schemas as probatio and serve it under the
# voluptuous name; older cores have only voluptuous.
if TYPE_CHECKING:
    import probatio as vol
else:
    import voluptuous as vol

_TEXT = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
_MULTILINE = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT, multiline=True))
_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
_HYSTERESIS_MINUTES = NumberSelector(
    NumberSelectorConfig(
        min=0,
        max=30,
        step=1,
        mode=NumberSelectorMode.BOX,
    )
)

# Guided download-cycle setup: how long a round waits for the user to
# select a program, and how often it live-reads /course/vs/0 while doing
# so. The read takes the session lock, so the interval is a few seconds
# rather than sub-second -- fast enough to feel immediate to someone
# standing at the appliance, slow enough not to starve polling.
_CLOUD_WAIT_TIMEOUT_S = 180.0
_CLOUD_PROBE_INTERVAL_S = 3.0

# How often, and how many times, an address refused as a silent second
# interface is asked again: a unit that really moved there answers once it is up.
_SECOND_INTERFACE_RETRY_S = 60.0
_SECOND_INTERFACE_RETRIES = 10

_LOGGER = logging.getLogger(__name__)


async def _follow_once_it_answers(
    hass: HomeAssistant, entry: config_entries.ConfigEntry, sighting: DhcpServiceInfo
) -> None:
    """Hand a refused sighting in again once its address answers: Home
    Assistant doesn't repeat one, so a real move would strand the entry."""
    for _ in range(_SECOND_INTERFACE_RETRIES):
        await asyncio.sleep(_SECOND_INTERFACE_RETRY_S)
        if entry.data[CONF_HOST] == sighting.ip:
            return
        if await hass.async_add_executor_job(probing.answers, sighting.ip):
            await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_DHCP}, data=sighting
            )
            return


# Every form that can show a probe error has to pass these: hassfest rejects a
# literal URL in a translation, and a missing one replaces the whole message.
_ERROR_LINKS = {
    "smartthings_url": SMARTTHINGS_ADVANCED_URL,
    "troubleshooting_url": TROUBLESHOOTING_URL,
}

# Families whose resources come from a Tizen TV's SmartThings service.
_TIZEN_FAMILIES = frozenset({"tv", "monitor", "projector"})

_SAMSUNG_CLOUD_HOST = "connect-v2.samsungiotcloud.com"


class CannotConnect(Exception):
    """Base for every probe failure.

    `error_key` selects which message the user sees. The subclasses below
    exist because "cannot connect" used to cover wildly different situations
    (nothing at that IP, cloud-only firmware, a stale held session, a
    rejected certificate) all under one unhelpful message. Raising this base
    class directly is still valid for a failure that can't be narrowed down.
    """

    error_key = "cannot_connect"
    # The plaintext port the appliance answered on, when the probe found one.
    plaintext_port: int | None = None


class NoResponse(CannotConnect):
    """Nothing at that address answered anything at all."""

    error_key = "no_response"


class PortsClosed(CannotConnect):
    """The host is up and actively refused every port in the range."""

    error_key = "ports_closed"


class NoDtlsServer(CannotConnect):
    """Ports are reachable, but nothing there speaks DTLS."""

    error_key = "no_dtls_server"


class ApplianceNoDtls(CannotConnect):
    """The device identified itself over plaintext CoAP, and no DTLS answered.

    Distinct from NoDtlsServer because the advice differs: there is no
    question left about whether the address belongs to an appliance.
    """

    error_key = "appliance_no_dtls"

    def __init__(self, message: str, model: str, port: str) -> None:
        super().__init__(message)
        self.placeholders = {"model": model, "port": port}


class NonApplianceStack(CannotConnect):
    """The address answers as an OCF stack that isn't an appliance (#540).

    It declares no appliance type, multicast found no appliance behind it
    (usually because Home Assistant is on another subnet), and its secure
    port then failed the handshake.
    """

    error_key = "non_appliance_stack"


class MultipleAppliances(CannotConnect):
    """More than one OCF appliance answers at this address (#540)."""

    error_key = "multiple_appliances"


class HandshakeTimeout(CannotConnect):
    """A DTLS server is confirmed present but never finished the handshake."""

    error_key = "handshake_timeout"


class ExecMemoryDenied(CannotConnect):
    """Home Assistant's own process may not map write+execute memory, which
    cffi needs for the DTLS library's callbacks (#740: systemd's
    MemoryDenyWriteExecute). No port or credential can change that."""

    error_key = "exec_memory_denied"


def _exec_memory_denied(exc: BaseException) -> bool:
    """Whether `exc`, or anything it wraps, is cffi refusing an ffi.callback()."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if "write+execute memory" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False


class CertRejected(CannotConnect):
    """The appliance broke off the handshake over our certificate."""

    error_key = "cert_rejected"


class PskRejected(CannotConnect):
    """The appliance broke off the handshake over our PSK identity or key."""

    error_key = "psk_rejected"


class IdentityUnproven(CannotConnect):
    """A PSK authenticated, but the appliance served no usable `/oic/d` di.

    ECDHE-PSK has no server certificate, so that read is the only proof of
    which appliance holds the key (#435). Without it there is nothing to
    bind the entry to, so setup stops rather than calling the key bad.
    """

    error_key = "identity_unproven"


class HandshakeFailed(CannotConnect):
    """The appliance broke off the handshake for a non-certificate reason."""

    error_key = "handshake_failed"

    def __init__(self, message: str, *, alert: str | None = None) -> None:
        super().__init__(message)
        # The alert it sent, when one was resolved.
        self.alert = alert


class CloudUnreachable(CannotConnect):
    """Samsung's cloud gateway, which mints the UUID, was unreachable."""

    error_key = "cloud_unreachable"


class UnexpectedResponse(CannotConnect):
    """We authenticated, but the device didn't return a usable description."""

    error_key = "unexpected_response"


class DeviceInStandby(CannotConnect):
    """A TV answered from network standby: its power switch reads off."""

    error_key = "tv_in_standby"


class TvServiceOffline(CannotConnect):
    """A TV that authenticates us while the service behind its own resources
    is off, so none of them answer (issue #1186)."""

    error_key = "tv_service_offline"


class TvServiceCanBeEnabled(TvServiceOffline):
    """The same, on a TV that takes a command to turn the service on.

    Carries which TV answered, so it can be checked before the command is
    offered, and the command sent to no other.
    """

    def __init__(self, message: str, *, device_key: str, ocf_device_id: str) -> None:
        super().__init__(message)
        self.device_key = device_key
        self.ocf_device_id = ocf_device_id


class TvServiceNotEnabled(CannotConnect):
    """The user had that command sent, and the TV still answers nothing."""

    error_key = "tv_service_not_enabled"


class TokenNotReceived(CannotConnect):
    """The legacy bridge never sent a device token back (issue #168).

    The appliance issues it through a callback to port 8889, so this is as
    often a network or an appliance-asleep problem as a real failure -- and
    the step it is raised from offers pasting a token instead.
    """

    error_key = "token_not_received"


class InvalidCA(Exception):
    error_key = "invalid_ca"


class LegacyHttpFamily(Exception):
    """The appliance serves the legacy HTTPS bridge, not CoAP/DTLS (issue #168).

    Raised before any credential work: there is nothing at this address to
    handshake with; the flow takes the device-token step instead.
    """


def _fetch_samsung_uuid() -> str:
    """Connect to Samsung's cloud gateway and extract the UUID from its TLS
    cert. Verification is disabled: Samsung's chain has a self-signed cert,
    and we only need to read the UUID from the subject, not verify trust."""
    from cryptography import x509 as _x509

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with (
        socket.create_connection((_SAMSUNG_CLOUD_HOST, 443), timeout=15) as raw,
        ctx.wrap_socket(raw, server_hostname=_SAMSUNG_CLOUD_HOST) as tls,
    ):
        der = tls.getpeercert(binary_form=True)
    if der is None:
        raise RuntimeError(f"No certificate received from {_SAMSUNG_CLOUD_HOST}")
    cert = _x509.load_der_x509_certificate(der)
    for attr in cert.subject:
        if attr.oid == _x509.oid.NameOID.ORGANIZATIONAL_UNIT_NAME and isinstance(attr.value, str):
            m = re.search(r"uuid:([0-9a-f-]+)", attr.value, re.IGNORECASE)
            if m:
                return m.group(1)
    raise RuntimeError(f"UUID not found in {_SAMSUNG_CLOUD_HOST} certificate subject")


def _normalize_pem(text: str) -> str:
    """Strip a pasted PEM's BOM, CRLF endings, and blank lines before
    `cryptography` sees it -- a text editor's copy carries all three and
    fails with an opaque InvalidHeader, while the same file dumped via
    `type` doesn't (issue #291)."""
    text = text.lstrip("\ufeff")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line for line in text.split("\n") if line.strip()]
    return "\n".join(lines)


def _uuid_subject_name(uuid: str):
    """The X.509 subject an appliance authenticates by.

    TizenRT's iotivity locates the peer identity with `memmem(subject,
    "uuid:")`, so the UUID must appear in an RDN in that form. The country
    and organization mirror Samsung's own leaf and are cosmetic; only the
    `uuid:` token in OU/CN is load-bearing.
    """
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    return x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "KR"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Samsung Electronics"),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, f"uuid:{uuid}"),
            x509.NameAttribute(NameOID.COMMON_NAME, f"urn:uuid:{uuid}"),
        ]
    )


def _mint_leaf_cert(ca_cert_pem: str, ca_key_pem: str, uuid: str) -> tuple[str, str]:
    """Mint a fresh RSA-2048 leaf cert signed by the CA.

    Returns (fullchain_pem, leaf_key_pem) where fullchain_pem is the leaf cert
    followed by the full CA PEM, suitable for use_certificate_chain_file.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519
    from cryptography.hazmat.primitives.asymmetric import rsa as _rsa

    m = re.search(
        r"(-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----)",
        ca_cert_pem,
        re.DOTALL,
    )
    if not m:
        raise InvalidCA("No certificate found in CA cert PEM")
    try:
        ca_cert = x509.load_pem_x509_certificate(m.group(1).encode())
        ca_key = serialization.load_pem_private_key(ca_key_pem.encode(), password=None)
    except Exception as exc:
        raise InvalidCA(f"Failed to load CA credentials: {exc}") from exc
    if not isinstance(
        ca_key,
        (
            _rsa.RSAPrivateKey,
            ec.EllipticCurvePrivateKey,
            ed25519.Ed25519PrivateKey,
            ed448.Ed448PrivateKey,
            dsa.DSAPrivateKey,
        ),
    ):
        raise InvalidCA(f"CA key is not a signing key (got {type(ca_key).__name__})")

    leaf_key = _rsa.generate_private_key(public_exponent=65537, key_size=2048)

    now = datetime.datetime.now(datetime.UTC)
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(_uuid_subject_name(uuid))
        .issuer_name(ca_cert.subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=10 * 365))
        .sign(ca_key, hashes.SHA256())
    )

    leaf_cert_pem = leaf_cert.public_bytes(serialization.Encoding.PEM).decode()
    leaf_key_pem = leaf_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()

    # Ensure a newline separates the leaf and CA blocks regardless of
    # whether the user's pasted CA PEM had a trailing newline.
    fullchain_pem = leaf_cert_pem.rstrip("\n") + "\n" + ca_cert_pem
    if not fullchain_pem.endswith("\n"):
        fullchain_pem += "\n"
    return fullchain_pem, leaf_key_pem


def _mint_self_signed(uuid: str) -> tuple[str, str]:
    """Mint a fresh RSA-2048 leaf that signs itself, keyed to the UUID.

    The AC14K_M-generation appliances (e.g. the AILITE dishwasher and TP1X
    refrigerator families) authorize by the subject UUID against the on-device
    ACL and do not validate the client certificate's signer, chain, or
    signature digest, so a self-signed leaf completes the DTLS handshake and is
    accepted -- confirmed by factorial test against two such units. This needs
    no CA material at all, which is why it is the default the config flow tries
    before ever asking for AC14K_M credentials.

    Returns (fullchain_pem, leaf_key_pem); the fullchain is the leaf alone,
    since it is its own issuer and there is nothing to append.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa as _rsa

    leaf_key = _rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = _uuid_subject_name(uuid)

    now = datetime.datetime.now(datetime.UTC)
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=10 * 365))
        .sign(leaf_key, hashes.SHA256())
    )

    fullchain_pem = leaf_cert.public_bytes(serialization.Encoding.PEM).decode()
    if not fullchain_pem.endswith("\n"):
        fullchain_pem += "\n"
    leaf_key_pem = leaf_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return fullchain_pem, leaf_key_pem


def _probe_legacy(host: str, cert_pem: str, key_pem: str, token: str) -> dict:
    """Read identity over the 8888 bridge, in the shape _create_entry wants."""
    from .legacy_http_transport import LegacyHttpTransport

    transport = LegacyHttpTransport(
        host, LEGACY_HTTP_PORT, cert_pem=cert_pem, key_pem=key_pem, token=token
    )
    transport.connect()
    try:
        return _read_device(transport, host, LEGACY_HTTP_PORT)
    except (OSError, http.client.HTTPException) as err:
        raise CannotConnect(f"{host}:{LEGACY_HTTP_PORT} did not answer: {err}") from err
    finally:
        transport.close()


# TLS alerts (RFC 5246 §7.2) that mean "I looked at your certificate and
# said no", as opposed to a protocol/cipher disagreement -- what an
# appliance sends when the CA behind the leaf isn't one it trusts, the
# single most common real setup mistake.
_CERT_ALERTS = frozenset(
    {
        "bad_certificate",
        "unsupported_certificate",
        "certificate_revoked",
        "certificate_expired",
        "certificate_unknown",
        "unknown_ca",
        "access_denied",
        "decrypt_error",
        "certificate_required",
    }
)

# What a PSK-only appliance can answer a certificate offer with, before any
# certificate is sent: handshake_failure from a TV on another subnet (#1151),
# decode_error from a 7A-PL-W-A1 smart plug.
_CERT_OFFER_ALERTS = frozenset({"handshake_failure", "decode_error"})

# What a PSK handshake draws when the identity is unknown or the key is
# wrong (the Finished MAC fails). decrypt_error is here as well as above
# because which carrier was offered decides what it means.
_PSK_ALERTS = frozenset({"unknown_psk_identity", "decrypt_error", "bad_record_mac"})

# Older smartthings-local (< 0.1.3) rendered a received fatal alert straight
# into the handshake exception's text, e.g. "tlsv1 alert unknown ca" wrapped
# in a ConnectionError -- reading it back told us what the appliance
# objected to. 0.1.3's "redacted typed failures" removed that: connect()'s
# exceptions now carry a fixed, non-sensitive message with the real OpenSSL
# text neither included nor chained (see smartthings_local.errors --
# "backend errors can contain remote endpoints, local paths, or credential
# metadata"). _alert_name is kept as a harmless fallback for exception text
# that does carry it; _resolve_alert below is what actually classifies a
# failure against a current library.
_ALERT_RE = re.compile(r"alert ([a-z0-9 ]+)")


def _alert_name(exc: Exception) -> str | None:
    """The TLS alert an appliance sent, if this failure's exception text
    carried one (only ever true against smartthings-local < 0.1.3)."""
    match = _ALERT_RE.search(str(exc).lower())
    return match.group(1).strip().replace(" ", "_") if match else None


def _diagnostic_alert(
    host: str,
    port: int,
    cert_pem: str | None,
    key_pem: str | None,
    *,
    auth: AuthenticationProvider | None = None,
):
    """One opt-in stateful handshake against `port`, using our real
    credentials, so a fatal Alert can be classified from the raw record
    itself rather than parsed out of an exception's text.

    This is the library's diagnose_dtls_handshake -- deliberately not used
    for the primary candidate scan (it commits association state on the
    device, and an orphaned association makes the *next* attempt time out
    per RFC 6347 §4.2.8). Here it only runs once every real candidate has
    already failed, to explain a failure that's happening either way --
    one more orphaned association is a fair trade for a message that says
    why, on a path the user is about to retry regardless.

    Imported lazily, like `_clienthello_scan`, so an install whose
    smartthings-local predates this API degrades to a generic message
    instead of failing to load the config flow at all.
    """
    from smartthings_local.protocol.dtls_probe import diagnose_dtls_handshake

    credential: dict[str, Any] = (
        {"auth": auth} if auth is not None else {"cert_pem": cert_pem, "key_pem": key_pem}
    )
    return diagnose_dtls_handshake(
        host,
        port,
        **credential,
        timeout=CLIENTHELLO_PROBE_TIMEOUT_S,
        retries=CLIENTHELLO_PROBE_RETRIES,
    )


def _resolve_alert(
    exc: Exception,
    host: str,
    port: int,
    cert_pem: str | None,
    key_pem: str | None,
    *,
    auth: AuthenticationProvider | None = None,
) -> str | None:
    """The TLS alert `port`'s failed handshake carried, if any -- the
    exception's own text first (cheap, and all an older library ever
    offers), then one bounded diagnostic handshake against a current one
    that redacts it (see _diagnostic_alert)."""
    name = _alert_name(exc)
    if name is not None:
        return name
    try:
        result = _diagnostic_alert(host, port, cert_pem, key_pem, auth=auth)
    except Exception:
        return None
    # How far the appliance got is the evidence a bare timeout lacks: no
    # reply at all, a cookie exchange and then silence, or its whole flight
    # and then silence after ours (#504). The counts include resends, so a
    # re-issued HelloVerifyRequest shows as two where the names show one.
    server_sent = getattr(result, "handshake_msgs", None)
    _LOGGER.debug(
        "diagnostic handshake on port %d: outcome=%s server_sent=%s counts=%s alert=%s",
        port,
        getattr(result, "outcome", None),
        server_sent,
        dict(getattr(result, "handshake_counts", None) or {}),
        result.alert,
    )
    if result.alert is None:
        return None
    if isinstance(exc, TimeoutError) and server_sent is not None and not server_sent:
        # A bare alert with nothing ahead of it, after the real handshake
        # timed out, is the appliance refusing every new peer by then: it
        # never got as far as our certificate, so it is not why the
        # handshake failed (#504).
        return None
    level, name = result.alert
    # ProbeResult.alert is set for a *received* alert record of either
    # level -- fatal (2) means the appliance actually broke off the
    # handshake over it; a warning (1, e.g. close_notify on an otherwise
    # ordinary close) is not evidence of a rejection and must not be read
    # as one. The old exception-text path never had this ambiguity: an
    # OpenSSL exception only ever rendered for a fatal alert.
    return name if level == 2 else None


def _classify_handshake_failure(
    host: str,
    scan: probing.HostProbe,
    failures: list[tuple[int, Exception]],
    alerts: dict[int, str] | None = None,
    *,
    psk: bool = False,
) -> CannotConnect:
    """Turn "no port worked" into the most specific thing we can honestly
    say, in rough order of how much the evidence tells us: an alert means
    the appliance refused us on purpose (and says whether it was our
    certificate); a confirmed DTLS port that then timed out, even after
    _worth_retrying's retry, is a handshake timeout; otherwise the sweep's own
    shape is the evidence.

    `alerts` is the per-port classification `_handshake_and_read` already
    resolved (exception text, or a diagnostic handshake -- see
    _resolve_alert); a caller with only raw failures (or an older library)
    still gets `_alert_name`'s exception-text reading as a fallback.

    `psk` says a pre-shared key was offered, which changes which alerts
    mean "your credential": no certificate was sent to reject.
    """
    resolved = dict(alerts or {})
    for port, exc in failures:
        resolved.setdefault(port, _alert_name(exc))
    alert_names = [name for name in resolved.values() if name]
    if psk:
        psk_alerts = [name for name in alert_names if name in _PSK_ALERTS]
        if psk_alerts:
            return PskRejected(f"{host} rejected our pre-shared key (alert {psk_alerts[0]})")
    cert_alerts = [name for name in alert_names if name in _CERT_ALERTS]
    if cert_alerts:
        return CertRejected(f"{host} rejected our certificate (alert {cert_alerts[0]})")
    if alert_names:
        return HandshakeFailed(
            f"{host} refused the DTLS handshake (alert {alert_names[0]})", alert=alert_names[0]
        )
    if scan.confirmed:
        return HandshakeTimeout(
            f"DTLS server confirmed on {host}:{scan.confirmed} but the handshake never completed"
        )

    if scan.plaintext is not None or scan.advertised:
        # It answered the discovery channel -- named its secure port, its
        # identity, or both -- so the address is not in doubt and neither is
        # what kind of device it is, even if /oic/d and /oic/p both failed.
        advertised = ", ".join(str(port) for port in scan.advertised) or "none advertised"
        model = "unknown"
        if scan.plaintext is not None:
            model = scan.plaintext.model or scan.plaintext.vendor_id or "unknown"
        return ApplianceNoDtls(
            f"{host} answered plaintext CoAP but no DTLS handshake completed",
            model=model,
            port=advertised,
        )

    sweep = scan.swept
    if sweep is None:
        return CannotConnect(f"no port on {host} completed a handshake")
    if sweep.unreachable and not sweep.refused:
        # Nothing was ever asked -- the kernel never got the datagrams off
        # the host, so "ports closed" would be exactly wrong.
        return NoResponse(f"{host} is unreachable (ports {sweep.unreachable})")
    if not sweep.live:
        # Every port answered ICMP port-unreachable: something is there and
        # not exposing the local API.
        return PortsClosed(
            f"{host} refused every port in {PROBE_PORT_RANGE[0]}-{PROBE_PORT_RANGE[-1]}"
        )
    if len(sweep.live) == len(PROBE_PORT_RANGE):
        # Not one refusal across a nine-port range -- a host that's
        # actually there answers for at least some of it.
        return NoResponse(f"nothing at {host} responded on any probed port")
    return NoDtlsServer(f"ports on {host} are reachable but none answered a DTLS handshake")


def _mint_for_current_uuid(
    mint: Callable[[str], tuple[str, str]],
) -> tuple[str, str]:
    """Fetch the current UUID from Samsung's cloud and mint a leaf with it.

    `mint` is the per-credential minter -- ``_mint_self_signed`` for the
    default, or a closure over ``_mint_leaf_cert`` and a CA for the fallback.
    The UUID fetch, its cloud-unreachable classification, and the mint
    failure wrapping are shared; only the signing differs.
    """
    _LOGGER.debug("Fetching Samsung cloud UUID from %s", _SAMSUNG_CLOUD_HOST)
    try:
        uuid = _fetch_samsung_uuid()
    except Exception as exc:
        _LOGGER.debug("UUID fetch failed: %s", exc, exc_info=True)
        raise CloudUnreachable(f"Failed to fetch Samsung UUID: {exc}") from exc

    _LOGGER.debug("Minting leaf cert for UUID %s", uuid)
    try:
        return mint(uuid)
    except InvalidCA:
        # Only _mint_leaf_cert raises this; the self-signed minter never does.
        _LOGGER.debug("CA credentials invalid", exc_info=True)
        raise
    except Exception as exc:
        _LOGGER.debug("Leaf cert minting failed: %s", exc, exc_info=True)
        raise CannotConnect(f"Failed to mint leaf cert: {exc}") from exc


def _mint_credentials(ca_cert_pem: str, ca_key_pem: str) -> tuple[str, str]:
    """Mint a leaf cert signed by the supplied AC14K_M CA."""
    return _mint_for_current_uuid(lambda uuid: _mint_leaf_cert(ca_cert_pem, ca_key_pem, uuid))


def _mint_preferred(ca_cert_pem: str, ca_key_pem: str) -> tuple[str, str]:
    """Mint with an AC14K_M CA when one is stored, self-signed otherwise.

    The credential choice is the same wherever a leaf is minted, so both
    the DTLS probe and the legacy 8888 branch share it rather than each
    deciding for itself.
    """
    if ca_cert_pem and ca_key_pem:
        return _mint_credentials(ca_cert_pem, ca_key_pem)
    return _mint_self_signed_credentials()


def _mint_self_signed_credentials() -> tuple[str, str]:
    """Mint a self-signed leaf -- the no-credentials default.

    Only the cloud UUID is needed, not an AC14K_M CA, so a first-time setup
    needs nothing but the appliance's IP.
    """
    return _mint_for_current_uuid(_mint_self_signed)


def _reconnect(transport, host: str) -> None:
    """A new session after one lost to the fragment length, or the timeout
    the user sees when the board doesn't come back from it."""
    from .registry.mfl import reconnect

    if not reconnect(transport, _LOGGER):
        raise HandshakeTimeout(f"{host} didn't answer again after a reply over the fragment length")


def _read_mfl_per_href(transport, identity) -> dict[str, dict]:
    """A fragment-length board's resources when its /device/0 can't arrive.
    Blocking. See registry/mfl.py for where the hrefs come from."""
    from .registry.by_type import for_device_by_oic_type
    from .registry.flat import FLAT_TIMEOUT_S
    from .registry.mfl import (
        MFL_ENUMERATION_BUDGET_S,
        candidate_hrefs,
        iter_reconnecting,
        reconnect,
    )

    sources = candidate_hrefs(
        transport,
        links=identity.raw.get("/oic/res"),
        registry=for_device_by_oic_type(identity.device_types),
        logger=_LOGGER,
        reconnect=lambda: reconnect(transport, _LOGGER),
    )
    if transport.fragment_limit_hit:
        # A filtered query took the session and the board didn't come back.
        return {}
    _LOGGER.debug("reading %d hrefs one at a time under the fragment length", len(sources))
    return dict(
        iter_reconnecting(
            transport,
            list(sources),
            timeout=FLAT_TIMEOUT_S,
            budget=MFL_ENUMERATION_BUDGET_S,
            logger=_LOGGER,
        )
    )


def _answers_links(transport) -> bool:
    """Whether /device/0 lists its links when asked for them alone.

    The caller's own query makes DtlsTransport.read send one GET under it,
    with no batch follow-up. A list or a map of links counts; anything else,
    a 4.04 included, does not.
    """
    try:
        code, body = transport.read(
            ["device", "0"], timeout=PROBE_GET_TIMEOUT_S, query=("if=oic.if.ll",)
        )
    except TimeoutError:
        return False
    if code != 0x45:
        return False
    links = body.get("links") if isinstance(body, dict) else body
    return (
        isinstance(links, list)
        and bool(links)
        and all(isinstance(link, dict) and "href" in link and "rep" not in link for link in links)
    )


# The service took 15 s to come online on the two boards seen (#1186).
TV_SERVICE_WAIT_S = 45.0
TV_SERVICE_POLL_S = 3.0


def _read_with_tv_service_enabled(
    transport, host: str, links, awake: str | None, read: Callable[[], dict[str, dict]]
) -> dict[str, dict]:
    """Turn a TV's SmartThings service on, then `read` it once it answers.

    The full read gets a second try, and its own time isn't taken from the
    wait: a service still starting can let it time out href by href.
    """
    from .registry.flat import enable_tv_service, tv_service_started
    from .registry.mfl import reconnect

    if not enable_tv_service(transport, logger=_LOGGER):
        raise TvServiceNotEnabled(f"{host} refused to turn its SmartThings service on")
    deadline = time.monotonic() + TV_SERVICE_WAIT_S
    reads = 0
    while reads < 2 and time.monotonic() < deadline:
        time.sleep(TV_SERVICE_POLL_S)
        if not tv_service_started(
            transport,
            links,
            awake,
            logger=_LOGGER,
            reconnect=lambda: reconnect(transport, _LOGGER),
        ):
            continue
        started = time.monotonic()
        if resources := read():
            return resources
        reads += 1
        deadline += time.monotonic() - started
    raise TvServiceNotEnabled(f"{host} still shares nothing after enableThing")


def _read_device(
    transport, host: str, port: int, *, mfl: bool = False, enable_tv_service_for: str | None = None
) -> dict:
    """Resolve this device's identity over an already-connected session.

    /oic/d before /device/0, deliberately: the device's own OCF device-type
    declaration is the primary detection signal when a board populates it
    (see registry/by_type's resolve()), and read_identity's three small
    GETs settle it long before the blockwise /device/0 dump lands.
    read_identity is defensive on every GET, so a device answering neither
    /oic/p nor /oic/d falls through to the model-string/resource-signature
    path.

    Everything the entry needs to name and key the device comes from here,
    so the coordinator never has to mint a registry key from a placeholder
    (issue #236).
    """
    from .registry.batch import parse_device0_batch
    from .registry.by_type import for_device_by_oic_type
    from .registry.by_type import resolve as resolve_registry
    from .registry.flat import (
        BoardInStandby,
        read_all,
        tv_service_can_be_enabled,
        tv_service_offline,
    )
    from .registry.identity import (
        proven_ocf_device_id,
        read_identity,
        resolve_device_key,
        resolve_mac,
        resolve_model,
        resolve_serial,
    )

    identity = read_identity(transport, None)

    mfl_per_href = False
    links_without_batch = False
    if mfl:
        # Small blocks first: the library asks for them under a fragment
        # length, and the batch is the only list of every href a board has.
        if transport.fragment_limit_hit:
            _reconnect(transport, host)
        try:
            code, body = transport.read(["device", "0"], timeout=3 * PROBE_GET_TIMEOUT_S)
        except FragmentLimitTimeoutError:
            _LOGGER.debug("%s:%d /device/0 didn't fit the fragment length", host, port)
            if transport.fragment_limit_hit:
                _reconnect(transport, host)
            code, body = None, None
            mfl_per_href = True
        else:
            # No Collection at all: still an appliance on a fragment length,
            # which read_all's single session and AV handling don't suit.
            mfl_per_href = code == 0x84
    else:
        # The Family Hub (25K_REF_LCD_FHUB10.0) lists its links and then never
        # answers the batch query, which DtlsTransport.read reports as a timeout.
        # Only that answer, still silent on one retry, makes the entry per-href:
        # a timeout from a normal batch board, or any other error, propagates.
        try:
            code, body = transport.read(["device", "0"], timeout=PROBE_GET_TIMEOUT_S)
        except TimeoutError:
            if not _answers_links(transport):
                raise
            try:
                code, body = transport.read(["device", "0"], timeout=PROBE_GET_TIMEOUT_S)
            except TimeoutError:
                code, body, links_without_batch = 0x45, None, True
    per_href = code == 0x84 or links_without_batch
    if mfl_per_href:
        resources = _read_mfl_per_href(transport, identity)
        usable = bool(resources)
    elif per_href:
        # No /device/0 Collection: read /oic/res's hrefs as the coordinator
        # will poll them (registry/flat.py). A batch board stored this way
        # while booting is moved back by the coordinator's /device/0 check.
        family = for_device_by_oic_type(identity.device_types)
        awake = family.awake_href if family is not None else None
        links = identity.raw.get("/oic/res") or []

        def read() -> dict[str, dict]:
            try:
                return read_all(
                    transport,
                    links,
                    logger=_LOGGER,
                    awake=awake,
                    unread=family.unread_hrefs if family is not None else frozenset(),
                    empty_ok=family.empty_hrefs if family is not None else frozenset(),
                )
            except BoardInStandby as err:
                raise DeviceInStandby(f"{host}:{port} is in standby: {err}") from err

        if (
            family is not None
            and family.name in _TIZEN_FAMILIES
            and tv_service_offline(transport, links, awake, logger=_LOGGER)
        ):
            message = f"{host}:{port} reports its SmartThings service offline"
            device_id = proven_ocf_device_id(identity)
            if device_id is None or not tv_service_can_be_enabled(transport, logger=_LOGGER):
                raise TvServiceOffline(message)
            if device_id != enable_tv_service_for:
                raise TvServiceCanBeEnabled(
                    message,
                    device_key=resolve_device_key(identity, None, host),
                    ocf_device_id=device_id,
                )
            resources = _read_with_tv_service_enabled(transport, host, links, awake, read)
        else:
            resources = read()
        usable = bool(resources)
    else:
        usable = code == 0x45 and body is not None
        resources = parse_device0_batch(body) if usable and isinstance(body, list) else {}
    if not usable:
        # Authenticated fine, so this isn't a connectivity or credentials
        # problem -- whatever is on this port just isn't an appliance whose
        # resources we understand.
        if mfl_per_href or code is None:
            raise UnexpectedResponse(
                f"{host}:{port} answered no resource read one at a time under the fragment length"
            )
        answer = (
            "links but no batch"
            if links_without_batch
            else f"{code >> 5}.{code & 0x1F:02d} ({code:#04x})"
        )
        raise UnexpectedResponse(f"{host}:{port} answered /device/0 with {answer}")

    info = resources.get("/information/vs/0", {})
    registry = resolve_registry(resources, device_types=identity.device_types)
    raw_serial = info.get("x.com.samsung.da.serialNum")
    return {
        "port": port,
        # Resolved through the same helpers _run_discovery uses, so the device
        # the coordinator registers up front is the one discovery would have
        # produced -- no rename, and no re-key, once the first poll lands.
        #
        # `device_key` is what the entry is actually keyed on; the serial is
        # kept alongside it because the coordinator corroborates a later
        # change of key against it (issue #381). read_identity has already
        # fetched /oic/p and /oic/d above, so this costs no extra round trip.
        "device_key": resolve_device_key(identity, raw_serial, host),
        # The `di` this handshake actually proved, kept beside `device_key`
        # rather than folded into it -- see const.CONF_OCF_DEVICE_ID. None
        # when the device reported no usable one.
        "ocf_device_id": proven_ocf_device_id(identity),
        "serial": resolve_serial(raw_serial, host),
        # None for a board that reports no MAC -- see resolve_mac, and
        # CONF_MAC for what the stored value is for.
        "mac": resolve_mac(resources),
        "model": resolve_model(info.get("x.com.samsung.da.modelNum", ""), identity),
        "manufacturer": identity.manufacturer or "Samsung",
        "device_type_name": registry.name if registry is not None else None,
        "device_type_recognized": registry is not None,
        # What the appliance calls its own family ('TP6X_WASHER'); the 8888
        # bridge still keys its course table and model settings by it (#168).
        "description": info.get("x.com.samsung.da.description", ""),
        # Stored as CONF_READ_MODE; None keeps the /device/0 Collection.
        "read_mode": (
            READ_MODE_MFL_PER_HREF if mfl_per_href else READ_MODE_PER_HREF if per_href else None
        ),
        "mfl_hrefs": sorted(resources) if mfl_per_href else None,
        "dtls_engine": DTLS_ENGINE_MFL if mfl else None,
        "negotiated_fragment_length": (
            getattr(transport, "negotiated_fragment_length", None) if mfl else None
        ),
    }


def _diagnose_failures(
    host: str,
    scan: probing.HostProbe,
    failures: list[tuple[int, Exception]],
    cert_pem: str | None,
    key_pem: str | None,
    *,
    auth: AuthenticationProvider | None = None,
) -> dict[int, str]:
    """At most one diagnostic handshake (see _diagnostic_alert) across every
    port `_handshake_and_read` just gave up on -- not one per port.

    Called only after that loop has fully exhausted `scan.candidates`, never
    interleaved with it: `_diagnostic_alert`'s own docstring says the extra
    orphaned association it costs is a fair trade "on a path the user is
    about to retry regardless" -- true for the retry `_probe_and_validate`
    itself makes on a CertRejected (a fresh `_handshake_and_read` call
    against this same `scan`), but only if that retry's real handshake
    attempts are the ones landing on a clean slate. Running the diagnostic
    per candidate mid-loop would pollute exactly the port(s) that retry is
    about to reattempt; running several of them multiplies both the latency
    (each is its own bounded handshake) and the pollution for no extra
    classification value, since _classify_handshake_failure only ever needs
    one alert to decide.

    Targets a confirmed-live port over an unconfirmed sweep candidate --
    the one actually worth spending the extra handshake on.
    """
    if not failures:
        return {}
    by_port = dict(failures)
    port = next((p for p in scan.confirmed if p in by_port), next(iter(by_port)))
    alert = _resolve_alert(by_port[port], host, port, cert_pem, key_pem, auth=auth)
    return {port: alert} if alert is not None else {}


def _worth_retrying(exc: Exception, confirmed: bool, local_port: int | None) -> bool:
    """One immediate retry on the same port, for the two failures a second
    handshake is known to clear.

    A peer-initiated collision clears the appliance's peer, so the library
    says an immediate retry normally succeeds. A timeout on a confirmed port
    is worth one only from the fixed source port: that ClientHello replaces
    the half-open peer the first attempt left, where one from a fresh port
    would just add a second to a table this firmware never prunes (#504).
    """
    if isinstance(exc, PeerInitiatedHandshakeError):
        return True
    return isinstance(exc, TimeoutError) and confirmed and local_port is not None


def _source_port_bindable(host: str, local_port: int) -> bool:
    """Whether the library's own bind of `local_port` would succeed: same
    family, same SO_REUSEADDR. Checked up front because the library reports
    a failed bind as the same EndpointError as a refused or failed send."""
    try:
        family = socket.getaddrinfo(host, None, type=socket.SOCK_DGRAM)[0][0]
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("::", local_port, 0, 0) if family == socket.AF_INET6 else ("", local_port))
    except OSError:
        return False
    return True


def _connect_and_read(
    host: str,
    port: int,
    cert_pem: str | None,
    key_pem: str | None,
    local_port: int | None,
    *,
    auth: AuthenticationProvider | None = None,
    mfl: bool = False,
    enable_tv_service_for: str | None = None,
) -> dict:
    transport = None
    try:
        transport = (
            DtlsTransport(host, port, auth=auth, local_port=local_port)
            if auth is not None
            else DtlsTransport(
                host, port, cert_pem=cert_pem, key_pem=key_pem, local_port=local_port
            )
        )
        transport.connect()
        return _read_device(
            transport, host, port, mfl=mfl, enable_tv_service_for=enable_tv_service_for
        )
    finally:
        if transport is not None:
            with contextlib.suppress(Exception):
                transport.close()


def _handshake_and_read(
    host: str,
    scan: probing.HostProbe,
    cert_pem: str | None,
    key_pem: str | None,
    local_port: int | None = None,
    *,
    psk: PskAuth | None = None,
    mfl: bool = False,
    enable_tv_service_for: str | None = None,
) -> dict:
    """Handshake each candidate in turn, returning the first device that answers.

    `local_port` is the fixed source port the entry's coordinator will dial
    from (transport.local_source_port), or None for an ephemeral one -- see
    LocalThingsConfigFlow._setup_source_port for when each applies.

    `psk`, when given, is offered instead of the certificate. `mfl` runs the
    certificate on the engine that offers max_fragment_length (#504).

    A failure carries the appliance's plaintext port as `plaintext_port`,
    so the credential step reads that stack's doxm and not another's (#540).
    """
    if scan.appliance_responders > 1:
        raise MultipleAppliances(f"{scan.appliance_responders} OCF appliances answer at {host}")
    if local_port is not None and scan.candidates and not _source_port_bindable(host, local_port):
        _LOGGER.debug("source port %d unavailable; using an ephemeral one", local_port)
        local_port = None
    auth: AuthenticationProvider | None = psk
    if mfl and psk is None and cert_pem and key_pem:
        auth = certificate_provider(cert_pem, key_pem, mfl=True)
    failures: list[tuple[int, Exception]] = []
    for port in scan.candidates:
        retried = False
        while True:
            try:
                return _connect_and_read(
                    host,
                    port,
                    cert_pem,
                    key_pem,
                    local_port,
                    auth=auth,
                    mfl=auth is not psk,
                    enable_tv_service_for=enable_tv_service_for,
                )
            except CannotConnect as err:
                # The device answered, just not with something we can use --
                # trying the remaining ports can't improve on that.
                failure = _stack_failure(host, scan, err)
                if failure is err:
                    raise
                raise failure from err
            except Exception as exc:
                if _exec_memory_denied(exc):
                    raise ExecMemoryDenied(
                        f"this host denies the write+execute memory cffi needs: {exc}"
                    ) from exc
                if not retried and _worth_retrying(exc, port in scan.confirmed, local_port):
                    retried = True
                    _LOGGER.debug("port %d failed (%s); retrying once", port, exc)
                    continue
                failures.append((port, exc))
                _LOGGER.debug("port %d failed: %s", port, exc)
                break
    alerts = _diagnose_failures(host, scan, failures, cert_pem, key_pem, auth=auth)
    raise _stack_failure(
        host, scan, _classify_handshake_failure(host, scan, failures, alerts, psk=psk is not None)
    )


def _stack_failure(host: str, scan: probing.HostProbe, err: CannotConnect) -> CannotConnect:
    """`err`, or NonApplianceStack when the stack dialled declared no
    appliance type: its refusal says nothing about our credential (#540)."""
    if scan.typeless_stack:
        err = NonApplianceStack(f"{host} answers as an OCF stack with no appliance type ({err})")
    err.plaintext_port = scan.plaintext_port
    return err


def _probe_and_validate(
    host: str,
    ca_cert_pem: str = "",
    ca_key_pem: str = "",
    existing_leaf: tuple[str, str] | None = None,
    local_port: int | None = None,
    mfl: bool = False,
    enable_tv_service_for: str | None = None,
    cancel: threading.Event | None = None,
) -> dict:
    """Find the device's port, authenticate to it, and resolve its identity.

    Port detection runs first and needs no credentials, so an unreachable
    host fails here rather than after a round trip to Samsung's cloud.

    The credential minted depends on what was supplied. With no CA (the
    default), a self-signed leaf is used: the AC14K_M-generation appliances
    accept it, so most setups never need any pasted credential. When an
    AC14K_M CA cert and key are supplied -- the fallback for a device that
    rejected the self-signed leaf -- the leaf is signed by that CA instead.

    `existing_leaf` is another entry's already-minted leaf (issue #211).
    Every appliance accepts the same leaf, so adding a second device can
    skip the fetch and mint entirely -- independent of Samsung-cloud
    reachability, not merely faster. If that reused leaf turns out to be
    stale (the UUID does rotate) or a chain-validating device rejects it, a
    confirmed-live device rejecting it re-mints and retries once, so the
    reuse stays self-correcting.

    Raises CertRejected when a freshly minted leaf is refused: only new
    credentials from the caller (the AC14K_M fallback step) can change that,
    so the retry is worthwhile solely for a reused leaf.

    `mfl` offers max_fragment_length from the start. Without it, a plain
    handshake that times out on a confirmed port is tried once more with it
    (_mfl_fallback), and only that success marks the entry for it.

    `cancel` is set when the flow closes, and ends a port search early.
    """
    scan = _look(host, cancel)
    if scan.legacy_http and not scan.candidates:
        raise LegacyHttpFamily(f"{host} serves the legacy bridge on TCP 8888")

    # An identity used directly by the 8888 bridge is not a DTLS client leaf.
    if (
        existing_leaf is not None
        and ca_cert_pem
        and existing_leaf[0].strip() == ca_cert_pem.strip()
    ):
        existing_leaf = None

    if existing_leaf is not None:
        cert_pem, key_pem = existing_leaf
        _LOGGER.debug("Reusing the leaf certificate from an existing entry")
    else:
        cert_pem, key_pem = _mint_preferred(ca_cert_pem, ca_key_pem)

    reused = existing_leaf is not None

    def attempt(use_mfl: bool) -> dict:
        nonlocal cert_pem, key_pem, reused
        try:
            return _handshake_and_read(
                host,
                scan,
                cert_pem,
                key_pem,
                local_port,
                mfl=use_mfl,
                enable_tv_service_for=enable_tv_service_for,
            )
        except CertRejected:
            # The only failure a fresh certificate can fix, and only worth a
            # second pass when the certificate wasn't freshly minted already.
            if not reused:
                raise
            _LOGGER.debug("Reused leaf rejected by %s; re-minting and retrying", host)
            cert_pem, key_pem = _mint_preferred(ca_cert_pem, ca_key_pem)
            reused = False
            return _handshake_and_read(
                host,
                scan,
                cert_pem,
                key_pem,
                local_port,
                mfl=use_mfl,
                enable_tv_service_for=enable_tv_service_for,
            )

    try:
        info = attempt(mfl)
    except HandshakeTimeout as exc:
        if mfl:
            raise
        info = _mfl_fallback(host, lambda: attempt(True), exc)

    return {**info, "leaf_cert_pem": cert_pem, "leaf_key_pem": key_pem}


def _look(host: str, cancel: threading.Event | None = None) -> probing.HostProbe:
    """`probing.look`, then a search for the appliance's plaintext port when
    nothing named it and the host is up (#977). A search `cancel` ended
    stops the probe, rather than handshaking for a flow that is gone."""
    scan = probing.look(host)
    if port_search.warranted_at_setup(scan) and (found := port_search.search(host, cancel=cancel)):
        return probing.look_at(host, found.plaintext_port)
    if cancel is not None and cancel.is_set():
        raise CannotConnect(f"setup of {host} was closed during a port search")
    return scan


# The boards that need max_fragment_length leave Wi-Fi for several seconds
# when a plain handshake fails, and are back after about ten (#504).
MFL_FALLBACK_SETTLE_S = 15.0


def _mfl_fallback(host: str, attempt: Callable[[], dict], timeout: HandshakeTimeout) -> dict:
    """One handshake offering max_fragment_length after a plain one timed out.

    Its success is the evidence an entry is stored on the fragmenting engine
    for, never the timeout alone: a washer that has just switched its Wi-Fi
    off times out the same way. If it fails too, the plain timeout is what's
    reported, as the more ordinary explanation; except a rejected certificate,
    which proves the board answered and needs the caller's own fallback.
    `attempt` carries the reused-leaf retry the plain handshake has.
    """
    _LOGGER.debug(
        "%s: retrying in %.0f s offering max_fragment_length", host, MFL_FALLBACK_SETTLE_S
    )
    time.sleep(MFL_FALLBACK_SETTLE_S)
    try:
        return attempt()
    except CertRejected:
        raise
    except CannotConnect as err:
        _LOGGER.debug("%s: max_fragment_length handshake failed too: %s", host, err)
        raise timeout from err


def _mfl_fields(info: dict) -> dict[str, Any]:
    """The entry fields a probe on the fragmenting engine adds."""
    fields: dict[str, Any] = {}
    if info.get("dtls_engine"):
        fields[CONF_DTLS_ENGINE] = info["dtls_engine"]
    if info.get("mfl_hrefs"):
        fields[CONF_MFL_HREFS] = info["mfl_hrefs"]
    return fields


def _probe_psk(
    host: str,
    identity: str,
    key: str,
    local_port: int | None = None,
    enable_tv_service_for: str | None = None,
    cancel: threading.Event | None = None,
) -> dict:
    """Authenticate with an imported pre-shared key and resolve the device.

    `identity` and `key` are already normalized (credentials.normalize_psk_*).
    The authenticated `/oic/d` di is required here, not merely recorded:
    it is the only binding a PSK entry has, and an entry created without
    one would have nothing for the coordinator's check to compare against
    (#435). `cancel` is as for _probe_and_validate.
    """
    scan = _look(host, cancel)
    auth = psk_provider(identity, key)
    # None when no fixed port was attempted (same-host reconfigure), False when
    # the fixed port succeeded, True when it timed out and ephemeral succeeded.
    ephemeral_source_port: bool | None = None if local_port is None else False
    try:
        info = _handshake_and_read(
            host,
            scan,
            None,
            None,
            local_port,
            psk=auth,
            enable_tv_service_for=enable_tv_service_for,
        )
    except HandshakeTimeout:
        if local_port is None:
            raise
        # Some PSK boards (25K_REF_LCD_FHUB10.0) drop handshakes from the
        # fixed source port; fall back to an ephemeral port only after it
        # times out and store it on the entry so runtime skips it (#679).
        _LOGGER.debug(
            "PSK handshake to %s timed out from fixed port %d; retrying with an ephemeral port",
            host,
            local_port,
        )
        info = _handshake_and_read(
            host, scan, None, None, None, psk=auth, enable_tv_service_for=enable_tv_service_for
        )
        ephemeral_source_port = True
    if info["ocf_device_id"] is None:
        raise IdentityUnproven(f"{host} authenticated but reported no usable /oic/d di")
    return {**info, "ephemeral_source_port": ephemeral_source_port}


# How long a submitted form waits for its probe before showing progress. Reverse
# proxies often drop a request after 60 s, and a probe can take longer (#1302).
_SUBMIT_WAIT_S = 5.0
# A sighting that answered nothing is looked at again every `_DHCP_RETRY_EVERY_S`
# for `_DHCP_RETRY_FOR_S`: an appliance takes its lease before its local API is
# up, and Home Assistant doesn't repeat a sighting until it restarts.
_DHCP_PENDING = f"{DOMAIN}_dhcp_pending"
_DHCP_RETRY_EVERY_S = 30.0
_DHCP_RETRY_FOR_S = 300.0

# What a submitted step ends in: a result, or a call that makes one as it is
# shown. Claiming a unique ID needs the second: a browser that went away during
# the progress screen never collects the result, and its flow would hold the ID.
type _Outcome = ConfigFlowResult | Callable[[], Awaitable[ConfigFlowResult]]


def _scan_label(hit: probing.ScanHit) -> str:
    """How a scan hit reads in the list: its model, or (?) when it never said
    what it is."""
    if not hit.identified:
        return f"{hit.host} (?)"
    return f"{hit.host} ({hit.label})" if hit.label else hit.host


def _addresses_of(hosts: Iterable[str]) -> set[str]:
    """The given addresses and hostnames, with the IPv4 address each hostname
    resolves to. Blocking; a name that does not resolve is kept as it is."""
    found: set[str] = set()
    for host in hosts:
        found.add(host)
        with contextlib.suppress(OSError):
            found.update(str(info[4][0]) for info in socket.getaddrinfo(host, None, socket.AF_INET))
    return found


def _ipv4_range(text: str) -> ipaddress.IPv4Network | None:
    """`text` as an IPv4 range such as 192.168.20.0/24, or None. A bare
    address is not one: it is an appliance to set up."""
    if "/" not in text:
        return None
    try:
        network_ = ipaddress.ip_network(text, strict=False)
    except ValueError:
        return None
    return network_ if isinstance(network_, ipaddress.IPv4Network) else None


class LocalThingsConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    # v3 relabels the particulate sensors' recorded statistics; a freshly
    # created entry has none to relabel, so it starts at the migrated
    # version rather than walking through v2 (see async_migrate_entry).
    # v4 keys the entry on the OCF device UUID (issue #381), which the probe
    # below resolves up front -- so a new entry is already on the v4 shape
    # and has nothing to re-key either.
    VERSION = 4

    def __init__(self) -> None:
        self._host: str = ""
        # Scan hits that did not say what they are (see probing.ScanHit).
        self._unconfirmed: set[str] = set()
        self._ca_cert_pem: str = ""
        self._ca_key_pem: str = ""
        self._pending_info: dict | None = None
        self._error_placeholders: dict[str, str] = {}
        # Set only on the 8888 branch (issue #168): the leaf minted before
        # the token step, since that step's own requests need it, and the
        # token once it is in hand.
        self._legacy_leaf: tuple[str, str] | None = None
        self._legacy_token: str = ""
        # The form a token exchange returns to: "legacy_token" when adding
        # an appliance, "reauth_confirm" when its token stopped working.
        self._legacy_step: str = "legacy_token"
        self._legacy_cert_rejected = False
        self._token_task: asyncio.Task[str | None] | None = None
        # The last submitted step, and the address it probes. `_cancel` is set
        # when the flow closes: cancelling the task leaves its executor job
        # running, and a port search in it would hold the host for minutes.
        self._probe_task: asyncio.Task[_Outcome] | None = None
        self._probe_host = ""
        self._cancel = threading.Event()
        # Set only on the PSK branch: the imported credential as it is
        # stored, and what plaintext doxm hinted before the menu.
        self._psk: dict[str, str] | None = None
        # The appliance's plaintext port from the probe the certificate was
        # refused on, for reading its doxm (#540).
        self._plaintext_port: int | None = None
        self._credential_hint = probing.CredentialHint()
        self._use_mfl = False
        # The TV whose SmartThings service is offline, what reruns the step that
        # met it, and the device that run may turn the service on for (#1186).
        self._tv_host = ""
        self._tv_device_id: str | None = None
        self._tv_retry: Callable[[], Awaitable[_Outcome]] | None = None
        self._enable_tv_service_for: str | None = None

    def _setup_source_port(
        self, host: str, entry: config_entries.ConfigEntry | None = None
    ) -> int | None:
        """The fixed source port to handshake from, or None for an ephemeral one.

        Fixed whenever no entry exists for `host`, so repeated setup attempts
        replace one peer on the appliance instead of each leaving another
        behind (issue #504). An existing entry's coordinator may be dialling
        from that same port, and the library binds it with SO_REUSEADDR, so a
        second socket there would share its address pair and our ClientHello
        would tear down its live session. `entry` is the one being
        reconfigured, which picks its port as its coordinator will.
        """
        entries = self.hass.config_entries.async_entries(DOMAIN)
        if any(e.data.get(CONF_HOST) == host for e in entries):
            return None
        return local_source_port(host, earlier_hosts(entries, entry))

    @callback
    def async_remove(self) -> None:
        """Drop a probe Home Assistant isn't tracking as a progress task yet,
        and end a port search its executor job is running."""
        self._cancel.set()
        if self._probe_task is not None:
            self._probe_task.cancel()

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> LocalThingsOptionsFlow:
        return LocalThingsOptionsFlow()

    def _create_entry(self, info: dict) -> ConfigFlowResult:
        """Persist everything the probe resolved, identity included.

        The identity fields aren't decoration: the coordinator seeds
        `device_key` and its DeviceInfo from them at construction time,
        so entity unique_ids are correct from the first entity that
        registers, even if the first poll is slow or fails (issue #236).
        """
        from .registry.identity import device_display_name

        # A PSK entry carries no certificate fields at all, not empty ones:
        # credentials.py refuses an entry holding both kinds.
        credential = self._psk or {
            CONF_CA_CERT_PEM: self._ca_cert_pem,
            CONF_CA_KEY_PEM: self._ca_key_pem,
            CONF_LEAF_CERT_PEM: info["leaf_cert_pem"],
            CONF_LEAF_KEY_PEM: info["leaf_key_pem"],
        }
        return self.async_create_entry(
            title=f"{device_display_name(info['device_type_name'], '')} ({self._host})",
            data={
                CONF_HOST: self._host,
                CONF_PORT: info["port"],
                **credential,
                CONF_DEVICE_KEY: info["device_key"],
                **(
                    {CONF_OCF_DEVICE_ID: info["ocf_device_id"]}
                    if info["ocf_device_id"] is not None
                    else {}
                ),
                **({CONF_MAC: info["mac"]} if info["mac"] is not None else {}),
                CONF_SERIAL: info["serial"],
                CONF_MODEL: info["model"],
                CONF_MANUFACTURER: info["manufacturer"],
                CONF_DEVICE_TYPE: info["device_type_name"],
                **({CONF_READ_MODE: info["read_mode"]} if info.get("read_mode") else {}),
                **_mfl_fields(info),
                **({CONF_EPHEMERAL_SOURCE_PORT: True} if info.get("ephemeral_source_port") else {}),
                **(
                    {
                        CONF_TRANSPORT: TRANSPORT_LEGACY_HTTP,
                        CONF_DEVICE_TOKEN: self._legacy_token,
                        CONF_LEGACY_FAMILY: info.get("description", ""),
                    }
                    if self._legacy_token
                    else {}
                ),
            },
        )

    async def _in_background(
        self, host: str, step: Coroutine[Any, Any, _Outcome]
    ) -> ConfigFlowResult:
        """Run the rest of a submitted step without holding its request open.

        One that takes longer than `_SUBMIT_WAIT_S` goes behind a progress
        screen, and closing the dialog cancels it. A second submission of the
        same flow meanwhile joins the one running. `step` must not call this
        again."""
        if self._probe_task is not None and not self._probe_task.done():
            step.close()
            return await self.async_step_probing()
        self._probe_host = host
        self._probe_task = task = self.hass.async_create_task(step)
        await asyncio.wait({task}, timeout=_SUBMIT_WAIT_S)
        if task.done():
            return await self.async_step_probed()
        return await self.async_step_probing()

    @staticmethod
    async def _shown(outcome: _Outcome) -> ConfigFlowResult:
        if callable(outcome):
            return await cast(Callable[[], Awaitable[ConfigFlowResult]], outcome)()
        return outcome

    async def async_step_probing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assert self._probe_task is not None
        if not self._probe_task.done():
            return self.async_show_progress(
                step_id="probing",
                # No address means the step is a network scan, not a probe.
                progress_action="probing" if self._probe_host else "scanning",
                progress_task=self._probe_task,
                description_placeholders={"host": self._probe_host},
            )
        return self.async_show_progress_done(next_step_id="probed")

    async def async_step_probed(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show what the finished step returned, or raise its abort. The task is
        kept, since another window on the same flow can ask again."""
        assert self._probe_task is not None
        return await self._shown(self._probe_task.result())

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return await self._shown(await self._user_step(None))
        host = user_input.get(CONF_HOST, "").strip()
        # Kept here too, for the address picked from a scan.
        self._use_mfl = bool(user_input.get(CONF_USE_MFL, self._use_mfl))
        if not host:
            # No address: look for appliances instead of asking for one.
            return await self._in_background("", self._scan_step(None))
        if (scanned := _ipv4_range(host)) is not None:
            return await self._in_background("", self._scan_step(scanned))
        return await self._in_background(host, self._user_step(user_input))

    async def _scan_step(self, scanned: ipaddress.IPv4Network | None) -> _Outcome:
        """Scan a range the user gave, or the subnets Home Assistant is on,
        and offer what answers."""
        if scanned is not None and not probing.is_private_range(scanned):
            return await self._user_step(None, scan_range_not_private=True)
        if scanned is not None and scanned.num_addresses - 2 > probing.SCAN_MAX_HOSTS:
            return await self._user_step(None, scan_range_too_large=True)
        # An entry set up by hostname is skipped by the address it resolves to.
        configured = await self.hass.async_add_executor_job(
            _addresses_of,
            [
                entry.data[CONF_HOST]
                for entry in self.hass.config_entries.async_entries(DOMAIN)
                if CONF_HOST in entry.data
            ],
        )
        own: set[str] = set()
        hosts: dict[str, None] = {}
        for adapter in await network.async_get_adapters(self.hass):
            if not adapter["enabled"]:
                continue
            for ipv4 in adapter["ipv4"]:
                own.add(ipv4["address"])
                if scanned is None:
                    for host in probing.scan_targets(
                        ipv4["address"], ipv4["network_prefix"], skip=configured
                    ):
                        hosts[host] = None
        if scanned is not None:
            for host in probing.range_targets(scanned, configured):
                hosts[host] = None
        found = await self.hass.async_add_executor_job(
            probing.scan, [host for host in hosts if host not in own], self._cancel
        )
        _LOGGER.debug("Network scan of %d addresses found %s", len(hosts), found)
        if not found:
            return await self._user_step(None, scan_empty=True)
        self._unconfirmed = {hit.host for hit in found if not hit.identified}
        return self.async_show_form(
            step_id="scan_results",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST): SelectSelector(
                        SelectSelectorConfig(
                            multiple=True,
                            options=[
                                {
                                    "value": hit.host,
                                    "label": _scan_label(hit),
                                }
                                for hit in found
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def async_step_scan_results(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up the addresses picked from a scan, as if each had been typed.

        A flow makes one entry, so the first address continues here and each
        other one becomes a flow of its own under Discovered.
        """
        if user_input is None:
            return await self.async_step_user()
        picked = user_input[CONF_HOST]
        hosts = [picked] if isinstance(picked, str) else list(dict.fromkeys(picked))
        if not hosts:
            return await self.async_step_user()
        for host in hosts[1:]:
            if host in self._unconfirmed:
                # It did not say it is a Samsung appliance; it is offered only
                # as the address that continues here.
                continue
            self.hass.async_create_task(
                self.hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={"source": SOURCE_INTEGRATION_DISCOVERY},
                    data={CONF_HOST: host},
                )
            )
        return await self.async_step_user({CONF_HOST: hosts[0]})

    async def async_step_integration_discovery(
        self, discovery_info: dict[str, Any]
    ) -> ConfigFlowResult:
        """An appliance picked from a scan alongside others, waiting its turn."""
        host = discovery_info[CONF_HOST]
        if any(
            entry.data.get(CONF_HOST) == host
            for entry in self.hass.config_entries.async_entries(DOMAIN)
        ):
            return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(f"scan_{host}")
        self._abort_if_unique_id_configured()
        self._host = host
        self.context["title_placeholders"] = {"host": host}
        return await self.async_step_scan_confirm()

    async def async_step_scan_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up an appliance a scan found, from its address."""
        if user_input is None:
            return self.async_show_form(
                step_id="scan_confirm", description_placeholders={"host": self._host}
            )
        return await self.async_step_user({CONF_HOST: self._host})

    async def _user_step(
        self,
        user_input: dict[str, Any] | None,
        *,
        scan_empty: bool = False,
        scan_range_too_large: bool = False,
        scan_range_not_private: bool = False,
    ) -> _Outcome:
        existing = self.hass.config_entries.async_entries(DOMAIN)
        # Only certificate entries have a leaf and CA to reuse; a PSK is
        # per-appliance and says nothing about the next one.
        certificate_entries = [
            entry
            for entry in existing
            if entry.source != SOURCE_IGNORE
            and entry.data.get(CONF_AUTH_CARRIER, AUTH_CERTIFICATE) == AUTH_CERTIFICATE
        ]
        has_creds = bool(certificate_entries)

        errors: dict[str, str] = {}
        if scan_empty:
            errors["base"] = "scan_empty"
        if scan_range_too_large:
            errors["base"] = "scan_range_too_large"
        if scan_range_not_private:
            errors["base"] = "scan_range_not_private"

        if user_input is not None:
            self._host = user_input[CONF_HOST].strip()
            self._use_mfl = bool(user_input.get(CONF_USE_MFL, self._use_mfl))
            existing_leaf = None
            if has_creds:
                # Reuse an existing entry's credentials. Prefer one that has
                # an AC14K_M CA stored, so a chain-validating appliance added
                # after a self-signed one still finds that CA and doesn't send
                # the user back to re-paste it. Fall back to the first entry
                # (all self-signed) otherwise. Its already-minted leaf is what
                # actually gets reused first -- every appliance accepts the
                # same leaf -- and the CA only matters if that leaf is refused.
                source = next(
                    (e for e in certificate_entries if e.data.get(CONF_CA_CERT_PEM)),
                    certificate_entries[0],
                )
                self._ca_cert_pem = source.data.get(CONF_CA_CERT_PEM, "")
                self._ca_key_pem = source.data.get(CONF_CA_KEY_PEM, "")
                leaf_cert = source.data.get(CONF_LEAF_CERT_PEM)
                leaf_key = source.data.get(CONF_LEAF_KEY_PEM)
                if leaf_cert and leaf_key:
                    existing_leaf = (leaf_cert, leaf_key)
            else:
                # No credentials up front: default to a self-signed leaf,
                # which the AC14K_M-generation appliances accept. The AC14K_M
                # CA is only requested if this device rejects it, in
                # async_step_fallback_ca.
                self._ca_cert_pem = ""
                self._ca_key_pem = ""

            try:
                info = await self.hass.async_add_executor_job(
                    _probe_and_validate,
                    self._host,
                    self._ca_cert_pem,
                    self._ca_key_pem,
                    existing_leaf,
                    self._setup_source_port(self._host),
                    self._use_mfl,
                    self._enable_tv_service_for,
                    self._cancel,
                )
            except LegacyHttpFamily:
                # The washer authenticates nothing about the certificate (a
                # TP6X_WW6500 answers any leaf 200), so the token step comes
                # first; fallback_ca is offered only if the token callback
                # refuses the leaf, as the TP6X_RAC appears to (#524).
                try:
                    self._legacy_leaf = existing_leaf or await self.hass.async_add_executor_job(
                        _mint_preferred, self._ca_cert_pem, self._ca_key_pem
                    )
                except (CannotConnect, InvalidCA) as exc:
                    _LOGGER.warning(
                        "Minting for %s failed [%s]: %s", self._host, exc.error_key, exc
                    )
                    errors["base"] = exc.error_key
                else:
                    return await self.async_step_legacy_token()
            except TvServiceCanBeEnabled as exc:
                _LOGGER.warning("Probe of %s failed [%s]: %s", self._host, exc.error_key, exc)
                return partial(
                    self._offer_new_tv_service, exc, partial(self._user_step, user_input)
                )
            except CertRejected as exc:
                self._plaintext_port = exc.plaintext_port
                # The self-signed leaf (or a reused one, re-minted and refused
                # again) didn't authenticate. Either this device validates the
                # chain and wants AC14K_M, or it isn't on the certificate
                # carrier at all and wants a pre-shared key (#435).
                _LOGGER.debug("%s rejected the automatic certificate", self._host)
                return await self.async_step_credential()
            except NonApplianceStack as exc:
                # Not the credential menu: the typeless stack refuses every
                # credential, and its doxm describes itself, not the appliance.
                _LOGGER.warning("Probe of %s failed [%s]: %s", self._host, exc.error_key, exc)
                return await self.async_step_non_appliance_stack()
            except HandshakeTimeout as exc:
                # Not every PSK appliance refuses the leaf the way a Family Hub
                # does: some DA_WM_TP1_21 units (oxms [65282] only) just stop
                # answering (#822), so the credential step must be reachable here.
                _LOGGER.warning("Probe of %s: %s; offering the credential step", self._host, exc)
                self._plaintext_port = None
                return await self.async_step_credential_timeout()
            except (CannotConnect, InvalidCA) as exc:
                if isinstance(exc, HandshakeFailed) and exc.alert in _CERT_OFFER_ALERTS:
                    # The same choice a refused certificate gets, not a dead end.
                    _LOGGER.warning(
                        "Probe of %s: %s; offering the credential step", self._host, exc
                    )
                    self._plaintext_port = exc.plaintext_port
                    return await self.async_step_credential()
                # Every probe failure carries the message that fits it (see
                # CannotConnect); the log line is where the specifics live.
                _LOGGER.warning("Probe of %s failed [%s]: %s", self._host, exc.error_key, exc)
                errors["base"] = exc.error_key
                self._error_placeholders = getattr(exc, "placeholders", {})
            except Exception:
                _LOGGER.exception("Unexpected error during device probe")
                errors["base"] = "unknown"
            else:
                return partial(self._finish_probe, info)

        # Both the first device and every later one now ask only for the host:
        # the first tries self-signed, later ones reuse the stored leaf. The
        # step_id still distinguishes them so their form text can differ.
        schema = vol.Schema(
            {vol.Optional(CONF_HOST): _TEXT, vol.Optional(CONF_USE_MFL, default=False): bool}
        )
        step_id = "user_reuse" if has_creds else "user"

        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders={
                **_ERROR_LINKS,
                "model": "unknown",
                "port": "unknown",
                **self._error_placeholders,
            },
        )

    async def _finish_probe(self, info: dict) -> ConfigFlowResult:
        """Turn a successful probe into an entry (or a confirm/abort).

        Shared by async_step_user and async_step_fallback_ca so the identity
        de-duplication runs identically whichever credential authenticated.
        """
        # An entry created before v4 still carries the serial-keyed
        # unique_id until its first *live* poll adopts the UUID
        # (coordinator._resolve_identity) -- which can be a long while for an
        # appliance that is off, since an entry loads from its snapshot in the
        # meantime (issue #295). The UUID check below can't see such an entry,
        # so re-adding this very appliance during that window would be waved
        # through as a second entry; the two would then collide the moment the
        # older one re-keyed, and rekey_entry resolves a collision by
        # *deleting* the duplicate rows -- taking the original entry's
        # entity_ids, history and automations with them. Matched on the legacy
        # key together with the host, so issue #381's two units (same serial,
        # different addresses) stay separable.
        legacy_unique_id = f"localthings_{info['serial']}"
        if any(
            other.unique_id == legacy_unique_id
            and other.data.get(CONF_HOST) == self._host
            and CONF_DEVICE_KEY not in other.data
            for other in self.hass.config_entries.async_entries(DOMAIN)
        ):
            return self.async_abort(reason="already_configured")
        # Keyed on the OCF device UUID rather than the serialNum (issue #381):
        # two units of a model that ship the same well-formed serial are
        # indistinguishable here otherwise, and the second one is turned away
        # as already configured.
        await self.async_set_unique_id(f"localthings_{info['device_key']}")
        self._abort_if_unique_id_configured()
        if info["device_type_recognized"]:
            return self._create_entry(info)
        self._pending_info = info
        return await self.async_step_confirm_unknown_type()

    async def async_step_fallback_ca(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the AC14K_M CA after a device rejects the self-signed leaf.

        Reached from the credential menu, or from the 8888 token exchange when
        the appliance's callback refused the self-signed leaf (#524). The
        pasted CA cert and key mint a chain-signed leaf, which is then stored
        on the entry so the retry is never needed again for this appliance.
        A DTLS refusal goes back to a menu (async_step_ca_rejected), since a
        PSK appliance refuses every CA.
        """
        if user_input is None:
            return await self._shown(await self._fallback_ca_step(None))
        return await self._in_background(self._host, self._fallback_ca_step(user_input))

    async def _fallback_ca_step(self, user_input: dict[str, Any] | None) -> _Outcome:
        errors: dict[str, str] = {}
        if user_input is None and self._legacy_cert_rejected:
            errors["base"] = "callback_cert_rejected"

        if user_input is not None:
            # Normalized here, not just before minting: this is also what gets
            # stored and reused to re-mint the leaf later.
            self._ca_cert_pem = _normalize_pem(user_input[CONF_CA_CERT_PEM])
            self._ca_key_pem = _normalize_pem(user_input[CONF_CA_KEY_PEM])
            if self._legacy_cert_rejected:
                if (result := await self._legacy_retry_with_ca(errors)) is not None:
                    return result
            else:
                try:
                    info = await self.hass.async_add_executor_job(
                        _probe_and_validate,
                        self._host,
                        self._ca_cert_pem,
                        self._ca_key_pem,
                        None,
                        self._setup_source_port(self._host),
                        self._use_mfl,
                        self._enable_tv_service_for,
                        self._cancel,
                    )
                except TvServiceCanBeEnabled as exc:
                    _LOGGER.warning("Probe of %s failed [%s]: %s", self._host, exc.error_key, exc)
                    return partial(
                        self._offer_new_tv_service, exc, partial(self._fallback_ca_step, user_input)
                    )
                except CertRejected as exc:
                    _LOGGER.warning("Probe of %s failed [%s]: %s", self._host, exc.error_key, exc)
                    return await self.async_step_ca_rejected()
                except (CannotConnect, InvalidCA) as exc:
                    _LOGGER.warning("Probe of %s failed [%s]: %s", self._host, exc.error_key, exc)
                    errors["base"] = exc.error_key
                    self._error_placeholders = getattr(exc, "placeholders", {})
                except Exception:
                    _LOGGER.exception("Unexpected error during device probe")
                    errors["base"] = "unknown"
                else:
                    return partial(self._finish_probe, info)

        schema = vol.Schema(
            {
                vol.Required(CONF_CA_CERT_PEM): _MULTILINE,
                vol.Required(CONF_CA_KEY_PEM): _MULTILINE,
            }
        )
        return self.async_show_form(
            step_id="fallback_ca",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders={
                "host": self._host,
                **_ERROR_LINKS,
                "model": "unknown",
                "port": "unknown",
                **self._error_placeholders,
            },
        )

    async def _legacy_retry_with_ca(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Mint an AC14K_M-signed leaf and rerun the token exchange with it.

        The listener presents the whole chain, as the manual `openssl
        s_server -cert_chain` workaround in #524 did. Returns None, with
        `errors` filled in, when the CA cannot mint.
        """
        try:
            self._legacy_leaf = await self.hass.async_add_executor_job(
                _mint_credentials, self._ca_cert_pem, self._ca_key_pem
            )
        except (CannotConnect, InvalidCA) as exc:
            _LOGGER.warning("Minting for %s failed [%s]: %s", self._host, exc.error_key, exc)
            errors["base"] = exc.error_key
            return None
        self._legacy_cert_rejected = False
        return await self.async_step_legacy_token_exchange()

    async def async_step_credential(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the next credential after the automatic certificate is refused.

        Plaintext doxm's `sct` picks it: a PSK-only device goes to the PSK
        menu. Any other gets every option, a certificate-only one with the CA
        first: going straight to the CA form left the owner of an RS80F64KEFEF
        nowhere to enter the OwnerPSK (#1408).
        """
        self._credential_hint = await self.hass.async_add_executor_job(
            probing.read_credential_hint, self._host, self._plaintext_port
        )
        if self._credential_hint.suggests_psk:
            return await self.async_step_credential_psk()
        return self.async_show_menu(
            step_id="credential",
            menu_options=self._credential_options(),
            description_placeholders=self._psk_placeholders(),
        )

    async def async_step_credential_timeout(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The credential choice after a confirmed port went quiet, with a retry.

        A timeout is not a refusal: a PSK-only unit does it (#822), and so does
        one still holding an old association, which a retry or a restart
        clears. The hint is read as on the refused path, for the PSK forms.
        """
        self._credential_hint = await self.hass.async_add_executor_job(
            probing.read_credential_hint, self._host, self._plaintext_port
        )
        return self.async_show_menu(
            step_id="credential_timeout",
            menu_options=["retry_probe", *self._credential_options()],
            description_placeholders=self._psk_placeholders(),
        )

    async def async_step_non_appliance_stack(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Only a typeless OCF stack answered, with no appliance found behind it.

        The same helper stack runs beside an AC's, a soundbar's and a Family
        Hub's own (#520, #902), and is all a sleeping Family Hub leaves
        answering (#213), so waking the appliance and retrying is the first
        thing to try (#903).
        """
        return self.async_show_menu(
            step_id="non_appliance_stack",
            menu_options=["retry_probe", "user"],
            description_placeholders={"host": self._host},
        )

    async def async_step_retry_probe(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Probe the same address again, as resubmitting the address form would."""
        return await self.async_step_user({CONF_HOST: self._host})

    async def _offer_new_tv_service(
        self, exc: TvServiceCanBeEnabled, retry: Callable[[], Awaitable[_Outcome]]
    ) -> ConfigFlowResult:
        await self.async_set_unique_id(f"localthings_{exc.device_key}")
        self._abort_if_unique_id_configured()
        return await self._offer_tv_service(self._host, exc, retry)

    async def _offer_tv_service(
        self,
        host: str,
        exc: TvServiceCanBeEnabled,
        retry: Callable[[], Awaitable[_Outcome]],
    ) -> ConfigFlowResult:
        self._tv_host, self._tv_device_id, self._tv_retry = host, exc.ocf_device_id, retry
        return await self.async_step_tv_service_offline()

    async def async_step_tv_service_offline(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain a TV's offline SmartThings service and offer to turn it on.

        Never done unasked: it also puts the TV back on Samsung's cloud, and
        the TV lists no command to undo it (#1186).
        """
        return self.async_show_menu(
            step_id="tv_service_offline",
            menu_options=["tv_service_enable", "tv_service_retry"],
            description_placeholders={"host": self._tv_host},
        )

    async def async_step_tv_service_enable(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Run the step again, turning the TV's service on along the way."""
        return await self._in_background(self._tv_host, self._retry_enabling_tv_service())

    async def _retry_enabling_tv_service(self) -> _Outcome:
        assert self._tv_retry is not None  # only reachable from the menu
        self._enable_tv_service_for = self._tv_device_id
        try:
            return await self._tv_retry()
        finally:
            self._enable_tv_service_for = None

    async def async_step_tv_service_retry(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Run the step again as it was, for a service turned on elsewhere."""
        return await self._in_background(self._tv_host, self._retry_tv_step())

    async def _retry_tv_step(self) -> _Outcome:
        assert self._tv_retry is not None  # only reachable from the menu
        return await self._tv_retry()

    async def async_step_credential_psk(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The PSK profiles alone, when doxm says the device takes only a PSK."""
        return self.async_show_menu(
            step_id="credential_psk",
            menu_options=self._credential_options(),
            description_placeholders=self._psk_placeholders(),
        )

    async def async_step_ca_rejected(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The pasted CA was refused too: another CA, or a pre-shared key.

        A menu rather than the CA form again, so an appliance that was never
        on the certificate carrier doesn't leave the user stuck pasting CAs.
        """
        return self.async_show_menu(
            step_id="ca_rejected",
            menu_options=self._credential_options(),
            description_placeholders=self._psk_placeholders(),
        )

    def _credential_options(self) -> list[str]:
        """The credential menu entries the doxm hint leaves open.

        A certificate hint only puts the CA first: a DA_DW_TP1_21_COMMON
        dishwasher reports certificate-only and takes its OwnerPSK (#1389).
        """
        if self._credential_hint.suggests_psk:
            return ["psk_owner", "psk_peer"]
        if self._credential_hint.suggests_certificate:
            return ["fallback_ca", "psk_owner", "psk_peer"]
        return ["psk_owner", "psk_peer", "fallback_ca"]

    def _psk_placeholders(self) -> dict[str, str]:
        return {
            "host": self._host,
            "guide_url": CREDENTIAL_GUIDE_URL,
            "issues_url": ISSUES_URL,
            **_ERROR_LINKS,
        }

    async def async_step_psk_owner(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Import an OwnerPSK: the identity is the OCF owner's UUID."""
        return await self._show_or_submit_psk(PSK_PROFILE_OWNER, user_input)

    async def async_step_psk_peer(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Import a pairwise peer PSK installed alongside Samsung's ownership."""
        return await self._show_or_submit_psk(PSK_PROFILE_PEER, user_input)

    async def _show_or_submit_psk(
        self, profile: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        if user_input is None:
            return await self._shown(await self._psk_step(profile, None))
        return await self._in_background(self._host, self._psk_step(profile, user_input))

    async def _psk_step(self, profile: str, user_input: dict[str, Any] | None) -> _Outcome:
        """Validate an imported identity and key against the appliance.

        Acquisition happens outside LocalThings (#435, decision 1); this only
        proves the credential works and records which device holds it.
        """
        step_id = f"psk_{profile}"
        errors: dict[str, str] = {}

        if user_input is not None:
            identity = key = None
            try:
                identity = normalize_psk_identity(user_input[CONF_PSK_IDENTITY])
            except PskIdentityZeroByte:
                errors[CONF_PSK_IDENTITY] = "psk_identity_zero_byte"
            except InvalidCredentialConfig:
                errors[CONF_PSK_IDENTITY] = "invalid_psk_identity"
            try:
                key = normalize_psk_key(user_input[CONF_PSK_KEY])
            except InvalidCredentialConfig:
                errors[CONF_PSK_KEY] = "invalid_psk_key"

            if identity is not None and key is not None:
                try:
                    info = await self.hass.async_add_executor_job(
                        _probe_psk,
                        self._host,
                        identity,
                        key,
                        self._setup_source_port(self._host),
                        self._enable_tv_service_for,
                        self._cancel,
                    )
                except TvServiceCanBeEnabled as exc:
                    _LOGGER.warning("Probe of %s failed [%s]: %s", self._host, exc.error_key, exc)
                    return partial(
                        self._offer_new_tv_service,
                        exc,
                        partial(self._psk_step, profile, user_input),
                    )
                except CannotConnect as exc:
                    _LOGGER.warning(
                        "PSK probe of %s failed [%s]: %s", self._host, exc.error_key, exc
                    )
                    errors["base"] = exc.error_key
                    self._error_placeholders = getattr(exc, "placeholders", {})
                except Exception:
                    _LOGGER.exception("Unexpected error during PSK probe")
                    errors["base"] = "unknown"
                else:
                    self._psk = {
                        CONF_AUTH_CARRIER: AUTH_PSK,
                        CONF_PSK_PROFILE: profile,
                        CONF_PSK_IDENTITY: identity,
                        CONF_PSK_KEY: key,
                    }
                    return partial(self._finish_probe, info)

        suggested: dict[str, Any] = {}
        if user_input is not None:
            # The key is never echoed back into the form.
            suggested = {CONF_PSK_IDENTITY: user_input.get(CONF_PSK_IDENTITY, "")}
        elif identity_may_be_suggested_from_doxm(profile) and self._credential_hint.owner_uuid:
            suggested = {CONF_PSK_IDENTITY: self._credential_hint.owner_uuid}
        schema = vol.Schema(
            {
                vol.Required(CONF_PSK_IDENTITY): _TEXT,
                vol.Required(CONF_PSK_KEY): _PASSWORD,
            }
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders={
                **self._psk_placeholders(),
                "model": "unknown",
                "port": "unknown",
                **self._error_placeholders,
            },
        )

    async def async_step_user_reuse(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the localized host-only form for additional appliances."""
        return await self.async_step_user(user_input)

    async def async_step_legacy_token(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Get the device token the 8888 bridge needs (issue #168).

        A pasted token is used as-is. An empty field asks the appliance to
        issue one, which it posts back to a listener on port 8889 -- see
        async_step_legacy_token_exchange.
        """
        if user_input is not None:
            return await self._legacy_submit(user_input)
        return self._legacy_token_form()

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """The 8888 bridge refused this entry's device token (a 401)."""
        if entry_data.get(CONF_TRANSPORT) != TRANSPORT_LEGACY_HTTP:
            return self.async_abort(reason="reauth_unsupported")
        self._host = entry_data[CONF_HOST]
        self._legacy_leaf = (entry_data[CONF_LEAF_CERT_PEM], entry_data[CONF_LEAF_KEY_PEM])
        self._ca_cert_pem = entry_data.get(CONF_CA_CERT_PEM, "")
        self._ca_key_pem = entry_data.get(CONF_CA_KEY_PEM, "")
        self._legacy_step = "reauth_confirm"
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self._legacy_submit(user_input)
        return self._legacy_token_form()

    async def async_step_legacy_token_exchange(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask the appliance for a token and wait for its callback.

        Up to a minute and a half, so it runs as a progress step rather than
        holding the form's submit open.
        """
        if self._token_task is None:
            assert self._legacy_leaf is not None
            cert_pem, key_pem = self._legacy_leaf
            self._token_task = self.hass.async_create_task(self._request_token(cert_pem, key_pem))
        if not self._token_task.done():
            return self.async_show_progress(
                step_id="legacy_token_exchange",
                progress_action="legacy_token",
                progress_task=self._token_task,
                description_placeholders={"host": self._host},
            )
        return self.async_show_progress_done(next_step_id="legacy_token_received")

    async def _request_token(self, cert_pem: str, key_pem: str) -> str | None:
        try:
            return await self.hass.async_add_executor_job(
                obtain_device_token, self._host, LEGACY_HTTP_PORT, cert_pem, key_pem
            )
        except CallbackCertRejected:
            # TP6X_RAC_16K accepts the original AC14K_M identity, not a minted leaf.
            identity = (self._ca_cert_pem, self._ca_key_pem)
            if not all(identity) or self._legacy_leaf == identity:
                raise
            self._legacy_leaf = identity
            return await self.hass.async_add_executor_job(
                obtain_device_token, self._host, LEGACY_HTTP_PORT, *identity
            )

    async def async_step_legacy_token_received(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        task, self._token_task = self._token_task, None
        try:
            token = task.result() if task is not None else None
        except CallbackPortUnavailable as err:
            _LOGGER.warning("Token callback port for %s unavailable: %s", self._host, err)
            return self._legacy_token_form({"base": "callback_port_in_use"})
        except CallbackCertRejected as err:
            _LOGGER.warning("Token callback from %s refused the certificate: %s", self._host, err)
            if self._ca_cert_pem:
                # Already an AC14K_M-signed leaf; another CA is a guess.
                return self._legacy_token_form({"base": "callback_ca_rejected"})
            self._legacy_cert_rejected = True
            return await self.async_step_fallback_ca()
        except OSError as err:
            _LOGGER.warning("Token request to %s failed: %s", self._host, err)
            return self._legacy_token_form({"base": "cannot_connect"})
        if not token:
            return self._legacy_token_form({"base": TokenNotReceived.error_key})
        return await self._finish_legacy(token)

    async def _legacy_submit(self, user_input: dict[str, Any]) -> ConfigFlowResult:
        token = (user_input.get(CONF_DEVICE_TOKEN) or "").strip()
        if not token:
            return await self.async_step_legacy_token_exchange()
        return await self._finish_legacy(token)

    async def _finish_legacy(self, token: str) -> ConfigFlowResult:
        """Read the appliance with `token`, then add it or update its entry."""
        return await self._in_background(self._host, self._finish_legacy_step(token))

    async def _finish_legacy_step(self, token: str) -> _Outcome:
        assert self._legacy_leaf is not None
        cert_pem, key_pem = self._legacy_leaf
        try:
            info = await self.hass.async_add_executor_job(
                _probe_legacy, self._host, cert_pem, key_pem, token
            )
        except AuthRejected:
            return self._legacy_token_form({"base": "invalid_token"})
        except (CannotConnect, InvalidCA) as exc:
            _LOGGER.warning("Setup of %s over 8888 failed [%s]: %s", self._host, exc.error_key, exc)
            return self._legacy_token_form({"base": exc.error_key})
        except Exception:
            _LOGGER.exception("Unexpected error setting up %s over 8888", self._host)
            return self._legacy_token_form({"base": "unknown"})
        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            if not _identity_matches(entry, info, self._host):
                return self._legacy_token_form({"base": "wrong_device"})
            # The leaf too: fallback_ca may have replaced it with a CA-signed one.
            return self._update_reload_and_abort(
                entry,
                data_updates={
                    CONF_DEVICE_TOKEN: token,
                    CONF_LEAF_CERT_PEM: cert_pem,
                    CONF_LEAF_KEY_PEM: key_pem,
                    CONF_CA_CERT_PEM: self._ca_cert_pem,
                    CONF_CA_KEY_PEM: self._ca_key_pem,
                },
            )
        self._legacy_token = token
        info = {**info, "leaf_cert_pem": cert_pem, "leaf_key_pem": key_pem}
        return partial(self._finish_probe, info)

    @callback
    def _update_reload_and_abort(
        self,
        entry: config_entries.ConfigEntry,
        *,
        data_updates: dict[str, Any],
        title: str | None = None,
        drop: tuple[str, ...] = (),
    ) -> _Outcome:
        """async_update_reload_and_abort without its reload, which Core
        2026.12 stops making for an entry with an update listener (issue
        #647); ours refreshes cloud courses on an options change. `drop`
        names keys to remove from the entry. A `title` of None keeps the
        entry's own.

        A reload ends the entry's reauth flows, so one waits until this flow's
        result is shown."""
        data = {k: v for k, v in entry.data.items() if k not in drop}
        self.hass.config_entries.async_update_entry(
            entry, title=entry.title if title is None else title, data={**data, **data_updates}
        )
        if self.source == config_entries.SOURCE_RECONFIGURE:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_abort(reason="reconfigure_successful")

        async def _reload_and_abort() -> ConfigFlowResult:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
            return self.async_abort(reason="reauth_successful")

        return _reload_and_abort

    def _legacy_token_form(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        return self.async_show_form(
            step_id=self._legacy_step,
            data_schema=vol.Schema({vol.Optional(CONF_DEVICE_TOKEN, default=""): _TEXT}),
            errors=errors or {},
            description_placeholders={
                "host": self._host,
                **_ERROR_LINKS,
            },
        )

    async def async_step_confirm_unknown_type(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Shown only when the probe already knows the device type is unrecognized."""
        info = self._pending_info or {}
        if user_input is not None:
            assert self._pending_info is not None
            return self._create_entry(self._pending_info)
        return self.async_show_form(
            step_id="confirm_unknown_type",
            data_schema=vol.Schema({}),
            # The probe already knows the board string detection failed on;
            # showing it here means a user filing the device-support issue
            # this step asks for can quote it without digging through logs.
            description_placeholders={"model": info.get("model") or "unknown"},
        )

    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """Follow a configured appliance whose DHCP lease moved (issue #469),
        or offer a new one sighted by its Samsung hostname (#1404).

        The MAC is the only field of a sighting that identifies a configured
        unit: an address is what we're being told has changed, and three of
        #469's air conditioners answer to one hostname.
        """
        mac = format_mac(discovery_info.macaddress)
        entry = next(
            (
                other
                for other in self.hass.config_entries.async_entries(DOMAIN)
                if (stored := other.data.get(CONF_MAC)) and format_mac(stored) == mac
            ),
            None,
        )
        if entry is None and not self._is_registered(mac):
            return await self._async_discovered(discovery_info, mac)
        if entry is None or entry.unique_id is None:
            # The registry carries this MAC, so the entry behind it predates
            # CONF_MAC being stored. It picks the address up on its next
            # successful poll instead.
            _LOGGER.debug("DHCP sighting of %s matches no entry that stores a MAC", mac)
            return self.async_abort(reason="no_entry_for_mac")

        await self.async_set_unique_id(entry.unique_id)
        if discovery_info.ip != entry.data.get(CONF_HOST) and await self._second_interface(
            entry, discovery_info
        ):
            return self.async_abort(reason="second_interface")
        # The address the title names moves with the entry; one the user has
        # made their own stays as it is (see _followed_title).
        moved = self.hass.config_entries.async_update_entry(
            entry,
            title=_followed_title(entry, discovery_info.ip),
            data={**entry.data, CONF_HOST: discovery_info.ip},
        )
        # Reloaded here rather than through `updates=`, which Core 2026.12
        # stops honouring for an entry with an update listener (issue #647).
        # A retrying entry reloads even when the address didn't move: the
        # sighting is the "back on the network" signal a poll can't produce
        # (issue #295).
        state = entry.state
        if state is config_entries.ConfigEntryState.SETUP_RETRY or (
            moved and state is config_entries.ConfigEntryState.LOADED
        ):
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="already_configured")

    def _is_registered(self, mac: str) -> bool:
        """Whether a device of this integration already has this MAC.

        Scans our own entries' rows rather than calling `async_get_device`,
        which is going in 2027.8 because a connection is only unique within
        one config entry -- same reasoning as devices.find_entry_device
        (#1428).
        """
        registry = dr.async_get(self.hass)
        connection = (dr.CONNECTION_NETWORK_MAC, mac)
        return any(
            connection in row.connections
            for entry in self.hass.config_entries.async_entries(DOMAIN)
            for row in dr.async_entries_for_config_entry(registry, entry.entry_id)
        )

    async def _async_discovered(self, sighting: DhcpServiceInfo, mac: str) -> ConfigFlowResult:
        """Offer a sighted address that answers like an appliance.

        The manifest matches Samsung hostnames, so a phone or a TV can arrive
        here too: only an address LocalThings can talk to is offered. One that
        answers nothing is looked at again in the background for a few
        minutes (see `_retry_sighting`), and one that turns out to be an
        appliance already set up is not offered.
        """
        host = sighting.ip
        if _host_is_configured(self.hass, host):
            return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(f"dhcp_{mac}")
        self._abort_if_unique_id_configured()
        if mac in self.hass.data.get(_DHCP_PENDING, {}):
            return self.async_abort(reason="not_an_appliance")
        scan = await self.hass.async_add_executor_job(probing.look, host)
        if not probing.answered(scan):
            _LOGGER.debug("DHCP sighting of %s at %s answers nothing yet", mac, host)
            self._retry_sighting(sighting, mac)
            return self.async_abort(reason="not_an_appliance")
        if _is_set_up(self.hass, scan):
            return self.async_abort(reason="already_configured")
        self._host = host
        self.context["title_placeholders"] = {"host": host}
        return await self.async_step_discovery_confirm()

    @callback
    def _retry_sighting(self, sighting: DhcpServiceInfo, mac: str) -> None:
        self.hass.data.setdefault(_DHCP_PENDING, {})[mac] = self.hass.async_create_background_task(
            _retry_sighting(self.hass, sighting, mac), f"{DOMAIN} dhcp retry {mac}"
        )

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up the appliance a DHCP sighting found, from its address."""
        if user_input is None:
            return self.async_show_form(
                step_id="discovery_confirm",
                description_placeholders={"host": self._host},
            )
        return await self.async_step_user({CONF_HOST: self._host})

    async def _second_interface(
        self, entry: config_entries.ConfigEntry, sighting: DhcpServiceInfo
    ) -> bool:
        """Whether a sighting is another interface of an appliance still at its host.

        A dual-radio TV reports the MAC of a Wi-Fi interface its OCF stack
        doesn't listen on (issue #994), so following that lease strands the
        entry. A lease that really moved leaves the old address silent, so
        this is only proven while it answers and the sighted one doesn't. The
        pair is then remembered, because a TV in standby answers at neither
        (issue #1247).
        """
        current, sighted = entry.data[CONF_HOST], sighting.ip
        sighted_answers, current_answers = await asyncio.gather(
            self.hass.async_add_executor_job(probing.answers, sighted),
            self.hass.async_add_executor_job(probing.answers, current),
        )
        if sighted_answers:
            return False
        pair = [current, sighted]
        if not current_answers:
            if entry.data.get(CONF_SECOND_INTERFACE) != pair:
                return False
            entry.async_create_background_task(
                self.hass,
                _follow_once_it_answers(self.hass, entry, sighting),
                "localthings_second_interface",
            )
            return True
        if entry.data.get(CONF_SECOND_INTERFACE) != pair:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_SECOND_INTERFACE: pair}
            )
        _LOGGER.debug(
            "DHCP sighting at %s answers nothing while %s still does; keeping %s",
            sighted,
            current,
            current,
        )
        return True

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Move an entry to a new address by hand.

        Without this the only way to correct an address is deleting the
        entry and adding it back, which takes its entity_ids, history and
        automations with it (issue #469). It is also how an entry too old to
        have a stored MAC gets one, after which a moved lease is followed
        automatically.

        Nothing else is editable here: the CA credentials are install-wide
        (see async_step_user) and every other stored field is the device's
        own answer, refreshed by the probe below.
        """
        if user_input is None:
            return await self._shown(await self._reconfigure_step(None))
        return await self._in_background(
            user_input[CONF_HOST].strip(), self._reconfigure_step(user_input)
        )

    async def _reconfigure_step(self, user_input: dict[str, Any] | None) -> _Outcome:
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            leaf_cert = entry.data.get(CONF_LEAF_CERT_PEM)
            leaf_key = entry.data.get(CONF_LEAF_KEY_PEM)
            info: dict[str, Any]
            try:
                if authentication_carrier(entry.data) == AUTH_PSK:
                    info = await self.hass.async_add_executor_job(
                        _probe_psk,
                        host,
                        *psk_credentials(entry.data),
                        self._setup_source_port(host, entry),
                        self._enable_tv_service_for,
                        self._cancel,
                    )
                elif entry.data.get(CONF_TRANSPORT) == TRANSPORT_LEGACY_HTTP:
                    info = await self.hass.async_add_executor_job(
                        _probe_legacy, host, leaf_cert, leaf_key, entry.data[CONF_DEVICE_TOKEN]
                    )
                    info = {
                        **info,
                        "port": LEGACY_HTTP_PORT,
                        "leaf_cert_pem": leaf_cert,
                        "leaf_key_pem": leaf_key,
                    }
                else:
                    info = await self.hass.async_add_executor_job(
                        _probe_and_validate,
                        host,
                        entry.data.get(CONF_CA_CERT_PEM, ""),
                        entry.data.get(CONF_CA_KEY_PEM, ""),
                        (leaf_cert, leaf_key) if leaf_cert and leaf_key else None,
                        self._setup_source_port(host),
                        bool(user_input.get(CONF_USE_MFL, False)),
                        self._enable_tv_service_for,
                        self._cancel,
                    )
            except (LegacyHttpFamily, AuthRejected):
                # An 8888 appliance where a DTLS one was, or one that refuses
                # this entry's token: either way not this entry's appliance
                # as it knows it.
                errors["base"] = "wrong_device"
            except TvServiceCanBeEnabled as exc:
                _LOGGER.warning("Probe of %s failed [%s]: %s", host, exc.error_key, exc)
                # Another TV typed by mistake must not have its service turned on.
                answered = {
                    "device_key": exc.device_key,
                    "serial": host,
                    "ocf_device_id": exc.ocf_device_id,
                }
                if _is_entrys_appliance(entry, answered, host):
                    return await self._offer_tv_service(
                        host, exc, partial(self._reconfigure_step, user_input)
                    )
                errors["base"] = "wrong_device"
            except (CannotConnect, InvalidCA) as exc:
                _LOGGER.warning("Probe of %s failed [%s]: %s", host, exc.error_key, exc)
                errors["base"] = exc.error_key
                self._error_placeholders = getattr(exc, "placeholders", {})
            except Exception:
                _LOGGER.exception("Unexpected error during device probe")
                errors["base"] = "unknown"
            else:
                if not _is_entrys_appliance(entry, info, host):
                    _LOGGER.warning(
                        "%s answered as %r, but this entry is registered as %r",
                        host,
                        info["device_key"],
                        entry.data.get(CONF_DEVICE_KEY) or entry.data.get(CONF_SERIAL),
                    )
                    errors["base"] = "wrong_device"
                else:
                    return self._update_reload_and_abort(
                        entry,
                        title=_followed_title(entry, host),
                        data_updates={
                            CONF_HOST: host,
                            # The port is probed, not typed, and a device that
                            # moved may well answer on a different one.
                            CONF_PORT: info["port"],
                            # A PSK entry keeps its credential and gains no
                            # certificate fields (credentials.py refuses both).
                            **(
                                {
                                    CONF_LEAF_CERT_PEM: info["leaf_cert_pem"],
                                    CONF_LEAF_KEY_PEM: info["leaf_key_pem"],
                                }
                                if "leaf_cert_pem" in info
                                else {}
                            ),
                            **({CONF_MAC: info["mac"]} if info["mac"] is not None else {}),
                            # A new address can be a different board, so
                            # the probe's read mode and source-port mode replace
                            # the stored ones (preserved if untested).
                            **(
                                {CONF_READ_MODE: info["read_mode"]} if info.get("read_mode") else {}
                            ),
                            # Unticking the box goes back to a plain
                            # handshake, unless that times out again.
                            **_mfl_fields(info),
                            **(
                                {CONF_EPHEMERAL_SOURCE_PORT: True}
                                if info.get("ephemeral_source_port") is True
                                else {}
                            ),
                        },
                        drop=(
                            *(
                                key
                                for key, present in (
                                    (CONF_READ_MODE, info.get("read_mode")),
                                    (CONF_DTLS_ENGINE, info.get("dtls_engine")),
                                    (CONF_MFL_HREFS, info.get("mfl_hrefs")),
                                )
                                if not present
                            ),
                            *(
                                (CONF_EPHEMERAL_SOURCE_PORT,)
                                if info.get("ephemeral_source_port") is False
                                else ()
                            ),
                        ),
                    )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required(CONF_HOST): _TEXT, vol.Optional(CONF_USE_MFL): bool}),
                user_input
                or {CONF_HOST: entry.data.get(CONF_HOST), CONF_USE_MFL: uses_mfl(entry.data)},
            ),
            errors=errors,
            description_placeholders={
                # identity_unproven links the issue tracker.
                "issues_url": ISSUES_URL,
                **_ERROR_LINKS,
                "model": "unknown",
                "port": "unknown",
                **self._error_placeholders,
            },
        )


def _host_keyed(entry: config_entries.ConfigEntry) -> bool:
    """True for an entry registered against an address rather than an identity.

    `resolve_serial` falls back to the host for a board whose serialNum is a
    placeholder (issues #83/#189) and `resolve_device_key` falls back with
    it, so such an entry's stored serial is an address -- which a real
    serialNum never parses as. Asked of the stored serial rather than of the
    current host because the two stop agreeing the moment the entry moves:
    `_resolve_identity` never re-keys a board that reports no `di`, so the
    key keeps naming the address the entry was created at.
    """
    try:
        ipaddress.ip_address(entry.data.get(CONF_SERIAL) or "")
    except ValueError:
        return False
    return True


def _identity_matches(entry: config_entries.ConfigEntry, info: dict, host: str) -> bool:
    """Whether the appliance that just answered at `host` is the one this
    entry is for.

    The same question `coordinator._resolve_identity` answers on a poll,
    asked before the host is written rather than after: an address typed
    with one digit wrong would otherwise hand this entry's registry rows --
    its entity_ids, history and automations -- to whatever appliance lives
    there. Structured to match that function so the two can't drift: the
    registered key, else the serial corroborating a regenerated `di`, else
    an entry with no identity to defend.
    """
    stored_serial = entry.data.get(CONF_SERIAL)
    current_key = entry.data.get(CONF_DEVICE_KEY) or stored_serial or entry.data.get(CONF_HOST)
    probed_key = info["device_key"]
    # An address is not an identity and corroborates nothing -- the exclusion
    # _resolve_identity makes with `polled_serial != host`. Both sides of
    # these comparisons fall back to an address when the board reports no
    # identity at all, and two of those would otherwise agree by
    # construction rather than by being the same appliance.
    if probed_key != host and probed_key == current_key:
        return True
    if stored_serial is not None and info["serial"] == stored_serial and info["serial"] != host:
        return True
    # Nothing to defend: a host-keyed entry is registered against whatever
    # answers at its address -- what _resolve_identity does with it on every
    # poll -- so no check here can be meaningful, and demanding one would
    # strand exactly the boards that exception exists to rescue. It still
    # takes an answer as identity-less as the entry is.
    return stored_serial is None or (_host_keyed(entry) and probed_key == host)


def _host_is_configured(hass: HomeAssistant, host: str) -> bool:
    return any(
        entry.data.get(CONF_HOST) == host for entry in hass.config_entries.async_entries(DOMAIN)
    )


def _is_set_up(hass: HomeAssistant, scan: probing.HostProbe) -> bool:
    """Whether the appliance that answered the look already has an entry.

    Its plaintext device ID is compared with the entries' own, so one seen on
    a second network interface, or at an address no entry knows because none
    stored a MAC, is recognized. An appliance that says nothing in plaintext
    can't be, and is offered.
    """
    from .registry.identity import is_usable_device_id

    device_id = scan.plaintext.device_id if scan.plaintext else None
    if device_id is None or not is_usable_device_id(device_id):
        return False
    device_id = device_id.strip().lower()
    return any(
        device_id in (entry.data.get(CONF_OCF_DEVICE_ID), entry.data.get(CONF_DEVICE_KEY))
        for entry in hass.config_entries.async_entries(DOMAIN)
    )


async def _retry_sighting(hass: HomeAssistant, sighting: DhcpServiceInfo, mac: str) -> None:
    """Look at a sighted address every so often until it answers or time is up,
    then send the sighting through the flow again."""
    pending: dict[str, asyncio.Task] = hass.data.setdefault(_DHCP_PENDING, {})
    try:
        deadline = time.monotonic() + _DHCP_RETRY_FOR_S
        while time.monotonic() < deadline:
            await asyncio.sleep(_DHCP_RETRY_EVERY_S)
            if _host_is_configured(hass, sighting.ip):
                return
            if probing.answered(await hass.async_add_executor_job(probing.look, sighting.ip)):
                break
        else:
            _LOGGER.debug("DHCP sighting of %s at %s never answered; giving up", mac, sighting.ip)
            return
    finally:
        pending.pop(mac, None)
    await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=sighting
    )


def _is_entrys_appliance(entry: config_entries.ConfigEntry, info: dict, host: str) -> bool:
    """_identity_matches, and for a PSK entry the authenticated di too: it is
    that entry's only binding, so it has to match outright (#435)."""
    return _identity_matches(entry, info, host) and (
        authentication_carrier(entry.data) != AUTH_PSK
        or check_device_binding(entry.data.get(CONF_OCF_DEVICE_ID), info["ocf_device_id"])
        is DeviceBinding.MATCHED
    )


def _followed_title(entry: config_entries.ConfigEntry, host: str) -> str:
    """The entry title with the address it names brought up to date.

    Titles are minted as "<device> (<host>)" but are also where a rename
    lands, so only a title still ending in the old address is rewritten --
    anything else the user has made their own and keeps.
    """
    suffix = f" ({entry.data.get(CONF_HOST)})"
    if not entry.title.endswith(suffix):
        return entry.title
    return f"{entry.title[: -len(suffix)]} ({host})"


# The subdevices form field; saved inverted, as CONF_DISABLED_SUBDEVICES.
_ENABLED_SUBDEVICES = "enabled_subdevices"

# The power correction field that acts once instead of being saved.
_RESTART_POWER_CALIBRATION = "restart_power_calibration"


def _subdevice_order(key: str) -> tuple[bool, int, str]:
    """Indexed slots in numeric order ('2' before '10'), then the rest."""
    return (not key.isdigit(), int(key) if key.isdigit() else 0, key)


class LocalThingsOptionsFlow(config_entries.OptionsFlow):
    """Per-device options: the remote-control-off write-block override
    (issue #54) plus a debug panel for writing an arbitrary body to an
    arbitrary resource href, so a user can pin down device-specific write
    behavior without waiting on a new release.

    The remote-control override exists because not every model actually
    enforces the block most devices do, so a user who's confirmed their
    device accepts writes anyway can turn it off for just that device. The
    debug panel goes further, bypassing that block (and every write_fn/
    validate_fn) entirely.
    """

    def __init__(self) -> None:
        self._debug_href: str = ""
        self._debug_result: tuple[int, dict] | None = None
        # Guided download-cycle setup. `_cloud_task` is created once per
        # round and reused across re-entries (Home Assistant re-enters a
        # progress step while its spinner is up).
        self._cloud_task: asyncio.Task[str | None] | None = None
        self._cloud_slot: str | None = None
        self._cloud_baseline: str | None = None

    def _coordinator(self):
        return self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        menu = ["settings", "forget_learned_modes", "debug_write"]
        # Only offered on an appliance that actually advertises downloaded
        # programs (issue #342) -- every other device would get a menu entry
        # leading to an empty screen.
        coord = self._coordinator()
        if coord is not None and cloudcourse.supports_cloud_courses(
            coord.cloud_course_rep(), cycle_options(coord.canonical_resources(MAIN))
        ):
            menu.insert(1, "cloud_courses")
        if coord is not None and (
            coord.subdevices or self.config_entry.options.get(CONF_DISABLED_SUBDEVICES)
        ):
            menu.insert(1, "subdevices")
        if (coord is not None and coord.device_type_name == "tv") or (
            self.config_entry.data.get(CONF_DEVICE_TYPE) == "tv"
        ):
            menu.insert(1, "camera_casting")
            if coord is not None and coord.av.can_show_popup():
                menu.insert(1, "simple_popups")
        family = (coord.device_type_name if coord is not None else None) or (
            self.config_entry.data.get(CONF_DEVICE_TYPE)
        )
        if coord is not None and coord.has_freezer_door_pair:
            menu.insert(1, "freezer_door")
        if coord is not None and coord.can_correct_power:
            menu.insert(1, "power_correction")
        if registry_for(family).pushed_hrefs:
            menu.insert(1, "push_input_changes")
        if family in WAKE_FAMILIES:
            menu.insert(1, "wake_mac")
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_freezer_door(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """CONF_FREEZER_DOOR_XOR: see its comment."""
        coord = self._coordinator()
        if coord is None:
            return self.async_abort(reason="not_loaded")
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        return self.async_show_form(
            step_id="freezer_door",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_FREEZER_DOOR_XOR,
                        default=coord.freezer_door_diagnostics()["decoding"],
                    ): bool,
                }
            ),
        )

    async def async_step_power_correction(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """CONF_POWER_CORRECTION: see its comment."""
        coord = self._coordinator()
        if coord is None:
            return self.async_abort(reason="not_loaded")
        if user_input is not None:
            options = dict(user_input)
            if options.pop(_RESTART_POWER_CALIBRATION, False):
                await coord.async_restart_power_calibration()
            return self.async_create_entry(data={**self.config_entry.options, **options})
        current = coord.power_correction_diagnostics()
        factor = current["factor"]
        return self.async_show_form(
            step_id="power_correction",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_POWER_CORRECTION, default=current["enabled"]): bool,
                    vol.Required(_RESTART_POWER_CALIBRATION, default=False): bool,
                }
            ),
            description_placeholders={"factor": f"{factor:.1f}" if factor is not None else "-"},
        )

    async def async_step_push_input_changes(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """CONF_PUSH_INPUT_CHANGES: see its comment, and docs/samsung-tv.md."""
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        return self.async_show_form(
            step_id="push_input_changes",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_PUSH_INPUT_CHANGES,
                        default=self.config_entry.options.get(
                            CONF_PUSH_INPUT_CHANGES, DEFAULT_PUSH_INPUT_CHANGES
                        ),
                    ): bool,
                }
            ),
        )

    async def async_step_wake_mac(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """CONF_WAKE_MAC: see its comment. Left empty goes back to automatic."""
        from .registry.identity import normalized_mac

        options = dict(self.config_entry.options)
        entered = options.get(CONF_WAKE_MAC, "")
        errors: dict[str, str] = {}
        if user_input is not None:
            entered = user_input.get(CONF_WAKE_MAC, "").strip()
            options.pop(CONF_WAKE_MAC, None)
            if not entered:
                return self.async_create_entry(data=options)
            if (mac := normalized_mac(entered)) is not None:
                return self.async_create_entry(data={**options, CONF_WAKE_MAC: mac})
            errors = {CONF_WAKE_MAC: "invalid_mac"}
        return self.async_show_form(
            step_id="wake_mac",
            data_schema=vol.Schema(
                {vol.Optional(CONF_WAKE_MAC, description={"suggested_value": entered}): str}
            ),
            errors=errors,
        )

    async def async_step_camera_casting(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """CONF_CAMERA_CASTING: see its comment, and docs/samsung-tv.md."""
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        return self.async_show_form(
            step_id="camera_casting",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_CAMERA_CASTING,
                        default=self.config_entry.options.get(
                            CONF_CAMERA_CASTING, DEFAULT_CAMERA_CASTING
                        ),
                    ): bool,
                }
            ),
        )

    async def async_step_simple_popups(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """CONF_SIMPLE_POPUPS: see its comment."""
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})
        return self.async_show_form(
            step_id="simple_popups",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SIMPLE_POPUPS,
                        default=self.config_entry.options.get(
                            CONF_SIMPLE_POPUPS, DEFAULT_SIMPLE_POPUPS
                        ),
                    ): bool,
                }
            ),
        )

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={**self.config_entry.options, **user_input})

        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_BYPASS_REMOTE_CONTROL,
                        default=self.config_entry.options.get(CONF_BYPASS_REMOTE_CONTROL, False),
                    ): bool,
                    vol.Required(
                        CONF_FINISH_TIME_HYSTERESIS_MINUTES,
                        default=self.config_entry.options.get(
                            CONF_FINISH_TIME_HYSTERESIS_MINUTES,
                            DEFAULT_FINISH_TIME_HYSTERESIS_MINUTES,
                        ),
                    ): _HYSTERESIS_MINUTES,
                    vol.Required(
                        CONF_LEARN_MODES,
                        default=self.config_entry.options.get(
                            CONF_LEARN_MODES, DEFAULT_LEARN_MODES
                        ),
                    ): bool,
                    vol.Required(
                        CONF_CLOUD_COURSES_ENABLED,
                        default=self.config_entry.options.get(
                            CONF_CLOUD_COURSES_ENABLED, DEFAULT_CLOUD_COURSES_ENABLED
                        ),
                    ): bool,
                    vol.Required(
                        CONF_PORT_SEARCH,
                        default=self.config_entry.options.get(
                            CONF_PORT_SEARCH, DEFAULT_PORT_SEARCH
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[PORT_SEARCH_AUTO, PORT_SEARCH_SLOW, PORT_SEARCH_OFF],
                            translation_key=CONF_PORT_SEARCH,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    async def async_step_subdevices(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose which discovered subdevices to keep (#670, #681).

        Some slots pass the liveness gate without being hardware, and only
        the owner can tell. A subdevice switched off here loses its device
        at once; the options listener then reloads without it.
        """
        coord = self._coordinator()
        if coord is None:
            return self.async_abort(reason="not_loaded")
        saved: dict[str, str] = dict(self.config_entry.options.get(CONF_DISABLED_SUBDEVICES) or {})
        labels: dict[str, str] = {}
        for sub in [*coord.subdevices, *coord.disabled_subdevices]:
            device = find_entry_device(
                self.hass, self.config_entry.entry_id, {coord.subdevice_identifier(sub.key)}
            )
            labels[sub.key] = (device.name_by_user or device.name or "") if device else ""
        # A disabled slot that didn't answer this time is still offered.
        for key, name in saved.items():
            labels[key] = labels.get(key) or name
        keys = sorted(labels, key=_subdevice_order)

        if user_input is not None:
            kept = set(user_input.get(_ENABLED_SUBDEVICES) or ())
            disabled = {key: labels[key] or saved.get(key, "") for key in keys if key not in kept}
            for key in disabled.keys() - saved.keys():
                device = find_entry_device(
                    self.hass, self.config_entry.entry_id, {coord.subdevice_identifier(key)}
                )
                if device is not None:
                    # Home Assistant plans to drop remove_config_entry_id (#989).
                    dr.async_get(self.hass).async_remove_device(device.id)
            return self.async_create_entry(
                data={**self.config_entry.options, CONF_DISABLED_SUBDEVICES: disabled}
            )

        return self.async_show_form(
            step_id="subdevices",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        _ENABLED_SUBDEVICES,
                        default=[key for key in keys if key not in saved],
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=key, label=labels[key] or key)
                                for key in keys
                            ],
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    async def async_step_forget_learned_modes(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm-and-clear for the learned-mode store (issue #327).

        The point of learning is that it's permanent, so a code learned
        from a one-off firmware hiccup would otherwise sit in an option
        list forever. An empty schema renders as a plain confirmation
        form; the description lists what's about to be forgotten.
        """
        coord = self._coordinator()
        # learned.py owns the entry key and the persisted shape, so this
        # step never parses or writes it itself -- including on an unloaded
        # entry, where a malformed record would otherwise abort the one
        # screen that can clear it.
        learned = (
            coord.learned_snapshot() if coord is not None else learned_stored(self.config_entry)
        )
        codes = sorted({code for codes in learned.values() for code in codes})

        if user_input is not None:
            if coord is not None:
                coord.forget_learned_modes()
            else:
                learned_persist(self.hass, self.config_entry, {})
            return self.async_create_entry(data=dict(self.config_entry.options))

        return self.async_show_form(
            step_id="forget_learned_modes",
            data_schema=vol.Schema({}),
            description_placeholders={"codes": ", ".join(codes) if codes else "(none)"},
        )

    async def async_step_cloud_courses(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Entry point for download-cycle setup (issue #342).

        Guided setup is offered first because it is the only version of this
        that a first-time user can complete confidently: it asks about a
        program in the moment they select it, rather than about a list of hex
        ids some time later. The bulk form stays for renaming afterwards,
        which guided setup is bad at.

        Setup still works with cloud_courses_enabled off (see
        CONF_CLOUD_COURSES_ENABLED's own comment for why) -- someone who
        wants to name one cycle without turning the feature fully on for
        everything else still can (issue #364). The catalog's own
        description covers that state directly rather than through a
        description_placeholder built here: a placeholder is a literal
        substitution HA never runs back through translation, so an
        English sentence assembled in Python would show untranslated text
        in every other locale -- unlike the SmartThings screen names
        quoted elsewhere in this catalog, which stay English everywhere
        because that's a third-party app's own label, not one of ours.
        """
        return self.async_show_menu(
            step_id="cloud_courses",
            menu_options=["cloud_guided", "cloud_manual"],
        )

    @callback
    def async_remove(self) -> None:
        """Stop probing when the flow goes away.

        Closing the dialog is the documented way to leave guided setup, so it
        has to actually stop: an abandoned round would otherwise go on
        live-reading /course/vs/0 every few seconds until its timeout, taking
        the session lock each time, for a user who has walked away.
        """
        if self._cloud_task is not None and not self._cloud_task.done():
            self._cloud_task.cancel()
        self._cloud_task = None

    async def async_step_cloud_guided(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start (or restart) a guided discovery round."""
        coord = self._coordinator()
        if coord is None:
            return self.async_abort(reason="not_loaded")
        self._cloud_task = None
        self._cloud_slot = None
        # Baseline: whatever is loaded right now. The round completes when
        # the appliance moves off it, so the program the user has *already*
        # selected can't immediately re-trigger and loop the flow.
        self._cloud_baseline = coord.cloud_courses.loaded_key(coord.cloud_course_rep())
        return await self.async_step_cloud_wait()

    async def async_step_cloud_wait(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Wait for the user to select a different downloaded program.

        The task is created once and reused across re-entries -- Home
        Assistant polls this step while the spinner is up, and building a
        fresh task each time would restart the wait forever.
        """
        coord = self._coordinator()
        if coord is None:
            return self.async_abort(reason="not_loaded")

        if self._cloud_task is None:
            self._cloud_task = self.hass.async_create_task(
                self._await_cloud_selection(coord), eager_start=False
            )
        if not self._cloud_task.done():
            return self.async_show_progress(
                step_id="cloud_wait",
                progress_action="cloud_wait",
                progress_task=self._cloud_task,
                description_placeholders=self._cloud_progress_placeholders(coord),
            )

        self._cloud_slot = self._cloud_task.result()
        self._cloud_task = None
        if self._cloud_slot is None:
            return self.async_show_progress_done(next_step_id="cloud_timeout")
        return self.async_show_progress_done(next_step_id="cloud_name")

    async def _await_cloud_selection(self, coord) -> str | None:
        """Poll until the loaded program changes; None on timeout."""
        deadline = time.monotonic() + _CLOUD_WAIT_TIMEOUT_S
        while time.monotonic() < deadline:
            slot = await coord.async_probe_cloud_courses()
            # Only a slot the store actually recorded: naming one with no
            # payload to replay would silently discard the name.
            if (
                slot is not None
                and slot != self._cloud_baseline
                and coord.cloud_courses.snapshot()["slots"].get(slot)
            ):
                return slot
            await asyncio.sleep(_CLOUD_PROBE_INTERVAL_S)
        return None

    def _cloud_progress_placeholders(self, coord) -> dict[str, str]:
        """Counts plus the names assigned so far.

        Listing them is what makes a nine-program walk followable -- it is
        the only orientation available, since the programs still to do are
        unnamed by definition. Shown while naming too, where it doubles as
        duplicate avoidance: the form rejects a repeated name, so seeing the
        others first beats being bounced.

        In the appliance's own advertised order, which is at least a stable
        order, without numbering them -- whether that order matches the dial
        is plausible but unverified, and implying it would be worse than
        saying nothing.
        """
        rep = coord.cloud_course_rep()
        courses = cycle_options(coord.canonical_resources(MAIN))
        record = coord.cloud_courses.snapshot()
        slots = cloudcourse.known_slots(rep, courses, record)
        names = [n for s in slots if (n := (record["slots"].get(s) or {}).get("name"))]
        return {
            "named": str(len(names)),
            "total": str(len(slots)),
            "named_list": ", ".join(names) if names else "none yet",
        }

    async def async_step_cloud_name(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Name the program the user just selected.

        Persists immediately rather than batching to the end of the flow, so
        closing the dialog at any point is a clean "save and exit" -- there is
        no pending work to lose, and reopening resumes from the store.
        """
        coord = self._coordinator()
        if coord is None or self._cloud_slot is None:
            return self.async_abort(reason="not_loaded")
        slot = self._cloud_slot
        existing = (coord.cloud_courses.snapshot()["slots"].get(slot) or {}).get("name", "")

        if user_input is not None:
            # Rebuilt into the shared validator's shape. `download_course`
            # is forwarded only when this form actually carried it, so its
            # absence still means "not asked about" rather than "clear it".
            payload: dict[str, Any] = {f"name_{slot}": str(user_input.get("name", "")).strip()}
            if "download_course" in user_input:
                payload["download_course"] = user_input["download_course"]
            errors = self._apply_cloud_course_names(coord, [slot], payload)
            if errors:
                return self._cloud_name_form(coord, slot, existing, errors=errors)
            # Straight back to waiting: the appliance is still sitting on this
            # program, and the next round baselines on it, so there is nothing
            # to click through.
            self._cloud_baseline = slot
            return await self.async_step_cloud_wait()

        return self._cloud_name_form(coord, slot, existing)

    def _cloud_name_form(
        self, coord, slot: str, existing: str, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """One text field, with the copy switched on whether this program is
        already set up. Re-selecting one is not an error -- it is how someone
        checks their work -- so it gets an edit form rather than a rejection,
        and the counter deliberately does not move.

        The Download course joins the form the first time round, and only
        until it is confirmed. Guided setup would otherwise finish having
        collected names but no course, and a program needs both before it can
        be offered -- so the whole walk would produce nothing selectable. It
        is asked here rather than up front because this is the first moment
        there is evidence to prefill: the user has just loaded a program, so
        the course showing alongside it is the Download one.
        """
        placeholders = self._cloud_progress_placeholders(coord)
        placeholders["slot"] = slot
        placeholders["remaining"] = (
            coord.resource("/operational/state/vs/0").get("x.com.samsung.da.remainingTime") or "--"
        )
        fields: dict[Any, Any] = {vol.Optional("name", default=existing): _TEXT}
        if not coord.cloud_courses.snapshot()["download_course"]:
            fields[
                vol.Optional("download_course", description={"suggested_value": self._cloud_course})
            ] = self._cloud_course_selector(coord)
        return self.async_show_form(
            step_id="cloud_name",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            description_placeholders=placeholders,
            last_step=False,
        )

    @property
    def _cloud_course(self) -> str | None:
        """The best observed candidate, narrowed to what the selector offers.

        Unfiltered, a candidate the appliance's own course list no longer
        contains would prefill a dropdown that rejects it, and the form would
        fail validation on a value the user never chose.
        """
        coord = self._coordinator()
        if coord is None:
            return None
        available = cycle_options(coord.canonical_resources(MAIN))
        return next((c for c in coord.cloud_courses.download_candidates() if c in available), None)

    def _cloud_course_selector(self, coord):
        """The appliance's own course codes, observed candidates first.

        custom_value stays off deliberately: whatever lands here becomes the
        Course_ token of a real write, and a typed-in code the appliance
        doesn't offer would start something nobody chose.
        """
        available = cycle_options(coord.canonical_resources(MAIN))
        candidates = [c for c in coord.cloud_courses.download_candidates() if c in available]
        ordered = candidates + [c for c in available if c not in candidates]
        return SelectSelector(
            SelectSelectorConfig(
                options=ordered,
                custom_value=False,
                mode=SelectSelectorMode.DROPDOWN,
            )
        )

    async def async_step_cloud_timeout(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Nothing was selected in time. Offer another round rather than
        dropping the user out of the flow -- and an explicit finish, for
        anyone who doesn't think to close the dialog."""
        coord = self._coordinator()
        if coord is None:
            return self.async_abort(reason="not_loaded")
        return self.async_show_menu(
            step_id="cloud_timeout",
            menu_options=["cloud_guided", "cloud_finish"],
            description_placeholders=self._cloud_progress_placeholders(coord),
        )

    async def async_step_cloud_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_create_entry(data=dict(self.config_entry.options))

    async def async_step_cloud_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Name the cloud "Download" programs this appliance has (issue #342).

        The device advertises how many downloaded programs it holds but never
        what any of them is called, and only ever exposes the replay payload
        for the one currently loaded. So this screen can only offer the ones
        already seen loaded, and asks the user for the names -- the appliance
        has no name to give and inventing one is not an option (the same rule
        that governs unrecognized local course codes).

        Also confirms which course code means Download. It is auto-detected
        by observation, but never used for a write until confirmed here: the
        options array replaces tokens by prefix and never evicts them, so a
        stale program token can be reported alongside an unrelated course and
        make an ordinary wash cycle look like the Download one. Writing the
        wrong code would start the wrong cycle.
        """
        coord = self._coordinator()
        if coord is None:
            return self.async_abort(reason="not_loaded")

        store = coord.cloud_courses
        rep = coord.cloud_course_rep()
        record = store.snapshot()
        slots = record["slots"]
        courses = cycle_options(coord.canonical_resources(MAIN))
        advertised = cloudcourse.cloud_slots(rep, courses)
        # Learned slots in the appliance's own order, then any it doesn't list
        # (issue #780) or no longer lists, so a name isn't stranded.
        known = [s for s in cloudcourse.known_slots(rep, courses, record) if s in slots]

        if user_input is not None:
            errors = self._apply_cloud_course_names(coord, known, user_input)
            if not errors:
                return self.async_create_entry(data=dict(self.config_entry.options))
            return self._cloud_courses_form(coord, known, advertised, errors=errors)

        return self._cloud_courses_form(coord, known, advertised)

    def _apply_cloud_course_names(self, coord, known, user_input) -> dict[str, str]:
        """Validate and store the submitted names + Download course code.

        The select maps a chosen label back to a raw value by matching display
        text, so two options sharing a label resolve to whichever comes first.
        Two sources of collision are checkable here and both are rejected:
        the user's own names against each other, and against the appliance's
        personal-course labels, which the device reports verbatim and the
        select renders as-is.

        A collision with a *translated* local course name is deliberately not
        checked. The catalog this process can read is English (catalog.py),
        while what the user actually sees is localized in the frontend -- so
        checking it would reject "Cotton" for a German user whose dropdown
        says "Baumwolle", and still miss the real collision when they type
        "Baumwolle". Wrong in both directions outside one locale, against an
        outcome the option ordering already makes deterministic (local
        courses come first, so a shared label resolves to the real cycle).
        """
        names = {slot: str(user_input.get(f"name_{slot}", "")).strip() for slot in known}
        stored_slots = coord.cloud_courses.snapshot()["slots"]
        taken = {name.casefold() for name in self._device_course_names(coord)}
        # Programs this form isn't editing. The bulk form edits every slot at
        # once so this adds nothing there, but guided setup submits one at a
        # time -- without it, naming two programs the same was accepted, and
        # the select resolves a shared label to whichever option comes first,
        # so picking the second would run the first one's payload.
        taken |= {
            record["name"].casefold()
            for slot, record in stored_slots.items()
            if record["name"] and slot not in known
        }
        for name in names.values():
            if not name:
                continue
            if name.casefold() in taken:
                return {"base": "cloud_course_name_duplicate"}
            taken.add(name.casefold())

        # Absent means "this form didn't ask" -- the guided name form drops
        # the field once the course is confirmed -- which must leave the
        # stored value alone rather than clearing it. A program is only
        # offerable when both a name and the course are set, so clearing it
        # here would make naming things remove them from the cycle list.
        if "download_course" not in user_input:
            coord.apply_cloud_courses(names)
            return {}

        # Belt and braces over the selector's own custom_value=False: this
        # value becomes the Course_ token of a real write, so it is checked
        # against the appliance's own course list here too, where the store
        # is actually updated.
        course = user_input.get("download_course") or None
        if course is not None and course not in cycle_options(coord.canonical_resources(MAIN)):
            return {"base": "cloud_course_unknown_course"}

        coord.apply_cloud_courses(names, course)
        return {}

    def _device_course_names(self, coord) -> set[str]:
        """Course names this appliance reports itself.

        Only the personal-course labels: the device sends these as text and
        the select renders them unchanged, so they are the same string in
        every locale and can be compared against safely. See the caller for
        why translated course names are not included.
        """
        resources = coord.canonical_resources(MAIN)
        personal = personal_course_labels(resources)
        return {name for code in cycle_options(resources) if (name := personal.get(code.upper()))}

    def _cloud_courses_form(
        self, coord, known, advertised, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        store = coord.cloud_courses
        record = store.snapshot()
        slots = record["slots"]

        fields: dict[Any, Any] = {}
        for slot in known:
            fields[vol.Optional(f"name_{slot}", default=slots.get(slot, {}).get("name", ""))] = (
                _TEXT
            )

        suggested = record["download_course"] or self._cloud_course
        fields[vol.Optional("download_course", description={"suggested_value": suggested})] = (
            self._cloud_course_selector(coord)
        )

        pending = [s for s in advertised if s not in slots]
        return self.async_show_form(
            step_id="cloud_manual",
            data_schema=vol.Schema(fields),
            errors=errors or {},
            description_placeholders={
                "found": str(len(known)),
                "total": str(len(known) + len(pending)),
                "pending": ", ".join(pending) if pending else "(none)",
            },
        )

    async def async_step_debug_write(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        coord = self._coordinator()
        if coord is None:
            return self.async_abort(reason="not_loaded")

        if user_input is not None:
            self._debug_href = user_input["href"]
            return await self.async_step_debug_edit()

        hrefs = sorted(coord.last_resources.keys())
        return self.async_show_form(
            step_id="debug_write",
            data_schema=vol.Schema(
                {
                    vol.Required("href"): SelectSelector(
                        SelectSelectorConfig(
                            options=hrefs,
                            custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    def _show_debug_edit_form(
        self,
        href: str,
        current: dict,
        errors: dict[str, str],
        payload,
    ) -> ConfigFlowResult:
        return self.async_show_form(
            step_id="debug_edit",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "payload",
                        default=(payload if payload is not None else {}),
                    ): ObjectSelector(),
                }
            ),
            errors=errors,
            description_placeholders={
                "href": href,
                "current_value": (
                    json.dumps(current, indent=2, ensure_ascii=False) if current else "{}"
                ),
            },
        )

    async def async_step_debug_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        coord = self._coordinator()
        if coord is None:
            return self.async_abort(reason="not_loaded")

        href = self._debug_href
        current = coord.resource(href)

        if user_input is not None:
            payload = user_input.get("payload") or {}
            if not isinstance(payload, dict) or not payload:
                return self._show_debug_edit_form(
                    href, current, {"payload": "empty_payload"}, payload
                )
            # Goes through the write_resource service (issue #300), not
            # coord.async_raw_write directly, so there is exactly one code
            # path that performs a raw write. MAIN's own device -- the
            # panel's href dropdown already lists actual hrefs off
            # coord.last_resources, and MAIN.to_actual is identity, so
            # this preserves the panel's existing behavior byte for byte.
            dev = find_entry_device(
                self.hass,
                self.config_entry.entry_id,
                device_info_get(coord.device_info, "identifiers"),
            )
            if dev is None:
                return self.async_abort(reason="not_loaded")
            try:
                response = await self.hass.services.async_call(
                    DOMAIN,
                    SERVICE_WRITE_RESOURCE,
                    {"writes": [{"href": href, "payload": payload}]},
                    target={"device_id": dev.id},
                    blocking=True,
                    return_response=True,
                )
                results = (response or {}).get("results")
                first = results[0] if isinstance(results, list) and results else None
                raw_code = first.get("raw_code") if isinstance(first, dict) else None
                after = first.get("after") if isinstance(first, dict) else None
                if not isinstance(raw_code, int) or not isinstance(after, dict):
                    raise RuntimeError("write_resource service returned an unexpected shape")
                code, new_rep = raw_code, after
            except Exception:
                _LOGGER.exception("debug raw write failed for %s", href)
                return self._show_debug_edit_form(href, current, {"base": "write_failed"}, payload)
            self._debug_result = (code, new_rep)
            return await self.async_step_debug_result()

        return self._show_debug_edit_form(href, current, {}, None)

    async def async_step_debug_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        code, new_rep = self._debug_result or (0, {})
        return self.async_show_menu(
            step_id="debug_result",
            menu_options=["debug_write", "finish"],
            description_placeholders={
                "code": f"{code >> 5}.{code & 0x1F:02d} ({code:#04x})",
                "new_value": (
                    json.dumps(new_rep, indent=2, ensure_ascii=False) if new_rep else "{}"
                ),
            },
        )

    async def async_step_finish(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        # Close the flow without altering saved options.
        return self.async_create_entry(data=dict(self.config_entry.options))
