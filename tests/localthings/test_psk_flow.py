"""Config-flow tests for importing a pre-shared key (issue #435).

The certificate is still tried first. When the appliance refuses it,
plaintext doxm's `sct` picks what comes next: the PSK profiles for `sct: 1`,
the AC14K_M CA for `sct: 8`, and a menu of all three otherwise. A PSK
entry is created only once the key has completed a handshake *and* the
appliance has reported its `/oic/d` di over that session, because that di
is the only binding a PSK entry has.
"""

from __future__ import annotations

from typing import ClassVar
from unittest.mock import patch
from uuid import UUID

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings import config_flow
from custom_components.localthings.const import (
    AUTH_PSK,
    CONF_AUTH_CARRIER,
    CONF_CA_CERT_PEM,
    CONF_CA_KEY_PEM,
    CONF_DEVICE_KEY,
    CONF_EPHEMERAL_SOURCE_PORT,
    CONF_HOST,
    CONF_LEAF_CERT_PEM,
    CONF_LEAF_KEY_PEM,
    CONF_OCF_DEVICE_ID,
    CONF_PORT,
    CONF_PSK_IDENTITY,
    CONF_PSK_KEY,
    CONF_PSK_PROFILE,
    CONF_READ_MODE,
    DOMAIN,
    PSK_PROFILE_OWNER,
    PSK_PROFILE_PEER,
    READ_MODE_PER_HREF,
)
from custom_components.localthings.credentials import psk_credentials
from custom_components.localthings.probing import CredentialHint, HostProbe

from .conftest import MOCK_HOST
from .test_config_flow import WASHER_DEVICE0

DEVICE_ID = "6f0b6c1e-5a41-4f7e-9c2d-3b8a1d4e7f10"
OWNER_UUID = "1a2b3c4d-5e6f-4a1b-8c9d-aebfc1d2e3f4"
PEER_UUID = "9e8d7c6b-5a49-4837-a625-14f3e2d1c0b9"
KEY = "00112233445566778899aabbccddeeff"
PORT = 58227


class PskAppliance:
    """Stands in for `config_flow.DtlsTransport`: an appliance holding one PSK.

    A certificate is always refused, as on the WD86 in #405. A PSK
    completes the handshake only when both identity and key match.
    """

    identity: ClassVar[bytes] = b""
    key: ClassVar[bytes] = b""
    device_id: ClassVar[str | None] = DEVICE_ID
    opened: ClassVar[list[PskAppliance]] = []

    def __init__(self, host, port, *, cert_pem=None, key_pem=None, auth=None, **kwargs):
        self.port = port
        self.cert_pem = cert_pem
        self.auth = auth
        self.local_port = kwargs.get("local_port")
        PskAppliance.opened.append(self)

    def connect(self):
        if self.auth is None:
            raise ConnectionError(
                "DTLS handshake error: [('SSL routines', '', 'tlsv1 alert unknown ca')]"
            )
        if (self.auth.identity, self.auth.key) != (self.identity, self.key):
            raise ConnectionError(
                "DTLS handshake error: [('SSL routines', '', 'tlsv1 alert unknown psk identity')]"
            )

    def pace(self):
        pass

    def read(self, path, timeout=15.0, query=()):
        if list(path) == ["oic", "d"]:
            return 0x45, ({"di": self.device_id} if self.device_id else {})
        if list(path) == ["device", "0"]:
            return 0x45, WASHER_DEVICE0
        return 0x84, None

    def close(self):
        pass


class _Psk:
    """`PskAuth` keeps its credential private; this exposes it to the fake."""

    def __init__(self, identity: str, key: str) -> None:
        self.identity = UUID(identity).bytes
        self.key = bytes.fromhex(key)


def _hold(identity: str, key: str = KEY) -> None:
    PskAppliance.identity = UUID(identity).bytes
    PskAppliance.key = bytes.fromhex(key)


