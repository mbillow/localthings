"""Finding appliances on the network instead of asking for an address (#1404).

`probing.scan` looks at every address of the subnets Home Assistant is on;
the config flow's empty-address submission runs it and offers what answered.
"""

from __future__ import annotations

import ipaddress
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings import config_flow as cf
from custom_components.localthings import probing
from custom_components.localthings.const import CONF_HOST, CONF_USE_MFL, DOMAIN


def test_targets_are_the_subnets_other_hosts():
    hosts = probing.scan_targets("192.168.1.10", 24, skip=["192.168.1.20"])

    assert len(hosts) == 252
    assert "192.168.1.10" not in hosts and "192.168.1.20" not in hosts
    assert hosts[0] == "192.168.1.1" and hosts[-1] == "192.168.1.254"


def test_a_wide_subnet_is_cut_to_the_24_around_the_address():
    hosts = probing.scan_targets("10.1.7.9", 16)

    assert len(hosts) == 253
    assert {host.rsplit(".", 1)[0] for host in hosts} == {"10.1.7"}


def test_a_point_to_point_link_has_its_peer_and_a_host_route_nobody():
    assert probing.scan_targets("10.0.0.1", 31) == ["10.0.0.0"]
    assert probing.scan_targets("10.0.0.1", 32) == []


def test_a_range_gives_its_hosts_less_the_skipped():
    network = ipaddress.IPv4Network("192.168.20.0/30")

    assert probing.range_targets(network) == ["192.168.20.1", "192.168.20.2"]
    assert probing.range_targets(network, ["192.168.20.1"]) == ["192.168.20.2"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("192.168.20.0/24", "192.168.20.0/24"),
        ("192.168.20.77/24", "192.168.20.0/24"),
        ("10.0.0.0/22", "10.0.0.0/22"),
    ],
)
def test_text_with_a_prefix_is_a_range(text, expected):
    assert str(cf._ipv4_range(text)) == expected


@pytest.mark.parametrize("text", ["192.168.20.5", "samsung.local", "192.168.20.0/33", "fe80::/64"])
def test_anything_else_is_not_a_range(text):
    assert cf._ipv4_range(text) is None


def test_scan_keeps_only_what_answered_in_address_order():
    answers = {
        "10.0.0.30": probing.ScanHit("10.0.0.30", "RF-A"),
        "10.0.0.4": probing.ScanHit("10.0.0.4"),
    }
    with patch.object(
        probing, "_scan_one", side_effect=lambda host, cancel=None: answers.get(host)
    ):
        found = probing.scan(["10.0.0.30", "10.0.0.9", "10.0.0.4"])

    assert [hit.host for hit in found] == ["10.0.0.4", "10.0.0.30"]


def _probe(responders):
    return patch(
        "smartthings_local.protocol.dtls_probe.probe_dtls_ports",
        return_value=SimpleNamespace(responder_ports=responders),
    )


def test_a_dtls_answer_makes_a_hit_and_names_the_model():
    with (
        _probe((49154,)),
        patch.object(probing, "_legacy_http_open", return_value=False),
        patch.object(probing, "_discover_advertised_ports", return_value=((49154,), 5683)),
        patch.object(
            probing,
            "_read_plaintext_identity",
            return_value=probing.PlaintextIdentity(
                device_id="x",
                model="DA_WM_TP2_20_COMMON|20260041|20010002011411A602",
                vendor_id="",
                firmware="",
                name="Washer",
            ),
        ),
    ):
        assert probing._scan_one("10.0.0.7") == probing.ScanHit("10.0.0.7", "DA_WM_TP2_20_COMMON")


def test_the_legacy_bridge_alone_makes_a_hit():
    with (
        _probe(()),
        patch.object(probing, "_legacy_http_open", return_value=True),
        patch.object(probing, "_discover_advertised_ports", side_effect=OSError),
    ):
        assert probing._scan_one("10.0.0.8") == probing.ScanHit("10.0.0.8", "")


def test_a_bare_dtls_answer_is_a_hit_that_did_not_identify_itself():
    """Other devices answer a ClientHello with an alert, so it is not proof."""
    with (
        _probe((49154,)),
        patch.object(probing, "_legacy_http_open", return_value=False),
        patch.object(probing, "_discover_advertised_ports", return_value=((), None)),
    ):
        assert probing._scan_one("10.0.0.6") == probing.ScanHit("10.0.0.6", "", identified=False)


def test_a_scan_that_was_cancelled_looks_at_nothing():
    cancel = threading.Event()
    cancel.set()

    with patch.object(probing, "_legacy_http_open") as legacy, _probe((49154,)) as dtls:
        assert probing.scan(["10.0.0.7", "10.0.0.8"], cancel) == []

    legacy.assert_not_called()
    dtls.assert_not_called()


