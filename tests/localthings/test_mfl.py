"""Certificate entries on max_fragment_length (#504).

Covers choosing the engine, the setup fallback that stores it, reading
/device/0 first and the per-href fallback when it can't fit, and the
backoff for hrefs whose reply never arrives.
"""

from __future__ import annotations

import logging
from typing import Any, cast

import cbor2
import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry
from smartthings_local.errors import FragmentLimitTimeoutError
from smartthings_local.protocol.auth import CertificateAuth, FragmentingCertificateAuth

from custom_components.localthings import config_flow
from custom_components.localthings.const import (
    CONF_DTLS_ENGINE,
    CONF_LEAF_CERT_PEM,
    CONF_LEAF_KEY_PEM,
    CONF_MFL_HREFS,
    CONF_READ_MODE,
    DOMAIN,
    DTLS_ENGINE_MFL,
    READ_MODE_MFL_PER_HREF,
)
from custom_components.localthings.coordinator import DeviceSilent, LocalThingsCoordinator
from custom_components.localthings.probing import HostProbe
from custom_components.localthings.registry import mfl
from custom_components.localthings.registry.by_type import registry_for
from custom_components.localthings.registry.mfl import (
    SOURCE_OIC_RES,
    SOURCE_REGISTRY,
    SOURCE_REMEMBERED,
    SOURCE_RT_QUERY,
    HrefBackoff,
    candidate_hrefs,
    iter_reconnecting,
    registry_rts,
    rt_query_key,
)
from custom_components.localthings.session import authentication_provider_from_entry
from custom_components.localthings.transport import DtlsTransport

from .conftest import ENTRY_DATA, MOCK_DEVICE_KEY, MOCK_HOST

_LOG = logging.getLogger(__name__)
_WASHER = registry_for("washer")


@pytest.fixture(scope="module")
def leaf() -> tuple[str, str]:
    return config_flow._mint_self_signed("ab0b0ac4-aae9-4958-a04d-8ec36fe1b2f9")


# -- engine selection ---------------------------------------------------------


def test_an_mfl_entry_gets_the_fragmenting_engine(leaf) -> None:
    data = {**ENTRY_DATA, CONF_LEAF_CERT_PEM: leaf[0], CONF_LEAF_KEY_PEM: leaf[1]}

    assert type(authentication_provider_from_entry(data)) is CertificateAuth
    provider = authentication_provider_from_entry({**data, CONF_DTLS_ENGINE: DTLS_ENGINE_MFL})
    assert isinstance(provider, FragmentingCertificateAuth)


# -- backoff ------------------------------------------------------------------


def test_backoff_doubles_to_an_hour_and_an_answer_clears_it() -> None:
    now = [0.0]
    backoff = HrefBackoff(clock=lambda: now[0])

    backoff.failed("/course/vs/0")
    assert backoff.blocked("/course/vs/0")
    now[0] = 59.0
    assert backoff.blocked("/course/vs/0")
    now[0] = 61.0
    assert not backoff.blocked("/course/vs/0")

    backoff.failed("/course/vs/0")
    assert backoff.snapshot() == {"/course/vs/0": 120}
    for _ in range(10):
        backoff.failed("/course/vs/0")
    assert backoff.snapshot() == {"/course/vs/0": 3600}

    backoff.answered("/course/vs/0")
    assert not backoff.blocked("/course/vs/0")
    assert backoff.snapshot() == {}


# -- where a per-href read's hrefs come from ----------------------------------


class _Board:
    """A transport whose /device/0 never fits, and whose `too_big` hrefs take
    the session with them, as fredrikbae measured on TP1X boards (#504)."""

    def __init__(self, resources, *, links=None, rt_answers=None, too_big=()):
        self.resources = resources
        self.links = links
        self.rt_answers = rt_answers or {}
        self.too_big = set(too_big)
        self.reads: list[str] = []
        self.connects = 0
        self.fragment_limit_hit = False
        self.last_fragment_limit_href: str | None = None
        self.negotiated_fragment_length = 1024

    def connect(self):
        self.connects += 1
        self.fragment_limit_hit = False

    def close(self):
        pass

    def pace(self):
        pass

    def read(self, path, timeout=None, query=()):
        href = "/" + "/".join(path)
        self.reads.append(href + (f"?{query[0]}" if query else ""))
        if self.fragment_limit_hit:
            raise TimeoutError("session lost")
        if href == "/oic/res":
            if query:
                answer = self.rt_answers.get(query[0])
                return (0x45, answer) if answer else (0x84, None)
            if self.links is None:
                self._lose(href)
            return 0x45, self.links
        if href == "/device/0" or href in self.too_big:
            self._lose(href)
        if href == "/oic/p":
            return 0x45, {"mnmn": "Samsung Electronics"}
        if href == "/oic/d":
            return 0x45, {"rt": ["oic.wk.d", "oic.d.washer"], "di": MOCK_DEVICE_KEY}
        rep = self.resources.get(href)
        return (0x45, rep) if rep is not None else (0x84, None)

    def _lose(self, href):
        self.fragment_limit_hit = True
        self.last_fragment_limit_href = href
        raise FragmentLimitTimeoutError(1024)


