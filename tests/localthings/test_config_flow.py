"""Tests for the localthings config flow."""

from __future__ import annotations

from collections.abc import Iterable
from typing import ClassVar, cast
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings.const import (
    CONF_BYPASS_REMOTE_CONTROL,
    CONF_CA_CERT_PEM,
    CONF_CA_KEY_PEM,
    CONF_CLOUD_COURSES_ENABLED,
    CONF_DEVICE_KEY,
    CONF_HOST,
    CONF_LEAF_CERT_PEM,
    CONF_LEARN_MODES,
    CONF_LEARNED_MODES,
    CONF_PORT,
    CONF_SERIAL,
    DOMAIN,
)
from custom_components.localthings.probing import CredentialHint

from .conftest import (
    ENTRY_DATA,
    MOCK_CA_CERT_PEM,
    MOCK_CA_KEY_PEM,
    MOCK_DEVICE_KEY,
    MOCK_HOST,
    MOCK_LEAF_CERT_PEM,
    MOCK_MODEL,
    MOCK_PORT,
    MOCK_SERIAL,
    _probe_result,
)
from .test_probing import _FakeLiveness, _FakeProbeSet


async def test_form_first_device(hass: HomeAssistant) -> None:
    """First device: the form asks only for the host now. The self-signed
    default needs no credentials, so the CA cert/key fields are gone from the
    initial step -- they resurface only if the device rejects the leaf."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user"
    data_schema = result["data_schema"]
    assert data_schema is not None
    assert CONF_HOST in data_schema.schema
    assert CONF_CA_CERT_PEM not in data_schema.schema
    assert CONF_CA_KEY_PEM not in data_schema.schema


async def test_form_second_device_reuses_creds(hass: HomeAssistant) -> None:
    """Second device: form only asks for host; CA cert/key schema fields absent."""
    existing = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA)
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "user_reuse"
    data_schema = result["data_schema"]
    assert data_schema is not None
    assert CONF_CA_CERT_PEM not in data_schema.schema
    assert CONF_CA_KEY_PEM not in data_schema.schema


async def test_successful_setup(hass: HomeAssistant, mock_probe) -> None:
    """Happy path: a valid IP alone connects (self-signed), entry created with
    the discovered port and no CA credentials stored."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == MOCK_HOST
    assert result["data"][CONF_PORT] == MOCK_PORT
    # The default path pastes no CA, so the entry stores empty CA fields.
    assert result["data"][CONF_CA_CERT_PEM] == ""
    assert result["data"][CONF_CA_KEY_PEM] == ""


async def test_setup_normalizes_messy_pasted_pem(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """A PEM with a leading UTF-8 BOM, CRLF line endings, and a stray blank
    line -- the kind a Windows text editor's copy produces, as opposed to a
    `type` dump (issue #291) -- must still be accepted and stored in its
    normalized form, not rejected with an opaque InvalidHeader. The CA is now
    pasted in the AC14K_M fallback step, reached by a device that rejects the
    self-signed leaf."""
    _patch_clienthello(monkeypatch, {49154})
    FakeSession.reject_certs = {"SELFSIGNED"}

    messy_cert = "\ufeff" + MOCK_CA_CERT_PEM.replace("\n", "\r\n") + "\r\n\r\n"
    messy_key = "\ufeff" + MOCK_CA_KEY_PEM.replace("\n", "\r\n")

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )
    result = await _choose(hass, result, "fallback_ca")
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "fallback_ca"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_CA_CERT_PEM: messy_cert,
            CONF_CA_KEY_PEM: messy_key,
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CA_CERT_PEM] == MOCK_CA_CERT_PEM
    assert result["data"][CONF_CA_KEY_PEM] == MOCK_CA_KEY_PEM


def test_normalize_pem_strips_bom_crlf_and_blank_lines() -> None:
    """Unit-level check of the helper itself, isolated from the flow."""
    from custom_components.localthings.config_flow import _normalize_pem

    messy = "\ufeff-----BEGIN CERTIFICATE-----\r\nTEST-CA\r\n\r\n-----END CERTIFICATE-----\r\n"
    assert _normalize_pem(messy) == (
        "-----BEGIN CERTIFICATE-----\nTEST-CA\n-----END CERTIFICATE-----"
    )
    # A clean PEM (the `type`-dump case) passes through unchanged.
    clean = "-----BEGIN CERTIFICATE-----\nTEST-CA\n-----END CERTIFICATE-----"
    assert _normalize_pem(clean) == clean


WASHER_DEVICE0 = [
    {"rt": ["x.com.samsung.devcol"]},
    {
        "href": "/information/vs/0",
        "rep": {
            "x.com.samsung.da.modelNum": "DA_WM_TP1_21_COMMON|20375141|20010002001811424AA30217008A0000",  # noqa: E501
            "x.com.samsung.da.description": "DA_WM_TP1_21_COMMON_WW5000C/DC92-03495A_B048",
            "x.com.samsung.da.serialNum": "DISHWASHER-49153",
        },
    },
    {"href": "/otninformation/vs/0", "rep": {"otnStatus": "None"}},
]


class FakeSession:
    """Stand-in for the probe's transport, answering /device/0 for any path.

    Patched in as `config_flow.DtlsTransport` rather than as the library
    session underneath it: `instances` counts what the *probe* opened, and
    patching the transport's own import of the library would also catch the
    coordinator's session once the flow creates the entry.

    `reject_certs` models a device whose DTLS stack breaks the handshake off
    itself -- the library raises ConnectionError for that, as opposed to the
    TimeoutError it raises when nothing answers at all.
    """

    instances: ClassVar[list[FakeSession]] = []
    reject_certs: ClassVar[set[str]] = set()
    # smartthings-local >= 0.1.3 ("redacted typed failures") no longer puts
    # the alert in connect()'s exception text -- set True to model that, so
    # a test can check the diagnostic-handshake fallback (_resolve_alert)
    # instead of the legacy _alert_name text-parsing path.
    redact_rejection: ClassVar[bool] = False
    # Raised by successive connect() calls, oldest first, before any of the
    # behaviour above -- a queued timeout models one failed handshake.
    connect_errors: ClassVar[list[Exception]] = []

    def __init__(self, host, port, cert_pem=None, key_pem=None, local_port=None, **kwargs):
        self.host, self.port, self.cert_pem = host, port, cert_pem
        self.local_port = local_port
        FakeSession.instances.append(self)

    def connect(self):
        if FakeSession.connect_errors:
            raise FakeSession.connect_errors.pop(0)
        if self.cert_pem in FakeSession.reject_certs:
            if FakeSession.redact_rejection:
                from smartthings_local.errors import SessionError

                raise SessionError()
            raise ConnectionError(
                "DTLS handshake error: [('SSL routines', '', 'sslv3 alert bad certificate')]"
            )

    def read(self, path, timeout=15.0):
        return 0x45, WASHER_DEVICE0

    def close(self):
        pass


async def _choose(hass: HomeAssistant, result, option: str):
    """Pick `option` from the menu shown after the certificate is refused."""
    assert result["type"] == FlowResultType.MENU
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": option}
    )


def _probe_sessions() -> list:
    """Sessions the config flow's certificate probe opened.

    The coordinator builds its session through `session.create_entry_session`
    now, which resolves `DtlsCoapSession` off the library module at call
    time -- so patching that class catches the coordinator's sessions as
    well as the probe's. The probe passes `cert_pem`/`key_pem` directly
    while every session built from an entry arrives with an `auth`
    provider, which is what separates them here.
    """
    return [session for session in FakeSession.instances if session.cert_pem is not None]


@pytest.fixture
def fake_dtls(monkeypatch):
    """Wire the probe path up to FakeSession with no real network anywhere."""
    from custom_components.localthings import config_flow

    FakeSession.instances = []
    FakeSession.reject_certs = set()
    FakeSession.redact_rejection = False
    FakeSession.connect_errors = []
    monkeypatch.setattr(config_flow, "_source_port_bindable", lambda host, port: True)
    monkeypatch.setattr(config_flow, "_fetch_samsung_uuid", lambda: "test-uuid")
    monkeypatch.setattr(
        config_flow,
        "_mint_leaf_cert",
        lambda ca_cert, ca_key, uuid: ("FULLCHAIN", "LEAFKEY"),
    )
    # The no-credentials default mints a self-signed leaf; a deterministic
    # stand-in keeps its cert id stable so reject_certs can target it and
    # tests avoid a real RSA keygen.
    monkeypatch.setattr(
        config_flow,
        "_mint_self_signed",
        lambda uuid: ("SELFSIGNED", "SELFKEY"),
    )
    # The probe reaches the device through the transport seam now, so the
    # double stands in one level up from DtlsCoapSession.
    monkeypatch.setattr(config_flow, "DtlsTransport", FakeSession)
    monkeypatch.setattr(
        "custom_components.localthings.probing._discover_advertised_ports",
        lambda host: ((), None),
    )
    monkeypatch.setattr(
        "custom_components.localthings.probing._read_plaintext_identity",
        lambda host, port: None,
    )
    monkeypatch.setattr(
        "custom_components.localthings.probing._legacy_http_open", lambda host: False
    )
    monkeypatch.setattr(
        "custom_components.localthings.probing.read_credential_hint",
        lambda host, port=None: CredentialHint(),
    )
    return FakeSession