@pytest.mark.parametrize(
    ("text", "private"),
    [
        ("10.0.0.0/8", True),
        ("172.16.0.0/12", True),
        ("172.31.5.0/24", True),
        ("192.168.20.0/24", True),
        ("172.32.0.0/24", False),
        ("11.0.0.0/24", False),
        ("8.8.8.0/24", False),
        ("192.168.0.0/15", False),
        ("0.0.0.0/0", False),
    ],
)
def test_only_private_ranges_can_be_scanned(text, private):
    assert probing.is_private_range(ipaddress.IPv4Network(text)) is private


def test_a_subnet_outside_private_space_has_nothing_to_scan():
    assert probing.scan_targets("203.0.113.9", 24) == []


def test_silence_is_not_a_hit():
    with _probe(()), patch.object(probing, "_legacy_http_open", return_value=False):
        assert probing._scan_one("10.0.0.9") is None


def _adapters():
    return [
        {"enabled": True, "ipv4": [{"address": "192.168.1.2", "network_prefix": 24}]},
        {"enabled": False, "ipv4": [{"address": "172.17.0.1", "network_prefix": 16}]},
    ]


async def _submit_empty(hass: HomeAssistant, found):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with (
        patch.object(cf.network, "async_get_adapters", return_value=_adapters()),
        patch.object(cf.probing, "scan", return_value=found) as scan,
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_HOST: ""})
    return result, scan


async def test_an_empty_address_scans_and_offers_what_answered(
    hass: HomeAssistant, enable_custom_integrations
):
    MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.168.1.50"}).add_to_hass(hass)

    result, scan = await _submit_empty(hass, [probing.ScanHit("192.168.1.20", "DW60")])

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "scan_results"
    hosts = scan.call_args.args[0]
    # Not this machine, not a configured appliance, and not a disabled adapter.
    assert "192.168.1.2" not in hosts and "192.168.1.50" not in hosts
    assert not any(host.startswith("172.17.") for host in hosts)
    config = result["data_schema"].schema[CONF_HOST].config
    assert config["options"] == [{"value": "192.168.1.20", "label": "192.168.1.20 (DW60)"}]
    # Tick boxes: several appliances can be picked at once.
    assert config["multiple"] is True and config["mode"] == "list"


async def test_a_scan_that_finds_nothing_returns_to_the_form_with_a_reason(
    hass: HomeAssistant, enable_custom_integrations
):
    result, _scan = await _submit_empty(hass, [])

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "scan_empty"}


async def test_the_address_picked_from_a_scan_is_set_up_as_if_typed(
    hass: HomeAssistant, enable_custom_integrations
):
    result, _scan = await _submit_empty(hass, [probing.ScanHit("192.168.1.20")])

    with patch.object(
        cf.LocalThingsConfigFlow, "async_step_user", return_value={"type": FlowResultType.ABORT}
    ) as user:
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: ["192.168.1.20"]}
        )

    user.assert_awaited_once_with({CONF_HOST: "192.168.1.20"})


async def test_max_fragment_length_ticked_before_a_scan_reaches_the_picked_address(
    hass: HomeAssistant, enable_custom_integrations
):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with (
        patch.object(cf.network, "async_get_adapters", return_value=_adapters()),
        patch.object(cf.probing, "scan", return_value=[probing.ScanHit("192.168.1.20")]),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "", CONF_USE_MFL: True}
        )
    with patch.object(
        cf, "_probe_and_validate", side_effect=cf.CannotConnect("no answer")
    ) as probe:
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: ["192.168.1.20"]}
        )

    host, use_mfl = probe.call_args.args[0], probe.call_args.args[5]
    assert (host, use_mfl) == ("192.168.1.20", True)


async def test_several_picked_appliances_continue_one_and_wait_the_rest_under_discovered(
    hass: HomeAssistant, enable_custom_integrations
):
    hits = [probing.ScanHit(f"192.168.1.{n}") for n in (20, 21, 22)]
    result, _scan = await _submit_empty(hass, hits)

    with patch.object(
        cf.LocalThingsConfigFlow, "async_step_user", return_value={"type": FlowResultType.ABORT}
    ) as user:
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: ["192.168.1.20", "192.168.1.21", "192.168.1.22"]}
        )
        await hass.async_block_till_done()

    user.assert_awaited_once_with({CONF_HOST: "192.168.1.20"})
    waiting = {
        flow["context"]["title_placeholders"]["host"]: flow
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == "integration_discovery"
    }
    assert sorted(waiting) == ["192.168.1.21", "192.168.1.22"]
    assert all(flow["step_id"] == "scan_confirm" for flow in waiting.values())


async def test_a_waiting_appliance_continues_with_its_own_address(
    hass: HomeAssistant, enable_custom_integrations
):
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_INTEGRATION_DISCOVERY},
        data={CONF_HOST: "192.168.1.21"},
    )
    assert result["step_id"] == "scan_confirm"
    assert result["description_placeholders"] == {"host": "192.168.1.21"}

    with patch.object(
        cf.LocalThingsConfigFlow, "async_step_user", return_value={"type": FlowResultType.ABORT}
    ) as user:
        await hass.config_entries.flow.async_configure(result["flow_id"], {})

    user.assert_awaited_once_with({CONF_HOST: "192.168.1.21"})