def test_a_full_oic_res_comes_first_and_the_registry_fills_in() -> None:
    board = _Board({}, links=[{"href": "/unknown/vs/0"}, {"href": "/oic/sec/doxm"}])

    sources = candidate_hrefs(
        board,
        links=board.links,
        registry=_WASHER,
        remembered=["/remembered/vs/0", "/unknown/vs/0"],
        logger=_LOG,
    )

    assert sources["/unknown/vs/0"] == SOURCE_OIC_RES
    assert sources["/remembered/vs/0"] == SOURCE_REMEMBERED
    assert "/oic/sec/doxm" not in sources
    registry_hrefs = {h for h, s in sources.items() if s == SOURCE_REGISTRY}
    assert registry_hrefs and registry_hrefs <= set(_WASHER.capabilities)
    # A full /oic/res is the whole list it has; filtered queries add nothing.
    assert not any("?" in read for read in board.reads)


def test_without_oic_res_filtered_queries_still_find_unknown_hrefs() -> None:
    rts = registry_rts(_WASHER)
    assert rts
    board = _Board({}, rt_answers={f"rt={rts[0]}": [{"href": "/not/in/registry/vs/0"}]})

    sources = candidate_hrefs(board, links=[], registry=_WASHER, logger=_LOG)

    assert sources["/not/in/registry/vs/0"] == SOURCE_RT_QUERY
    assert sum(1 for read in board.reads if "?rt=" in read) == len(rts)


def test_a_reply_that_doesnt_fit_costs_a_session_not_the_list() -> None:
    board = _Board({"/a/vs/0": {"v": 1}, "/c/vs/0": {"v": 3}}, too_big=["/b/vs/0"])

    out = dict(
        iter_reconnecting(
            board, ["/a/vs/0", "/b/vs/0", "/c/vs/0"], timeout=1.0, budget=30.0, logger=_LOG
        )
    )

    assert out == {"/a/vs/0": {"v": 1}, "/c/vs/0": {"v": 3}}
    assert board.connects == 1
    assert board.reads == ["/a/vs/0", "/b/vs/0", "/c/vs/0"]


# -- setup --------------------------------------------------------------------


def test_setup_reads_device0_first_and_keeps_the_batch_when_it_fits() -> None:
    batch = [{"href": "/power/vs/0", "rep": {"x.com.samsung.da.power": "On"}}]

    class _Fits(_Board):
        def read(self, path, timeout=None, query=()):
            if list(path) == ["device", "0"]:
                self.reads.append("/device/0")
                return 0x45, batch
            return super().read(path, timeout, query)

    board = _Fits({}, links=[])
    info = config_flow._read_device(board, MOCK_HOST, 49154, mfl=True)

    assert info["read_mode"] is None
    assert info["dtls_engine"] == DTLS_ENGINE_MFL
    assert info["mfl_hrefs"] is None
    assert board.reads.count("/device/0") == 1
    assert not any("?rt=" in read for read in board.reads)


def test_setup_falls_back_to_per_href_when_device0_doesnt_fit() -> None:
    board = _Board(
        {
            "/power/vs/0": {"x.com.samsung.da.power": "On"},
            "/information/vs/0": {"x.com.samsung.da.modelNum": "DA_WM_TP2_20_COMMON|1|2"},
        },
        links=[{"href": "/power/vs/0"}, {"href": "/information/vs/0"}],
        too_big=["/course/vs/0"],
    )

    info = config_flow._read_device(board, MOCK_HOST, 49154, mfl=True)

    assert info["read_mode"] == READ_MODE_MFL_PER_HREF
    assert info["dtls_engine"] == DTLS_ENGINE_MFL
    assert info["negotiated_fragment_length"] == 1024
    assert "/power/vs/0" in info["mfl_hrefs"]
    # One new session after /device/0, one after the oversized course list.
    assert board.connects == 2


