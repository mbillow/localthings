"""Polling a device with no /device/0 Collection (registry/flat.py).

Covers the per-href reads, and the setup probe's fallback to them;
test_flat_detection.py covers the read mode stored in the entry.
"""

from __future__ import annotations

import json
import logging
from typing import Any, ClassVar, cast
from unittest.mock import patch

import cbor2
import pytest
from homeassistant.core import HomeAssistant

from custom_components.localthings.config_flow import (
    DeviceInStandby,
    TvServiceOffline,
    UnexpectedResponse,
    _read_device,
)
from custom_components.localthings.const import CONF_DEVICE_TYPE, READ_MODE_PER_HREF
from custom_components.localthings.coordinator import DeviceSilent, LocalThingsCoordinator, _Polled
from custom_components.localthings.observe import MODE_POLL
from custom_components.localthings.registry.by_type import registry_for
from custom_components.localthings.registry.flat import (
    BoardInStandby,
    flat_hrefs,
    iter_resources,
    read_all,
    reads_off,
)
from custom_components.localthings.registry.identity import DeviceIdentity
from custom_components.localthings.transport import DtlsTransport

from .conftest import FakeObserveSession

_LINKS = [
    {"href": "/oic/d", "rt": ["oic.wk.d"]},
    {"href": "/oic/p", "rt": ["oic.wk.p"]},
    {"href": "/oic/res", "rt": ["oic.wk.res"]},
    {"href": "/oic/sec/doxm", "rt": ["oic.r.doxm"]},
    {"href": "/oic/sec/pstat", "rt": ["oic.r.pstat"]},
    {"href": "/device/0", "rt": ["oic.wk.col"]},
    {"href": "/sec/switch/binary", "rt": ["oic.r.switch.binary"]},
    {"href": "/sec/audio", "rt": ["oic.r.audio"]},
    {"href": "/capability/mediaPlayback/main/0", "rt": ["x.com.st.mediaplayer"]},
    # Duplicate links across interfaces, and junk a reader must survive.
    {"href": "/sec/audio", "rt": ["oic.r.audio"], "if": ["oic.if.a"]},
    {"rt": ["oic.wk.col"]},
    "not-a-link",
]

_GETTABLE = ["/capability/mediaPlayback/main/0", "/sec/audio", "/sec/switch/binary"]

_RESOURCES = {
    "/sec/switch/binary": {"value": True},
    "/sec/audio": {"volume": 11, "mute": False},
    "/capability/mediaPlayback/main/0": {"modes": ["stop"]},
}
_RESOURCES_WITH_META = {
    "/sec/switch/binary": {"rt": ["oic.r.switch.binary"], "value": True},
    "/sec/audio": {"rt": ["oic.r.audio"], "if": ["oic.if.a"], "volume": 11, "mute": False},
    "/capability/mediaPlayback/main/0": {"rt": ["x.com.st.mediaplayer"], "modes": ["stop"]},
}


def _identity(links=_LINKS, device_types=("oic.wk.d", "oic.d.networkaudio")) -> DeviceIdentity:
    return DeviceIdentity(
        manufacturer="Samsung Electronics",
        model="HW-TEST",
        name="Test AV",
        serial=None,
        device_id="7b1f0c9e-2a44-4d6b-9f10-4c8e2b5a0d31",
        device_types=device_types,
        raw={"/oic/res": links},
    )


# As the real AV boards answer: /oic/res advertises no /device/0.
_AV_LINKS = [
    link for link in _LINKS if not (isinstance(link, dict) and link.get("href") == "/device/0")
]


class FakeFlatSession:
    """A Transport stand-in whose /oic/res advertises `links` and whose
    property resources come from `resources`; /device/0 answers 4.04."""

    supports_observe = True

    _OIC_P: ClassVar[dict] = {"mnmn": "Samsung Electronics", "mnmo": "HW-TEST"}
    _OIC_D: ClassVar[dict] = {
        "rt": ["oic.wk.d", "oic.d.networkaudio"],
        "di": "7b1f0c9e-2a44-4d6b-9f10-4c8e2b5a0d31",
        "n": "Test AV",
    }

    def __init__(self, resources=None, links=_LINKS, device0_code=0x84):
        self.resources = resources if resources is not None else _RESOURCES
        self.links = links
        self.device0_code = device0_code
        self.reads: list[str] = []

    def read(self, path, timeout=None, query=()):
        href = "/" + "/".join(path)
        self.reads.append(href)
        if list(path) == ["device", "0"]:
            return self.device0_code, None
        if href == "/oic/res":
            return 0x45, self.links
        if href == "/oic/p":
            return 0x45, self._OIC_P
        if href == "/oic/d":
            return 0x45, self._OIC_D
        rep = self.resources.get(href)
        return (0x45, rep) if rep is not None else (0x84, None)

    def pace(self):
        pass

    def diagnostics(self):
        return {}


class _BatchBoard(FakeFlatSession):
    _OIC_D: ClassVar[dict] = {**FakeFlatSession._OIC_D, "rt": ["oic.wk.d", "oic.d.washer"]}


def test_flat_hrefs_keeps_only_pollable_resources() -> None:
    assert flat_hrefs(_LINKS) == _GETTABLE


def test_flat_hrefs_skips_devicelog_file() -> None:
    """/devicelog/file returns a multi-KB diagnostic ZIP and is never read."""
    links = [*_LINKS, {"href": "/devicelog/file"}]
    assert flat_hrefs(links) == _GETTABLE


def test_flat_hrefs_unwraps_a_di_grouped_answer() -> None:
    """The HW-S61B itself answers /oic/res as one {'di', 'links'} entry
    rather than a bare link array."""
    wrapped = [{"di": "7b1f0c9e-2a44-4d6b-9f10-4c8e2b5a0d31", "links": _LINKS}]
    assert flat_hrefs(wrapped) == _GETTABLE


def test_iter_resources_tolerates_gaps() -> None:
    sess = FakeFlatSession(resources={"/sec/audio": {"volume": 3}})
    out = dict(
        iter_resources(
            sess, _GETTABLE, timeout=5.0, budget=20.0, logger=logging.getLogger(__name__)
        )
    )
    assert out == {"/sec/audio": {"volume": 3}}
    assert sess.reads == _GETTABLE