def _patch_clienthello(monkeypatch, live_ports):
    """Patch the library's DTLS probe so `live_ports` answer, each from itself."""
    calls: list[int] = []

    def _probe_ports(host, ports, *, preferred_port=None, **kwargs):
        calls.extend(ports)
        live = [p for p in ports if p in live_ports]
        if preferred_port in live:
            selected = preferred_port
        elif len(live) == 1:
            selected = live[0]
        else:
            selected = None
        return _FakeProbeSet(
            outcome="selected" if selected else ("ambiguous" if live else "unreachable"),
            selected_port=selected,
            results=tuple(
                _FakeLiveness(port=p, responder_port=p if p in live_ports else None) for p in ports
            ),
        )

    monkeypatch.setattr("smartthings_local.protocol.dtls_probe.probe_dtls_ports", _probe_ports)
    return calls


async def test_clienthello_probe_picks_the_confirmed_port(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """Issue #211: the stateless ClientHello probe identifies the real DTLS
    port, so exactly one port gets a full certificate handshake -- not every
    port the UDP sweep couldn't rule out, each costing 12s to time out."""
    from custom_components.localthings import probing

    probed = _patch_clienthello(monkeypatch, {49153})

    def _no_sweep(host, ports, timeout):
        raise AssertionError("UDP sweep must not run once a port is confirmed")

    monkeypatch.setattr(probing, "find_live_ports", _no_sweep)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PORT] == 49153
    # The whole range plus the multicast rescue port is probed (cheaply, in
    # parallel) but only the confirmed port is handed a handshake.
    assert set(probed) == {*probing.PROBE_PORT_RANGE, probing.MULTICAST_SECURE_PORT}
    assert [s.port for s in _probe_sessions()] == [49153]


async def test_probe_uses_discovered_low_port(hass: HomeAssistant, monkeypatch, fake_dtls) -> None:
    """A device that only answers on 49153 — outside the historical
    49154/49155 pair — is found by the liveness sweep and its port is stored
    on the config entry (issue #13).

    The sweep is the fallback now: it runs when the ClientHello probe confirms
    nothing, which covers both a path that eats our ClientHello and an install
    still on smartthings-local < 0.1.2.
    """
    from custom_components.localthings import probing

    _patch_clienthello(monkeypatch, set())
    monkeypatch.setattr(
        probing,
        "sweep_ports",
        lambda host, ports, timeout: (_sweep_result(live=[49153]), [49153]),
    )

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PORT] == 49153


async def test_probe_falls_back_when_library_lacks_the_clienthello_probe(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """An install whose smartthings-local predates 0.1.18 lacks both
    ocf_discovery (tier 1) and dtls_probe.probe_dtls_ports (tier 2) -- port
    detection degrades all the way to the UDP sweep rather than raising out
    of look() before tier 2's own already-guarded import is ever reached.

    `fake_dtls` patches _discover_advertised_ports/_read_plaintext_identity
    to trivial no-ops; those are overridden below to actually raise the way
    an unguarded lazy import on an old wheel does, so tier 1's guard in
    look() is the thing under test, not bypassed by it.
    """
    from custom_components.localthings import probing

    def _no_ocf_discovery(host):
        raise ImportError("No module named 'smartthings_local.protocol.ocf_discovery'")

    monkeypatch.setattr(probing, "_discover_advertised_ports", _no_ocf_discovery)

    def _missing(host, ports, *, preferred_port=None, **kwargs):
        raise ImportError("no module named dtls_probe")

    monkeypatch.setattr("smartthings_local.protocol.dtls_probe.probe_dtls_ports", _missing)
    monkeypatch.setattr(
        probing,
        "sweep_ports",
        lambda host, ports, timeout: (_sweep_result(live=[49154]), [49154]),
    )

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PORT] == 49154


async def test_entry_stores_resolved_identity(hass: HomeAssistant, monkeypatch, fake_dtls) -> None:
    """The probe's identity lands on the entry (issue #236), so the
    coordinator can key its device and entities before the first poll."""
    from custom_components.localthings import config_flow
    from custom_components.localthings.const import (
        CONF_DEVICE_TYPE,
        CONF_MANUFACTURER,
        CONF_MODEL,
        CONF_SERIAL,
    )

    _patch_clienthello(monkeypatch, {49154})

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SERIAL] == "DISHWASHER-49153"
    assert result["data"][CONF_MODEL] == "DA_WM_TP1_21_COMMON"
    assert result["data"][CONF_MANUFACTURER] == "Samsung"
    assert result["data"][CONF_DEVICE_TYPE] == "washer"
    assert result["title"] == f"Samsung Washer ({MOCK_HOST})"
    assert result["result"].version == config_flow.LocalThingsConfigFlow.VERSION


async def test_second_device_reuses_the_existing_leaf(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """Adding a second appliance skips the Samsung-cloud round trip: every
    device accepts the same leaf, and the existing entry already has one
    (issue #211). That makes the add independent of cloud reachability, not
    just faster."""
    from custom_components.localthings import config_flow

    existing = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id="localthings_other")
    existing.add_to_hass(hass)
    _patch_clienthello(monkeypatch, {49154})

    def _no_cloud():
        raise AssertionError("must not contact Samsung's cloud when a leaf is available")

    monkeypatch.setattr(config_flow, "_fetch_samsung_uuid", _no_cloud)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LEAF_CERT_PEM] == MOCK_LEAF_CERT_PEM
    assert _probe_sessions()[0].cert_pem == MOCK_LEAF_CERT_PEM


async def test_reuse_prefers_an_entry_that_has_a_ca(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """A self-signed entry stores no CA. When one was added first and an
    AC14K_M entry second, adding a further device must reuse the stored CA
    rather than send the user back to the fallback step to re-paste it."""
    self_signed = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, CONF_CA_CERT_PEM: "", CONF_CA_KEY_PEM: ""},
        unique_id="localthings_selfsigned",
    )
    self_signed.add_to_hass(hass)
    with_ca = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id="localthings_withca")
    with_ca.add_to_hass(hass)
    _patch_clienthello(monkeypatch, {49154})

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    # The CA-bearing entry was chosen as the reuse source over the self-signed
    # one added first, so the stored CA is carried onto the new entry.
    assert result["data"][CONF_CA_CERT_PEM] == MOCK_CA_CERT_PEM


async def test_rejected_reused_leaf_is_reminted(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """The UUID behind the shared leaf does rotate. A confirmed-live device
    rejecting the reused one is unambiguous enough to mint a fresh cert and
    try again, so credential reuse stays self-correcting."""
    existing = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id="localthings_other")
    existing.add_to_hass(hass)
    _patch_clienthello(monkeypatch, {49154})
    FakeSession.reject_certs = {MOCK_LEAF_CERT_PEM}

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    # Freshly minted, and it's the fresh one that got stored.
    assert result["data"][CONF_LEAF_CERT_PEM] == "FULLCHAIN"
    assert [s.cert_pem for s in _probe_sessions()] == [MOCK_LEAF_CERT_PEM, "FULLCHAIN"]


async def test_rejected_reused_leaf_is_reminted_against_a_redacted_library(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """Same flow as test_rejected_reused_leaf_is_reminted, but against a
    connect() failure shaped like smartthings-local >= 0.1.3 -- a fixed,
    redacted exception with no alert text at all (see errors.py's
    "Classified errors"). The re-mint decision has to come from
    _resolve_alert's diagnostic-handshake fallback instead of _alert_name."""
    from custom_components.localthings import config_flow

    existing = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id="localthings_other")
    existing.add_to_hass(hass)
    _patch_clienthello(monkeypatch, {49154})
    FakeSession.reject_certs = {MOCK_LEAF_CERT_PEM}
    FakeSession.redact_rejection = True

    class _DiagnosticResult:
        alert = (2, "bad_certificate")

    diagnosed: list[int] = []

    def _diagnostic_alert(host, port, cert_pem, key_pem, **kwargs):
        diagnosed.append(port)
        return _DiagnosticResult()

    monkeypatch.setattr(config_flow, "_diagnostic_alert", _diagnostic_alert)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LEAF_CERT_PEM] == "FULLCHAIN"
    assert [s.cert_pem for s in _probe_sessions()] == [MOCK_LEAF_CERT_PEM, "FULLCHAIN"]
    assert diagnosed == [49154]


def test_diagnostic_handshake_runs_once_not_once_per_failing_port(monkeypatch) -> None:
    """_diagnostic_alert commits association state on the device (see its
    own docstring) -- running it once per failing candidate instead of once
    overall would both add latency (each is its own bounded handshake) and
    multiply that pollution right before _probe_and_validate might retry a
    real handshake against these very same ports. Three candidates fail
    here; the diagnostic must run exactly once, against the confirmed-live
    port, not three times against every candidate in scan order."""
    from custom_components.localthings import config_flow

    FakeSession.instances = []
    FakeSession.reject_certs = {MOCK_LEAF_CERT_PEM}
    FakeSession.redact_rejection = True
    monkeypatch.setattr("smartthings_local.protocol.dtls_session.DtlsCoapSession", FakeSession)

    diagnosed: list[int] = []

    class _DiagnosticResult:
        alert = (2, "bad_certificate")

    def _diagnostic_alert(host, port, cert_pem, key_pem, **kwargs):
        diagnosed.append(port)
        return _DiagnosticResult()

    monkeypatch.setattr(config_flow, "_diagnostic_alert", _diagnostic_alert)

    scan = _scan(confirmed=[49153, 49154], candidates=[49153, 49154, 49155])
    with pytest.raises(config_flow.CertRejected):
        config_flow._handshake_and_read(MOCK_HOST, scan, MOCK_LEAF_CERT_PEM, "KEY")

    assert diagnosed == [49153]  # confirmed-live, and only once