def _scan() -> HostProbe:
    return HostProbe(MOCK_HOST, [49154], [49154], None)


@pytest.fixture
def handshakes(monkeypatch):
    """`_handshake_and_read` answers per `mfl`: an exception, or info."""
    calls: list[bool] = []
    outcomes: dict[bool, Any] = {}

    def fake(host, scan, cert_pem, key_pem, local_port=None, *, psk=None, mfl=False, **_):
        calls.append(mfl)
        outcome = outcomes[mfl]
        if isinstance(outcome, Exception):
            raise outcome
        return {"port": 49154, "dtls_engine": DTLS_ENGINE_MFL if mfl else None}

    monkeypatch.setattr(config_flow.probing, "look", lambda host: _scan())
    monkeypatch.setattr(config_flow, "_handshake_and_read", fake)
    monkeypatch.setattr(config_flow, "MFL_FALLBACK_SETTLE_S", 0.0)
    return calls, outcomes


def _probe(**kwargs) -> dict:
    return config_flow._probe_and_validate(MOCK_HOST, existing_leaf=("CERT", "KEY"), **kwargs)


def test_a_plain_handshake_that_works_never_tries_mfl(handshakes) -> None:
    calls, outcomes = handshakes
    outcomes[False] = None

    assert _probe()["dtls_engine"] is None
    assert calls == [False]


def test_mfl_is_stored_only_when_it_succeeds_after_a_plain_timeout(handshakes) -> None:
    calls, outcomes = handshakes
    outcomes[False] = config_flow.HandshakeTimeout("plain timed out")
    outcomes[True] = None

    assert _probe()["dtls_engine"] == DTLS_ENGINE_MFL
    assert calls == [False, True]


def test_both_timing_out_reports_the_plain_timeout(handshakes) -> None:
    calls, outcomes = handshakes
    plain = config_flow.HandshakeTimeout("plain timed out")
    outcomes[False] = plain
    outcomes[True] = config_flow.HandshakeTimeout("mfl timed out")

    with pytest.raises(config_flow.HandshakeTimeout) as err:
        _probe()
    assert err.value is plain
    assert calls == [False, True]


def test_the_checkbox_goes_straight_to_mfl(handshakes) -> None:
    calls, outcomes = handshakes
    outcomes[True] = config_flow.HandshakeTimeout("mfl timed out")

    with pytest.raises(config_flow.HandshakeTimeout):
        _probe(mfl=True)
    assert calls == [True]


def test_entry_fields_for_an_mfl_probe() -> None:
    assert config_flow._mfl_fields({"dtls_engine": None, "mfl_hrefs": None}) == {}
    assert config_flow._mfl_fields({"dtls_engine": DTLS_ENGINE_MFL, "mfl_hrefs": ["/a"]}) == {
        CONF_DTLS_ENGINE: DTLS_ENGINE_MFL,
        CONF_MFL_HREFS: ["/a"],
    }


# -- transport ----------------------------------------------------------------


class _LibrarySession:
    negotiated_fragment_length = 1024

    def __init__(self, too_big=("/course/vs/0",), survives=False):
        self.too_big = set(too_big)
        self.survives = survives
        self.lost = False
        self.gets: list[str] = []

    def pace(self):
        pass

    def get(self, path, query=(), timeout=10.0, **caps):
        href = "/" + "/".join(path)
        self.gets.append(href)
        if self.lost:
            raise TimeoutError
        if href in self.too_big:
            self.lost = not self.survives
            raise FragmentLimitTimeoutError(1024)
        return 0x45, b"\xa0"


def test_the_transport_backs_off_an_href_that_didnt_fit() -> None:
    backoff = HrefBackoff()
    transport = DtlsTransport(MOCK_HOST, 49154, auth=cast(Any, object()), href_backoff=backoff)
    session = _LibrarySession()
    transport._session = cast(Any, session)

    assert transport.read(["power", "vs", "0"], timeout=1.0) == (0x45, {})
    with pytest.raises(FragmentLimitTimeoutError):
        transport.read(["course", "vs", "0"], timeout=1.0)
    assert transport.fragment_limit_hit
    assert transport.last_fragment_limit_href == "/course/vs/0"
    assert backoff.blocked("/course/vs/0")
    # The session is gone: nothing more is asked of it.
    with pytest.raises(TimeoutError):
        transport.read(["power", "vs", "0"], timeout=1.0)
    assert session.gets == ["/power/vs/0", "/course/vs/0", "/oic/d"]

    # On the next session the backed-off href answers 4.04 without being asked.
    transport.fragment_limit_hit = False
    assert transport.read(["course", "vs", "0"], timeout=1.0) == (0x84, None)
    assert session.gets == ["/power/vs/0", "/course/vs/0", "/oic/d"]