def test_iter_resources_budget_spent_returns_what_it_has() -> None:
    sess = FakeFlatSession()
    out = dict(
        iter_resources(sess, _GETTABLE, timeout=5.0, budget=0.0, logger=logging.getLogger(__name__))
    )
    assert out == {}
    assert sess.reads == []


def test_a_per_href_board_reads_what_oic_res_advertises(hass: HomeAssistant, mock_entry) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = True  # as CONF_READ_MODE sets it
    sess = FakeFlatSession()
    coordinator._session = cast(Any, sess)
    # As the real AV boards answer: /oic/res advertises no /device/0.
    coordinator._identity = _identity(_AV_LINKS)

    resources = coordinator._poll_once()

    assert coordinator._flat is True
    assert resources == _RESOURCES_WITH_META
    # /device/0 was asked exactly once (test_flat_detection.py); every later
    # poll goes straight to the per-href reads.
    coordinator._poll_once()
    assert sess.reads.count("/device/0") == 1
    assert "/oic/sec/doxm" not in sess.reads


def test_a_board_advertising_device0_does_not_go_flat_on_404(
    hass: HomeAssistant, mock_entry
) -> None:
    """A batch board answering 4.04 while it boots is a failed poll."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._session = cast(Any, FakeFlatSession())
    coordinator._identity = _identity(device_types=("oic.wk.d", "oic.d.washer"))

    with pytest.raises(RuntimeError):
        coordinator._poll_once()
    assert coordinator._flat is False


def test_flat_poll_after_discovery_cold_sweep_every_n_cycles(
    hass: HomeAssistant, mock_entry
) -> None:
    """Off-cadence cycles cost one liveness GET; every Nth reads bound and
    cold-tier hrefs, minus hot/warm ones."""
    from types import SimpleNamespace

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = coordinator._read_mode_checked = True
    coordinator._discovered = True
    coordinator._hot_hrefs = ["/sec/audio"]
    coordinator._warm_hrefs = ["/sec/switch/binary"]
    coordinator.bound = cast(
        Any,
        [
            SimpleNamespace(href="/sec/audio"),
            SimpleNamespace(href="/sec/switch/binary"),
            SimpleNamespace(href="/capability/mediaPlayback/main/0"),
        ],
    )
    # A cold-tier capability with no entity: no BoundEntity, still swept.
    coordinator._cold_hrefs = ["/sec/networkaudio/info"]
    resources_map = {
        "/capability/mediaPlayback/main/0": {"modes": ["stop"]},
        "/sec/networkaudio/info": {"x.info": "value"},
    }
    sess = FakeFlatSession(resources=resources_map)
    coordinator._session = cast(Any, sess)

    for _ in range(LocalThingsCoordinator._FLAT_FULL_EVERY_N_POLLS - 1):
        assert coordinator._poll_once() == {}
    assert sess.reads == ["/oic/d"] * (LocalThingsCoordinator._FLAT_FULL_EVERY_N_POLLS - 1)

    resources = coordinator._poll_once()
    assert resources == resources_map
    assert sess.reads[-2:] == ["/capability/mediaPlayback/main/0", "/sec/networkaudio/info"]


def test_late_404_keeps_a_discovered_batch_device(hass: HomeAssistant, mock_entry) -> None:
    """A 4.04 on an already-discovered batch board is a failed poll, not flat."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._discovered = True
    sess = FakeFlatSession()
    coordinator._session = cast(Any, sess)
    coordinator._identity = _identity()

    with pytest.raises(RuntimeError):
        coordinator._poll_once()
    assert coordinator._flat is False


def test_a_board_dozing_in_standby_is_not_discovered(hass: HomeAssistant, mock_entry) -> None:
    """A handshake that completes, then most reads time out: discovering from
    that would register a few entities and drop the rest."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = True
    coordinator._identity = _identity(_AV_LINKS)
    # One of the three advertised resources answers.
    coordinator._session = cast(Any, FakeFlatSession(resources={"/sec/audio": {"volume": 3}}))

    with pytest.raises(DeviceSilent, match="no resource answered"):
        coordinator._poll_once()
    assert coordinator._flat is True


def test_flat_poll_with_every_href_failing_raises(hass: HomeAssistant, mock_entry) -> None:
    """No href answering on a just-connected device means a dead session."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = True
    coordinator._identity = _identity()
    coordinator._session = cast(Any, FakeFlatSession(resources={}))

    with pytest.raises(DeviceSilent, match="no resource answered"):
        coordinator._poll_once()


async def test_flat_device_attempts_observe_like_any_other(hass: HomeAssistant, mock_entry) -> None:
    """A flat device on the default subscribe scope still attempts OBSERVE."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = True
    coordinator._discovered = True
    coordinator._hot_hrefs = ["/sec/audio"]
    coordinator._session = cast(Any, FakeObserveSession())

    await coordinator._attempt_observe_mode()

    assert cast(FakeObserveSession, coordinator._session).subscribed == ["/sec/audio"]
    assert coordinator._observe.mode == MODE_POLL


def test_probe_reads_a_flat_device() -> None:
    """The setup probe also reads /oic/res's hrefs when /device/0 answers 4.04."""
    sess = FakeFlatSession(links=_AV_LINKS)

    info = _read_device(sess, "10.0.0.99", 49154)

    assert info["device_key"] == "7b1f0c9e-2a44-4d6b-9f10-4c8e2b5a0d31"
    assert info["model"] == "HW-TEST"
    assert info["manufacturer"] == "Samsung Electronics"
    # /oic/d's rt is the only route on this family.
    assert info["device_type_recognized"] is True
    assert info["device_type_name"] == "soundbar"
    assert info["read_mode"] == READ_MODE_PER_HREF


def test_probe_of_a_batch_board_still_booting_is_unusable() -> None:
    """A batch board answering 4.04 while it boots answers few of its
    resources either; setup reports it instead of storing it per href."""
    sess = _BatchBoard(resources={"/sec/audio": {"volume": 3}})
    with pytest.raises(UnexpectedResponse, match=r"4\.04"):
        _read_device(sess, "10.0.0.99", 49154)