async def test_unconfirmed_port_failure_is_not_reminted(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """A timeout means nothing answered, which a fresh certificate can't fix
    -- so the re-mint retry stays scoped to a device that proved it is there
    and broke the handshake off itself."""
    from custom_components.localthings import probing

    existing = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id="localthings_other")
    existing.add_to_hass(hass)
    _patch_clienthello(monkeypatch, set())
    monkeypatch.setattr(
        probing,
        "sweep_ports",
        lambda host, ports, timeout: (_sweep_result(live=[49154]), [49154]),
    )

    def _timeout(self):
        raise TimeoutError("DTLS handshake timeout")

    monkeypatch.setattr(FakeSession, "connect", _timeout)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    assert result["type"] == FlowResultType.FORM
    errors = result["errors"]
    assert errors is not None
    assert errors["base"] == "no_dtls_server"
    assert len(_probe_sessions()) == 1


# ---------------------------------------------------------------------------
# Failure classification: one "cannot connect" used to cover all of these
# ---------------------------------------------------------------------------


def _sweep_result(live=(), refused=(), unreachable=()):
    from custom_components.localthings.probing import SweepResult

    return SweepResult(list(live), list(refused), list(unreachable))


def _scan(confirmed=(), swept=None, candidates=(49154,)):
    from custom_components.localthings.probing import HostProbe

    return HostProbe(MOCK_HOST, list(candidates), list(confirmed), swept)


def _openssl_alert(name: str) -> ConnectionError:
    """How the library surfaces a fatal alert received from the appliance."""
    return ConnectionError(f"DTLS handshake error: [('SSL routines', '', '{name}')]")


def test_cert_alert_is_reported_as_a_certificate_problem() -> None:
    """The single most common real setup mistake -- CA credentials that
    aren't the AC14K_M CA the appliance trusts -- used to render as "check
    the IP address is reachable and the CA credentials are correct", which
    is half wrong and gives no way to tell which half."""
    from custom_components.localthings.config_flow import (
        CertRejected,
        _classify_handshake_failure,
    )

    for alert in ("tlsv1 alert unknown ca", "sslv3 alert bad certificate"):
        err = _classify_handshake_failure(
            MOCK_HOST, _scan(confirmed=[49154]), [(49154, _openssl_alert(alert))]
        )
        assert isinstance(err, CertRejected), alert
        assert err.error_key == "cert_rejected"


def test_classify_handshake_failure_uses_a_resolved_alert_over_exception_text() -> None:
    """_handshake_and_read passes its own resolved `alerts` mapping (built
    via _resolve_alert, which is what actually classifies a failure against
    smartthings-local >= 0.1.3's redacted exceptions) -- it must win even
    when the exception text itself says nothing."""
    from custom_components.localthings.config_flow import (
        CertRejected,
        _classify_handshake_failure,
    )

    err = _classify_handshake_failure(
        MOCK_HOST,
        _scan(confirmed=[49154]),
        [(49154, RuntimeError("session operation failed"))],
        {49154: "bad_certificate"},
    )
    assert isinstance(err, CertRejected)
    assert err.error_key == "cert_rejected"


def test_resolve_alert_prefers_exception_text_over_the_diagnostic_handshake() -> None:
    """A library still stamping the alert into its exception text (< 0.1.3)
    answers for free; the diagnostic handshake must not run at all then."""
    from custom_components.localthings.config_flow import _resolve_alert

    def _must_not_run(*args, **kwargs):
        raise AssertionError("must not run the diagnostic handshake")

    with patch("custom_components.localthings.config_flow._diagnostic_alert", _must_not_run):
        name = _resolve_alert(
            _openssl_alert("tlsv1 alert unknown ca"), MOCK_HOST, 49154, "CERT", "KEY"
        )
    assert name == "unknown_ca"


def test_resolve_alert_falls_back_to_the_diagnostic_handshake() -> None:
    """smartthings-local >= 0.1.3 redacts the exception text (see errors.py's
    "Classified errors"), so the only way left to learn *why* a handshake
    failed is the library's own classification of the raw alert record."""
    from smartthings_local.errors import SessionError

    from custom_components.localthings import config_flow

    class _Result:
        alert = (2, "bad_certificate")

    with patch.object(config_flow, "_diagnostic_alert", lambda *a, **k: _Result()):
        name = config_flow._resolve_alert(SessionError(), MOCK_HOST, 49154, "CERT", "KEY")
    assert name == "bad_certificate"


def test_resolve_alert_ignores_a_non_fatal_alert() -> None:
    """ProbeResult.alert is set for a *received* alert of either level, but
    only a fatal one (2) means the appliance actually broke off the
    handshake over it -- a warning-level alert (e.g. close_notify on an
    otherwise ordinary close) is not evidence of a rejection. The old
    exception-text path never had this ambiguity: OpenSSL's exception only
    ever rendered for a fatal alert, so nothing pre-0.1.3 could confuse the
    two -- the diagnostic-handshake fallback must not introduce the mix-up."""
    from smartthings_local.errors import SessionError

    from custom_components.localthings import config_flow

    class _Result:
        alert = (1, "close_notify")  # warning level, not fatal

    with patch.object(config_flow, "_diagnostic_alert", lambda *a, **k: _Result()):
        name = config_flow._resolve_alert(SessionError(), MOCK_HOST, 49154, "CERT", "KEY")
    assert name is None


def test_resolve_alert_logs_how_far_the_diagnostic_handshake_got(caplog) -> None:
    """A timeout carries no alert, so the diagnostic's record of which
    server messages arrived is the only sign of where the appliance stopped
    (#504). It has to reach the debug log even when there is nothing to
    classify."""
    from smartthings_local.errors import SessionTimeoutError

    from custom_components.localthings import config_flow

    class _Result:
        outcome = "live"
        handshake_msgs = ("HelloVerifyRequest", "ServerHello", "ServerHelloDone")
        alert = None

    caplog.set_level("DEBUG", logger="custom_components.localthings.config_flow")
    with patch.object(config_flow, "_diagnostic_alert", lambda *a, **k: _Result()):
        name = config_flow._resolve_alert(SessionTimeoutError(), MOCK_HOST, 49154, "CERT", "KEY")
    assert name is None
    assert "outcome=live" in caplog.text
    assert "ServerHelloDone" in caplog.text


def test_resolve_alert_logs_resends_by_count(caplog) -> None:
    """A re-issued HelloVerifyRequest shows as one name but two sends (#504)."""
    from collections import Counter

    from smartthings_local.errors import SessionTimeoutError

    from custom_components.localthings import config_flow

    class _Result:
        outcome = "live"
        handshake_msgs = ("HelloVerifyRequest",)
        alert = None

        def __init__(self) -> None:
            self.handshake_counts = Counter({"HelloVerifyRequest": 2})

    caplog.set_level("DEBUG", logger="custom_components.localthings.config_flow")
    with patch.object(config_flow, "_diagnostic_alert", lambda *a, **k: _Result()):
        config_flow._resolve_alert(SessionTimeoutError(), MOCK_HOST, 49154, "CERT", "KEY")
    assert "counts={'HelloVerifyRequest': 2}" in caplog.text


def test_a_bare_alert_after_a_timeout_is_not_the_reason() -> None:
    """#504: the real handshake timed out, then the diagnostic drew a fatal
    handshake_failure with nothing ahead of it. The appliance was refusing
    every new peer by then and never reached our certificate, so the
    failure stays a timeout rather than "refused the handshake"."""
    from smartthings_local.errors import SessionTimeoutError

    from custom_components.localthings import config_flow

    class _Result:
        outcome = "rejected"
        handshake_msgs = ()
        alert = (2, "handshake_failure")

    with patch.object(config_flow, "_diagnostic_alert", lambda *a, **k: _Result()):
        name = config_flow._resolve_alert(SessionTimeoutError(), MOCK_HOST, 49154, "CERT", "KEY")
    assert name is None


def test_a_bare_alert_after_a_refusal_still_counts() -> None:
    """Without the timeout, the same bare alert is the appliance's answer to
    this handshake -- a cipher refusal, say -- and keeps its label."""
    from smartthings_local.errors import SessionError

    from custom_components.localthings import config_flow

    class _Result:
        outcome = "rejected"
        handshake_msgs = ()
        alert = (2, "handshake_failure")

    with patch.object(config_flow, "_diagnostic_alert", lambda *a, **k: _Result()):
        name = config_flow._resolve_alert(SessionError(), MOCK_HOST, 49154, "CERT", "KEY")
    assert name == "handshake_failure"