@pytest.fixture
def appliance(monkeypatch):
    PskAppliance.opened = []
    PskAppliance.device_id = DEVICE_ID
    _hold(OWNER_UUID)
    scan = HostProbe(MOCK_HOST, [PORT], [PORT], advertised=(PORT,))
    monkeypatch.setattr(config_flow.probing, "look", lambda host: scan)
    monkeypatch.setattr(config_flow, "DtlsTransport", PskAppliance)
    monkeypatch.setattr(config_flow, "psk_provider", _Psk)
    monkeypatch.setattr(config_flow, "_source_port_bindable", lambda host, port: True)
    monkeypatch.setattr(config_flow, "_fetch_samsung_uuid", lambda: "test-uuid")
    monkeypatch.setattr(config_flow, "_mint_self_signed", lambda uuid: ("SELFSIGNED", "SELFKEY"))
    # No real diagnostic handshake: the refusal's alert is in the exception.
    monkeypatch.setattr(config_flow, "_diagnostic_alert", lambda *a, **k: None)
    with patch("custom_components.localthings.async_setup_entry", return_value=True):
        yield PskAppliance


def _hint(monkeypatch, hint: CredentialHint) -> None:
    monkeypatch.setattr(config_flow.probing, "read_credential_hint", lambda host, port=None: hint)


async def _refused(hass: HomeAssistant):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    return await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: MOCK_HOST})


async def _choose(hass: HomeAssistant, result, option: str):
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": option}
    )


async def test_psk_hint_says_so_on_the_menu(hass: HomeAssistant, monkeypatch, appliance) -> None:
    _hint(monkeypatch, CredentialHint(sct=1))
    result = await _refused(hass)
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "credential_psk"
    # A PSK-only device refuses every certificate, so no CA is offered.
    assert result["menu_options"] == ["psk_owner", "psk_peer"]


async def test_certificate_hint_goes_straight_to_the_ca(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    _hint(monkeypatch, CredentialHint(sct=8))
    result = await _refused(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "fallback_ca"
    assert result["errors"] == {}


@pytest.mark.parametrize("sct", [None, 9])
async def test_no_clear_hint_offers_every_credential(
    hass: HomeAssistant, monkeypatch, appliance, sct
) -> None:
    _hint(monkeypatch, CredentialHint(sct=sct))
    result = await _refused(hass)
    assert result["step_id"] == "credential"
    assert result["menu_options"] == ["psk_owner", "psk_peer", "fallback_ca"]


async def test_hint_is_read_on_the_appliances_own_plaintext_port(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    """Where another OCF stack answers 5683 (#540), the doxm that orders the
    menu is the appliance's, on the plaintext port the probe found it on."""
    scan = HostProbe(MOCK_HOST, [PORT], [PORT], advertised=(PORT,), plaintext_port=60137)
    monkeypatch.setattr(config_flow.probing, "look", lambda host: scan)
    asked: list[int | None] = []

    def _read(host, port=None):
        asked.append(port)
        return CredentialHint(sct=1)

    monkeypatch.setattr(config_flow.probing, "read_credential_hint", _read)

    result = await _refused(hass)

    assert result["step_id"] == "credential_psk"
    assert asked == [60137]


async def test_owner_psk_creates_a_psk_entry_bound_to_the_proven_di(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    _hint(monkeypatch, CredentialHint(sct=1, owner_uuid=OWNER_UUID))
    result = await _choose(hass, await _refused(hass), "psk_owner")
    assert result["type"] == FlowResultType.FORM
    # devowneruuid is offered as the identity, never the key.
    schema = result["data_schema"]
    assert schema is not None
    suggested = {
        str(field): (field.description or {}).get("suggested_value") for field in schema.schema
    }
    assert suggested == {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: None}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_PSK_IDENTITY: OWNER_UUID.upper(), CONF_PSK_KEY: KEY.upper()},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_AUTH_CARRIER] == AUTH_PSK
    assert data[CONF_PSK_PROFILE] == PSK_PROFILE_OWNER
    assert data[CONF_PSK_IDENTITY] == OWNER_UUID
    assert data[CONF_PSK_KEY] == KEY
    assert data[CONF_OCF_DEVICE_ID] == DEVICE_ID
    assert data[CONF_PORT] == PORT
    for field in (CONF_CA_CERT_PEM, CONF_CA_KEY_PEM, CONF_LEAF_CERT_PEM, CONF_LEAF_KEY_PEM):
        assert field not in data
    # What the coordinator will build its session from.
    assert psk_credentials(data) == (OWNER_UUID, KEY)
    # The washer answers /device/0: the Collection, no stored read mode.
    assert CONF_READ_MODE not in data


async def test_peer_psk_is_never_prefilled_from_doxm(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    _hold(PEER_UUID)
    _hint(monkeypatch, CredentialHint(sct=1, owner_uuid=OWNER_UUID))
    result = await _choose(hass, await _refused(hass), "psk_peer")
    schema = result["data_schema"]
    assert schema is not None
    assert all(not (field.description or {}).get("suggested_value") for field in schema.schema)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: PEER_UUID, CONF_PSK_KEY: KEY}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PSK_PROFILE] == PSK_PROFILE_PEER


async def test_wrong_key_is_reported_as_a_rejected_psk(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    _hint(monkeypatch, CredentialHint(sct=1))
    result = await _choose(hass, await _refused(hass), "psk_owner")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: "ff" * 16}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "psk_rejected"}
    # The key the user typed is not put back into the form.
    schema = result["data_schema"]
    assert schema is not None
    suggested = {
        str(field): (field.description or {}).get("suggested_value") for field in schema.schema
    }
    assert suggested[CONF_PSK_KEY] is None