def test_a_session_that_still_answers_is_kept() -> None:
    """#1269: a dryer's session outlived the read that got no answer."""
    backoff = HrefBackoff()
    transport = DtlsTransport(MOCK_HOST, 49154, auth=cast(Any, object()), href_backoff=backoff)
    transport._session = cast(Any, _LibrarySession(survives=True))

    with pytest.raises(FragmentLimitTimeoutError):
        transport.read(["course", "vs", "0"], timeout=1.0)
    assert not transport.fragment_limit_hit
    assert backoff.blocked("/course/vs/0")
    assert transport.read(["power", "vs", "0"], timeout=1.0) == (0x45, {})


def test_a_poll_keeps_a_session_that_outlived_device0(hass: HomeAssistant) -> None:
    coordinator = LocalThingsCoordinator(hass, _mfl_entry(hass))
    transport = DtlsTransport(MOCK_HOST, 49154, auth=cast(Any, object()))
    transport._session = cast(Any, _LibrarySession(too_big=["/device/0"], survives=True))
    coordinator._session = transport

    with pytest.raises(FragmentLimitTimeoutError):
        coordinator._poll_once()
    assert coordinator._session is transport
    assert coordinator._fragment_limit_polls == 1


def test_a_filtered_query_the_session_outlived_is_backed_off() -> None:
    board = _Board({})
    read = board.read

    def unanswered(path, timeout=None, query=()):
        if query:
            raise FragmentLimitTimeoutError(1024)
        return read(path, timeout, query)

    board.read = cast(Any, unanswered)
    backoff = HrefBackoff()
    candidate_hrefs(board, links=[], registry=_WASHER, logger=_LOG, backoff=backoff)

    assert all(backoff.blocked(rt_query_key(rt)) for rt in mfl.registry_rts(_WASHER))


def test_a_collection_is_never_backed_off() -> None:
    backoff = HrefBackoff()
    transport = DtlsTransport(MOCK_HOST, 49154, auth=cast(Any, object()), href_backoff=backoff)
    session = _LibrarySession(too_big=["/device/0"])
    transport._session = cast(Any, session)

    with pytest.raises(FragmentLimitTimeoutError):
        transport.read(["device", "0"], timeout=1.0)
    assert not backoff.blocked("/device/0")


# -- coordinator --------------------------------------------------------------


def _mfl_entry(hass: HomeAssistant, **data) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**ENTRY_DATA, CONF_DTLS_ENGINE: DTLS_ENGINE_MFL, **data},
        unique_id=f"localthings_{MOCK_DEVICE_KEY}",
        version=4,
    )
    entry.add_to_hass(hass)
    return entry


def test_an_mfl_per_href_board_reads_like_an_appliance(hass: HomeAssistant) -> None:
    entry = _mfl_entry(hass, **{CONF_READ_MODE: READ_MODE_MFL_PER_HREF})
    coordinator = LocalThingsCoordinator(hass, entry)

    assert coordinator._flat and coordinator._mfl_reads
    assert not coordinator._av_flat
    assert coordinator._href_backoff is not None


def test_discovery_reads_every_source_and_retries_after_one_doesnt_fit(
    hass: HomeAssistant,
) -> None:
    entry = _mfl_entry(
        hass,
        **{CONF_READ_MODE: READ_MODE_MFL_PER_HREF, CONF_MFL_HREFS: ["/remembered/vs/0"]},
    )
    coordinator = LocalThingsCoordinator(hass, entry)
    coordinator._read_mode_checked = True
    board = _Board(
        {"/remembered/vs/0": {"v": 1}, "/power/vs/0": {"x.com.samsung.da.power": "On"}},
        links=[{"href": "/power/vs/0"}],
        too_big=["/course/vs/0"],
    )
    coordinator._session = cast(Any, board)
    coordinator._last_oic_res = [{"href": "/power/vs/0"}]
    coordinator.device_type_name = "washer"

    # Discovering from part of a list would register part of the appliance.
    with pytest.raises(DeviceSilent):
        coordinator._read_mfl_candidates(board)
    assert coordinator._mfl_sources["/remembered/vs/0"] == SOURCE_REMEMBERED

    board.too_big.clear()
    board.fragment_limit_hit = False
    results = coordinator._read_mfl_candidates(board)
    # Mostly 4.04s from the registry, and no "half of them answered" rule.
    assert results == {
        "/remembered/vs/0": {"v": 1},
        "/power/vs/0": {"x.com.samsung.da.power": "On"},
    }
    diag = coordinator.fragment_length_diagnostics()
    assert diag["engine"] == DTLS_ENGINE_MFL
    assert diag["href_sources"][SOURCE_OIC_RES] == 1


