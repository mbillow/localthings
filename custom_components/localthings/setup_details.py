"""The details block setup shows on the pages where pairing gets stuck.

English and plain on purpose: it is pasted into a GitHub issue, not read in
place. It leaves out the appliance's address, device and owner UUIDs and MAC,
which the README asks reporters to keep out of the tracker.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .legacy_http_token import TokenExchangeLog
from .probing import CredentialHint, HostProbe

# doxm sct bits (OCF oic.sec.credtype), named for the report.
_SCT_BITS = ((0x1, "PSK"), (0x2, "asymmetric"), (0x4, "signed asymmetric"), (0x8, "certificate"))


@dataclass
class SetupDetails:
    """Everything setup has learned about an appliance it couldn't add yet."""

    versions: str = ""
    failure: str | None = None
    alert: str | None = None
    port_failures: list[tuple[int, str]] = field(default_factory=list)
    scan: HostProbe | None = None
    # None until plaintext doxm has been read; an empty hint means it was
    # read and said nothing.
    hint: CredentialHint | None = None
    mfl: bool = False
    credential: str | None = None
    token_log: TokenExchangeLog | None = None

    def render(self) -> str:
        """A fenced block to append to a page's description, or "" if empty."""
        lines = self._lines()
        if not lines:
            return ""
        return "\n\n```\n" + "\n".join(lines) + "\n```"

    def _lines(self) -> list[str]:
        lines: list[str] = []
        if self.failure:
            lines.append(f"failure: {self.failure}")
        if self.alert:
            lines.append(f"tls alert: {self.alert}")
        if self.credential:
            lines.append(f"credential offered: {self.credential}")
        if self.mfl:
            lines.append("max_fragment_length: offered")
        if self.port_failures:
            lines.append(
                "ports tried: " + ", ".join(f"{port} {why}" for port, why in self.port_failures)
            )
        if self.scan is not None:
            lines.extend(_scan_lines(self.scan))
        if self.hint is not None:
            lines.extend(_hint_lines(self.hint))
        if self.token_log is not None:
            lines.extend(_token_lines(self.token_log))
        if lines and self.versions:
            lines.insert(0, self.versions)
        return lines


def _ports(ports) -> str:
    return ", ".join(str(port) for port in ports) or "none"


def _scan_lines(scan: HostProbe) -> list[str]:
    lines = []
    if scan.legacy_http:
        lines.append("tcp 8888: open")
    if scan.candidates or scan.confirmed or scan.advertised:
        lines.append(
            f"secure ports: advertised {_ports(scan.advertised)}; "
            f"dtls confirmed {_ports(scan.confirmed)}; candidates {_ports(scan.candidates)}"
        )
    if scan.swept is not None:
        sweep = scan.swept
        lines.append(
            f"udp sweep: live {_ports(sweep.live)}; refused {_ports(sweep.refused)}; "
            f"unreachable {_ports(sweep.unreachable)}"
        )
    lines.append(f"plaintext coap port: {scan.plaintext_port or 'none answered'}")
    identity = scan.plaintext
    if identity is not None:
        lines.append(f"oic/d types: {', '.join(identity.device_types) or 'none'}")
        lines.append(f"oic/p model: {identity.model or 'none'}")
        lines.append(f"oic/p firmware: {identity.firmware or 'none'}")
        lines.append(f"oic/p vendor: {identity.vendor_id or 'none'}")
    if scan.typeless_stack:
        lines.append("typeless ocf stack: yes, no appliance found behind it")
    if scan.appliance_responders:
        lines.append(f"appliance responders (multicast): {scan.appliance_responders}")
    return lines


def _hint_lines(hint: CredentialHint) -> list[str]:
    if hint.sct is None:
        sct = "not reported"
    else:
        names = [name for bit, name in _SCT_BITS if hint.sct & bit]
        sct = f"{hint.sct} ({', '.join(names) or 'no known bits'})"
    owner = "owned" if hint.owner_uuid else "unowned or not reported"
    return [f"doxm sct: {sct}", f"doxm owner: {owner}"]


def _token_lines(log: TokenExchangeLog) -> list[str]:
    # One request every few seconds for a minute and a half: runs collapse.
    runs: list[list] = []
    for status in log.statuses:
        if runs and runs[-1][0] == status:
            runs[-1][1] += 1
        else:
            runs.append([status, 1])
    statuses = ", ".join(f"{s} x{n}" if n > 1 else s for s, n in runs) or "none sent"
    if log.callback_handshake_failed:
        callback = "yes, tls handshake failed"
    else:
        callback = "yes" if log.called_back else "no"
    return [f"token requests answered: {statuses}", f"appliance called back on 8889: {callback}"]
