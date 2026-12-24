"""Reading a board on a negotiated max_fragment_length (#504).

These boards can't send a record over the negotiated length, so a reply
that won't fit never arrives and the session is dead afterwards. The library
asks for small blocks, so /device/0 is tried first. This module covers a
board whose /device/0 still can't arrive: the list of hrefs to read one at
a time, and the backoff that keeps a too-big href from killing every poll.

Unlike a flat AV board, /oic/res isn't the complete list here (composite
boards hide whole trees from it), and it may not arrive either. So the list
combines every source there is, and each href is confirmed by its own GET.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING

from smartthings_local.errors import FragmentLimitTimeoutError

from .flat import _SKIP_EXACT, _SKIP_PREFIXES, flat_hrefs
from .subdevices import _iter_oic_res_hrefs

if TYPE_CHECKING:
    import logging

    from .by_type._base import DeviceRegistry

# Where an href in the list came from, for diagnostics: a dump from one of
# these boards is only as complete as its sources.
SOURCE_OIC_RES = "oic_res"
SOURCE_RT_QUERY = "rt_query"
SOURCE_REGISTRY = "registry"
SOURCE_REMEMBERED = "remembered"

# Most registry hrefs are missing on a given board, and under a fragment length
# each of those waits out its read before the library returns the 4.04.
MFL_ENUMERATION_BUDGET_S = 90.0
_RT_QUERY_TIMEOUT_S = 2.5
# All filtered queries together: a board that ignores them would otherwise
# spend 2.5 s on each of ~50 while the session lock is held.
_RT_QUERY_BUDGET_S = 20.0
# These boards step off Wi-Fi for about ten seconds after trouble (#504), so
# a reconnect that fails is tried once more after this.
RECONNECT_SETTLE_S = 15.0


def rt_query_key(rt: str) -> str:
    """The HrefBackoff key for a filtered /oic/res query."""
    return f"/oic/res?rt={rt}"


def reconnect(transport, logger: logging.Logger) -> bool:
    """A new session after one lost to the fragment length. Blocking.

    False when the board still doesn't answer after a settle, so a caller
    keeps what it read instead of failing on the handshake.
    """
    for attempt in range(2):
        if attempt:
            time.sleep(RECONNECT_SETTLE_S)
        transport.close()
        try:
            transport.connect()
        except Exception as e:
            logger.debug("reconnect after a fragment-length loss failed: %s", e)
            continue
        return True
    return False


def readable(href: str) -> bool:
    """Same exclusions as a flat board's read (registry/flat.py)."""
    return href not in _SKIP_EXACT and not href.startswith(_SKIP_PREFIXES)


# Resource types the /oic/res links in tests/fixtures carry, minus the
# security and onboarding ones. Appliance registries bind on href, not rt, so
# this is what filtered queries can ask for beyond what an href suggests.
_KNOWN_RTS = (
    "oic.r.airflow",
    "oic.r.door",
    "oic.r.energy.consumption",
    "oic.r.humidity",
    "oic.r.mode",
    "oic.r.switch.binary",
    "oic.r.temperature",
    "x.com.samsung.da.actions",
    "x.com.samsung.da.alarms",
    "x.com.samsung.da.cabinetlight",
    "x.com.samsung.da.cleanstationstatus",
    "x.com.samsung.da.configuration",
    "x.com.samsung.da.consumable",
    "x.com.samsung.da.controllerstatus.ehs",
    "x.com.samsung.da.diagnosis",
    "x.com.samsung.da.doorwinecellar",
    "x.com.samsung.da.dustbag",
    "x.com.samsung.da.dustbinsetting",
    "x.com.samsung.da.energyconsumption",
    "x.com.samsung.da.energygeneration",
    "x.com.samsung.da.filter.airdust",
    "x.com.samsung.da.frequencyratio",
    "x.com.samsung.da.fridge",
    "x.com.samsung.da.humidity",
    "x.com.samsung.da.ice.night",
    "x.com.samsung.da.icemaker",
    "x.com.samsung.da.information",
    "x.com.samsung.da.light.enhanced",
    "x.com.samsung.da.lockstatus",
    "x.com.samsung.da.mode",
    "x.com.samsung.da.multidevice",
    "x.com.samsung.da.operation",
    "x.com.samsung.da.option.autoclean",
    "x.com.samsung.da.option.outgoing",
    "x.com.samsung.da.otninformation",
    "x.com.samsung.da.realtimenotiforclient",
    "x.com.samsung.da.reserverulesets",
    "x.com.samsung.da.rm.state",
    "x.com.samsung.da.sensors",
    "x.com.samsung.da.stickstatus",
    "x.com.samsung.da.subdevice",
    "x.com.samsung.da.temperatures",
    "x.com.samsung.da.wind",
)
# Most vendor hrefs are /<name>/vs/<n> with rt x.com.samsung.da.<name>:
# about 70% of the fixtures' links.
_VENDOR_HREF = re.compile(r"/([A-Za-z0-9]+)/vs/\d+")