async def test_missing_di_refuses_the_entry(hass: HomeAssistant, monkeypatch, appliance) -> None:
    """A key that works on an appliance that won't say which it is creates
    nothing: there would be no binding for the coordinator to check."""
    PskAppliance.device_id = None
    _hint(monkeypatch, CredentialHint(sct=1))
    result = await _choose(hass, await _refused(hass), "psk_owner")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: KEY}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "identity_unproven"}
    assert not hass.config_entries.async_entries(DOMAIN)


@pytest.mark.parametrize(
    ("identity", "key", "errors"),
    [
        ("not-a-uuid", KEY, {CONF_PSK_IDENTITY: "invalid_psk_identity"}),
        ("00000000-0000-0000-0000-000000000000", KEY, {CONF_PSK_IDENTITY: "invalid_psk_identity"}),
        (
            "12345678-0000-4000-8000-123456789abc",
            KEY,
            {CONF_PSK_IDENTITY: "psk_identity_zero_byte"},
        ),
        (OWNER_UUID, "abc", {CONF_PSK_KEY: "invalid_psk_key"}),
        ("x", "y", {CONF_PSK_IDENTITY: "invalid_psk_identity", CONF_PSK_KEY: "invalid_psk_key"}),
    ],
)
async def test_malformed_credentials_never_reach_the_appliance(
    hass: HomeAssistant, monkeypatch, appliance, identity, key, errors
) -> None:
    if errors.get(CONF_PSK_IDENTITY) == "psk_identity_zero_byte":
        from smartthings_local.protocol.auth import PskAuth

        def unsupported(_identity):
            raise ValueError("binary identity backend unavailable")

        monkeypatch.setattr(PskAuth, "validate_identity", unsupported)
    _hint(monkeypatch, CredentialHint(sct=1))
    result = await _choose(hass, await _refused(hass), "psk_owner")
    opened = len(PskAppliance.opened)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: identity, CONF_PSK_KEY: key}
    )
    assert result["errors"] == errors
    assert len(PskAppliance.opened) == opened


async def test_a_psk_entry_is_not_reused_for_the_next_appliance(
    hass: HomeAssistant, appliance
) -> None:
    """Only a certificate is shared between appliances. With nothing but a
    PSK entry installed, the next setup starts from the first-device form."""
    MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "10.0.0.9",
            CONF_PORT: PORT,
            CONF_AUTH_CARRIER: AUTH_PSK,
            CONF_PSK_PROFILE: PSK_PROFILE_OWNER,
            CONF_PSK_IDENTITY: OWNER_UUID,
            CONF_PSK_KEY: KEY,
        },
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["step_id"] == "user"