def test_device0_that_keeps_not_fitting_moves_the_entry_per_href(
    hass: HomeAssistant, monkeypatch
) -> None:
    entry = _mfl_entry(hass)
    coordinator = LocalThingsCoordinator(hass, entry)
    monkeypatch.setattr(coordinator, "_connect_session", lambda: None)

    for attempt in range(coordinator._MFL_SWITCH_AFTER):
        coordinator._session = cast(Any, _Board({}, links=[]))
        with pytest.raises(FragmentLimitTimeoutError):
            coordinator._poll_once()
        assert coordinator._session is None
        assert coordinator._flat is (attempt == coordinator._MFL_SWITCH_AFTER - 1)

    assert coordinator._mfl_reads and coordinator._read_mode_checked


async def test_the_switch_is_stored_and_undone_by_a_batch(hass: HomeAssistant) -> None:
    entry = _mfl_entry(hass, **{CONF_MFL_HREFS: ["/a/vs/0"]})
    coordinator = LocalThingsCoordinator(hass, entry)

    coordinator._flat = coordinator._mfl_reads = True
    coordinator._persist_read_mode()
    assert entry.data[CONF_READ_MODE] == READ_MODE_MFL_PER_HREF

    # _device0_answers proved the Collection fits after all.
    coordinator._flat = coordinator._mfl_reads = False
    coordinator._persist_read_mode()
    assert CONF_READ_MODE not in entry.data
    assert CONF_MFL_HREFS not in entry.data
    assert entry.data[CONF_DTLS_ENGINE] == DTLS_ENGINE_MFL


# -- the flow -----------------------------------------------------------------


async def test_the_setup_checkbox_reaches_the_probe_and_the_entry(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.localthings.const import CONF_HOST, CONF_USE_MFL

    from .conftest import _probe_result

    result = {
        **_probe_result(recognized=True),
        "dtls_engine": DTLS_ENGINE_MFL,
        "read_mode": READ_MODE_MFL_PER_HREF,
        "mfl_hrefs": ["/power/vs/0"],
    }
    with patch.object(config_flow, "_probe_and_validate", return_value=result) as probe:
        flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        flow = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_HOST: MOCK_HOST, CONF_USE_MFL: True}
        )

    assert flow["type"] is FlowResultType.CREATE_ENTRY
    assert probe.call_args.args[5] is True
    data = flow["result"].data
    assert data[CONF_DTLS_ENGINE] == DTLS_ENGINE_MFL
    assert data[CONF_READ_MODE] == READ_MODE_MFL_PER_HREF
    assert data[CONF_MFL_HREFS] == ["/power/vs/0"]


async def test_unticking_in_reconfigure_goes_back_to_a_plain_handshake(
    hass: HomeAssistant,
) -> None:
    from unittest.mock import patch

    from homeassistant.data_entry_flow import FlowResultType

    from custom_components.localthings.const import CONF_HOST, CONF_USE_MFL

    from .conftest import _probe_result

    entry = _mfl_entry(
        hass, **{CONF_READ_MODE: READ_MODE_MFL_PER_HREF, CONF_MFL_HREFS: ["/power/vs/0"]}
    )
    with (
        patch.object(
            config_flow, "_probe_and_validate", return_value=_probe_result(recognized=True)
        ) as probe,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        flow = await entry.start_reconfigure_flow(hass)
        schema = flow["data_schema"]
        assert schema is not None
        suggested = {
            str(key): key.description["suggested_value"]
            for key in schema.schema
            if key.description and "suggested_value" in key.description
        }
        assert suggested[CONF_USE_MFL] is True
        flow = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {CONF_HOST: MOCK_HOST, CONF_USE_MFL: False}
        )

    assert flow["type"] is FlowResultType.ABORT
    assert flow["reason"] == "reconfigure_successful"
    assert probe.call_args.args[5] is False
    for key in (CONF_DTLS_ENGINE, CONF_READ_MODE, CONF_MFL_HREFS):
        assert key not in entry.data


# -- losing a session to a filtered query or a reconnect ----------------------


