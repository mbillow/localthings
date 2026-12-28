"""Unicast search for DTLS servers, for networks where multicast can't pass."""

from __future__ import annotations

import contextlib
import os
import socket
import struct
import time


def _client_hello() -> bytes:
    ciphers = struct.pack("!6H", 0xC02B, 0xC02C, 0xC0AE, 0xC023, 0xC037, 0x00A8)
    ext = bytes.fromhex("000a000400020017000b00020100000d000400020403")
    body = (
        b"\xfe\xfd"
        + os.urandom(32)
        + b"\x00\x00"
        + struct.pack("!H", len(ciphers))
        + ciphers
        + b"\x01\x00"
        + struct.pack("!H", len(ext))
        + ext
    )
    size = len(body).to_bytes(3, "big")
    hs = b"\x01" + size + b"\x00\x00" + b"\x00\x00\x00" + size + body
    return b"\x16\xfe\xff" + bytes(8) + struct.pack("!H", len(hs)) + hs


def scan_dtls_ports(host: str, first: int = 32768, last: int = 60999) -> list[int]:
    """Unicast search for DTLS servers: ports that answer with HelloVerifyRequest."""
    ip = socket.gethostbyname(host)
    hello = _client_hello()
    found: set[int] = set()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:

        def drain(wait: float) -> None:
            end = time.monotonic() + wait
            while True:
                sock.settimeout(max(end - time.monotonic(), 0.001))
                try:
                    data, (addr, port) = sock.recvfrom(2048)
                except OSError:
                    return
                if addr == ip and len(data) > 13 and data[0] == 0x16 and data[13] == 3:
                    found.add(port)

        for _ in range(2):
            for n, port in enumerate(range(first, last + 1), 1):
                with contextlib.suppress(OSError):
                    sock.sendto(hello, (ip, port))
                if n % 100 == 0:
                    drain(0.05)
            drain(2.0)
            if found:
                break
    return sorted(found)