def test_an_alert_after_the_appliances_own_flight_still_counts() -> None:
    """A certificate refusal comes after the appliance's own messages, so a
    timeout ahead of it doesn't hide it."""
    from smartthings_local.errors import SessionTimeoutError

    from custom_components.localthings import config_flow

    class _Result:
        outcome = "rejected"
        handshake_msgs = ("HelloVerifyRequest", "ServerHello", "CertificateRequest")
        alert = (2, "unknown_ca")

    with patch.object(config_flow, "_diagnostic_alert", lambda *a, **k: _Result()):
        name = config_flow._resolve_alert(SessionTimeoutError(), MOCK_HOST, 49154, "CERT", "KEY")
    assert name == "unknown_ca"


def test_resolve_alert_is_none_when_the_diagnostic_handshake_also_fails() -> None:
    """A best-effort extra probe: its own failure must not raise out of
    _resolve_alert, it just leaves the caller with no alert to report."""
    from smartthings_local.errors import SessionError, SessionTimeoutError

    from custom_components.localthings import config_flow

    def _boom(*args, **kwargs):
        raise SessionTimeoutError()

    with patch.object(config_flow, "_diagnostic_alert", _boom):
        name = config_flow._resolve_alert(SessionError(), MOCK_HOST, 49154, "CERT", "KEY")
    assert name is None


def test_non_cert_alert_is_kept_distinct_from_a_cert_problem() -> None:
    """A cipher or version mismatch is also a deliberate refusal, but no
    amount of fiddling with CA credentials will fix it."""
    from custom_components.localthings.config_flow import (
        HandshakeFailed,
        _classify_handshake_failure,
    )

    err = _classify_handshake_failure(
        MOCK_HOST,
        _scan(confirmed=[49154]),
        [(49154, _openssl_alert("tlsv1 alert protocol version"))],
    )
    assert isinstance(err, HandshakeFailed)
    assert err.error_key == "handshake_failed"


def test_confirmed_port_that_times_out_is_reported_as_a_stuck_session() -> None:
    """The ClientHello probe proved a DTLS server is right there, so this is
    not a connectivity or credentials problem -- it's the appliance still
    holding the association from the last attempt, which clears itself."""
    from custom_components.localthings.config_flow import (
        HandshakeTimeout,
        _classify_handshake_failure,
    )

    err = _classify_handshake_failure(
        MOCK_HOST, _scan(confirmed=[49154]), [(49154, TimeoutError("handshake timeout"))]
    )
    assert isinstance(err, HandshakeTimeout)
    assert err.error_key == "handshake_timeout"


async def test_several_appliances_at_the_address_stop_before_any_handshake(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    from custom_components.localthings import probing

    monkeypatch.setattr(
        probing,
        "look",
        lambda host: probing.HostProbe(
            host=host, candidates=[], confirmed=[], appliance_responders=2
        ),
    )

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    assert result["errors"] == {"base": "multiple_appliances"}
    assert _probe_sessions() == []


def _typeless_scan(monkeypatch) -> None:
    from custom_components.localthings import probing

    monkeypatch.setattr(
        probing,
        "look",
        lambda host: probing.HostProbe(
            host=host, candidates=[49154], confirmed=[49154], typeless_stack=True
        ),
    )


async def test_a_typeless_stack_that_completes_the_handshake_is_added(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """An appliance whose /oic/d declares no type of its own, with nothing
    else at its address, must still set up as it did before #540's fix."""
    _typeless_scan(monkeypatch)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PORT] == 49154


async def test_a_refusal_from_a_typeless_stack_is_not_called_a_certificate_problem(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """#540: the other stack's unknown_ca would otherwise send the user to
    the credential menu for a device they never reached."""
    _typeless_scan(monkeypatch)
    FakeSession.reject_certs = {"SELFSIGNED"}

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "non_appliance_stack"
    # No credential option: the typeless stack refuses every credential (#903).
    assert result["menu_options"] == ["retry_probe", "user"]


async def test_the_non_appliance_menu_retries_the_same_address(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """#903: an appliance woken from standby answers on the retry."""
    _typeless_scan(monkeypatch)
    FakeSession.reject_certs = {"SELFSIGNED"}

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )
    FakeSession.reject_certs = set()
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "retry_probe"}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == MOCK_HOST


async def test_the_non_appliance_menu_can_return_to_the_address_form(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    _typeless_scan(monkeypatch)
    FakeSession.reject_certs = {"SELFSIGNED"}

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "user"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {}


def test_advertised_only_host_is_reported_as_appliance_no_dtls() -> None:
    """A host that named its secure port over plaintext CoAP but whose
    /oic/d and /oic/p reads both failed has scan.plaintext=None -- it must
    still be reported as appliance_no_dtls, not fall through to
    ports_closed, whose wording ("answered nothing on the discovery
    channel") would be exactly backwards for a host that just did."""
    from custom_components.localthings import probing
    from custom_components.localthings.config_flow import (
        ApplianceNoDtls,
        _classify_handshake_failure,
    )

    scan = probing.HostProbe(
        host=MOCK_HOST,
        candidates=[],
        confirmed=[],
        swept=_sweep_result(),
        advertised=(49154,),
        plaintext=None,
        plaintext_port=5683,
    )
    err = _classify_handshake_failure(MOCK_HOST, scan, [])
    assert isinstance(err, ApplianceNoDtls)
    assert err.error_key == "appliance_no_dtls"
    assert err.placeholders == {"model": "unknown", "port": "49154"}


def test_every_port_refused_is_reported_as_closed_ports() -> None:
    """ICMP port-unreachable on the whole range means the host is up and
    answering -- it just isn't exposing a local API. Cloud-only firmware and
    a wrong-but-live IP both land here."""
    from custom_components.localthings.config_flow import (
        PROBE_PORT_RANGE,
        PortsClosed,
        _classify_handshake_failure,
    )

    err = _classify_handshake_failure(
        MOCK_HOST,
        _scan(swept=_sweep_result(refused=PROBE_PORT_RANGE)),
        [(49154, TimeoutError("handshake timeout"))],
    )
    assert isinstance(err, PortsClosed)
    assert err.error_key == "ports_closed"


def test_unreachable_host_is_not_reported_as_closed_ports() -> None:
    """A wrong IP on the local subnet never answers ARP, so the kernel fails
    every send with EHOSTUNREACH -- no port is "live", but nothing refused
    us either. Lumping that in with a genuine refusal would tell the user
    their appliance is on cloud-only firmware when in fact there is nothing
    at that address at all."""
    from custom_components.localthings.config_flow import (
        PROBE_PORT_RANGE,
        NoResponse,
        _classify_handshake_failure,
    )

    err = _classify_handshake_failure(
        MOCK_HOST,
        _scan(swept=_sweep_result(unreachable=PROBE_PORT_RANGE)),
        [(49154, TimeoutError("handshake timeout"))],
    )
    assert isinstance(err, NoResponse)
    assert err.error_key == "no_response"


def test_total_silence_is_reported_as_no_response() -> None:
    """Not one ICMP refusal across a nine-port ephemeral range: a host that
    is really there answers for at least some of it, so this reads as
    nothing at that address rather than as a device that won't talk."""
    from custom_components.localthings.config_flow import (
        PROBE_PORT_RANGE,
        NoResponse,
        _classify_handshake_failure,
    )

    err = _classify_handshake_failure(
        MOCK_HOST,
        _scan(swept=_sweep_result(live=PROBE_PORT_RANGE)),
        [(49154, TimeoutError("handshake timeout"))],
    )
    assert isinstance(err, NoResponse)
    assert err.error_key == "no_response"


def test_partially_open_range_is_reported_as_no_dtls_server() -> None:
    """Some ports answered, some refused -- something is listening at that
    address, it just isn't a DTLS appliance."""
    from custom_components.localthings.config_flow import (
        NoDtlsServer,
        _classify_handshake_failure,
    )

    err = _classify_handshake_failure(
        MOCK_HOST,
        _scan(swept=_sweep_result(live=[49154, 49155], refused=[49153])),
        [(49154, TimeoutError("timeout"))],
    )
    assert isinstance(err, NoDtlsServer)
    assert err.error_key == "no_dtls_server"


async def test_identified_appliance_that_refuses_dtls_says_so(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """The device named itself over plaintext CoAP, so 'check the IP belongs
    to the appliance' is the one thing we know is not the problem."""
    from custom_components.localthings import probing

    identity = probing.PlaintextIdentity(
        device_id="62304e1f-eb40-741d-4aee-99175ed16e81",
        model="TP1X_REF_21K|00176141|0000085003181329",
        vendor_id="DA-REF-NORMAL-01011",
        firmware="A-RFWW-TP1-24-T4-COM_20260617",
        name="Samsung-Refrigerator",
    )
    monkeypatch.setattr(
        probing,
        "look",
        lambda host: probing.HostProbe(
            host=host,
            candidates=[],
            confirmed=[],
            swept=probing.SweepResult([], [], []),
            advertised=(49154,),
            plaintext=identity,
            plaintext_port=5683,
        ),
    )
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "appliance_no_dtls"}
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["model"].startswith("TP1X_REF_21K")
    assert placeholders["port"] == "49154"


async def test_reconfigure_identified_appliance_that_refuses_dtls_has_placeholders(
    hass: HomeAssistant, monkeypatch
) -> None:
    """Same failure as test_identified_appliance_that_refuses_dtls_says_so, but
    reached via reconfigure: an appliance moved address, answered plaintext
    CoAP at the new one, and refuses DTLS (Remote Control off at its panel).
    async_step_reconfigure's async_show_form must pass appliance_no_dtls's
    {model}/{port} description_placeholders, or HA renders "Translation
    error" instead of the message."""
    from custom_components.localthings import probing

    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)

    identity = probing.PlaintextIdentity(
        device_id="62304e1f-eb40-741d-4aee-99175ed16e81",
        model="TP1X_REF_21K|00176141|0000085003181329",
        vendor_id="DA-REF-NORMAL-01011",
        firmware="A-RFWW-TP1-24-T4-COM_20260617",
        name="Samsung-Refrigerator",
    )
    monkeypatch.setattr(
        probing,
        "look",
        lambda host: probing.HostProbe(
            host=host,
            candidates=[],
            confirmed=[],
            swept=probing.SweepResult([], [], []),
            advertised=(49154,),
            plaintext=identity,
            plaintext_port=5683,
        ),
    )

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "10.0.0.99"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "appliance_no_dtls"}
    placeholders = result["description_placeholders"]
    assert placeholders is not None
    assert placeholders["model"].startswith("TP1X_REF_21K")
    assert placeholders["port"] == "49154"