def test_a_filtered_query_that_doesnt_fit_is_backed_off_and_the_rest_go_on() -> None:
    rts = registry_rts(_WASHER)
    board = _Board(
        {},
        rt_answers={f"rt={rts[-1]}": [{"href": "/found/late/vs/0"}]},
        too_big=[],
    )
    lost = f"rt={rts[0]}"
    read = board.read

    def read_losing_first(path, timeout=None, query=()):
        if query and query[0] == lost and board.connects == 0:
            board.reads.append(f"/oic/res?{lost}")
            board._lose("/oic/res")
        return read(path, timeout, query)

    board.read = cast(Any, read_losing_first)
    backoff = HrefBackoff()

    sources = candidate_hrefs(
        board,
        links=[],
        registry=_WASHER,
        logger=_LOG,
        backoff=backoff,
        reconnect=lambda: (board.connect(), True)[1],
    )

    assert board.connects == 1
    assert sources["/found/late/vs/0"] == SOURCE_RT_QUERY
    assert backoff.blocked(rt_query_key(rts[0]))
    # The next discovery doesn't ask it again while it's backed off.
    board.reads.clear()
    candidate_hrefs(board, links=[], registry=_WASHER, logger=_LOG, backoff=backoff)
    assert f"/oic/res?{lost}" not in board.reads


def test_without_a_reconnect_the_queries_stop_at_a_lost_session() -> None:
    board = _Board({})
    board.rt_answers = {}
    read = board.read

    def lose_on_query(path, timeout=None, query=()):
        if query:
            board.reads.append("?")
            board._lose("/oic/res")
        return read(path, timeout, query)

    board.read = cast(Any, lose_on_query)
    candidate_hrefs(board, links=[], registry=_WASHER, logger=_LOG)

    assert board.reads == ["?"]
    assert board.fragment_limit_hit


def test_filtered_queries_share_one_time_budget(monkeypatch) -> None:
    monkeypatch.setattr(mfl, "_RT_QUERY_BUDGET_S", 0.0)
    board = _Board({})

    sources = candidate_hrefs(board, links=[], registry=_WASHER, logger=_LOG)

    assert not any("?rt=" in read for read in board.reads)
    assert set(sources.values()) == {SOURCE_REGISTRY}


class _GoneAfterLoss(_Board):
    """A board that steps off Wi-Fi after a reply over the fragment length."""

    def connect(self):
        if self.fragment_limit_hit:
            self.connects += 1
            raise TimeoutError("handshake timed out")
        super().connect()


def test_a_board_that_doesnt_come_back_ends_the_list_with_what_was_read(monkeypatch) -> None:
    monkeypatch.setattr(mfl, "RECONNECT_SETTLE_S", 0.0)
    board = _GoneAfterLoss({"/a/vs/0": {"v": 1}, "/c/vs/0": {"v": 3}}, too_big=["/b/vs/0"])

    out = dict(
        iter_reconnecting(
            board, ["/a/vs/0", "/b/vs/0", "/c/vs/0"], timeout=1.0, budget=30.0, logger=_LOG
        )
    )

    assert out == {"/a/vs/0": {"v": 1}}
    # Tried twice, the second after the settle.
    assert board.connects == 2


def test_setup_reports_a_timeout_when_the_board_doesnt_come_back(monkeypatch) -> None:
    monkeypatch.setattr(mfl, "RECONNECT_SETTLE_S", 0.0)
    board = _GoneAfterLoss({}, links=[])

    with pytest.raises(config_flow.HandshakeTimeout):
        config_flow._read_device(board, MOCK_HOST, 49154, mfl=True)


def test_setup_reads_a_board_without_device0_as_mfl_per_href() -> None:
    class _NoCollection(_Board):
        def read(self, path, timeout=None, query=()):
            if list(path) == ["device", "0"]:
                self.reads.append("/device/0")
                return 0x84, None
            return super().read(path, timeout, query)

    board = _NoCollection(
        {
            "/power/vs/0": {"x.com.samsung.da.power": "On"},
            "/information/vs/0": {"x.com.samsung.da.modelNum": "DA_WM_TP2_20_COMMON|1|2"},
        },
        links=[{"href": "/power/vs/0"}, {"href": "/information/vs/0"}],
        too_big=["/course/vs/0"],
    )

    info = config_flow._read_device(board, MOCK_HOST, 49154, mfl=True)

    assert info["read_mode"] == READ_MODE_MFL_PER_HREF
    assert "/power/vs/0" in info["mfl_hrefs"]
    # The oversized course list cost a session, not the rest of the list.
    assert board.connects == 1