class SilentAppliance(PskAppliance):
    """A PSK appliance that never refuses the certificate (some DA_WM_TP1_21
    units, #822): the handshake just times out, unlike the Family Hub's
    unknown_ca. A matching PSK completes as on PskAppliance."""

    def connect(self):
        if self.auth is None:
            raise TimeoutError("handshake timed out")
        super().connect()


class _SilentDiagnostic:
    """The diagnostic handshake sees the same silence: no alert record."""

    alert = None
    outcome = "timeout"
    handshake_msgs: ClassVar[list[str]] = []
    handshake_counts: ClassVar[dict[str, int]] = {}


@pytest.fixture
def silent_appliance(monkeypatch, appliance):
    monkeypatch.setattr(config_flow, "DtlsTransport", SilentAppliance)
    monkeypatch.setattr(config_flow, "_diagnostic_alert", lambda *a, **k: _SilentDiagnostic())
    return SilentAppliance


@pytest.mark.parametrize(
    ("sct", "credentials"),
    [
        (1, ["psk_owner", "psk_peer"]),
        (8, ["fallback_ca"]),
        (None, ["psk_owner", "psk_peer", "fallback_ca"]),
    ],
)
async def test_a_timeout_offers_a_retry_ahead_of_the_credentials(
    hass: HomeAssistant, monkeypatch, silent_appliance, sct, credentials
) -> None:
    """A timeout isn't a refusal, so it gets its own menu whatever the hint:
    a unit holding an old association needs a retry, not a key. The hint
    still narrows the credentials after it."""
    _hint(monkeypatch, CredentialHint(sct=sct))
    result = await _refused(hass)
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "credential_timeout"
    assert result["menu_options"] == ["retry_probe", *credentials]


async def test_retry_probes_the_same_address_again(
    hass: HomeAssistant, monkeypatch, silent_appliance
) -> None:
    _hint(monkeypatch, CredentialHint(sct=None))
    result = await _refused(hass)
    assert result["step_id"] == "credential_timeout"
    # Still silent: the retry lands back on the same menu.
    opened = len(PskAppliance.opened)
    result = await _choose(hass, result, "retry_probe")
    assert result["step_id"] == "credential_timeout"
    assert len(PskAppliance.opened) > opened
    assert {t.port for t in PskAppliance.opened[opened:]} == {PORT}
    # Now it answers, and refuses the certificate: the refused menu.
    monkeypatch.setattr(config_flow, "DtlsTransport", PskAppliance)
    result = await _choose(hass, result, "retry_probe")
    assert result["step_id"] == "credential"


async def test_owner_psk_after_a_timeout_creates_the_entry(
    hass: HomeAssistant, monkeypatch, silent_appliance
) -> None:
    _hint(monkeypatch, CredentialHint(sct=1, owner_uuid=OWNER_UUID))
    result = await _choose(hass, await _refused(hass), "psk_owner")
    assert result["type"] == FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: KEY}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_AUTH_CARRIER] == AUTH_PSK
    assert data[CONF_PSK_PROFILE] == PSK_PROFILE_OWNER
    assert data[CONF_OCF_DEVICE_ID] == DEVICE_ID
    assert data[CONF_PORT] == PORT


def _psk_entry(**extra) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"localthings_{DEVICE_ID}",
        data={
            CONF_HOST: "10.0.0.9",
            CONF_PORT: 41820,
            CONF_AUTH_CARRIER: AUTH_PSK,
            CONF_PSK_PROFILE: PSK_PROFILE_OWNER,
            CONF_PSK_IDENTITY: OWNER_UUID,
            CONF_PSK_KEY: KEY,
            CONF_DEVICE_KEY: DEVICE_ID,
            CONF_OCF_DEVICE_ID: DEVICE_ID,
            **extra,
        },
    )