async def test_self_signed_default_stores_empty_ca_and_leaf(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """The no-credentials happy path: host alone authenticates with a
    self-signed leaf, and the entry stores that leaf with empty CA fields."""
    _patch_clienthello(monkeypatch, {49154})

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CA_CERT_PEM] == ""
    assert result["data"][CONF_CA_KEY_PEM] == ""
    assert result["data"][CONF_LEAF_CERT_PEM] == "SELFSIGNED"
    # The self-signed leaf is what actually reached the device.
    assert FakeSession.instances[0].cert_pem == "SELFSIGNED"


async def test_self_signed_rejection_advances_to_the_fallback_ca_step(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """A device that validates the certificate chain rejects the self-signed
    default. Rather than a dead-end error, the flow advances to the AC14K_M CA
    step; supplying a working CA then completes setup and stores it."""
    _patch_clienthello(monkeypatch, {49154})
    FakeSession.reject_certs = {"SELFSIGNED"}

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    # Not an error on the host form: with no doxm hint, a menu of every
    # credential.
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "credential"
    assert result["menu_options"] == ["psk_owner", "psk_peer", "fallback_ca"]
    result = await _choose(hass, result, "fallback_ca")
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "fallback_ca"
    data_schema = result["data_schema"]
    assert data_schema is not None
    assert CONF_CA_CERT_PEM in data_schema.schema
    assert CONF_CA_KEY_PEM in data_schema.schema

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_CA_CERT_PEM: MOCK_CA_CERT_PEM, CONF_CA_KEY_PEM: MOCK_CA_KEY_PEM},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CA_CERT_PEM] == MOCK_CA_CERT_PEM
    # The CA-signed leaf replaced the rejected self-signed one.
    assert result["data"][CONF_LEAF_CERT_PEM] == "FULLCHAIN"
    assert [s.cert_pem for s in FakeSession.instances] == ["SELFSIGNED", "FULLCHAIN"]


async def test_fallback_ca_rejection_offers_another_ca_or_a_psk(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """When even the pasted AC14K_M CA is refused, the flow goes back to a
    menu rather than the CA form: a PSK appliance refuses every CA, so
    re-showing the form would leave its owner no way out but restarting."""
    _patch_clienthello(monkeypatch, {49154})
    FakeSession.reject_certs = {"SELFSIGNED", "FULLCHAIN"}

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )
    result = await _choose(hass, result, "fallback_ca")
    assert result["step_id"] == "fallback_ca"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_CA_CERT_PEM: MOCK_CA_CERT_PEM, CONF_CA_KEY_PEM: MOCK_CA_KEY_PEM},
    )
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "ca_rejected"
    assert result["menu_options"] == ["psk_owner", "psk_peer", "fallback_ca"]

    result = await _choose(hass, result, "psk_owner")
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "psk_owner"


async def test_certificate_hint_keeps_the_ca_first_after_a_refused_ca(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """`sct: 8` makes a wrong CA the likelier cause, but not the only one (#1408)."""
    _patch_clienthello(monkeypatch, {49154})
    FakeSession.reject_certs = {"SELFSIGNED", "FULLCHAIN"}
    monkeypatch.setattr(
        "custom_components.localthings.probing.read_credential_hint",
        lambda host, port=None: CredentialHint(sct=8),
    )

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )
    result = await _choose(hass, result, "fallback_ca")
    assert result["step_id"] == "fallback_ca"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_CA_CERT_PEM: MOCK_CA_CERT_PEM, CONF_CA_KEY_PEM: MOCK_CA_KEY_PEM},
    )
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "ca_rejected"
    assert result["menu_options"] == ["fallback_ca", "psk_owner", "psk_peer"]

    FakeSession.reject_certs = {"SELFSIGNED"}
    result = await _choose(hass, result, "fallback_ca")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_CA_CERT_PEM: MOCK_CA_CERT_PEM, CONF_CA_KEY_PEM: MOCK_CA_KEY_PEM},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_LEAF_CERT_PEM] == "FULLCHAIN"


async def test_unreachable_cloud_gateway_is_reported_separately(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """Minting a certificate needs Samsung's cloud once, for the UUID. Losing
    that is an internet problem on Home Assistant's side, not anything about
    the appliance or the CA credentials the old message pointed at."""
    from custom_components.localthings import config_flow

    _patch_clienthello(monkeypatch, {49154})

    def _no_cloud():
        raise OSError("Name or service not known")

    monkeypatch.setattr(config_flow, "_fetch_samsung_uuid", _no_cloud)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )

    assert result["type"] == FlowResultType.FORM
    errors = result["errors"]
    assert errors is not None
    assert errors["base"] == "cloud_unreachable"


async def test_unusable_device0_is_reported_separately(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """Authenticating fine and then getting something we can't read is
    neither a connectivity nor a credentials problem, and saying so saves a
    user checking both."""
    _patch_clienthello(monkeypatch, {49154})
    monkeypatch.setattr(FakeSession, "read", lambda self, path, timeout=15.0: (0x84, None))

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )

    assert result["type"] == FlowResultType.FORM
    errors = result["errors"]
    assert errors is not None
    assert errors["base"] == "unexpected_response"


def test_every_error_key_the_flow_can_raise_has_a_message() -> None:
    """A key with no catalog entry renders as the bare key in the UI, so the
    taxonomy and the strings have to stay in step.

    Two sources, because not every error is a failed probe: the exception
    taxonomy, and the keys a step assigns directly (issue #469's
    wrong_device, which is a judgement about who answered rather than a
    connection that failed)."""
    import json
    import re
    from pathlib import Path

    from custom_components.localthings import config_flow

    keys = {
        cls.error_key
        for cls in vars(config_flow).values()
        if isinstance(cls, type)
        and issubclass(cls, (config_flow.CannotConnect, config_flow.InvalidCA))
    }
    keys.add("unknown")
    source = Path(config_flow.__file__).read_text()
    keys |= set(re.findall(r'errors\["base"\] = "(\w+)"', source))
    keys |= set(re.findall(r'errors\[CONF_\w+\] = "(\w+)"', source))
    keys |= set(re.findall(r'_legacy_token_form\(\{"base": "(\w+)"\}\)', source))

    catalog = json.loads(
        (
            Path(__file__).parents[2]
            / "custom_components"
            / "localthings"
            / "translations"
            / "en.json"
        ).read_text()
    )["config"]["error"]

    assert keys <= set(catalog)
    # And nothing unreachable left behind in the catalog either.
    assert set(catalog) == keys


async def test_cannot_connect(hass: HomeAssistant) -> None:
    """Failed probe: form re-shown with cannot_connect error."""
    from custom_components.localthings.config_flow import CannotConnect

    with patch(
        "custom_components.localthings.config_flow._probe_and_validate",
        side_effect=CannotConnect("no port"),
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_HOST: MOCK_HOST},
        )
    assert result["type"] == FlowResultType.FORM
    errors = result["errors"]
    assert errors is not None
    assert errors["base"] == "cannot_connect"


def test_mint_self_signed_is_self_signed_sha256_and_carries_the_uuid() -> None:
    """The default leaf signs itself (no CA), keeps the UUID in the subject
    RDNs TizenRT scans, and is a single-cert chain -- the properties two live
    AC14K_M-generation appliances accept."""
    from cryptography import x509

    from custom_components.localthings.config_flow import _mint_self_signed

    uuid = "ab0b0ac4-aae9-4958-a04d-8ec36fe1b2f9"
    fullchain, key_pem = _mint_self_signed(uuid)

    assert fullchain.count("BEGIN CERTIFICATE") == 1
    assert "BEGIN PRIVATE KEY" in key_pem
    cert = x509.load_pem_x509_certificate(fullchain.encode())
    assert cert.issuer == cert.subject
    assert cert.signature_hash_algorithm is not None
    assert cert.signature_hash_algorithm.name == "sha256"
    subject = cert.subject.rfc4514_string()
    assert f"uuid:{uuid}" in subject
    assert f"urn:uuid:{uuid}" in subject