async def test_an_appliance_already_set_up_is_not_left_waiting(
    hass: HomeAssistant, enable_custom_integrations
):
    MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "192.168.1.21"}).add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_INTEGRATION_DISCOVERY},
        data={CONF_HOST: "192.168.1.21"},
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def _submit(hass: HomeAssistant, host: str, found=()):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with (
        patch.object(cf.network, "async_get_adapters", return_value=_adapters()),
        patch.object(cf.probing, "scan", return_value=list(found)) as scan,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: host}
        )
    return result, scan


async def test_a_range_is_scanned_instead_of_the_adapters_subnets(
    hass: HomeAssistant, enable_custom_integrations
):
    result, scan = await _submit(hass, "192.168.20.0/29", [probing.ScanHit("192.168.20.3")])

    assert result["step_id"] == "scan_results"
    assert scan.call_args.args[0] == [f"192.168.20.{n}" for n in range(1, 7)]


async def test_a_range_leaves_out_this_machines_own_address(
    hass: HomeAssistant, enable_custom_integrations
):
    _result, scan = await _submit(hass, "192.168.1.0/30")

    assert scan.call_args.args[0] == ["192.168.1.1"]


async def test_a_range_wider_than_the_limit_is_refused_before_scanning(
    hass: HomeAssistant, enable_custom_integrations
):
    result, scan = await _submit(hass, "10.0.0.0/16")

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "scan_range_too_large"}
    scan.assert_not_called()


async def test_a_range_at_the_limit_is_scanned(hass: HomeAssistant, enable_custom_integrations):
    _result, scan = await _submit(hass, "10.0.0.0/22")

    assert len(scan.call_args.args[0]) == probing.SCAN_MAX_HOSTS


async def test_a_public_range_is_refused_before_scanning(
    hass: HomeAssistant, enable_custom_integrations
):
    result, scan = await _submit(hass, "8.8.8.0/24")

    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "scan_range_not_private"}
    scan.assert_not_called()


async def test_the_scan_stops_when_the_dialog_closes(
    hass: HomeAssistant, enable_custom_integrations
):
    _result, scan = await _submit(hass, "192.168.20.0/29")
    cancel = scan.call_args.args[1]
    assert isinstance(cancel, threading.Event) and not cancel.is_set()

    flow = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]
    hass.config_entries.flow.async_abort(flow["flow_id"])

    assert cancel.is_set()


async def test_an_appliance_set_up_by_hostname_is_not_scanned_again(
    hass: HomeAssistant, enable_custom_integrations
):
    MockConfigEntry(domain=DOMAIN, data={CONF_HOST: "fridge.lan"}).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})

    with (
        patch.object(cf.network, "async_get_adapters", return_value=_adapters()),
        patch.object(
            cf.socket,
            "getaddrinfo",
            return_value=[(cf.socket.AF_INET, 0, 0, "", ("192.168.20.2", 0))],
        ),
        patch.object(cf.probing, "scan", return_value=[]) as scan,
    ):
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: "192.168.20.0/29"}
        )

    assert "192.168.20.2" not in scan.call_args.args[0]
    assert "192.168.20.3" in scan.call_args.args[0]


async def test_an_address_that_did_not_identify_itself_is_marked_and_not_sent_to_discovered(
    hass: HomeAssistant, enable_custom_integrations
):
    hits = [
        probing.ScanHit("192.168.1.20", "RF-A"),
        probing.ScanHit("192.168.1.21", identified=False),
        probing.ScanHit("192.168.1.22", "WM-B"),
    ]
    result, _scan = await _submit_empty(hass, hits)
    options = result["data_schema"].schema[CONF_HOST].config["options"]
    assert [option["label"] for option in options] == [
        "192.168.1.20 (RF-A)",
        "192.168.1.21 (?)",
        "192.168.1.22 (WM-B)",
    ]

    with patch.object(
        cf.LocalThingsConfigFlow, "async_step_user", return_value={"type": FlowResultType.ABORT}
    ) as user:
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: ["192.168.1.20", "192.168.1.21", "192.168.1.22"]}
        )
        await hass.async_block_till_done()

    user.assert_awaited_once_with({CONF_HOST: "192.168.1.20"})
    waiting = {
        flow["context"]["title_placeholders"]["host"]
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if flow["context"]["source"] == "integration_discovery"
    }
    assert waiting == {"192.168.1.22"}


async def test_an_address_that_did_not_identify_itself_still_continues_when_it_is_first(
    hass: HomeAssistant, enable_custom_integrations
):
    result, _scan = await _submit_empty(hass, [probing.ScanHit("192.168.1.21", identified=False)])

    with patch.object(
        cf.LocalThingsConfigFlow, "async_step_user", return_value={"type": FlowResultType.ABORT}
    ) as user:
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: ["192.168.1.21"]}
        )

    user.assert_awaited_once_with({CONF_HOST: "192.168.1.21"})
