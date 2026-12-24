"""Wake-on-LAN for a TV or projector, whose OCF stack is down while it is off.

Wi-Fi wake requires Samsung's "Power On with Mobile" setting; WOWLAN is
reported in /DevConfResURI's `sl`.
"""

from __future__ import annotations

import logging
import socket
import time
from collections.abc import Callable, Iterable, Sequence
from ipaddress import IPv4Interface
from pathlib import Path

from homeassistant.core import HomeAssistant

from .registry.identity import normalized_mac

_LOGGER = logging.getLogger(__name__)

WOL_PORT = 9
# Wi-Fi drops broadcasts more readily than Ethernet, so more than one, spaced
# like ha-samsungtv-smart's repeats.
WOL_PACKETS = 3
WOL_INTERVAL_S = 0.25
IPV4_BROADCAST = "255.255.255.255"
_ARP_TABLE = Path("/proc/net/arp")


def magic_packet(mac: str) -> bytes:
    """The magic packet for `mac` (any of aa:bb:.., aa-bb-.., aabb..)."""
    digits = mac.strip().lower().replace(":", "").replace("-", "").replace(".", "")
    if len(digits) != 12 or set(digits) - set("0123456789abcdef"):
        raise ValueError(f"not a MAC address: {mac!r}")
    return b"\xff" * 6 + bytes.fromhex(digits) * 16


def send_magic_packet(
    macs: Sequence[str],
    targets: Iterable[str],
    *,
    packets: int = WOL_PACKETS,
    interval: float = WOL_INTERVAL_S,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Send `packets` rounds of each MAC's magic packet to every target. Blocking.

    Returns how many datagrams went out; a target that refuses (no route,
    say) is skipped, so 0 means none was sent anywhere.
    """
    payloads = [magic_packet(mac) for mac in dict.fromkeys(macs)]
    targets = list(dict.fromkeys(targets))
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for round_ in range(packets):
            if round_:
                sleep(interval)
            for payload in payloads:
                for target in targets:
                    try:
                        sock.sendto(payload, (target, WOL_PORT))
                        sent += 1
                    except OSError as err:
                        _LOGGER.debug("Wake-on-LAN to %s failed: %s", target, err)
    return sent


def neighbor_mac(host: str) -> str | None:
    """The MAC this machine's ARP table has for `host`, or None: another
    subnet, a hostname, or a system without the table. Blocking."""
    try:
        rows = _ARP_TABLE.read_text().splitlines()[1:]
    except OSError:
        return None
    for row in rows:
        # IP address, HW type, flags, HW address, mask, device; an unresolved
        # row's address is all zeros, which normalized_mac refuses.
        fields = row.split()
        if len(fields) >= 4 and fields[0] == host and (mac := normalized_mac(fields[3])):
            return mac
    return None


async def async_targets(hass: HomeAssistant, host: str) -> list[str]:
    """Directed broadcasts for every adapter, plus the TV's unicast address.

    Limited broadcasts use only the default route; unicast can cross a
    router that retains the TV's ARP entry.
    """
    try:
        from homeassistant.components import network

        broadcasts = [str(a) for a in await network.async_get_ipv4_broadcast_addresses(hass)]
        # HA returns only 255.255.255.255 when the default adapter alone is
        # enabled. Also send the directed subnet broadcast: some Wi-Fi TVs
        # wake from that packet but ignore limited broadcasts and unicast.
        for adapter in await network.async_get_adapters(hass):
            if not adapter["enabled"]:
                continue
            for info in adapter["ipv4"]:
                interface = IPv4Interface(f"{info['address']}/{info['network_prefix']}")
                if not interface.ip.is_loopback and interface.network.prefixlen < 31:
                    broadcasts.append(str(interface.network.broadcast_address))
    except Exception as err:  # network unavailable: the limited broadcast still works
        _LOGGER.debug("broadcast addresses unavailable (%s); using %s", err, IPV4_BROADCAST)
        broadcasts = [IPV4_BROADCAST]
    return list(dict.fromkeys([*sorted(broadcasts), host]))