def test_probe_needs_no_family_flag_to_read_per_href() -> None:
    """Any board without /device/0 that answers its resources is set up per
    href; no registry has to say so first."""
    info = _read_device(_BatchBoard(links=_AV_LINKS), "10.0.0.99", 49154)
    assert info["read_mode"] == READ_MODE_PER_HREF


def test_probe_of_a_collection_board_keeps_the_collection() -> None:
    class _Collection(FakeFlatSession):
        def read(self, path, timeout=None, query=()):
            if list(path) == ["device", "0"]:
                return 0x45, []
            return super().read(path, timeout, query=query)

    assert _read_device(_Collection(), "10.0.0.99", 49154)["read_mode"] is None


def test_probe_flat_device_answering_nothing_is_unusable() -> None:
    sess = FakeFlatSession(resources={}, links=_AV_LINKS)
    with pytest.raises(UnexpectedResponse, match=r"4\.04"):
        _read_device(sess, "10.0.0.99", 49154)


def test_probe_links_only_batch_timeout_retries_once_then_reads_per_href() -> None:
    """Family Hub answers /device/0 links (oic.if.ll) while batch (oic.if.b)
    times out: setup verifies links, retries the batch once, then falls back
    to per-href reads."""

    class _LinksOnlySession(FakeFlatSession):
        def __init__(self) -> None:
            super().__init__(resources=_RESOURCES, links=_AV_LINKS)
            self.device0_calls: list[tuple] = []

        def read(self, path, timeout=None, query=()):
            if list(path) == ["device", "0"]:
                self.device0_calls.append(tuple(query))
                if tuple(query) == ("if=oic.if.ll",):
                    return 0x45, {"links": [{"href": "/sec/switch/binary"}]}
                raise TimeoutError("if=oic.if.b timed out")
            return super().read(path, timeout, query=query)

    sess = _LinksOnlySession()
    result = _read_device(sess, "10.0.0.99", 49154)

    assert result["read_mode"] == READ_MODE_PER_HREF
    assert sess.device0_calls == [(), ("if=oic.if.ll",), ()]


def test_probe_transient_batch_timeout_succeeding_on_retry_keeps_collection() -> None:
    """When the links check succeeds and the single batch retry recovers,
    the device stays in normal Collection mode."""

    class _FlakyBatchSession(FakeFlatSession):
        def __init__(self) -> None:
            super().__init__(resources=_RESOURCES, links=_AV_LINKS)
            self.device0_calls: list[tuple] = []
            self._batch_attempts = 0

        def read(self, path, timeout=None, query=()):
            if list(path) == ["device", "0"]:
                self.device0_calls.append(tuple(query))
                if tuple(query) == ("if=oic.if.ll",):
                    return 0x45, {"links": [{"href": "/sec/switch/binary"}]}
                self._batch_attempts += 1
                if self._batch_attempts == 1:
                    raise TimeoutError("transient batch timeout")
                return 0x45, []
            return super().read(path, timeout, query=query)

    sess = _FlakyBatchSession()
    result = _read_device(sess, "10.0.0.99", 49154)

    assert result["read_mode"] is None
    assert sess.device0_calls == [(), ("if=oic.if.ll",), ()]


def test_probe_dead_device0_timeout_propagates_without_per_href() -> None:
    """A genuine timeout where even oic.if.ll does not answer /device/0 must
    propagate rather than silently switching to per-href."""

    class _DeadSession(FakeFlatSession):
        def read(self, path, timeout=None, query=()):
            if list(path) == ["device", "0"]:
                raise TimeoutError("device timed out")
            return super().read(path, timeout, query=query)

    with pytest.raises(TimeoutError):
        _read_device(_DeadSession(), "10.0.0.99", 49154)


def test_probe_links_only_non_mfl_goes_per_href_and_mfl_skips_links_fallback() -> None:
    """After #1051, a links-only board on the non-MFL path still goes per-href
    (and reports 'links but no batch' if empty), while the MFL branch never
    runs the links-only fallback on a plain TimeoutError."""

    class _LinksOnlySession(FakeFlatSession):
        fragment_limit_hit = False

        def __init__(self, *, resources) -> None:
            super().__init__(resources=resources, links=_AV_LINKS)
            self.device0_calls: list[tuple] = []

        def read(self, path, timeout=None, query=()):
            if list(path) == ["device", "0"]:
                self.device0_calls.append(tuple(query))
                if tuple(query) == ("if=oic.if.ll",):
                    return 0x45, {"links": [{"href": "/sec/switch/binary"}]}
                raise TimeoutError("if=oic.if.b timed out")
            return super().read(path, timeout, query=query)

    non_mfl = _LinksOnlySession(resources=_RESOURCES)
    info = _read_device(non_mfl, "10.0.0.99", 49154, mfl=False)
    assert info["read_mode"] == READ_MODE_PER_HREF
    assert non_mfl.device0_calls == [(), ("if=oic.if.ll",), ()]

    empty_non_mfl = _LinksOnlySession(resources={})
    with pytest.raises(UnexpectedResponse, match="links but no batch"):
        _read_device(empty_non_mfl, "10.0.0.99", 49154, mfl=False)

    mfl_sess = _LinksOnlySession(resources=_RESOURCES)
    with pytest.raises(TimeoutError):
        _read_device(mfl_sess, "10.0.0.99", 49154, mfl=True)
    assert mfl_sess.device0_calls == [()]