def test_a_reused_leaf_rejected_on_the_fallback_is_reminted(handshakes, monkeypatch) -> None:
    calls, outcomes = handshakes
    outcomes[False] = config_flow.HandshakeTimeout("plain timed out")
    outcomes[True] = config_flow.CertRejected("reused leaf")
    monkeypatch.setattr(config_flow, "_mint_preferred", lambda *_: ("NEW", "KEY"))
    real = config_flow._handshake_and_read

    def fresh_leaf_works(
        host, scan, cert_pem, key_pem, local_port=None, *, psk=None, mfl=False, **_
    ):
        if cert_pem == "NEW":
            outcomes[True] = None
        return real(host, scan, cert_pem, key_pem, local_port, psk=psk, mfl=mfl)

    monkeypatch.setattr(config_flow, "_handshake_and_read", fresh_leaf_works)

    info = _probe()

    assert info["dtls_engine"] == DTLS_ENGINE_MFL
    assert info["leaf_cert_pem"] == "NEW"
    assert calls == [False, True, True]


def test_identity_and_liveness_reads_are_never_backed_off() -> None:
    backoff = HrefBackoff()
    transport = DtlsTransport(MOCK_HOST, 49154, auth=cast(Any, object()), href_backoff=backoff)
    transport._session = cast(Any, _LibrarySession(too_big=["/oic/d"]))

    with pytest.raises(FragmentLimitTimeoutError):
        transport.read(["oic", "d"], timeout=1.0)
    assert not backoff.blocked("/oic/d")


# -- the coordinator treats it as an appliance --------------------------------


def test_an_mfl_appliance_isnt_unreachable_like_a_tv(hass: HomeAssistant) -> None:
    entry = _mfl_entry(hass, **{CONF_READ_MODE: READ_MODE_MFL_PER_HREF})
    coordinator = LocalThingsCoordinator(hass, entry)
    coordinator._failed_cycles = 1
    coordinator._discovered = True

    assert not coordinator.av.unreachable()
    # Its handshake timeout is deferred like any appliance's.
    assert coordinator._defer_reconnect_for(TimeoutError("handshake"))


def test_hrefs_skipped_while_backed_off_are_retried_and_remembered(
    hass: HomeAssistant,
) -> None:
    entry = _mfl_entry(hass, **{CONF_READ_MODE: READ_MODE_MFL_PER_HREF})
    coordinator = LocalThingsCoordinator(hass, entry)
    backoff = coordinator._href_backoff
    assert backoff is not None
    backoff.failed("/course/vs/0")
    board = _Board(
        {"/power/vs/0": {"x.com.samsung.da.power": "On"}, "/course/vs/0": {"v": 1}},
        links=[{"href": "/power/vs/0"}, {"href": "/course/vs/0"}],
    )

    class _Skipping(_Board):
        def read(self, path, timeout=None, query=()):
            href = "/" + "/".join(path)
            if backoff.blocked(href):
                return 0x84, None
            return super().read(path, timeout, query)

    board.__class__ = _Skipping
    coordinator._session = cast(Any, board)
    coordinator._last_oic_res = board.links or []
    coordinator.device_type_name = "washer"

    results = coordinator._read_mfl_candidates(board)

    assert "/course/vs/0" not in results
    assert coordinator._mfl_retry_hrefs == ["/course/vs/0"]

    # Once its backoff lapses, a sweep reads it and it leaves the retry list.
    backoff.answered("/course/vs/0")
    coordinator._discovered = True
    coordinator._failed_cycles = 1  # a full sweep
    assert coordinator._poll_flat_blocking(board)["/course/vs/0"] == {"v": 1}
    assert coordinator._mfl_retry_hrefs == []


def _slow_board(monkeypatch, coordinator, resources, *, silent=(), read_s=2.6):
    """A board whose session outlives everything, on a clock its reads advance:
    a missing or silent href takes `read_s`, one it serves none."""
    from types import SimpleNamespace

    from custom_components.localthings.registry import flat

    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], sleep=lambda _s: None)
    monkeypatch.setattr(flat, "time", clock)
    coordinator._href_backoff = HrefBackoff(clock=lambda: now[0])

    class _Slow(_LibrarySession):
        def get(self, path, query=(), timeout=10.0, **caps):
            href = "/" + "/".join(path)
            self.gets.append(href)
            if href == "/oic/d":
                return 0x45, b"\xa0"
            if href in resources:
                return 0x45, cbor2.dumps(resources[href])
            now[0] += read_s
            if href in silent:
                raise FragmentLimitTimeoutError(1024)
            return 0x84, b""

    session = _Slow()
    transport = DtlsTransport(
        MOCK_HOST, 49154, auth=cast(Any, object()), href_backoff=coordinator._href_backoff
    )
    transport._session = cast(Any, session)
    coordinator._session = transport
    coordinator.device_type_name = "washer"
    return transport, session, now