async def test_reconfigure_a_psk_entry_keeps_its_credential(hass: HomeAssistant, appliance) -> None:
    """Laundry ports move across a power cycle (#435), so reconfigure has to
    reach a PSK entry with its own key and add no certificate to it."""
    entry = _psk_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == MOCK_HOST
    assert entry.data[CONF_PORT] == PORT
    assert CONF_LEAF_CERT_PEM not in entry.data
    assert psk_credentials(entry.data) == (OWNER_UUID, KEY)
    assert all(session.auth is not None for session in PskAppliance.opened)


async def test_reconfigure_a_psk_entry_needs_a_matching_di(hass: HomeAssistant, appliance) -> None:
    entry = _psk_entry()
    entry.add_to_hass(hass)
    PskAppliance.device_id = "0d9c8b7a-6f5e-4d3c-8b2a-19f8e7d6c5b4"
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )
    assert result["errors"] == {"base": "wrong_device"}
    assert entry.data[CONF_HOST] == "10.0.0.9"


class FlatPskAppliance(PskAppliance):
    """A PSK board without /device/0 (an AV board), whose resources answer."""

    _RESOURCES: ClassVar[dict[str, dict]] = {
        "/sec/networkaudio/audio": {"volume": 7},
        "/sec/networkaudio/switch/binary": {"value": True},
    }

    def read(self, path, timeout=15.0, query=()):
        href = "/" + "/".join(path)
        if href == "/oic/d":
            return 0x45, {"di": self.device_id, "rt": ["oic.wk.d", "oic.d.networkaudio"]}
        if href == "/oic/res":
            return 0x45, [{"href": h} for h in self._RESOURCES]
        if href in self._RESOURCES:
            return 0x45, dict(self._RESOURCES[href])
        if href == "/device/0":
            return 0x84, None
        return super().read(path, timeout, query=query)


async def test_a_board_without_device0_is_stored_per_href(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    monkeypatch.setattr(config_flow, "DtlsTransport", FlatPskAppliance)
    _hint(monkeypatch, CredentialHint(sct=1, owner_uuid=OWNER_UUID))
    result = await _choose(hass, await _refused(hass), "psk_owner")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: KEY}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_READ_MODE] == READ_MODE_PER_HREF


@pytest.mark.parametrize(
    ("before", "transport", "after"),
    [
        ({}, FlatPskAppliance, READ_MODE_PER_HREF),
        ({CONF_READ_MODE: READ_MODE_PER_HREF}, PskAppliance, None),
        ({CONF_READ_MODE: READ_MODE_PER_HREF}, FlatPskAppliance, READ_MODE_PER_HREF),
    ],
)
async def test_reconfigure_detects_the_read_mode_again(
    hass: HomeAssistant, monkeypatch, appliance, before, transport, after
) -> None:
    """A new address can be a different board, so setup's detection reruns."""
    monkeypatch.setattr(config_flow, "DtlsTransport", transport)
    entry = _psk_entry(**before)
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data.get(CONF_READ_MODE) == after


def test_psk_alerts_are_not_read_as_a_certificate_rejection() -> None:
    """decrypt_error means "bad certificate" only when one was offered."""
    scan = HostProbe(MOCK_HOST, [PORT], [PORT])
    failure: list[tuple[int, Exception]] = [(PORT, ConnectionError("x"))]
    for alert in ("unknown_psk_identity", "decrypt_error", "bad_record_mac"):
        err = config_flow._classify_handshake_failure(
            MOCK_HOST, scan, failure, {PORT: alert}, psk=True
        )
        assert isinstance(err, config_flow.PskRejected), alert
    err = config_flow._classify_handshake_failure(MOCK_HOST, scan, failure, {PORT: "decrypt_error"})
    assert isinstance(err, config_flow.CertRejected)