def test_probe_links_only_with_real_dtls_transport_retries_and_uses_per_href(
    monkeypatch,
) -> None:
    """End-to-end check with real DtlsTransport: transport.read sends plain GET
    -> {"links": ...} -> if=oic.if.b (which times out and raises TimeoutError);
    setup verifies if=oic.if.ll, retries once, and stores READ_MODE_PER_HREF."""

    class _CoapSession:
        def __init__(self, host, port, **kwargs):
            self.get_calls: list[tuple[list[str], tuple]] = []

        def connect(self, *, cancel=None):
            pass

        def start_reader(self):
            pass

        def pace(self):
            pass

        def close(self):
            pass

        def get(self, path_segs, query=(), timeout=None):
            self.get_calls.append((list(path_segs), tuple(query)))
            href = "/" + "/".join(path_segs)
            if path_segs == ["device", "0"]:
                if tuple(query) == ("if=oic.if.b",):
                    raise TimeoutError("batch not supported")
                return 0x45, cbor2.dumps({"links": [{"href": "/sec/switch/binary"}]})
            if href == "/oic/res":
                return 0x45, cbor2.dumps(_AV_LINKS)
            if href == "/oic/p":
                return 0x45, cbor2.dumps(FakeFlatSession._OIC_P)
            if href == "/oic/d":
                return 0x45, cbor2.dumps(FakeFlatSession._OIC_D)
            rep = _RESOURCES.get(href)
            return (0x45, cbor2.dumps(rep)) if rep is not None else (0x84, b"")

    monkeypatch.setattr("custom_components.localthings.transport.DtlsCoapSession", _CoapSession)
    transport = DtlsTransport("10.0.0.99", 49154, cert_pem="CERT", key_pem="KEY")
    transport.connect()
    coap = cast(_CoapSession, transport._session)
    try:
        result = _read_device(transport, "10.0.0.99", 49154)
    finally:
        transport.close()

    assert result["read_mode"] == READ_MODE_PER_HREF
    device0_queries = [q for p, q in coap.get_calls if p == ["device", "0"]]
    assert device0_queries == [
        (),
        ("if=oic.if.b",),
        ("if=oic.if.ll",),
        (),
        ("if=oic.if.b",),
    ]


def test_flat_liveness_without_an_answer_fails_the_cycle(hass: HomeAssistant, mock_entry) -> None:
    """A soundbar switched off by its own remote: the off-cadence liveness GET gets
    nothing, and the cycle fails at once instead of being taken for a slow
    transfer."""

    class _Silent(FakeFlatSession):
        def read(self, path, timeout=None, query=()):
            raise TimeoutError("no answer")

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = True
    coordinator._discovered = True
    coordinator._session = cast(Any, _Silent())

    with pytest.raises(DeviceSilent, match="liveness"):
        coordinator._poll_once()


def test_advertised_hrefs_survive_a_reconnect_without_identity(
    hass: HomeAssistant, mock_entry
) -> None:
    """Write-only hrefs are known only from /oic/res; a reconnect whose
    identity read failed must not make them unsupported."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._last_oic_res = _AV_LINKS
    coordinator._identity = _identity(links=[])  # the reconnect's /oic/res read failed

    assert coordinator.has_href("/sec/switch/binary")
    assert not coordinator.has_href("/sec/tv/nothing")


def test_flat_reads_keep_no_wifi_secrets_or_onboarding_tokens() -> None:
    links = [{"href": h} for h in ("/WiFiConfResURI", "/CoapCloudConfResURI", "/sec/audio")]
    assert flat_hrefs(links) == ["/WiFiConfResURI", "/sec/audio"]
    sess = FakeFlatSession(
        resources={"/WiFiConfResURI": {"tnn": "HomeNet", "cd": "secret", "wat": "WPA2"}}
    )
    reps = dict(iter_resources(sess, ["/WiFiConfResURI"], timeout=1, logger=logging.getLogger()))
    assert reps["/WiFiConfResURI"] == {"tnn": "wifi", "wat": "WPA2"}


def test_flat_reads_keep_no_network_identity() -> None:
    """The BSSID, and the SSIDs nested in a soundbar's networkInfo, are
    dropped too; what the entities read stays."""
    info = {"ssid": "HomeNet", "bssid": "x", "wifidirectssid": "y", "rssi": 3, "ch": 8}
    sess = FakeFlatSession(
        resources={
            "/WiFiConfResURI": {"tnn": "ethernet", "x.com.samsung.bssid": "x"},
            "/sec/networkaudio/networkInfo": {"x.com.samsung.networkaudio.networkInfo": info},
        }
    )
    reps = dict(
        iter_resources(
            sess,
            ["/WiFiConfResURI", "/sec/networkaudio/networkInfo"],
            timeout=1,
            logger=logging.getLogger(),
        )
    )
    assert reps == {
        "/WiFiConfResURI": {"tnn": "ethernet"},
        "/sec/networkaudio/networkInfo": {
            "x.com.samsung.networkaudio.networkInfo": {"rssi": 3, "ch": 8}
        },
    }


def test_iter_resources_survives_a_failing_pace() -> None:
    """A pace that raises (a session closed underneath) costs that href only."""

    class _BadPace(FakeFlatSession):
        def pace(self):
            raise RuntimeError("no session")

    sess = _BadPace()
    reps = dict(iter_resources(sess, _GETTABLE, timeout=1, logger=logging.getLogger()))
    assert list(reps) == _GETTABLE[:1]


@pytest.mark.parametrize(("family", "failed_update"), [("tv", False), ("soundbar", True)])
async def test_an_off_flat_board_stays_unavailable(
    hass: HomeAssistant, mock_entry, family: str, failed_update: bool
) -> None:
    """Every cycle whose handshake times out counts as dark: none is deferred
    as a slow transfer, which would show the last state as live in between.
    Only a TV's is no failed update, so switching a TV off logs no error."""
    from unittest.mock import AsyncMock, patch

    from homeassistant.helpers.update_coordinator import UpdateFailed

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator.device_type_name = family
    coordinator._flat = coordinator._discovered = True
    coordinator._observe.apply("/sec/audio", {"volume": 3}, source="poll")

    def _off():
        coordinator._handshake_failed = True
        raise TimeoutError("handshake timed out")

    with (
        patch.object(coordinator, "_poll_once", side_effect=_off),
        patch.object(coordinator, "_close_session"),
        patch("custom_components.localthings.coordinator.asyncio.sleep", new_callable=AsyncMock),
    ):
        for cycle in range(1, LocalThingsCoordinator._POLL_TIMEOUT_LIMIT + 2):
            try:
                await coordinator._async_update_data()
            except UpdateFailed:
                coordinator.last_update_success = False
                assert failed_update
            else:
                assert not failed_update
            assert coordinator._failed_cycles == cycle
            assert coordinator.av.unreachable()