async def test_recognized_type_skips_confirmation_step(hass: HomeAssistant, mock_probe) -> None:
    """A recognized device type creates the entry with no extra step."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY


async def test_unknown_type_shows_confirmation_step(
    hass: HomeAssistant, mock_probe_unknown_type
) -> None:
    """An unrecognized device type shows a confirmation step before creating the entry."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "confirm_unknown_type"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_HOST] == MOCK_HOST


async def test_unknown_type_step_description_makes_no_version_claim(
    hass: HomeAssistant, mock_probe_unknown_type
) -> None:
    """One confirmation step covers every unrecognized device. It used to be
    two, differing only in whether they blamed a missing oneUiVersion -- a
    distinction that stopped existing when detection stopped reading it."""
    import json
    import re
    from pathlib import Path

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )
    assert result["step_id"] == "confirm_unknown_type"

    steps = json.loads(
        (
            Path(__file__).parents[2]
            / "custom_components"
            / "localthings"
            / "translations"
            / "en.json"
        ).read_text()
    )["config"]["step"]

    assert "confirm_unknown_type_no_version" not in steps
    description = steps["confirm_unknown_type"]["description"]
    assert "oneUiVersion" not in description
    # {model} is the only placeholder, and the step must supply it -- an
    # unfilled one renders as literal braces to the user.
    placeholders = re.findall(r"{(\w+)}", description)
    assert placeholders == ["model"]
    supplied = result["description_placeholders"]
    assert supplied is not None
    assert supplied["model"] == MOCK_MODEL


async def test_duplicate_device_aborted(hass: HomeAssistant, mock_probe) -> None:
    """Second add of the same *device key*: flow aborts.

    Keyed on the OCF device UUID rather than the serialNum (issue #381), so
    this is now the check that two genuinely distinct units can no longer
    trip -- see test_same_serial_on_two_units_is_not_a_duplicate.

    When a device already exists the form only asks for host (CA creds are
    reused), so we only submit CONF_HOST in the second configure call.
    """
    existing = MockConfigEntry(
        domain=DOMAIN,
        data=ENTRY_DATA,
        unique_id=f"localthings_{MOCK_DEVICE_KEY}",
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    # Second-device form only has CONF_HOST; CA creds are reused from existing.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HOST: MOCK_HOST},
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_same_serial_on_two_units_is_not_a_duplicate(hass: HomeAssistant, mock_probe) -> None:
    """Issue #381: two Samsung air purifiers of one model ship the identical,
    well-formed serialNum, so keying the entry on it turned the second one
    away as already configured. The OCF device UUID differs between them,
    and it is what the entry is keyed on now, so both can be added.

    Deliberately holds the serial *constant* across the two probes and varies
    only the device key -- the exact shape of the bug report.
    """
    first = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, CONF_HOST: "192.168.0.3"},
        unique_id=f"localthings_{MOCK_DEVICE_KEY}",
    )
    first.add_to_hass(hass)

    second_probe = {
        **_probe_result(recognized=True),
        "device_key": "3771f8bf-c184-3a2d-d885-e4c9818736d2",
        "serial": MOCK_SERIAL,
    }
    with patch(
        "custom_components.localthings.config_flow._probe_and_validate",
        return_value=second_probe,
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.168.0.14"}
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DEVICE_KEY] == "3771f8bf-c184-3a2d-d885-e4c9818736d2"
    # Both entries exist, and the shared serial is still recorded on each --
    # it is what corroborates a later change of key.
    assert len(hass.config_entries.async_entries(DOMAIN)) == 2
    assert result["data"][CONF_SERIAL] == first.data[CONF_SERIAL]


async def test_re_adding_during_the_migration_window_is_still_a_duplicate(
    hass: HomeAssistant, mock_probe
) -> None:
    """An entry created before v4 keeps its serial-keyed unique_id until its
    first *live* poll adopts the UUID, which can be a long while for an
    appliance that is off (it loads from its snapshot meanwhile, issue
    #295). The UUID check can't see such an entry, so without a second
    check on the legacy key, re-adding this very appliance in that window
    would be waved through -- and the two entries would collide the moment
    the older one re-keyed, with rekey_entry resolving the collision by
    deleting the duplicate rows and taking the original's entity_ids,
    history and automations with them.
    """
    existing = MockConfigEntry(
        domain=DOMAIN,
        data={k: v for k, v in ENTRY_DATA.items() if k != CONF_DEVICE_KEY},
        unique_id=f"localthings_{MOCK_SERIAL}",
        version=3,
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: ENTRY_DATA[CONF_HOST]}
    )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_the_migration_window_check_still_separates_two_same_serial_units(
    hass: HomeAssistant, mock_probe
) -> None:
    """The legacy-key check above matches on the host as well as the serial,
    so it cannot undo the fix: issue #381's two units share a serial but sit
    at different addresses, and the second must still be addable while the
    first is mid-migration."""
    existing = MockConfigEntry(
        domain=DOMAIN,
        data={
            **{k: v for k, v in ENTRY_DATA.items() if k != CONF_DEVICE_KEY},
            CONF_HOST: "192.168.0.3",
        },
        unique_id=f"localthings_{MOCK_SERIAL}",
        version=3,
    )
    existing.add_to_hass(hass)

    second_probe = {
        **_probe_result(recognized=True),
        "device_key": "3771f8bf-c184-3a2d-d885-e4c9818736d2",
        "serial": MOCK_SERIAL,
    }
    with patch(
        "custom_components.localthings.config_flow._probe_and_validate",
        return_value=second_probe,
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.168.0.14"}
        )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DEVICE_KEY] == "3771f8bf-c184-3a2d-d885-e4c9818736d2"


def test_probe_reads_the_device_key_from_oic_d_without_an_extra_round_trip(monkeypatch):
    """`_read_device` already fetches /oic/p and /oic/d for the device-type
    signal, so keying on the OCF UUID costs no additional GET -- it reads
    the identity that call already returned."""
    from custom_components.localthings.config_flow import _read_device

    device0 = [
        {"rt": ["x.com.samsung.devcol"]},
        {
            "href": "/information/vs/0",
            "rep": {
                "x.com.samsung.da.modelNum": "AVT-WW-TP1-23-AXX500|10251941",
                "x.com.samsung.da.serialNum": "BS7SP9AW400114A",
            },
        },
    ]

    class _Session:
        def __init__(self):
            self.paths = []

        def read(self, path, timeout=10.0):
            self.paths.append(tuple(path))
            table = {
                ("oic", "p"): {"mnmn": "Samsung Electronics", "pi": "PLATFORM-UUID"},
                ("oic", "d"): {"di": "CCFD73B3-AEB4-792A-1100-68F06F5D603B"},
                ("device", "0"): device0,
            }
            body = table.get(tuple(path))
            if body is None:
                return 0x84, None
            return 0x45, body

    sess = _Session()
    info = _read_device(sess, "192.168.0.3", MOCK_PORT)

    assert info["device_key"] == "ccfd73b3-aeb4-792a-1100-68f06f5d603b"
    assert info["serial"] == "BS7SP9AW400114A"
    # Exactly the three reads the probe already made before this change.
    assert sess.paths == [("oic", "p"), ("oic", "d"), ("oic", "res"), ("device", "0")]


def test_probe_marks_washer_as_recognized(monkeypatch):
    """A washer reports no oneUiVersion at all -- its consumer-model code
    must still resolve so setup doesn't warn about an unrecognized type."""

    device0 = [
        {"rt": ["x.com.samsung.devcol"]},
        {
            "href": "/information/vs/0",
            "rep": {
                "x.com.samsung.da.modelNum": "DA_WM_TP1_21_COMMON|20375141|20010002001811424AA30217008A0000",  # noqa: E501
                "x.com.samsung.da.description": "DA_WM_TP1_21_COMMON_WW5000C/DC92-03495A_B048",
                "x.com.samsung.da.serialNum": "TEST-SERIAL",
            },
        },
        {"href": "/otninformation/vs/0", "rep": {"otnStatus": "None"}},
    ]
    from custom_components.localthings.registry.batch import parse_device0_batch

    resources = parse_device0_batch(device0)

    from custom_components.localthings.registry.by_type import resolve

    assert resolve(resources) is not None


async def test_options_flow_init_shows_menu(hass: HomeAssistant) -> None:
    """The options flow's entry point is now a menu (issue #54's debug
    panel lives alongside the remote-control settings), not the settings
    form directly."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "init"
    assert set(cast(Iterable[str], result["menu_options"])) == {
        "settings",
        "forget_learned_modes",
        "debug_write",
    }


async def test_options_flow_default_is_off(hass: HomeAssistant) -> None:
    """The bypass defaults to False, so devices that never touch this
    option see no change in the remote-control write block."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "settings"}
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "settings"
    data_schema = result["data_schema"]
    assert data_schema is not None
    assert data_schema({})[CONF_BYPASS_REMOTE_CONTROL] is False


async def test_options_flow_can_enable_bypass(hass: HomeAssistant) -> None:
    """Submitting the form with the toggle on stores it in entry.options,
    where coordinator.async_send_command reads it (issue #54)."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={CONF_BYPASS_REMOTE_CONTROL: True}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_BYPASS_REMOTE_CONTROL] is True


async def test_learned_modes_option_defaults_to_on(hass: HomeAssistant) -> None:
    """Issue #327's remembering is on by default -- a device that hides a
    mode it's in should just work, not need the option found first."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "settings"}
    )

    data_schema = result["data_schema"]
    assert data_schema is not None
    assert data_schema({})[CONF_LEARN_MODES] is True


