"""Optional `host:port` setup input for appliances outside the probe range."""

from __future__ import annotations

import pytest

from custom_components.localthings import config_flow, probing


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("192.168.1.5", ("192.168.1.5", None)),
        ("192.168.1.5:49676", ("192.168.1.5", 49676)),
        (" 192.168.1.5:49676 ", ("192.168.1.5", 49676)),
        ("[2001:db8::1]:49676", ("2001:db8::1", 49676)),
        ("2001:db8::1", ("2001:db8::1", None)),
        ("192.168.1.5:0", ("192.168.1.5:0", None)),
        ("192.168.1.5:65536", ("192.168.1.5:65536", None)),
        ("192.168.1.5:notaport", ("192.168.1.5:notaport", None)),
    ],
)
def test_split_host_port(raw: str, expected: tuple[str, int | None]) -> None:
    assert probing.split_host_port(raw) == expected


def test_forced_port_scan_never_calls_discovery(monkeypatch) -> None:
    captured = {}

    def handshake(host, scan, cert_pem, key_pem, local_port=None, **kwargs):
        captured["scan"] = scan
        return {"model": "TEST"}

    monkeypatch.setattr(config_flow, "_handshake_and_read", handshake)
    monkeypatch.setattr(config_flow, "_mint_preferred", lambda *args: ("leaf", "key"))
    monkeypatch.setattr(
        config_flow.probing, "look", lambda host: pytest.fail("discovery was called")
    )

    result = config_flow._probe_and_validate("192.0.2.1", forced_port=49676)

    scan = captured["scan"]
    assert scan.candidates == [49676]
    assert scan.confirmed == []
    assert scan.legacy_http is False
    assert result["leaf_cert_pem"] == "leaf"


def test_forced_legacy_port_routes_to_the_8888_flow(monkeypatch) -> None:
    monkeypatch.setattr(
        config_flow.probing, "look", lambda host: pytest.fail("discovery was called")
    )
    with pytest.raises(config_flow.LegacyHttpFamily):
        config_flow._probe_and_validate("192.0.2.1", forced_port=8888)


def test_flow_parses_host_port_and_keeps_it_even_without_discovery() -> None:
    flow = config_flow.LocalThingsConfigFlow()
    assert flow._parse_host_input(" 192.168.1.5:49676 ") == "192.168.1.5"
    assert flow._host_input == "192.168.1.5:49676"
    assert flow._forced_port == 49676