@pytest.mark.parametrize("family", ["tv", "soundbar"])
async def test_a_flat_board_never_seen_answering_still_fails(
    hass: HomeAssistant, mock_entry, family: str
) -> None:
    """An offline load starts failed; it stays a failed update until the
    board answers, so the base class logs no false recovery."""
    from unittest.mock import patch

    from homeassistant.helpers.update_coordinator import UpdateFailed

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator.device_type_name = family
    coordinator._flat = coordinator._discovered = True
    coordinator._observe.apply("/sec/audio", {"volume": 3}, source="poll")
    coordinator.last_update_success = False

    def _off():
        coordinator._handshake_failed = True
        raise TimeoutError("handshake timed out")

    with (
        patch.object(coordinator, "_poll_once", side_effect=_off),
        pytest.raises(UpdateFailed),
    ):
        await coordinator._async_update_data()


def test_a_board_back_from_off_is_read_in_full_at_once(hass: HomeAssistant, mock_entry) -> None:
    """The poll that finds it answering again reads everything, not one
    liveness GET: its settings may have changed while it was off."""
    from types import SimpleNamespace

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = coordinator._discovered = coordinator._read_mode_checked = True
    coordinator.bound = cast(Any, [SimpleNamespace(href="/sec/audio")])
    sess = FakeFlatSession()
    coordinator._session = cast(Any, sess)
    coordinator._failed_cycles = 2

    # In the order _async_update_data runs them.
    coordinator._poll_once()
    coordinator._mark_device_answered()
    assert sess.reads == ["/sec/audio"]

    # Back on the usual cadence afterwards.
    coordinator._poll_once()
    assert sess.reads[-1] == "/oic/d"


async def test_flat_subpolls_rotate_so_no_href_is_starved(hass: HomeAssistant, mock_entry) -> None:
    """The budget covers the paced reads plus about two timeouts: hrefs that
    keep timing out at the head of the list mustn't keep the others from ever
    being read."""
    from unittest.mock import AsyncMock, patch

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = True
    coordinator._hot_hrefs = ["/a", "/b", "/c", "/d"]
    coordinator._warm_hrefs = []
    first: list[str] = []

    budgets: list[float] = []

    def _capture(hrefs, **kwargs):
        first.append(hrefs[0])
        budgets.append(kwargs["budget"])

    with (
        patch.object(coordinator, "_poll_hrefs_blocking", side_effect=_capture),
        patch("custom_components.localthings.coordinator.asyncio.sleep", new_callable=AsyncMock),
    ):
        await coordinator._run_subpolls()

    assert set(first) == {"/a", "/b", "/c", "/d"}
    # Four live reads fit, with room for two timeouts.
    assert set(budgets) == {2 * coordinator._FLAT_TIMEOUT_S + 4 * coordinator._FLAT_READ_S}


async def _first_flat_cycle(coordinator, live):
    from unittest.mock import patch

    with (
        patch.object(coordinator, "_poll_once", return_value=live),
        patch.object(coordinator, "_attempt_observe_mode"),
    ):
        await coordinator._async_update_data()


async def test_flat_discovery_without_a_snapshot_is_the_live_read(
    hass: HomeAssistant, mock_entry
) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = True
    coordinator._identity = _identity(_AV_LINKS)
    await _first_flat_cycle(coordinator, _RESOURCES)
    assert not coordinator.registration.retained
    assert coordinator.discovery_resources == coordinator.last_resources


async def test_a_first_flat_cycle_banks_what_did_not_answer(
    hass: HomeAssistant, mock_entry
) -> None:
    """End to end: the new snapshot carries the remembered rep, the state
    cache only what answered."""
    from unittest.mock import patch

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._flat = True
    coordinator._identity = _identity(_AV_LINKS)
    switch = {"rt": ["oic.r.switch.binary"], "value": False}
    await coordinator._snapshot_store.async_save(
        {"resources": {"/sec/switch/binary": switch}, "subdevice_candidates": [], "identity": None}
    )

    with (
        patch.object(coordinator, "_poll_once", return_value={"/sec/audio": {"volume": 9}}),
        patch.object(coordinator, "_attempt_observe_mode"),
    ):
        await coordinator._async_update_data()

    assert "/sec/switch/binary" not in coordinator.last_resources
    stored = await coordinator._snapshot_store.async_load()
    assert stored is not None
    assert stored["resources"]["/sec/switch/binary"] == switch


# ---------------------------------------------------------------------------
# A TV in network standby
# ---------------------------------------------------------------------------

_TV_SWITCH = "/sec/tv/switch/binary"
_TV_LINKS = [
    {"href": "/oic/d", "rt": ["oic.wk.d"]},
    {"href": _TV_SWITCH, "rt": ["oic.r.switch.binary"]},
    {"href": "/sec/tv/audio", "rt": ["oic.r.audio"]},
    {"href": "/sec/tv/channel", "rt": ["x.com.samsung.tv.channel"]},
]
# What a TV dozing in network standby answers: everything but its switch.
_TV_STANDBY = {"/sec/tv/audio": {"volume": 9}, "/sec/tv/channel": {"name": "One"}}
_TV_ON = {**_TV_STANDBY, _TV_SWITCH: {"value": True}}
_TV_STANDBY_META = {
    "/sec/tv/audio": {"rt": ["oic.r.audio"], "volume": 9},
    "/sec/tv/channel": {"rt": ["x.com.samsung.tv.channel"], "name": "One"},
}
_TV_ON_META = {**_TV_STANDBY_META, _TV_SWITCH: {"rt": ["oic.r.switch.binary"], "value": True}}


def _tv(hass: HomeAssistant, mock_entry, resources: dict) -> LocalThingsCoordinator:
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator.device_type_name = "tv"
    coordinator._flat = coordinator._read_mode_checked = True
    coordinator._identity = _identity(_TV_LINKS, ("oic.wk.d", "oic.d.tv"))
    coordinator._session = cast(Any, FakeFlatSession(resources=resources, links=_TV_LINKS))
    return coordinator


def _discovered_tv(hass: HomeAssistant, mock_entry, resources: dict) -> LocalThingsCoordinator:
    from types import SimpleNamespace

    coordinator = _tv(hass, mock_entry, resources)
    coordinator._discovered = True
    coordinator._read_per_href_lock = True
    coordinator._hot_hrefs = [_TV_SWITCH]
    coordinator.bound = cast(
        Any, [SimpleNamespace(href=_TV_SWITCH), SimpleNamespace(href="/sec/tv/audio")]
    )
    return coordinator


