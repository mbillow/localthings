"""Devices with no /device/0 Collection, polled one href at a time.

Samsung's AV boards (oic.d.tv, oic.d.networkaudio) serve plain property
resources instead of the devcol batch. The config flow and the coordinator
both read them through here, so they agree on which hrefs to GET.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING

from .capabilities.av import ONBOARDING_HREFS
from .capabilities.tv import APPDATA_PREFIX, HREF_DEVICE_INFO, HREF_SWITCH
from .subdevices import _iter_oic_res_hrefs

if TYPE_CHECKING:
    import logging

# Reps answer in milliseconds; the timeout only matters for advertised hrefs
# that never answer (a TV has several).
FLAT_TIMEOUT_S = 2.5
# The first full read must outlast those: an href it misses gets no
# entities until a later discovery reads it.
FLAT_ENUMERATION_BUDGET_S = 60.0

# Never read: the onboarding resources (tokens, a paired phone, nearby
# networks), /devicelog/file (raw multi-KB diagnostic ZIP, 10.7 KB measured on
# 25K_REF_LCD_FHUB10.0), /oic/sec/* (refused, no entities), identity
# (read_identity has it), /device/<n> Collections (owned by the subdevice code)
# and a TV's appdata mailboxes (an account list and a remote token, #815).
_SKIP_EXACT = frozenset({"/oic/d", "/oic/p", "/oic/res", "/devicelog/file", *ONBOARDING_HREFS})
_SKIP_PREFIXES = ("/oic/sec/", "/device/", APPDATA_PREFIX)


def flat_hrefs(links) -> list[str]:
    """GET-able hrefs from a raw /oic/res answer, bare or wrapped, sorted."""
    hrefs = {
        link["href"] for link in _iter_oic_res_hrefs(links) if isinstance(link.get("href"), str)
    }
    return sorted(h for h in hrefs if h not in _SKIP_EXACT and not h.startswith(_SKIP_PREFIXES))


class BoardInStandby(RuntimeError):
    """The board answered, and its awake href says it is off (network standby)."""


def reads_off(rep: dict | None) -> bool:
    """True for an awake href's answer saying off, as a TV's power switch does in
    network standby (picture-off keeps it true)."""
    return isinstance(rep, dict) and rep.get("value") is False


def _link_meta(links) -> dict[str, dict[str, list[str]]]:
    """Advertised `rt` and `if` lists per href from `/oic/res`, merged across
    duplicate links."""
    meta: dict[str, dict[str, list[str]]] = {}
    for link in _iter_oic_res_hrefs(links):
        href = link.get("href")
        if not isinstance(href, str):
            continue
        entry = meta.setdefault(href, {})
        for key in ("rt", "if"):
            values = link.get(key)
            if not isinstance(values, list):
                continue
            valid = [v for v in values if isinstance(v, str) and v]
            if not valid:
                continue
            merged = entry.setdefault(key, [])
            for v in valid:
                if v not in merged:
                    merged.append(v)
    return {href: entry for href, entry in meta.items() if entry}


def _with_link_meta(href: str, rep: dict, meta: Mapping[str, dict[str, list[str]]]) -> dict:
    """Backfill missing baseline fields from `/oic/res`.

    OIC 1.1 boards omit them on default GETs. Preserve each field the
    device reports, since its interfaces can change in standby.
    """
    link = meta.get(href)
    if not link:
        return rep
    missing = {k: list(v) for k, v in link.items() if k not in rep and v}
    return {**missing, **rep} if missing else rep


def read_all(
    transport,
    links,
    *,
    logger: logging.Logger,
    awake: str | None = None,
    unread: frozenset[str] = frozenset(),
    empty_ok: frozenset[str] = frozenset(),
) -> dict[str, dict]:
    """Every resource /oic/res advertises, for discovery. Blocking.

    Nothing unless at least half of them answered, and `awake` (the
    family's DeviceRegistry.awake_href) among them when advertised. A
    board in network standby can complete the handshake and then let
    reads time out or report itself off; discovering from that would
    register only the entities that answered. `awake` is read first; its
    answer saying off raises `BoardInStandby`. `unread` hrefs are skipped
    and not counted.
    """
    hrefs = [href for href in flat_hrefs(links) if href not in unread]
    resources: dict[str, dict] = {}
    if awake in hrefs:
        resources = dict(
            iter_resources(transport, [awake], timeout=FLAT_TIMEOUT_S, logger=logger, links=links)
        )
        if awake not in resources:
            logger.debug("%s gave no state; taking the board to be in standby", awake)
            return {}
        if reads_off(resources[awake]):
            raise BoardInStandby(f"{awake} reads off")
        transport.pace()
    resources.update(
        iter_resources(
            transport,
            [href for href in hrefs if href != awake],
            timeout=FLAT_TIMEOUT_S,
            budget=FLAT_ENUMERATION_BUDGET_S,
            logger=logger,
            links=links,
            empty_ok=empty_ok - {awake} if awake is not None else empty_ok,
        )
    )
    if 2 * len(resources) < len(hrefs):
        logger.debug("only %d of %d resources answered; not ready", len(resources), len(hrefs))
        return {}
    return resources


_CONNECTION_INFO_HREF = "/devicelog/connectioninfo"


def _online_status(transport, *, logger: logging.Logger) -> str | None:
    """A Tizen board's own word on its SmartThings service: "" when it answers
    without saying, None when it doesn't answer. Blocking."""
    for _, rep in iter_resources(
        transport, [_CONNECTION_INFO_HREF], timeout=FLAT_TIMEOUT_S, logger=logger
    ):
        try:
            info = json.loads(rep["x.com.samsung.devicelog.connectioninfo"])
        except (KeyError, TypeError, ValueError):
            return ""
        return str(info.get("online_status") or "") if isinstance(info, dict) else ""
    return None


def _tv_answers(transport, links, awake: str | None, *, logger: logging.Logger) -> bool:
    """Whether one resource the service backs answers, sparing a board that
    lets each read time out the full enumeration. Blocking.

    True when the board advertises none of them, leaving it to the full read.
    """
    advertised = [h for h in (awake, HREF_DEVICE_INFO, HREF_SWITCH) if h in flat_hrefs(links)]
    return not advertised or any(
        iter_resources(transport, advertised[:1], timeout=FLAT_TIMEOUT_S, logger=logger)
    )


def tv_service_offline(transport, links, awake: str | None, *, logger: logging.Logger) -> bool:
    """Whether a Tizen board says its SmartThings service is offline, and
    shares nothing. Blocking.

    That service backs every /sec/tv/* resource: with it off a QE43Q60C
    answered them all 4.00 and a Smart Monitor M5 none, both while showing a
    picture, so neither was in standby (#1186).
    """
    return _online_status(transport, logger=logger) == "offline" and not _tv_answers(
        transport, links, awake, logger=logger
    )


def tv_service_started(
    transport,
    links,
    awake: str | None,
    *,
    logger: logging.Logger,
    reconnect: Callable[[], object],
) -> bool:
    """One look at whether the service just turned on is answering. Blocking.

    `reconnect` is for a board that goes quiet: whether turning the service
    on ends the session isn't known, and a dead one never answers again.
    """
    status = _online_status(transport, logger=logger)
    if status is None:
        reconnect()
        return False
    return status != "offline" and _tv_answers(transport, links, awake, logger=logger)


_TV_COMMAND_HREF = "/calmconnection/command"
_ENABLE_THING = "enableThing"


def tv_service_can_be_enabled(transport, *, logger: logging.Logger) -> bool:
    """Whether the board lists the command enable_tv_service sends. Blocking."""
    for _, rep in iter_resources(
        transport, [_TV_COMMAND_HREF], timeout=FLAT_TIMEOUT_S, logger=logger
    ):
        return _ENABLE_THING in (rep.get("x.com.samsung.calmconnection.supportcommands") or ())
    return False


def enable_tv_service(transport, *, logger: logging.Logger) -> bool:
    """Ask a Tizen board to turn its SmartThings service on. Blocking.

    False when it refused. A QE43Q60C and a Smart Monitor M5 answered 2.04,
    and the service was online 15 s later (#1186). The board lists no command
    to turn it off again, so this is only sent once the user has agreed.
    """
    try:
        code, answer = transport.write(
            _TV_COMMAND_HREF.strip("/").split("/"),
            {"x.com.samsung.calmconnection.command": _ENABLE_THING},
            timeout=FLAT_TIMEOUT_S,
        )
    except TimeoutError as e:
        # It may have been acted on all the same; the caller's reads tell.
        logger.debug("%s gave no answer: %s", _ENABLE_THING, e)
        return True
    logger.debug("%s: answered %d.%02d %r", _ENABLE_THING, code >> 5, code & 0x1F, answer)
    return code >> 5 == 2


def iter_resources(
    transport,
    hrefs: list[str],
    *,
    timeout: float,
    logger: logging.Logger,
    budget: float | None = None,
    stop: Callable[[], bool] | None = None,
    unsettled: set[str] | None = None,
    links=None,
    empty_ok: frozenset[str] = frozenset(),
    silent: set[str] | None = None,
) -> Iterator[tuple[str, dict]]:
    """GET each href in turn, tolerating individual failures. Blocking.

    A 4.04 or timeout just leaves the href out, and each GET is clamped to
    what is left of `budget`. Once `stop()` is true the rest are skipped.
    Hrefs that got no answer or were skipped are added to `unsettled`.
    `silent`, when supplied, records timeouts and 4.04 replies.
    Sequential, because concurrent reads corrupt IoTivity's per-peer
    blockwise state (see probing._discover_advertised_ports).
    """
    meta = _link_meta(links) if links is not None else {}
    deadline = time.monotonic() + budget if budget is not None else None
    first = True
    for index, href in enumerate(hrefs):
        if stop is not None and stop():
            if unsettled is not None:
                unsettled.update(hrefs[index:])
            break
        remaining = deadline - time.monotonic() if deadline is not None else timeout
        if remaining <= 0:
            logger.debug("flat read budget spent; skipping %d hrefs", len(hrefs) - index)
            if unsettled is not None:
                unsettled.update(hrefs[index:])
            break
        try:
            if not first:
                transport.pace()
            first = False
            code, rep = transport.read(href.strip("/").split("/"), timeout=min(timeout, remaining))
            if code == 0x45 and isinstance(rep, dict):
                yield href, _with_link_meta(href, _without_secrets(rep), meta)
            elif code == 0x45 and rep is None and href in empty_ok and href in meta:
                # Command anchors declared in DeviceRegistry.empty_hrefs may
                # answer 2.05 with an empty body on OIC 1.1 boards.
                yield href, _with_link_meta(href, {}, meta)
            else:
                if silent is not None and code == 0x84:
                    silent.add(href)
                logger.debug("flat read %s: answered %d.%02d", href, code >> 5, code & 0x1F)
        except Exception as e:
            logger.debug("flat read %s: %s", href, e)
            if silent is not None and isinstance(e, TimeoutError):
                silent.add(href)
            if unsettled is not None and isinstance(e, OSError):  # a timeout or a lost session
                unsettled.add(href)


# The WiFi passphrase (oic.r.wificonf's cd) and the network's identity: its
# BSSID, and the SSIDs a soundbar's networkInfo reports.
_SECRET_KEYS = frozenset({"cd", "x.com.samsung.bssid", "ssid", "bssid", "wifidirectssid"})


def _without_secrets(rep: dict) -> dict:
    """`rep` without _SECRET_KEYS, at the top level or one level down, so they
    are never cached or stored. tnn (the SSID, or "ethernet" on a wired unit)
    is kept as just "wifi" or "ethernet"."""

    def _strip(value):
        if not isinstance(value, dict) or _SECRET_KEYS.isdisjoint(value):
            return value
        return {k: v for k, v in value.items() if k not in _SECRET_KEYS}

    rep = {k: _strip(v) for k, v in _strip(rep).items()}
    if rep.get("tnn") and str(rep["tnn"]).lower() != "ethernet":
        rep["tnn"] = "wifi"
    return rep
