import socket
import threading

from custom_components.localthings.portscan import scan_dtls_ports


def test_scan_finds_hello_verify_request(socket_enabled):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]

        def answer():
            _, peer = server.recvfrom(2048)
            server.sendto(b"\x16" + bytes(12) + b"\x03", peer)

        threading.Thread(target=answer, daemon=True).start()
        assert scan_dtls_ports("127.0.0.1", port, port) == [port]