def test_a_tv_in_network_standby_is_not_discovered(hass: HomeAssistant, mock_entry) -> None:
    """Most of it answers, so the half rule alone would discover it, without
    the entities on its power switch."""
    coordinator = _tv(hass, mock_entry, _TV_STANDBY)
    with pytest.raises(DeviceSilent, match="no resource answered"):
        coordinator._poll_once()

    coordinator._session = cast(Any, FakeFlatSession(resources=_TV_ON, links=_TV_LINKS))
    assert coordinator._poll_once() == _TV_ON_META


def test_a_family_without_an_awake_href_needs_only_half(hass: HomeAssistant, mock_entry) -> None:
    coordinator = _tv(hass, mock_entry, _TV_STANDBY)
    coordinator.device_type_name = "soundbar"
    assert coordinator._poll_once() == _TV_STANDBY_META


def test_the_liveness_read_of_a_tv_is_its_switch(hass: HomeAssistant, mock_entry) -> None:
    """Off the full-sweep cadence the switch is the one GET, and its answer is
    kept; a TV answering /oic/d but not it is in standby, so off."""
    coordinator = _discovered_tv(hass, mock_entry, _TV_ON)
    assert coordinator._poll_once() == {_TV_SWITCH: {"rt": ["oic.r.switch.binary"], "value": True}}
    sess = cast(FakeFlatSession, coordinator._session)
    assert sess.reads == [_TV_SWITCH]

    coordinator._session = cast(Any, FakeFlatSession(resources=_TV_STANDBY, links=_TV_LINKS))
    with pytest.raises(DeviceSilent, match="liveness"):
        coordinator._poll_once()


def test_a_full_sweep_without_the_switch_fails(hass: HomeAssistant, mock_entry) -> None:
    """The poll after failed cycles reads the (hot) switch first, and a TV
    that answers everything else stays off; one that reads on is read in
    full by the next poll."""
    coordinator = _discovered_tv(hass, mock_entry, _TV_STANDBY)
    coordinator._failed_cycles = 1
    with pytest.raises(RuntimeError, match="network standby"):
        coordinator._poll_once()

    coordinator._session = cast(Any, FakeFlatSession(resources=_TV_ON, links=_TV_LINKS))
    assert coordinator._poll_once() == {_TV_SWITCH: {"rt": ["oic.r.switch.binary"], "value": True}}
    coordinator._failed_cycles = 0  # as _mark_device_answered leaves it
    # The rest of a TV's sweep is read after the poll, one href per lock hold.
    polled = coordinator._poll_once()
    assert polled == {_TV_SWITCH: {"rt": ["oic.r.switch.binary"], "value": True}}
    assert isinstance(polled, _Polled)
    assert polled.deferred == ["/sec/tv/audio"]


def test_the_switch_is_not_required_once_nothing_is_bound_to_it(
    hass: HomeAssistant, mock_entry
) -> None:
    from types import SimpleNamespace

    coordinator = _discovered_tv(hass, mock_entry, _TV_STANDBY)
    coordinator.bound = cast(Any, [SimpleNamespace(href="/sec/tv/audio")])
    coordinator._failed_cycles = 1
    assert coordinator._poll_once() == {"/sec/tv/audio": {"rt": ["oic.r.audio"], "volume": 9}}


def test_setup_probe_of_a_tv_in_network_standby_is_unusable() -> None:
    class _TvBoard(FakeFlatSession):
        _OIC_D: ClassVar[dict] = {**FakeFlatSession._OIC_D, "rt": ["oic.wk.d", "oic.d.tv"]}

    with pytest.raises(UnexpectedResponse):
        _read_device(_TvBoard(resources=_TV_STANDBY, links=_TV_LINKS), "10.0.0.99", 49154)
    info = _read_device(_TvBoard(resources=_TV_ON, links=_TV_LINKS), "10.0.0.99", 49154)
    assert info["device_type_name"] == "tv"


def test_a_full_sweep_reads_the_switch_first(hass: HomeAssistant, mock_entry) -> None:
    """Hrefs that time out go last; the switch can't be among them, or a TV
    that is on would run out of budget and read as in standby."""
    coordinator = _discovered_tv(hass, mock_entry, _TV_ON)
    coordinator._failed_cycles = 1
    coordinator._unconfirmed = {"/sec/tv/audio": "/sec/tv/audio"}

    coordinator._poll_once()

    sess = cast(FakeFlatSession, coordinator._session)
    assert sess.reads[0] == _TV_SWITCH


# What the TV answers during its periodic wake from standby: its switch, off.
_TV_STANDBY_OFF = {**_TV_STANDBY, _TV_SWITCH: {"value": False}}


@pytest.mark.parametrize(
    ("rep", "off"),
    [({"value": False}, True), ({"value": True}, False), ({}, False), ({"value": None}, False)],
)
def test_only_an_explicit_off_is_standby(rep: dict, off: bool) -> None:
    """A switch answer without a value says nothing about power."""
    assert reads_off(rep) is off


@pytest.mark.parametrize(
    ("family", "skipped"),
    [("tv", True), ("monitor", True), ("projector", True), ("soundbar", False)],
)
def test_a_tv_does_not_read_its_unanswered_resources(family: str, skipped: bool) -> None:
    """Each would only wait out a read timeout in every TV discovery, and a
    monitor and a projector inherit that from the TV registry; other families read them, and
    they still count as advertised."""
    unread = ["/sec/tv/remotecontrol", "/sec/tv/launchnativeapp", "/autoreconnect/ap"]
    hrefs = [*unread, "/sec/tv/showmenu", "/sec/tv/uicontrol"]
    board = FakeFlatSession(
        resources={h: {"v": 1} for h in hrefs}, links=[{"href": h} for h in hrefs]
    )

    found = read_all(
        board,
        board.links,
        logger=logging.getLogger(__name__),
        unread=registry_for(family).unread_hrefs,
    )

    assert set(found) == set(hrefs) - (set(unread) if skipped else set())
    assert set(flat_hrefs(board.links)) == set(hrefs)