def test_discovery_cut_short_by_its_budget_goes_on_in_the_sweeps(
    hass: HomeAssistant, monkeypatch
) -> None:
    coordinator = LocalThingsCoordinator(
        hass,
        _mfl_entry(
            hass,
            **{CONF_READ_MODE: READ_MODE_MFL_PER_HREF, CONF_MFL_HREFS: ["/washer/vs/0"]},
        ),
    )
    links = [{"href": "/a/silent/vs/0"}, {"href": "/power/vs/0"}]
    registry_last = sorted(h for h in _WASHER.capabilities if mfl.readable(h))[-1]
    served = {"/power/vs/0": {"v": 1}, "/washer/vs/0": {"v": 2}, registry_last: {"v": 3}}
    transport, session, now = _slow_board(
        monkeypatch, coordinator, served, silent=["/a/silent/vs/0"]
    )
    coordinator._last_oic_res = links

    results = coordinator._read_mfl_candidates(transport)

    # What an earlier read found is read before the budget goes on misses.
    assert {"/power/vs/0", "/washer/vs/0"} <= results.keys()
    assert registry_last not in results
    # Its 60 s backoff lapsed during the pass, and it's still retried.
    assert "/a/silent/vs/0" in coordinator._mfl_retry_hrefs
    assert registry_last in coordinator._mfl_retry_hrefs
    # A 4.04 settles an href.
    missing = next(h for h in session.gets if h not in served and h in _WASHER.capabilities)
    assert missing not in coordinator._mfl_retry_hrefs

    coordinator._discovered = True
    coordinator._failed_cycles = 1
    coordinator._cold_hrefs = ["/power/vs/0"]
    found: dict[str, dict] = {}
    for _ in range(20):
        found.update(coordinator._poll_flat_blocking(transport))
        now[0] += 120
    assert found[registry_last] == {"v": 3}
    assert coordinator._mfl_retry_hrefs == ["/a/silent/vs/0"]


def test_a_missing_href_is_backed_off_only_under_a_fragment_length(monkeypatch) -> None:
    for length, blocked in ((1024, True), (None, False)):
        backoff = HrefBackoff()
        transport = DtlsTransport(MOCK_HOST, 49154, auth=cast(Any, object()), href_backoff=backoff)
        session = _LibrarySession()
        monkeypatch.setattr(session, "negotiated_fragment_length", length)
        monkeypatch.setattr(session, "get", lambda *_a, **_k: (0x84, b""))
        transport._session = cast(Any, session)

        assert transport.read(["nope", "vs", "0"], timeout=1.0)[0] == 0x84
        assert backoff.blocked("/nope/vs/0") is blocked


async def test_discovered_hrefs_are_added_to_the_entry(hass: HomeAssistant) -> None:
    entry = _mfl_entry(
        hass, **{CONF_READ_MODE: READ_MODE_MFL_PER_HREF, CONF_MFL_HREFS: ["/a/vs/0"]}
    )
    coordinator = LocalThingsCoordinator(hass, entry)

    coordinator._persist_mfl_hrefs(["/b/vs/0"])

    assert entry.data[CONF_MFL_HREFS] == ["/a/vs/0", "/b/vs/0"]


def test_a_robot_vacuums_plumbing_is_read_only_when_listed_and_its_wifi_never() -> None:
    from custom_components.localthings.registry.by_type.robot_vacuum import REGISTRY

    wifi, reset = "/WiFiConfResURI", "/da/softreset/vs/0"
    board = _Board({}, links=[{"href": wifi}, {"href": reset}])

    listed = candidate_hrefs(
        board, links=board.links, registry=REGISTRY, remembered=[wifi], logger=_LOG
    )
    assert listed[reset] == SOURCE_OIC_RES
    assert "/relocal/pause/vs/0" not in listed
    assert wifi not in listed

    unlisted = candidate_hrefs(_Board({}), links=[], registry=REGISTRY, logger=_LOG)
    assert not {wifi, reset} & set(unlisted)
    assert "x.com.samsung.da.debug" not in registry_rts(REGISTRY)
    # Nothing an entity needs is left to the board's own list.
    for href in REGISTRY.advertised_only_hrefs:
        assert not any(cap.entities for cap in REGISTRY.capabilities[href])