async def test_learned_modes_option_can_be_turned_off(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={CONF_BYPASS_REMOTE_CONTROL: False, CONF_LEARN_MODES: False},
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_LEARN_MODES] is False


async def test_cloud_courses_enabled_option_defaults_to_on(hass: HomeAssistant) -> None:
    """Issue #364's toggle starts on -- devices that already have a working
    downloaded-cycle setup keep it without having to find the option first."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "settings"}
    )

    data_schema = result["data_schema"]
    assert data_schema is not None
    assert data_schema({})[CONF_CLOUD_COURSES_ENABLED] is True


async def test_cloud_courses_enabled_option_can_be_turned_off(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "settings"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={
            CONF_BYPASS_REMOTE_CONTROL: False,
            CONF_LEARN_MODES: True,
            CONF_CLOUD_COURSES_ENABLED: False,
        },
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_CLOUD_COURSES_ENABLED] is False


@pytest.mark.parametrize(
    ("stored", "listed"),
    [
        ({"/mode/convenient/vs/0": ["Quiet"]}, "Quiet"),
        # Malformed -- nothing writes this shape, but a hand-edited
        # .storage can hold it, and this step is the one screen that can
        # clear it, so it must not be the one screen that trips over it.
        ({"/mode/convenient/vs/0": None}, "(none)"),
    ],
)
async def test_forget_learned_modes_clears_the_entry(hass: HomeAssistant, stored, listed) -> None:
    """The reset step works on an unloaded entry too, by dropping the
    persisted copy directly -- that's all a reload would restore from."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, CONF_LEARNED_MODES: stored},
        unique_id=f"localthings_{MOCK_SERIAL}",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "forget_learned_modes"}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["description_placeholders"] == {"codes": listed}

    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input={})

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_LEARNED_MODES] == {}


async def test_options_flow_reflects_previously_saved_value(hass: HomeAssistant) -> None:
    """Reopening the form shows the currently-saved choice as the default,
    not always False."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=ENTRY_DATA,
        unique_id=f"localthings_{MOCK_SERIAL}",
        options={CONF_BYPASS_REMOTE_CONTROL: True},
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "settings"}
    )

    data_schema = result["data_schema"]
    assert data_schema is not None
    assert data_schema({})[CONF_BYPASS_REMOTE_CONTROL] is True


async def test_options_flow_debug_write_shows_hrefs_from_coordinator(
    hass: HomeAssistant,
    mock_coordinator_session,
) -> None:
    """The debug panel's href dropdown is populated from the live
    coordinator's cached resources, not a static list."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "debug_write"}
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "debug_write"


async def test_options_flow_debug_write_aborts_when_device_not_loaded(
    hass: HomeAssistant,
) -> None:
    """No coordinator in hass.data (device never finished loading) means
    the debug panel has nothing to write to or read from."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "debug_write"}
    )

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "not_loaded"


async def test_options_flow_debug_edit_writes_and_shows_result(
    hass: HomeAssistant,
    mock_coordinator_session,
) -> None:
    """Picking an href, then submitting a payload, calls the write_resource
    service (issue #300) -- which drives
    coordinator.async_raw_write_sequence -- and lands on the result menu
    with the device's response."""
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "debug_write"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"href": "/washer/vs/0"},
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "debug_edit"

    with patch(
        "custom_components.localthings.coordinator.LocalThingsCoordinator.async_raw_write_sequence",
        return_value={
            "results": [
                {
                    "href": "/washer/vs/0",
                    "code": "2.04",
                    "raw_code": 0x44,
                    "accepted": True,
                    "response_body": None,
                    "before": {},
                    "readback": True,
                    "after": {"a": 1},
                    "changed": True,
                }
            ]
        },
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"payload": {"a": 1}},
        )

    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "debug_result"
    description_placeholders = result["description_placeholders"]
    assert description_placeholders is not None
    assert description_placeholders["code"] == "2.04 (0x44)"


async def test_options_flow_debug_edit_rejects_empty_payload(
    hass: HomeAssistant,
    mock_coordinator_session,
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id=f"localthings_{MOCK_SERIAL}")
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "debug_write"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"href": "/washer/vs/0"},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"payload": {}},
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "debug_edit"
    assert result["errors"] == {"payload": "empty_payload"}