@pytest.mark.parametrize("failed_cycles", [0, 1], ids=["liveness", "full-sweep"])
def test_a_tv_whose_switch_reads_off_is_in_standby(
    hass: HomeAssistant, mock_entry, failed_cycles: int
) -> None:
    """The switch answering off ends the poll after that one read, and the
    off is kept for the media player."""
    coordinator = _discovered_tv(hass, mock_entry, _TV_STANDBY_OFF)
    coordinator._failed_cycles = failed_cycles

    # No entities to push the kept answer to here.
    with patch.object(coordinator, "_schedule_push"), pytest.raises(BoardInStandby):
        coordinator._poll_once()

    sess = cast(FakeFlatSession, coordinator._session)
    assert sess.reads == [_TV_SWITCH]
    assert coordinator.resource(_TV_SWITCH) == {"rt": ["oic.r.switch.binary"], "value": False}


def test_a_tv_whose_switch_reads_off_is_not_discovered(hass: HomeAssistant, mock_entry) -> None:
    """One read, not a pass over every advertised href."""
    coordinator = _tv(hass, mock_entry, _TV_STANDBY_OFF)

    with pytest.raises(BoardInStandby):
        coordinator._poll_once()

    sess = cast(FakeFlatSession, coordinator._session)
    assert [href for href in sess.reads if not href.startswith("/oic/")] == [_TV_SWITCH]


def test_setup_probe_of_a_tv_whose_switch_reads_off_is_unusable() -> None:
    class _TvBoard(FakeFlatSession):
        _OIC_D: ClassVar[dict] = {**FakeFlatSession._OIC_D, "rt": ["oic.wk.d", "oic.d.tv"]}

    board = _TvBoard(resources=_TV_STANDBY_OFF, links=_TV_LINKS)
    with pytest.raises(DeviceInStandby):
        _read_device(board, "10.0.0.99", 49154)
    assert "/sec/tv/audio" not in board.reads


@pytest.mark.parametrize(
    ("status", "error"),
    [("offline", TvServiceOffline), ("online", UnexpectedResponse), (None, UnexpectedResponse)],
)
@pytest.mark.parametrize("family", ["oic.d.tv", "x.com.st.d.monitor"])
def test_setup_names_a_tv_whose_smartthings_service_is_off(family, status, error) -> None:
    """Every /sec/tv/* read fails while the TV is on; only connectioninfo
    says why (#1186)."""

    class _TvBoard(FakeFlatSession):
        _OIC_D: ClassVar[dict] = {**FakeFlatSession._OIC_D, "rt": ["oic.wk.d", family]}

    info = "" if status is None else json.dumps({"online_status": status})
    board = _TvBoard(
        resources={
            "/devicelog/connectioninfo": {"x.com.samsung.devicelog.connectioninfo": info},
        },
        links=[*_TV_LINKS, {"href": "/devicelog/connectioninfo"}],
    )
    with pytest.raises(error):
        _read_device(board, "10.0.0.99", 49154)


def test_advertised_hrefs_follow_a_new_oic_res_answer(hass: HomeAssistant, mock_entry) -> None:
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._identity = _identity(links=[])
    coordinator._last_oic_res = [{"href": "/sec/a"}]
    assert coordinator.has_href("/sec/a")

    coordinator._last_oic_res = [{"href": "/sec/b"}]
    assert coordinator.has_href("/sec/b")
    assert not coordinator.has_href("/sec/a")


async def test_the_snapshot_keeps_the_last_good_oic_res(hass: HomeAssistant, mock_entry) -> None:
    """A reconnect whose /oic/res read failed mustn't bank an identity
    without it: an offline load would lose the write-only hrefs."""
    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._identity = _identity(links=[])
    coordinator._last_oic_res = _AV_LINKS

    await coordinator._async_save_snapshot({"/sec/audio": {"volume": 1}}, [])

    stored = await coordinator._snapshot_store.async_load()
    assert stored is not None
    assert stored["identity"]["raw"]["/oic/res"] == _AV_LINKS


def test_a_collection_poll_on_a_session_gone_quiet_is_silent(
    hass: HomeAssistant, mock_entry
) -> None:
    """A timed-out poll whose session no longer answers is the device gone
    quiet, logged without a traceback (coordinator._ROUTINE_UNREACHABLE)."""

    class _Quiet(FakeFlatSession):
        def read(self, path, timeout=None, query=()):
            raise TimeoutError("timed out")

    coordinator = LocalThingsCoordinator(hass, mock_entry)
    coordinator._discovered = coordinator._read_mode_checked = True
    coordinator._session = cast(Any, _Quiet())

    with (
        patch.object(coordinator, "_session_answers", return_value=False),
        pytest.raises(DeviceSilent, match="no longer answers"),
    ):
        coordinator._poll_once()


def test_discovery_paces_after_the_awake_read(hass: HomeAssistant, mock_entry) -> None:
    """The switch read is followed by the rate limiter's pause before the rest."""
    events: list[str] = []

    class _Paced(FakeFlatSession):
        def read(self, path, timeout=None, query=()):
            events.append("/" + "/".join(path))
            return super().read(path, timeout, query=query)

        def pace(self):
            events.append("pace")

    board = _Paced(resources=_TV_ON, links=_TV_LINKS)
    read_all(board, _TV_LINKS, logger=logging.getLogger(__name__), awake=_TV_SWITCH)

    assert events[:2] == [_TV_SWITCH, "pace"]
    assert events.count(_TV_SWITCH) == 1


def test_a_full_sweep_reads_the_awake_href_once_then_paces(hass: HomeAssistant, mock_entry) -> None:
    events: list[str] = []

    class _Paced(FakeFlatSession):
        def read(self, path, timeout=None, query=()):
            events.append("/" + "/".join(path))
            return super().read(path, timeout, query=query)

        def pace(self):
            events.append("pace")

    coordinator = _discovered_tv(hass, mock_entry, _TV_ON)
    coordinator._hot_hrefs = []
    coordinator._session = cast(Any, _Paced(resources=_TV_ON, links=_TV_LINKS))
    coordinator.av.coming_on.full_read_due = True  # the poll after a TV came back: a full sweep

    polled = coordinator._poll_flat_blocking(coordinator._session)

    assert events == [_TV_SWITCH]
    assert isinstance(polled, _Polled)
    assert _TV_SWITCH not in polled.deferred

    # A family read in full under one hold paces after its awake read.
    events.clear()
    coordinator._read_per_href_lock = False
    coordinator.av.coming_on.full_read_due = True
    coordinator._poll_flat_blocking(coordinator._session)

    assert events[:2] == [_TV_SWITCH, "pace"]
    assert events.count(_TV_SWITCH) == 1


