"""Base DeviceRegistry dataclass and builder."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from ..capabilities.ignored import ADVERTISED_ONLY_HREFS
from ..capability import Capability
from ..entities import BinarySensorDesc, SensorDesc


@dataclass(frozen=True)
class DeviceRegistry:
    """Registry of capabilities for a specific device type."""

    name: str
    capabilities: dict[str, list[Capability]]
    pattern_capabilities: list[Capability] = field(default_factory=list)
    # Poll tiers that may carry an OBSERVE subscription; () when
    # subscriptions cost other clients their session (the AV boards).
    subscribe_tiers: tuple[str, ...] = ("hot", "warm")
    # Write-settle window in seconds; None keeps the coordinator's default,
    # sized for boards that settle well after the ACK (washer course).
    write_settle_s: float | None = None
    # An href that answers on only while the board is fully on (a power switch). A board
    # answering others but not this one, or this one off, is in network standby: polled as
    # off, never discovered from.
    awake_href: str | None = None
    # Advertised hrefs discovery doesn't read (registry/flat.read_all).
    unread_hrefs: frozenset[str] = frozenset()
    # Command-only hrefs that may answer 2.05 with an empty body on OIC 1.1
    # boards (registry/flat.py); state and awake hrefs are never synthesized.
    empty_hrefs: frozenset[str] = frozenset()
    # Coverage-only hrefs an MFL read (registry/mfl.py) asks for only when the
    # board lists them: each one it doesn't have can cost a full read timeout.
    advertised_only_hrefs: frozenset[str] = ADVERTISED_ONLY_HREFS
    # Flat reads take the session lock per href, so a write waits for one read
    # rather than a whole pass (a board whose keys and writes must stay prompt).
    read_per_href_lock: bool = False
    # Hrefs measured to push their changes while the device is polled, each
    # with the fields whose changes it pushes: with CONF_PUSH_INPUT_CHANGES on,
    # each session subscribes to them, and polling goes on as before. A read
    # that finds one of those fields changed without a push subscribes again.
    pushed_hrefs: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # Whether power_watts is checked against the energy counter for a reading
    # many times too high (powerscale.py). Only a family that always runs, and
    # whose real average draw is known to be small.
    calibrates_power: bool = False


def unpolled(*groups: Iterable[Capability]) -> list[Capability]:
    """Coverage-only capabilities a flat board reads once, at discovery:
    re-reading them every sweep would cost a GET each for nothing."""
    return [
        dataclasses.replace(cap, poll_tier="never") if cap.poll_tier == "cold" else cap
        for group in groups
        for cap in group
    ]


def _build(caps: list[Capability]) -> dict[str, list[Capability]]:
    """Build a capabilities dict from a list of Capability objects.

    Args:
        caps: List of Capability objects to organize by href.

    Returns:
        A dict mapping href to list of Capability objects sharing that href.

    Raises:
        ValueError: If any capability has href=None (use pattern_capabilities instead),
                   or if multiple caps share an href without all having rt_filter or match_fn.
    """
    out: dict[str, list[Capability]] = {}

    for cap in caps:
        if cap.href is None:
            raise ValueError("Use pattern_capabilities for href=None caps")
        if cap.href_prefix is not None:
            raise ValueError(
                f"href_prefix is only valid for pattern caps (href=None); "
                f"cap with href={cap.href!r} must not set href_prefix"
            )
        out.setdefault(cap.href, []).append(cap)

    # Validate that multi-cap hrefs have proper discrimination
    for href, cs in out.items():
        if len(cs) > 1 and any(c.rt_filter is None and c.match_fn is None for c in cs):
            raise ValueError(
                f"href {href!r} has multiple caps but at least one lacks rt_filter and match_fn"
            )

    return out


def replacing(base: Iterable[Capability], replacements: Iterable[Capability]) -> list[Capability]:
    """`base` with every capability on a replacement's href swapped for the
    replacement. A replacement whose href `base` doesn't bind is an error, so
    a renamed base href can't leave both bound or the override silently idle."""
    replacements = list(replacements)
    base = list(base)
    hrefs = {cap.href for cap in replacements}
    missing = hrefs - {cap.href for cap in base}
    if missing:
        raise ValueError(f"replacing hrefs the base doesn't bind: {sorted(map(str, missing))}")
    return [*(cap for cap in base if cap.href not in hrefs), *replacements]


def exclude_when(cap: Capability, placeholder: Callable[[dict], bool]) -> Capability:
    """`cap`, binding nothing on a device `placeholder(resources)` recognizes.

    For a sibling slot that answers with constant filler: once none of its
    entities bind, the generic subdevice liveness gate rejects it.
    """
    return dataclasses.replace(
        cap,
        match_fn=lambda rep, resources: (
            not placeholder(resources) and (cap.match_fn is None or cap.match_fn(rep, resources))
        ),
    )


def read_only_when(cap: Capability, unconfirmed: Callable[[dict], bool]) -> list[Capability]:
    """`cap` as a control part and a read part, the controls binding nothing
    on a device `unconfirmed(resources)` recognizes: a family whose writes
    failed or were never tested keeps its readings. Controls come first, as
    they do within each capability (a power switch before its read-only
    twin)."""
    readings = tuple(d for d in cap.entities if isinstance(d, (SensorDesc, BinarySensorDesc)))
    controls = tuple(d for d in cap.entities if not isinstance(d, (SensorDesc, BinarySensorDesc)))
    if not controls:
        return [cap]
    match_fn = cap.match_fn or (lambda rep, resources: True)
    return [
        exclude_when(dataclasses.replace(cap, entities=controls, match_fn=match_fn), unconfirmed),
        dataclasses.replace(cap, entities=readings, match_fn=match_fn),
    ]