async def test_every_psk_screen_links_the_credential_guide(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    """Each PSK screen's text links docs/credential-acquisition.md through
    {guide_url}, so every one of them has to be given it."""
    from custom_components.localthings.const import CREDENTIAL_GUIDE_URL

    _hint(monkeypatch, CredentialHint(sct=1))
    menu = await _refused(hass)
    assert menu["description_placeholders"]["guide_url"] == CREDENTIAL_GUIDE_URL
    form = await _choose(hass, menu, "psk_peer")
    assert form["description_placeholders"]["guide_url"] == CREDENTIAL_GUIDE_URL


async def test_links_only_psk_appliance_sets_per_href_without_ephemeral_port(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    """A Family Hub that answers /device/0 with oic.if.ll links but times out
    on batch oic.if.b finishes setup in per-href mode without latching an
    ephemeral source port."""

    class _LinksOnlyPskAppliance(FlatPskAppliance):
        def read(self, path, timeout=15.0, query=()):
            if list(path) == ["device", "0"]:
                if tuple(query) == ("if=oic.if.ll",):
                    return 0x45, {"links": [{"href": "/sec/networkaudio/switch/binary"}]}
                raise TimeoutError("batch /device/0 timed out")
            return super().read(path, timeout, query=query)

    monkeypatch.setattr(config_flow, "DtlsTransport", _LinksOnlyPskAppliance)
    _hint(monkeypatch, CredentialHint(sct=1, owner_uuid=OWNER_UUID))
    result = await _choose(hass, await _refused(hass), "psk_owner")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: KEY}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY, result.get("errors")
    assert result["data"][CONF_READ_MODE] == READ_MODE_PER_HREF
    assert CONF_EPHEMERAL_SOURCE_PORT not in result["data"]


class _FixedTimeoutPskAppliance(PskAppliance):
    """A PSK board that drops handshakes from the fixed source port."""

    def connect(self):
        if self.auth is not None and self.local_port is not None:
            raise TimeoutError("fixed source port handshake timed out")
        super().connect()


async def test_psk_probe_falls_back_to_ephemeral_port_and_persists_flag(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    """When fixed source port handshake times out, _probe_psk retries on an
    ephemeral port and persists CONF_EPHEMERAL_SOURCE_PORT in entry.data."""
    monkeypatch.setattr(config_flow, "_diagnostic_alert", lambda *a, **k: _SilentDiagnostic())
    monkeypatch.setattr(config_flow, "DtlsTransport", _FixedTimeoutPskAppliance)
    _hint(monkeypatch, CredentialHint(sct=1, owner_uuid=OWNER_UUID))
    result = await _choose(hass, await _refused(hass), "psk_owner")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: KEY}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY, result.get("errors")
    assert result["data"][CONF_EPHEMERAL_SOURCE_PORT] is True
    psk_ports = [s.local_port for s in PskAppliance.opened if s.auth is not None]
    assert len(psk_ports) >= 2
    assert all(isinstance(p, int) for p in psk_ports[:-1])
    assert psk_ports[-1] is None


async def test_psk_wrong_key_does_not_fall_back_to_ephemeral_port(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    """A rejected PSK raises InvalidAuth, not HandshakeTimeout, so it must
    never retry with an ephemeral source port."""
    _hint(monkeypatch, CredentialHint(sct=1))
    result = await _choose(hass, await _refused(hass), "psk_owner")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: "ff" * 16}
    )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "psk_rejected"}
    psk_ports = [s.local_port for s in PskAppliance.opened if s.auth is not None]
    assert len(psk_ports) == 1
    assert isinstance(psk_ports[0], int)