def test_a_tv_discovery_skips_its_unread_hrefs(hass: HomeAssistant, mock_entry) -> None:
    links = [*_TV_LINKS, {"href": "/sec/tv/remotecontrol"}]
    coordinator = _tv(hass, mock_entry, _TV_ON)
    coordinator._identity = _identity(links, ("oic.wk.d", "oic.d.tv"))
    coordinator._session = cast(Any, FakeFlatSession(resources=_TV_ON, links=links))

    assert coordinator._poll_once() == _TV_ON_META

    sess = cast(FakeFlatSession, coordinator._session)
    assert "/sec/tv/remotecontrol" not in sess.reads
    assert coordinator.has_href("/sec/tv/remotecontrol")


def test_read_all_backfills_missing_rt_if_and_empty_command_anchors() -> None:
    """OIC 1.1 TVs omit rt/if on default GETs and return empty 2.05 bodies on
    command anchors; /oic/res metadata restores both without overriding fields
    reported by the board itself or accepting empty state resources."""
    links = [
        {"href": "/sec/tv/switch/binary", "rt": ["oic.r.switch.binary"], "if": ["oic.if.a"]},
        {"href": "/sec/tv/audio", "rt": ["oic.r.audio"], "if": ["oic.if.a"]},
        {"href": "/sec/tv/audio", "rt": ["x.extra.audio"], "if": ["oic.if.baseline"]},
        {"href": "/sec/tv/mode/sound", "rt": ["x.com.samsung.tv.mode"], "if": ["oic.if.a"]},
        {"href": "/sec/tv/uicontrol", "rt": ["x.com.samsung.tv.uicontrol"], "if": ["oic.if.a"]},
        {"href": "/sec/tv/channel", "rt": ["x.com.samsung.tv.channel"], "if": ["oic.if.a"]},
        {"href": "/sec/tv/launchapp", "rt": [], "if": [""]},
    ]

    class _Oic11Board(FakeFlatSession):
        def read(self, path, timeout=None, query=()):
            href = "/" + "/".join(path)
            if href in ("/sec/tv/uicontrol", "/sec/tv/channel", "/sec/tv/launchapp"):
                return 0x45, None
            return super().read(path, timeout, query=query)

    board = _Oic11Board(
        resources={
            "/sec/tv/switch/binary": {"value": True},
            # Explicit baseline-only `if` (Smart Monitor standby) and explicit `rt` are preserved.
            "/sec/tv/audio": {"if": ["oic.if.baseline"], "volume": 10},
            "/sec/tv/mode/sound": {"rt": ["custom.rt"], "x.com.samsung.tv.currentMode": "Standard"},
        },
        links=links,
    )
    tv_reg = registry_for("tv")
    found = read_all(
        board,
        links,
        logger=logging.getLogger(__name__),
        awake="/sec/tv/switch/binary",
        empty_ok=tv_reg.empty_hrefs,
    )
    assert found["/sec/tv/switch/binary"] == {
        "rt": ["oic.r.switch.binary"],
        "if": ["oic.if.a"],
        "value": True,
    }
    assert found["/sec/tv/audio"] == {
        "rt": ["oic.r.audio", "x.extra.audio"],
        "if": ["oic.if.baseline"],
        "volume": 10,
    }
    assert found["/sec/tv/mode/sound"] == {
        "rt": ["custom.rt"],
        "if": ["oic.if.a"],
        "x.com.samsung.tv.currentMode": "Standard",
    }
    assert found["/sec/tv/uicontrol"] == {
        "rt": ["x.com.samsung.tv.uicontrol"],
        "if": ["oic.if.a"],
    }
    # State resources and malformed metadata (even on an empty_ok href) are never synthesized.
    assert "/sec/tv/channel" not in found
    assert "/sec/tv/launchapp" not in found


def test_empty_205_on_awake_switch_never_establishes_liveness() -> None:
    """An empty 2.05 on the awake href must fail discovery even if listed in empty_ok."""
    links = [
        {"href": _TV_SWITCH, "rt": ["oic.r.switch.binary"], "if": ["oic.if.a"]},
        {"href": "/sec/tv/audio", "rt": ["oic.r.audio"], "if": ["oic.if.a"]},
    ]

    class _EmptySwitch(FakeFlatSession):
        def read(self, path, timeout=None, query=()):
            if "/" + "/".join(path) == _TV_SWITCH:
                return 0x45, None
            return super().read(path, timeout, query=query)

    board = _EmptySwitch(resources={"/sec/tv/audio": {"volume": 10}}, links=links)
    found = read_all(
        board,
        links,
        logger=logging.getLogger(__name__),
        awake=_TV_SWITCH,
        empty_ok=frozenset({_TV_SWITCH}),
    )
    assert found == {}


def test_a_tv_known_only_from_its_entry_skips_its_unread_hrefs(
    hass: HomeAssistant, mock_entry
) -> None:
    """Before discovery the family comes from the entry, as on every start."""
    hass.config_entries.async_update_entry(
        mock_entry, data={**mock_entry.data, CONF_DEVICE_TYPE: "tv"}
    )
    links = [*_TV_LINKS, {"href": "/sec/tv/remotecontrol"}]
    coordinator = _tv(hass, mock_entry, _TV_ON)
    coordinator.device_type_name = None
    coordinator._identity = _identity(links, ("oic.wk.d", "oic.d.tv"))
    coordinator._session = cast(Any, FakeFlatSession(resources=_TV_ON, links=links))

    coordinator._poll_once()

    assert "/sec/tv/remotecontrol" not in cast(FakeFlatSession, coordinator._session).reads


def test_setup_of_a_tv_skips_its_unread_hrefs() -> None:
    class _TvBoard(FakeFlatSession):
        _OIC_D: ClassVar[dict] = {**FakeFlatSession._OIC_D, "rt": ["oic.wk.d", "oic.d.tv"]}

    board = _TvBoard(resources=_TV_ON, links=[*_TV_LINKS, {"href": "/sec/tv/remotecontrol"}])

    _read_device(board, "10.0.0.99", 49154)

    assert "/sec/tv/remotecontrol" not in board.reads
    assert "/sec/tv/audio" in board.reads