async def test_options_flow_finish_preserves_existing_options(
    hass: HomeAssistant,
    mock_coordinator_session,
) -> None:
    """Finishing from the debug-result menu must not clobber a previously
    saved remote-control bypass setting."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=ENTRY_DATA,
        unique_id=f"localthings_{MOCK_SERIAL}",
        options={CONF_BYPASS_REMOTE_CONTROL: True},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "debug_write"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        user_input={"href": "/washer/vs/0"},
    )
    with patch(
        "custom_components.localthings.coordinator.LocalThingsCoordinator.async_raw_write_sequence",
        return_value={
            "results": [
                {
                    "href": "/washer/vs/0",
                    "code": "2.04",
                    "raw_code": 0x44,
                    "accepted": True,
                    "response_body": None,
                    "before": {},
                    "readback": True,
                    "after": {"a": 1},
                    "changed": True,
                }
            ]
        },
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            user_input={"payload": {"a": 1}},
        )
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "debug_result"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={"next_step_id": "finish"}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_BYPASS_REMOTE_CONTROL] is True


def test_is_placeholder_serial_catches_nothing_svc():
    """Issue #83: the ARTIK051_DONGLE_REF firmware family reports the
    literal string 'Nothing(SVC)' as serialNum on every unit -- non-empty,
    so it must be caught by name, not by the plain `if not serial` check."""
    from custom_components.localthings.registry.identity import is_placeholder_serial

    assert is_placeholder_serial("Nothing(SVC)") is True
    assert is_placeholder_serial("nothing(svc)") is True
    assert is_placeholder_serial("  Nothing(SVC)  ") is True


def test_is_placeholder_serial_accepts_real_serials():
    from custom_components.localthings.registry.identity import is_placeholder_serial

    assert is_placeholder_serial("0A1B2C3D4E5F") is False
    assert is_placeholder_serial("") is False


def test_is_placeholder_serial_catches_all_same_hex_digit():
    """Issue #189: the DA_WM_A51_20_COMMON (ARTIK051) laundry board family
    reports a flash-unset sentinel instead of 'Nothing(SVC)' -- every
    character the same repeated hex digit. A washer and a dryer, two
    different physical units, both reported the literal serialNum
    'FFFFFFFFFFFFFFF', colliding on the config-entry unique_id."""
    from custom_components.localthings.registry.identity import is_placeholder_serial

    assert is_placeholder_serial("FFFFFFFFFFFFFFF") is True
    assert is_placeholder_serial("ffffffffffffffff") is True
    assert is_placeholder_serial("00000000") is True
    # Too short to be the flash-unset sentinel -- a real serial could
    # plausibly repeat one hex digit seven times by chance.
    assert is_placeholder_serial("FFFFFFF") is False


def test_resolve_serial_falls_back_to_host():
    """Both sides of the identity -- the config flow's probe and the
    coordinator's first poll -- now resolve a serial through one function, so
    they cannot disagree about what a device is called. They used to: the
    flow fell back to `host:port` and the coordinator to `host`."""
    from custom_components.localthings.registry.identity import resolve_serial

    assert resolve_serial("REAL-SERIAL", "10.0.0.5") == "REAL-SERIAL"
    assert resolve_serial("  REAL-SERIAL  ", "10.0.0.5") == "REAL-SERIAL"
    assert resolve_serial("Nothing(SVC)", "10.0.0.5") == "10.0.0.5"
    assert resolve_serial("", "10.0.0.5") == "10.0.0.5"
    assert resolve_serial(None, "10.0.0.5") == "10.0.0.5"


# -- issue #504: fixed source port and one immediate retry -------------------


def _handshake_fixture(monkeypatch):
    from custom_components.localthings import config_flow

    FakeSession.instances = []
    FakeSession.reject_certs = set()
    FakeSession.redact_rejection = False
    FakeSession.connect_errors = []
    monkeypatch.setattr(config_flow, "DtlsTransport", FakeSession)

    class _NoAlert:
        alert = None

    monkeypatch.setattr(config_flow, "_diagnostic_alert", lambda *a, **k: _NoAlert())
    monkeypatch.setattr(config_flow, "_source_port_bindable", lambda host, port: True)
    return config_flow


def test_confirmed_port_timeout_is_retried_once_from_the_fixed_port(monkeypatch) -> None:
    """The retry's ClientHello replaces the half-open peer the first attempt
    left, because it comes from the same source port."""
    from smartthings_local.errors import SessionTimeoutError

    config_flow = _handshake_fixture(monkeypatch)
    FakeSession.connect_errors = [SessionTimeoutError()]

    info = config_flow._handshake_and_read(
        MOCK_HOST, _scan(confirmed=[49154]), MOCK_LEAF_CERT_PEM, "KEY", 61042
    )

    assert info["port"] == 49154
    assert [(s.port, s.local_port) for s in FakeSession.instances] == [
        (49154, 61042),
        (49154, 61042),
    ]


def test_timeout_is_not_retried_from_an_ephemeral_port(monkeypatch) -> None:
    """From a fresh port a retry would only leave a second peer behind."""
    from smartthings_local.errors import SessionTimeoutError

    config_flow = _handshake_fixture(monkeypatch)
    FakeSession.connect_errors = [SessionTimeoutError()]

    with pytest.raises(config_flow.HandshakeTimeout):
        config_flow._handshake_and_read(
            MOCK_HOST, _scan(confirmed=[49154]), MOCK_LEAF_CERT_PEM, "KEY", None
        )
    assert len(FakeSession.instances) == 1


def test_timeout_is_retried_only_once(monkeypatch) -> None:
    from smartthings_local.errors import SessionTimeoutError

    config_flow = _handshake_fixture(monkeypatch)
    FakeSession.connect_errors = [SessionTimeoutError(), SessionTimeoutError()]

    with pytest.raises(config_flow.HandshakeTimeout):
        config_flow._handshake_and_read(
            MOCK_HOST, _scan(confirmed=[49154]), MOCK_LEAF_CERT_PEM, "KEY", 61042
        )
    assert len(FakeSession.instances) == 2


def test_peer_initiated_handshake_is_retried_even_from_an_ephemeral_port(monkeypatch) -> None:
    """The library documents an immediate retry as the fix for this one."""
    from smartthings_local.errors import PeerInitiatedHandshakeError

    config_flow = _handshake_fixture(monkeypatch)
    FakeSession.connect_errors = [PeerInitiatedHandshakeError()]

    info = config_flow._handshake_and_read(
        MOCK_HOST, _scan(confirmed=[49154]), MOCK_LEAF_CERT_PEM, "KEY", None
    )
    assert info["port"] == 49154
    assert len(FakeSession.instances) == 2


_CFFI_WX_DENIED = (
    "Cannot allocate write+execute memory for ffi.callback(). You might be running on "
    "a system that prevents this. For more information, see "
    "https://cffi.readthedocs.io/en/latest/using.html#callbacks"
)


def test_denied_exec_memory_stops_the_sweep_with_its_own_error(monkeypatch) -> None:
    """A host-side W^X policy fails every port the same way, so it's named
    rather than reported as an appliance that never answered (#740)."""
    config_flow = _handshake_fixture(monkeypatch)
    FakeSession.connect_errors = [MemoryError(_CFFI_WX_DENIED)]

    with pytest.raises(config_flow.ExecMemoryDenied) as caught:
        config_flow._handshake_and_read(
            MOCK_HOST, _scan(candidates=[49153, 49154]), MOCK_LEAF_CERT_PEM, "KEY", None
        )
    assert caught.value.error_key == "exec_memory_denied"
    assert len(FakeSession.instances) == 1


def test_denied_exec_memory_is_found_behind_a_wrapping_error(monkeypatch) -> None:
    config_flow = _handshake_fixture(monkeypatch)
    wrapped = RuntimeError("handshake failed")
    wrapped.__cause__ = MemoryError(_CFFI_WX_DENIED)
    FakeSession.connect_errors = [wrapped]

    with pytest.raises(config_flow.ExecMemoryDenied):
        config_flow._handshake_and_read(
            MOCK_HOST, _scan(confirmed=[49154]), MOCK_LEAF_CERT_PEM, "KEY", None
        )


def test_unbindable_fixed_port_falls_back_to_an_ephemeral_one(monkeypatch) -> None:
    config_flow = _handshake_fixture(monkeypatch)
    monkeypatch.setattr(config_flow, "_source_port_bindable", lambda host, port: False)

    info = config_flow._handshake_and_read(
        MOCK_HOST, _scan(confirmed=[49154]), MOCK_LEAF_CERT_PEM, "KEY", 61042
    )
    assert info["port"] == 49154
    assert [s.local_port for s in FakeSession.instances] == [None]


def test_endpoint_error_on_one_port_keeps_the_fixed_port_for_the_next(monkeypatch) -> None:
    """The library raises EndpointError for a refused or failed send too, so
    one port's failure says nothing about whether the source port binds."""
    from smartthings_local.errors import EndpointError

    config_flow = _handshake_fixture(monkeypatch)
    FakeSession.connect_errors = [EndpointError()]

    info = config_flow._handshake_and_read(
        MOCK_HOST,
        _scan(confirmed=[49155], candidates=[49154, 49155]),
        MOCK_LEAF_CERT_PEM,
        "KEY",
        61042,
    )
    assert info["port"] == 49155
    assert [(s.port, s.local_port) for s in FakeSession.instances] == [
        (49154, 61042),
        (49155, 61042),
    ]


async def test_new_device_handshakes_from_its_fixed_source_port(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    from custom_components.localthings.transport import local_source_port

    _patch_clienthello(monkeypatch, {49154})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert FakeSession.instances[0].local_port == local_source_port(MOCK_HOST)


async def test_host_with_an_entry_handshakes_from_an_ephemeral_port(
    hass: HomeAssistant, monkeypatch, fake_dtls
) -> None:
    """That entry's coordinator may hold the fixed port; sharing it would
    tear down its live session."""
    MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, unique_id="localthings_other").add_to_hass(hass)
    _patch_clienthello(monkeypatch, {49154})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: MOCK_HOST})

    assert FakeSession.instances[0].local_port is None


def test_dtls_does_not_reuse_an_original_legacy_ca_identity(monkeypatch):
    from unittest.mock import MagicMock

    from custom_components.localthings import config_flow

    scan = MagicMock(legacy_http=False)
    monkeypatch.setattr(config_flow.probing, "look", lambda host: scan)
    mint = MagicMock(return_value=("NEW-LEAF", "NEW-KEY"))
    handshake = MagicMock(return_value={"model": "TEST"})
    monkeypatch.setattr(config_flow, "_mint_preferred", mint)
    monkeypatch.setattr(config_flow, "_handshake_and_read", handshake)
    result = config_flow._probe_and_validate(
        "192.0.2.1", "CA-CERT", "CA-KEY", ("CA-CERT", "CA-KEY")
    )
    mint.assert_called_once_with("CA-CERT", "CA-KEY")
    assert handshake.call_args.args[2:4] == ("NEW-LEAF", "NEW-KEY")
    assert result["leaf_cert_pem"] == "NEW-LEAF"


async def test_setup_source_port_matches_the_coordinator_for_a_reconfigured_entry(
    hass: HomeAssistant,
) -> None:
    """#918: a reconfigured entry doesn't count its own old host as an
    earlier device, so the probe dials from the port its coordinator will;
    a new device whose octet an existing entry's host shares moves."""
    from custom_components.localthings.config_flow import LocalThingsConfigFlow
    from custom_components.localthings.const import DTLS_LOCAL_PORT_BASE
    from custom_components.localthings.transport import local_source_port

    entry = MockConfigEntry(domain=DOMAIN, data={**ENTRY_DATA, CONF_HOST: "10.0.0.99"})
    entry.add_to_hass(hass)
    flow = LocalThingsConfigFlow()
    flow.hass = hass

    assert flow._setup_source_port("10.0.1.99", entry) == DTLS_LOCAL_PORT_BASE + 99
    assert flow._setup_source_port("10.0.1.99") == local_source_port("10.0.1.99", ["10.0.0.99"])
    assert flow._setup_source_port("10.0.0.99") is None


@pytest.mark.parametrize(
    ("alert", "credential_offered"),
    [("handshake_failure", True), ("decode_error", True), ("protocol_version", False)],
)
async def test_a_refusal_of_the_certificate_offers_the_credential_step(
    hass: HomeAssistant, monkeypatch, fake_dtls, alert, credential_offered
) -> None:
    """Issue #1151: a PSK-only TV answered the certificate offer with
    handshake_failure, no cipher suite in common, and setup stopped on an
    error instead of offering the pre-shared key. A 7A-PL-W-A1 smart plug
    answers decode_error. Other refusals still stop on the error."""
    from custom_components.localthings import config_flow

    def _refuse(*args, **kwargs):
        raise config_flow.HandshakeFailed(f"{MOCK_HOST} refused ({alert})", alert=alert)

    monkeypatch.setattr(config_flow, "_probe_and_validate", _refuse)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )

    if credential_offered:
        assert result["type"] == FlowResultType.MENU
        assert result["step_id"] == "credential"
    else:
        assert result["type"] == FlowResultType.FORM
        assert result["errors"] == {"base": "handshake_failed"}


async def test_every_form_that_shows_a_probe_error_supplies_its_links(
    hass: HomeAssistant,
) -> None:
    """HA replaces the whole message when a placeholder is missing."""
    from custom_components.localthings import config_flow

    links = {"smartthings_url", "troubleshooting_url"}
    flow = config_flow.LocalThingsConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    flow._host = MOCK_HOST
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA)
    entry.add_to_hass(hass)

    forms = [
        await flow.async_step_user(),
        await flow.async_step_fallback_ca(),
        await flow.async_step_psk_owner(),
        flow._legacy_token_form(),
        await entry.start_reconfigure_flow(hass),
    ]
    for form in forms:
        assert form["type"] is FlowResultType.FORM
        assert links <= set(form["description_placeholders"] or {}), form["step_id"]