def registry_rts(registry: DeviceRegistry | None) -> list[str]:
    """Resource types to ask /oic/res for when its full answer didn't arrive."""
    rts = set(_KNOWN_RTS)
    if registry is not None:
        caps = [cap for caps in registry.capabilities.values() for cap in caps]
        caps += registry.pattern_capabilities
        rts.update(cap.rt_filter for cap in caps if cap.rt_filter)
        for href in registry.capabilities.keys() - registry.advertised_only_hrefs:
            if match := _VENDOR_HREF.fullmatch(href):
                rts.add(f"x.com.samsung.da.{match.group(1)}")
    return sorted(rts)


def candidate_hrefs(
    transport,
    *,
    links,
    registry: DeviceRegistry | None,
    remembered: Iterable[str] = (),
    logger: logging.Logger,
    backoff: HrefBackoff | None = None,
    reconnect: Callable[[], bool] | None = None,
) -> dict[str, str]:
    """Every href worth one GET, mapped to the first source that named it. Blocking.

    The full /oic/res comes first. When it didn't arrive, filtered
    `/oic/res?rt=` queries stand in for it, so a board can still show an href
    the registry doesn't know and the coverage repair keeps working. The ones
    an earlier read found and the registry's follow, because neither of the
    first two lists everything. The registry's are last: most are missing, and
    waiting on those can spend the read's budget.
    """
    unread = registry.unread_hrefs if registry is not None else frozenset()
    sources: dict[str, str] = {}
    for href in flat_hrefs(links or []):
        if href not in unread:
            sources.setdefault(href, SOURCE_OIC_RES)
    if not links:
        deadline = time.monotonic() + _RT_QUERY_BUDGET_S
        asked = False
        for rt in registry_rts(registry):
            key = rt_query_key(rt)
            if backoff is not None and backoff.blocked(key):
                continue
            if time.monotonic() >= deadline:
                logger.debug("filtered /oic/res queries out of time at rt=%s", rt)
                break
            if asked:
                transport.pace()
            asked = True
            try:
                code, body = transport.read(
                    ["oic", "res"], timeout=_RT_QUERY_TIMEOUT_S, query=[f"rt={rt}"]
                )
            except Exception as e:
                logger.debug("%s: %s", key, e)
                if backoff is not None and isinstance(e, FragmentLimitTimeoutError):
                    backoff.failed(key)
                if not transport.fragment_limit_hit:
                    continue
                if reconnect is None or not reconnect():
                    break
                asked = False
                continue
            if backoff is not None:
                if code == 0x84:
                    # Same delayed 4.04 as in DtlsTransport.read.
                    backoff.failed(key)
                else:
                    backoff.answered(key)
            if code != 0x45 or not body:
                continue
            for link in _iter_oic_res_hrefs(body):
                href = link.get("href")
                if isinstance(href, str) and readable(href) and href not in unread:
                    sources.setdefault(href, SOURCE_RT_QUERY)
    for href in sorted(remembered):
        if readable(href) and href not in unread:
            sources.setdefault(href, SOURCE_REMEMBERED)
    if registry is not None:
        for href in sorted(registry.capabilities.keys() - registry.advertised_only_hrefs):
            if readable(href) and href not in unread:
                sources.setdefault(href, SOURCE_REGISTRY)
    return sources


class HrefBackoff:
    """Hrefs a read under a fragment length waited out, skipped for a while.

    60 s after the first timeout or 4.04, doubling to an hour, and cleared by an
    answer, so nothing is given up for good: a timeout is also what a board
    with its radio asleep looks like. Owned by the coordinator, so it goes
    with the entry.
    """

    INITIAL_S = 60.0
    MAX_S = 3600.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._until: dict[str, float] = {}
        self._delay: dict[str, float] = {}

    def blocked(self, href: str) -> bool:
        until = self._until.get(href)
        return until is not None and self._clock() < until

    def failed(self, href: str) -> None:
        delay = min(self._delay.get(href, self.INITIAL_S / 2) * 2, self.MAX_S)
        self._delay[href] = delay
        self._until[href] = self._clock() + delay

    def answered(self, href: str) -> None:
        self._until.pop(href, None)
        self._delay.pop(href, None)

    def snapshot(self) -> dict[str, float]:
        """Seconds left per blocked href, for diagnostics."""
        now = self._clock()
        return {href: round(until - now) for href, until in self._until.items() if until > now}


def iter_reconnecting(
    transport,
    hrefs: list[str],
    *,
    timeout: float,
    budget: float,
    logger: logging.Logger,
) -> Iterator[tuple[str, dict]]:
    """`flat.iter_resources` for setup, starting a new session after an href
    whose reply couldn't fit, so one oversized resource doesn't end the list.
    A board that doesn't come back ends it with what was read. Blocking."""
    from .flat import iter_resources

    deadline = time.monotonic() + budget
    remaining = list(hrefs)
    while remaining:
        left = deadline - time.monotonic()
        if left <= 0:
            logger.debug("fragment-length read budget spent; skipping %d hrefs", len(remaining))
            return
        yield from iter_resources(
            transport,
            remaining,
            timeout=timeout,
            budget=left,
            logger=logger,
            stop=lambda: transport.fragment_limit_hit,
        )
        if not transport.fragment_limit_hit:
            return
        failed = transport.last_fragment_limit_href
        remaining = remaining[remaining.index(failed) + 1 :] if failed in remaining else []
        logger.debug("%s didn't fit the fragment length; new session for the rest", failed)
        if not reconnect(transport, logger):
            logger.debug("no new session; keeping what was read, %d hrefs unread", len(remaining))
            return