@pytest.mark.parametrize(
    ("before", "host", "transport", "expected"),
    [
        # Fixed port times out on new host -> flag added.
        ({}, MOCK_HOST, _FixedTimeoutPskAppliance, True),
        # Same host skips fixed-port probe (local_port=None) -> existing flag preserved.
        ({CONF_EPHEMERAL_SOURCE_PORT: True}, "10.0.0.9", PskAppliance, True),
        # Different host where fixed port succeeds -> flag removed.
        ({CONF_EPHEMERAL_SOURCE_PORT: True}, MOCK_HOST, PskAppliance, None),
    ],
)
async def test_reconfigure_updates_and_preserves_ephemeral_source_port(
    hass: HomeAssistant, monkeypatch, appliance, before, host, transport, expected
) -> None:
    """Reconfigure on a new host sets CONF_EPHEMERAL_SOURCE_PORT when fixed
    port times out and drops it when fixed port succeeds; reconfiguring on
    the same host preserves the existing flag."""
    scan = HostProbe(host, [PORT], [PORT], advertised=(PORT,))
    monkeypatch.setattr(config_flow.probing, "look", lambda _h: scan)
    monkeypatch.setattr(config_flow, "_diagnostic_alert", lambda *a, **k: _SilentDiagnostic())
    monkeypatch.setattr(config_flow, "DtlsTransport", transport)

    entry = _psk_entry(**before)
    entry.add_to_hass(hass)
    with patch.object(hass.config_entries, "async_schedule_reload"):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: host}
        )

    assert result["type"] == FlowResultType.ABORT, result.get("errors")
    assert result["reason"] == "reconfigure_successful"
    assert entry.data.get(CONF_EPHEMERAL_SOURCE_PORT) is expected


async def test_reconfigure_mfl_entry_preserves_ephemeral_source_port(
    hass: HomeAssistant, monkeypatch, appliance
) -> None:
    """Reconfiguring a certificate MFL entry drops MFL fields when unticked
    without clearing CONF_EPHEMERAL_SOURCE_PORT, and a same-host PSK
    reconfigure drops stale MFL fields while preserving the ephemeral flag."""
    from custom_components.localthings.const import (
        CONF_DTLS_ENGINE,
        CONF_MFL_HREFS,
        CONF_USE_MFL,
        DTLS_ENGINE_MFL,
        READ_MODE_MFL_PER_HREF,
    )

    from .conftest import _probe_result

    # 1. Certificate MFL entry reconfigured to plain: MFL keys dropped,
    #    ephemeral flag preserved because cert probe leaves it None.
    cert_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="localthings_cert_mfl_ephemeral",
        data={
            CONF_HOST: "10.0.0.9",
            CONF_PORT: PORT,
            CONF_CA_CERT_PEM: "CA",
            CONF_CA_KEY_PEM: "CAKEY",
            CONF_LEAF_CERT_PEM: "LEAF",
            CONF_LEAF_KEY_PEM: "LEAFKEY",
            CONF_DEVICE_KEY: "cert-device-key",
            CONF_DTLS_ENGINE: DTLS_ENGINE_MFL,
            CONF_READ_MODE: READ_MODE_MFL_PER_HREF,
            CONF_MFL_HREFS: ["/power/vs/0"],
            CONF_EPHEMERAL_SOURCE_PORT: True,
        },
        version=4,
    )
    cert_entry.add_to_hass(hass)
    with (
        patch.object(
            config_flow, "_probe_and_validate", return_value=_probe_result(recognized=True)
        ),
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        flow = await cert_entry.start_reconfigure_flow(hass)
        flow = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_HOST: MOCK_HOST, CONF_USE_MFL: False}
        )

    assert flow["type"] is FlowResultType.ABORT
    assert flow["reason"] == "reconfigure_successful"
    assert cert_entry.data.get(CONF_EPHEMERAL_SOURCE_PORT) is True
    for key in (CONF_DTLS_ENGINE, CONF_READ_MODE, CONF_MFL_HREFS):
        assert key not in cert_entry.data

    # 2. Same-host PSK reconfigure with stale MFL keys: MFL keys dropped,
    #    ephemeral flag preserved.
    same_host = "10.0.0.9"
    scan = HostProbe(same_host, [PORT], [PORT], advertised=(PORT,))
    monkeypatch.setattr(config_flow.probing, "look", lambda _h: scan)
    psk_entry = _psk_entry(
        **{
            CONF_DTLS_ENGINE: DTLS_ENGINE_MFL,
            CONF_MFL_HREFS: ["/power/vs/0"],
            CONF_EPHEMERAL_SOURCE_PORT: True,
        }
    )
    psk_entry.add_to_hass(hass)
    with patch.object(hass.config_entries, "async_schedule_reload"):
        flow = await psk_entry.start_reconfigure_flow(hass)
        flow = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_HOST: same_host}
        )

    assert flow["type"] is FlowResultType.ABORT
    assert flow["reason"] == "reconfigure_successful"
    assert psk_entry.data.get(CONF_EPHEMERAL_SOURCE_PORT) is True
    for key in (CONF_DTLS_ENGINE, CONF_MFL_HREFS):
        assert key not in psk_entry.data


# --- a key the appliance no longer accepts ----------------------------------

NEW_OWNER = "2b3c4d5e-6f70-4b2c-9dae-bfc1d2e3f4a5"
NEW_KEY = "ffeeddccbbaa99887766554433221100"


def _entry_with_a_refused_key(hass: HomeAssistant, monkeypatch) -> MockConfigEntry:
    entry = _psk_entry(**{CONF_HOST: MOCK_HOST, CONF_PORT: PORT})
    entry.add_to_hass(hass)
    _hold(NEW_OWNER, NEW_KEY)
    _hint(monkeypatch, CredentialHint(owner_uuid=NEW_OWNER))
    return entry


async def _start(hass: HomeAssistant, entry, source: str):
    if source == "reauth":
        return await entry.start_reauth_flow(hass)
    result = await entry.start_reconfigure_flow(hass)
    return await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: MOCK_HOST})


@pytest.mark.parametrize("source", ["reauth", "reconfigure"])
async def test_a_refused_key_is_replaced_in_place(
    hass: HomeAssistant, appliance, monkeypatch, source
) -> None:
    entry = _entry_with_a_refused_key(hass, monkeypatch)
    before = dict(entry.data)

    result = await _start(hass, entry, source)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "psk_owner"

    # The old key again is refused again, and nothing is saved.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: KEY}
    )
    assert result["errors"] == {"base": "psk_rejected"}
    assert dict(entry.data) == before

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: NEW_OWNER, CONF_PSK_KEY: NEW_KEY}
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "psk_replaced"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert psk_credentials(entry.data) == (NEW_OWNER, NEW_KEY)
    unchanged = {k: v for k, v in before.items() if k not in (CONF_PSK_IDENTITY, CONF_PSK_KEY)}
    assert {k: entry.data[k] for k in unchanged} == unchanged


async def test_a_waiting_prompt_shows_the_owner_the_appliance_has_now(
    hass: HomeAssistant, appliance, monkeypatch
) -> None:
    entry = _entry_with_a_refused_key(hass, monkeypatch)
    result = await _start(hass, entry, "reauth")
    readded = "3c4d5e6f-7081-4b2c-9dae-bfc1d2e3f4a5"
    _hint(monkeypatch, CredentialHint(owner_uuid=readded))

    result = await hass.config_entries.flow.async_configure(result["flow_id"])

    schema = result["data_schema"]
    assert schema is not None
    identity = next(k for k in schema.schema if k == CONF_PSK_IDENTITY)
    assert identity.description == {"suggested_value": readded}


@pytest.mark.parametrize("source", ["reauth", "reconfigure"])
async def test_a_key_for_another_appliance_is_not_saved(
    hass: HomeAssistant, appliance, monkeypatch, source
) -> None:
    entry = _entry_with_a_refused_key(hass, monkeypatch)
    before = dict(entry.data)
    appliance.device_id = "7a0b6c1e-5a41-4f7e-9c2d-3b8a1d4e7f11"

    result = await _start(hass, entry, source)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: NEW_OWNER, CONF_PSK_KEY: NEW_KEY}
    )

    assert result["errors"] == {"base": "wrong_device"}
    assert dict(entry.data) == before


async def test_reconfigure_keeps_a_key_that_still_works(
    hass: HomeAssistant, appliance, monkeypatch
) -> None:
    entry = _entry_with_a_refused_key(hass, monkeypatch)
    _hold(OWNER_UUID)

    result = await _start(hass, entry, "reconfigure")

    assert result["reason"] == "reconfigure_successful"
    assert psk_credentials(entry.data) == (OWNER_UUID, KEY)
