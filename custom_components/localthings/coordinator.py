"""Coordinator for Local Things integration."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import math
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, cast
from urllib.parse import unquote, urlsplit

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from smartthings_local.errors import (
    EndpointError,
    FragmentLimitTimeoutError,
    HandshakeRefusedError,
    PeerInitiatedHandshakeError,
    SessionClosedError,
    SessionError,
)
from smartthings_local.ocf.state_cache import StateCache

from . import cloudcourse, finish, freezerdoor, port_search, powerscale, probing, tvapps
from .av import AVControl
from .cleanup import async_notify_removed, async_reconcile_entities
from .cloudcourse import CloudCourses
from .cloudcourse import persist as cloud_persist
from .const import (
    CONF_BYPASS_REMOTE_CONTROL,
    CONF_CAMERA_CASTING,
    CONF_CLOUD_COURSES,
    CONF_CLOUD_COURSES_ENABLED,
    CONF_DEVICE_KEY,
    CONF_DEVICE_TYPE,
    CONF_DISABLED_SUBDEVICES,
    CONF_DTLS_ENGINE,
    CONF_EPHEMERAL_SOURCE_PORT,
    CONF_FREEZER_DOOR_XOR,
    CONF_HOST,
    CONF_KNOWN_APPS,
    CONF_LEARN_MODES,
    CONF_LEARNED_MODES,
    CONF_MAC,
    CONF_MANUFACTURER,
    CONF_MFL_HREFS,
    CONF_MODEL,
    CONF_OCF_DEVICE_ID,
    CONF_PORT,
    CONF_PORT_SEARCH,
    CONF_POWER_CORRECTION,
    CONF_PUSH_INPUT_CHANGES,
    CONF_READ_MODE,
    CONF_SERIAL,
    CONF_SIMPLE_POPUPS,
    CONF_TRANSPORT,
    DEFAULT_CAMERA_CASTING,
    DEFAULT_CLOUD_COURSES_ENABLED,
    DEFAULT_LEARN_MODES,
    DEFAULT_PORT_SEARCH,
    DEFAULT_POWER_CORRECTION,
    DEFAULT_PUSH_INPUT_CHANGES,
    DEFAULT_SIMPLE_POPUPS,
    DEVICE_SUPPORT_ISSUE_URL,
    DOMAIN,
    FREEZER_DOOR_ISSUE,
    MULTICAST_SECURE_PORT,
    PORT_SEARCH_OFF,
    PORT_SEARCH_SLOW,
    POWER_ISSUE,
    READ_MODE_MFL_PER_HREF,
    READ_MODE_PER_HREF,
    STUCK_ISSUE,
    SUMMARY_INTERVAL_S,
    TRANSPORT_LEGACY_HTTP,
    TROUBLESHOOTING_URL,
)
from .credentials import (
    DeviceBinding,
    DeviceIdentityMismatch,
    check_device_binding,
    requires_authenticated_device_id,
)
from .devices import device_info_get, device_info_set, device_info_with, set_via_device
from .learned import LEARNABLE, LearnedModes, persist
from .observe import GRACE_PERIOD_S, MODE_OBSERVE, MODE_POLL, ObserveManager
from .playback import PlaybackController
from .refusals import HandshakeHeldOff, RefusalTracker
from .registration import Registration, bound_id, by_id, is_included, is_late
from .registry import CAPABILITIES
from .registry.adapter import flatten
from .registry.batch import is_stub_rep, parse_device0_batch
from .registry.by_type import WRITE_ONLY_PROBES, registry_for
from .registry.by_type import resolve as resolve_registry
from .registry.capabilities import cook, range_hood, tv
from .registry.capabilities.common import (
    REMOTE_CONTROL_HREFS,
    merge_items_field,
    merge_options_field,
    remote_control_enabled,
    remote_control_required_for_write,
)
from .registry.capabilities.laundry import cycle_options, with_reencoded_course
from .registry.capabilities.washer import ai_energy_renewal_due
from .registry.discovery import BoundEntity, bound_from
from .registry.encode import from_json_safe, json_safe
from .registry.entities import ClimateDesc, RemoteDesc
from .registry.flat import (
    FLAT_ENUMERATION_BUDGET_S,
    FLAT_TIMEOUT_S,
    BoardInStandby,
    _link_meta,
    _with_link_meta,
    _without_secrets,
    flat_hrefs,
    iter_resources,
    read_all,
    reads_off,
)
from .registry.identity import (
    DeviceIdentity,
    device_display_name,
    display_serial,
    ocf_device_key,
    proven_ocf_device_id,
    read_identity,
    reread_device,
    reread_links,
    reread_platform,
    resolve_firmware,
    resolve_mac,
    resolve_model,
    resolve_serial,
)
from .registry.mfl import (
    MFL_ENUMERATION_BUDGET_S,
    SOURCE_REGISTRY,
    HrefBackoff,
    candidate_hrefs,
)
from .registry.registry import PROBE_HREFS
from .registry.subdevices import (
    MAIN,
    Subdevice,
    _iter_oic_res_hrefs,
    canonical_view,
    discover_partitioned,
    enumerate_subdevices,
    normalize_seed_batch,
)
from .rekey import rekey_entry
from .session import uses_mfl
from .transport import (
    AuthRejected,
    DecodeError,
    OvenStartUnconfirmed,
    Transport,
    create_transport,
    earlier_hosts,
)
from .transport import local_source_port as _local_source_port
from .transport import spare_source_port as _spare_source_port


def _fragment_lost(sess) -> bool:
    """True once a reply over the fragment length has taken `sess` (#504)."""
    return getattr(sess, "fragment_limit_hit", False)


# Sentinel for apply_cloud_courses: "leave this field as it is",
# distinct from None which means "clear it".
_KEEP = object()

_LOGGER = logging.getLogger(__name__)

_SEED_PATH = ["device", "0"]
# Small and single-block on every board, and any answer counts, a 4.04
# included -- see _session_answers.
_LIVENESS_PATH = ["oic", "d"]

# Discovery snapshot (issue #295): exactly what the last successful first
# cycle fed _run_discovery, so a restart can register the same entities
# while the appliance is unreachable. Kept in .storage rather than on the
# config entry -- it's device state, not configuration, and runs to tens of
# kilobytes.
_SNAPSHOT_VERSION = 1


def snapshot_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, Any]]:
    """This entry's discovery-snapshot store. A free function so
    `async_remove_entry` can delete the file without standing up a whole
    coordinator to reach it."""
    return Store(hass, _SNAPSHOT_VERSION, f"{DOMAIN}.{entry.entry_id}.discovery")


_MODE_SPEC_STORE_VERSION = 1


def mode_spec_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, Any]]:
    """This entry's last modeSpec with entries, per actual mode href (#600);
    see cook.with_cached_specs."""
    return Store(hass, _MODE_SPEC_STORE_VERSION, f"{DOMAIN}.{entry.entry_id}.mode_specs")


_LAST_STATE_VERSION = 1


def last_state_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, Any]]:
    """The live state as it stood when this entry last closed; see
    LocalThingsCoordinator.async_restore_off_state."""
    return Store(hass, _LAST_STATE_VERSION, f"{DOMAIN}.{entry.entry_id}.last_state")


_POWER_SCALE_VERSION = 1


def power_scale_store(hass: HomeAssistant, entry: ConfigEntry) -> Store[dict[str, Any]]:
    """What powerscale.PowerCalibrator has measured so far (#1156)."""
    return Store(hass, _POWER_SCALE_VERSION, f"{DOMAIN}.{entry.entry_id}.power_scale")


def _powered_off(resources: dict[str, dict]) -> bool:
    """Whether these reps have the appliance off, read from the same resource
    the power entity binds to (POWER_GENERIC first, then POWER_VS_FALLBACK)."""
    generic = resources.get("/power/0")
    if generic is not None and "value" in generic:
        return generic["value"] is False
    power = (resources.get("/power/vs/0") or {}).get("x.com.samsung.da.power")
    return isinstance(power, str) and power.lower() == "off"


class _NoOpDescriptor:
    """No-op: StateCache requires an on_observation hook; this integration
    doesn't use per-capability observation hooks."""

    def on_observation(self, state: dict, href: str, rep: dict) -> None:
        return None


_RECOVERY_RETRY_S = 600.0  # re-attempt observe mode this often while polling


def _mac_connections(mac: str | None) -> set[tuple[str, str]]:
    """The device-registry connection a stored MAC contributes, if any.

    Publishing it is what makes the manifest's `registered_devices` DHCP
    matcher work: Home Assistant resolves a sighting's MAC against the
    device registry and hands the flow to whichever integration owns it
    (issue #469).
    """
    return {(CONNECTION_NETWORK_MAC, mac)} if mac else set()


# Debug raw write/read caps (issue #300) -- generous enough for a real
# probing session (the wall-oven reporter's own sequences run well under
# 10 steps) while bounding how long one service call can hold up polling.
_DEBUG_MAX_WRITES = 10
_DEBUG_MAX_SETTLE_S = 30.0
_DEBUG_MAX_VERIFY_AFTER_S = 60.0
# Elements in one Collection batch payload. The cook start measured on an
# NV7000BS is four; the headroom is for permutation testing, not for
# writing a whole device at once.
_DEBUG_MAX_BATCH_ELEMENTS = 16


_MODES_FIELD = "x.com.samsung.da.modes"
_OPTIONS_FIELD = "x.com.samsung.da.options"

# Row lists a write may send only the changed row of, and the field each row
# is matched by (common.merge_items_field).
_MERGED_ROWS = (
    ("x.com.samsung.da.items", "x.com.samsung.da.id"),
    ("x.com.samsung.networkaudio.channelVolume", "name"),
)


def _href_to_path_segs(href: str) -> list[str]:
    """'/mode/vs/0' -> ['mode', 'vs', '0'], the shape a transport's
    `read`/`write` take. Shared by every raw debug read/write path."""
    return [s for s in str(href).strip("/").split("/") if s]


def normalize_href(href: str) -> str:
    """A user-typed href in one canonical spelling. Public because
    services.py must normalize before `Subdevice.to_actual`, which rewrites
    only a trailing '0' segment: '/mode/vs/0/' slips through it unchanged
    and would land on the master's resource, not the subdevice's."""
    return "/" + "/".join(_href_to_path_segs(href))


def split_href_query(href: str) -> tuple[str, tuple[str, ...]]:
    """'/device/1?if=oic.if.b&x=%2C' -> ('/device/1', ('if=oic.if.b', 'x=,')):
    one URI-Query option per `&`-separated parameter, percent-decoded as
    RFC 7252 §6.4 specifies, fragment dropped."""
    parts = urlsplit(href)
    return parts.path, tuple(unquote(q) for q in parts.query.split("&") if q)


def _coap_code_str(code: int) -> str:
    """Raw CoAP response code -> its 'C.DD' rendering (e.g. 0x44 -> '2.04'),
    the class/detail split RFC 7252 §12.1.2 defines. `raw_code` is kept
    alongside it in every debug response so a caller can format it
    differently."""
    return f"{code >> 5}.{code & 0x1F:02d}"


_COAP_BAD_REQUEST = 0x80
_COAP_NOT_FOUND = 0x84
_COAP_METHOD_NOT_ALLOWED = 0x85
# The write-only probe's body under a negotiated fragment length: a field no
# board knows. The OT80H30 drops it and answers 2.04 on /hood/control/vs/0,
# and 4.04 on an href it doesn't have.
_WRITE_ONLY_PROBE_BODY = {"probe": "localthings"}


def _coap_accepted(code: int) -> bool:
    """True for a 2.xx class CoAP response."""
    return (code >> 5) == 2


class DeviceSilent(RuntimeError):
    """The device stopped answering: switched off, asleep or gone."""


class _TvPowerSilent(DeviceSilent):
    """An open TV session gave no usable power response."""


# How a device that is off, asleep or refusing shows: no traceback for these.
_ROUTINE_UNREACHABLE = (OSError, DeviceSilent, BoardInStandby)


class _PrepareFailed(Exception):
    """A prepare_body callback raised; `error` is re-raised as is."""

    def __init__(self, error: Exception) -> None:
        super().__init__(error)
        self.error = error


def _control_refused(response: Any) -> bool:
    """AV boards and air conditioners can answer 2.04 to a command they
    refused, saying so in controlResponse (HW-Q950T, QN90A, MIM-H04N; #719,
    #755, #939). The body can echo the value it refused."""
    control = response.get("controlResponse") if isinstance(response, dict) else None
    return isinstance(control, dict) and control.get("result") is False


def _validate_debug_batch_payload(payload: list) -> None:
    """Shape checks for a Collection batch payload (issue #473).

    `rep` is optional, since the measured cook start leads with a bare
    `{"href": "/devices/0"}` marker. Hrefs are neither validated nor
    rewritten: the payload is the experiment, and correcting a spelling
    the caller is deliberately varying would discard the permutation.
    """
    if not payload or len(payload) > _DEBUG_MAX_BATCH_ELEMENTS:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="debug_batch_too_many_elements",
            translation_placeholders={"max": str(_DEBUG_MAX_BATCH_ELEMENTS)},
        )
    for element in payload:
        if not isinstance(element, dict) or not isinstance(element.get("href"), str):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="debug_batch_element_invalid",
            )
        if not element["href"].strip():
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="debug_batch_element_invalid",
            )
        if "rep" in element and not isinstance(element["rep"], dict):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="debug_batch_element_invalid",
            )


def _batch_element_reps(payload: list) -> dict[str, dict]:
    """`{href: rep}` for the elements of a batch payload that wrote
    something, for verification only -- the payload itself goes on the wire
    whole.

    An empty rep drops out alongside the rep-less markers: neither wrote a
    field, and "every field I sent is present" is vacuously true of both.
    Two elements sharing an href keep the last, the same way `verified`
    already reports only the last payload written to a href.
    """
    return {
        element["href"]: element["rep"]
        for element in payload
        if isinstance(element.get("rep"), dict) and element["rep"]
    }


def _cavity_label(resources: dict[str, dict]) -> str | None:
    """'Upper oven'/'Lower oven' when this subdevice says which cavity it is."""
    cavity = cook.cavity(resources)
    return f"{cavity} oven" if cavity else None


def _main_cavity_label(device_type: str | None, siblings: Iterable[dict[str, dict]]) -> str | None:
    """The main cavity also operates the whole oven without the divider."""
    if device_type != "microwave" and any(
        cook.cavity(resources) == "Lower" for resources in siblings
    ):
        return "Main oven"
    return None


# Write errors after which the session is fine and a re-poll shows the
# appliance's real state; a dead session isn't re-polled (see _async_put).
_APPLIANCE_ANSWERED = frozenset({"command_refused", "command_not_confirmed"})
# hass.data key: entries already reloaded this run for a changed device type,
# so a type that flips between reads can't reload in a loop.
_TYPE_RELOADS = f"{DOMAIN}_type_reloads"


def _refusal(code: int, response: Any) -> str:
    """A refused write's CoAP code, with the appliance's own reason when it
    gave one (`Control fail, <...>`; see transport.Transport)."""
    text = _coap_code_str(code)
    if _control_refused(response):
        reason = response["controlResponse"].get("errorCode")
        return f"{text} controlResponse.result=false" + (f" ({reason})" if reason else "")
    return f"{text} {response}" if isinstance(response, str) and response else text


def _field_present_in(key: str, value: Any, readback: dict) -> bool:
    """Compare written fields, allowing the device's merged options and items."""
    if key not in readback:
        return False
    current = readback.get(key)
    if key == "x.com.samsung.da.options" and isinstance(value, list) and isinstance(current, list):
        return all(token in current for token in value)
    if key == "x.com.samsung.da.items" and isinstance(value, list) and isinstance(current, list):
        return _items_present_in(value, current)
    if key == "x.com.samsung.da.desired":
        # Legacy HTTPS returns numeric setpoints even when the request used
        # strings. IDs, units and other fields still compare without coercion.
        if type(value) not in (str, int, float) or type(current) not in (str, int, float):
            return False
        try:
            wanted, actual = Decimal(str(value)), Decimal(str(current))
        except InvalidOperation:
            return False
        return wanted.is_finite() and actual.is_finite() and wanted == actual
    return current == value


def _items_present_in(written: list, current: list) -> bool:
    """Match partial writes by unique ID; reads also carry metadata and sibling items."""
    if not written:
        return current == written
    id_key = "x.com.samsung.da.id"
    if not all(
        isinstance(item, dict) and isinstance(item.get(id_key), str) and item[id_key]
        for item in [*written, *current]
    ):
        return False
    indexed = {item[id_key]: item for item in current}
    if len(indexed) != len(current) or len({item[id_key] for item in written}) != len(written):
        return False
    return all(
        item[id_key] in indexed
        and all(_field_present_in(k, v, indexed[item[id_key]]) for k, v in item.items())
        for item in written
    )


def _payload_present_in(payload: dict | list, readback: dict) -> bool:
    """Whether everything `payload` wrote is present in `readback`.

    For a Property map that is the field-by-field comparison this has
    always made. For a batch it is the same comparison per element,
    against that element's own href in the parsed readback -- so a batch
    reports held/changed for the resources it actually named, not for the
    Collection it was posted to, which no useful claim can be made about.
    """
    if isinstance(payload, dict):
        return all(_field_present_in(k, v, readback) for k, v in payload.items())
    return all(
        _payload_present_in(rep, readback.get(element_href) or {})
        for element_href, rep in _batch_element_reps(payload).items()
    )


def _validate_debug_write_item(item: dict) -> tuple[list[str], str, dict | list, float, bool]:
    """The checks `async_raw_write` has always applied to a single write
    (issue #54), reused per-item by `async_raw_write_sequence` (issue
    #300). Payload is checked before href, matching the original
    single-write order -- not load-bearing for any test, just avoiding a
    silent behavior change in the refactor.

    A payload may also be a *list*, which is an OCF Collection batch --
    the `[{href, rep}, ...]` shape `/device/0` answers on a read and the
    one shape measured to start a cook (issue #473). Nothing here inspects
    the href to decide: a board that takes a batch on some other
    collection is a board this should work on too.
    """
    payload = item.get("payload")
    if isinstance(payload, list):
        _validate_debug_batch_payload(payload)
    elif not isinstance(payload, dict) or not payload:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="debug_payload_empty",
        )
    path_segs = _href_to_path_segs(item.get("href", ""))
    if not path_segs:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="resource_href_required",
        )
    settle = item.get("settle") or 0.0
    if not 0 <= settle <= _DEBUG_MAX_SETTLE_S:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="debug_settle_out_of_range",
        )
    # Only an explicit False skips the follow-up read: a caller that knows
    # nothing about the key (the options-flow debug panel) keeps the old
    # readback-always behavior.
    readback = item.get("readback") is not False
    return path_segs, "/" + "/".join(path_segs), cast(dict | list, payload), settle, readback


def disabled_subdevice_keys(options: Mapping[str, Any]) -> frozenset[str]:
    """The subdevice keys CONF_DISABLED_SUBDEVICES switches off."""
    return frozenset(options.get(CONF_DISABLED_SUBDEVICES) or ())


class _Polled(dict[str, dict]):
    """A flat poll's resources, plus the hrefs it left to read one per
    session-lock hold (`DeviceRegistry.read_per_href_lock`)."""

    def __init__(self, resources: dict[str, dict], deferred: list[str]) -> None:
        super().__init__(resources)
        self.deferred = deferred


class _AwakeOnly(dict[str, dict]):
    """The awake href's rep alone, from a board this run hasn't discovered
    yet: enough to show it on while its full read is still to come."""


class LocalThingsCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Manages one Samsung appliance: session, discovery, polling."""

    bound: list[BoundEntity]
    device_info: DeviceInfo
    device_key: str

    # Class-level so tests can shrink these via patch.object() without
    # touching the production defaults.
    _SUBPOLL_STEP_S: float = SUMMARY_INTERVAL_S / 10  # 3.0 s
    # Sub-polls hold off this long after a key or a volume step: a TV's per-href reads
    # kept the lock busy most of the time, so each key of a burst queued behind one.
    _KEY_QUIET_S: float = 6.0
    _OBSERVE_GRACE_PERIOD_S: float = GRACE_PERIOD_S
    _RECONNECT_PAUSE_S: float = 5.0
    # Between lookups of a moved secure port while the device stays
    # unreachable. It doesn't grow: a washer or soundbar switched on after
    # hours off can be on a new port, and only a lookup finds it (#1315).
    _REDISCOVERY_INTERVAL_S: float = 60.0
    # Cap of the doubling poll interval of a dark TV whose SSDP announcements
    # reach Home Assistant; its power-on announcement finds it (async_device_announced).
    _DARK_POLL_MAX_S: float = 120.0

    # A single reconnect is normal appliance behavior (README's "Known
    # device behavior"); only escalate once they pile up in a trailing
    # window (issue #119). Can't be a literal 60s: consecutive attempts are
    # always >= one summary interval + _RECONNECT_PAUSE_S apart, so at most
    # ~2 could ever land in 60s regardless of how unhealthy the connection
    # is. 300s/3 is reachable under normal polling and still a reasonable
    # "actually broken" proxy.
    _RECONNECT_WARN_WINDOW_S: float = 300.0
    _RECONNECT_WARN_THRESHOLD: int = 3

    # A block-level ACK timeout on the summary GET doesn't prove the session
    # is dead (see _poll_once) -- require this many in a row before treating
    # it as one, so one slow transfer doesn't tear down a working OBSERVE
    # subscription. Only covers the case the liveness probe says is slow
    # rather than dead: smartthings-local >= 0.1.6 raises a distinct
    # SessionClosedError the moment a dead reader thread is confirmed, and
    # _defer_reconnect_for never defers that.
    _POLL_TIMEOUT_LIMIT: int = 3
    # Failed cycles an appliance that answers its port lookup keeps its last
    # values for before it reads unavailable; a lone outage is routine
    # (README's "Known device behavior"), hours of one are not (issue #1298).
    _AWAKE_CARRY_CYCLES: int = 3
    # Consecutive /device/0 polls that didn't fit the fragment length before
    # an MFL entry is read per href instead (#504); one can be a board busy.
    _MFL_SWITCH_AFTER: int = 2
    _LIVENESS_PROBE_TIMEOUT_S: float = 5.0

    # Named (not inline literals) so the write-settle window in
    # async_send_command can be sized to outlast both round trips a write
    # triggers: the PUT itself, then the confirming summary poll.
    _POST_TIMEOUT_S: float = 8.0
    # How long a write sent with Remote Control off is given before it is
    # read back (_took_effect).
    _CONFIRM_DELAY_S: float = 3.0
    # Cycles a banked href's owner must answer without it before the
    # snapshot lets it go (_track_unconfirmed): about two hours on a
    # Collection board, and several times _PROBE_EVERY_N_CYCLES so a probe
    # href gets a few reads first. A flat board answers in full only every
    # _FLAT_FULL_EVERY_N_POLLS polls, so there it is about eight.
    _PRUNE_AFTER_CYCLES: int = 240
    # A known sub-unit that isn't live (switched off at startup, say) gets
    # its seed read after this many cycles, doubling to the cap while it
    # stays quiet or fails the liveness gate (_recover_dormant).
    _DORMANT_RETRY_CYCLES: int = 10
    _DORMANT_RETRY_MAX_CYCLES: int = 120
    _DORMANT_SEED_TIMEOUT_S: float = 3.0
    _POLL_TIMEOUT_S: float = 35.0
    # Summary polls run every 30 s; probe hrefs get one read per this many
    # cycles (~30 min). A usage file gains one record a day and costs a
    # multi-KB blockwise transfer, so anything faster is pure waste
    # (issue #301).
    _PROBE_EVERY_N_CYCLES: int = 60
    # Per href, and for the whole probe pass. A few-KB blockwise transfer
    # needs more than a Property map's 10 s, but not the summary poll's 35 s
    # -- and the total matters more than the per-href figure here: the
    # first-discovery probe runs inside entry setup, and the periodic one
    # holds _session_lock, which entity writes also need. On a composite
    # appliance the href count is 2 x (1 + subdevices), so an unbounded pass
    # would scale with the hardware. Same reasoning, and roughly the same
    # budget, as registry.subdevices' enumeration budget.
    _PROBE_TIMEOUT_S: float = 12.0
    _PROBE_BUDGET_S: float = 20.0
    # Flat-board sweep (self._flat): the bound and cold-tier hrefs the
    # sub-polls don't cover, only every Nth poll, with one liveness GET in
    # between. A sweep holds the session lock that writes wait on, for up to
    # the budget when hrefs time out.
    _FLAT_TIMEOUT_S: float = FLAT_TIMEOUT_S
    _FLAT_BUDGET_S: float = 20.0
    _FLAT_FULL_EVERY_N_POLLS: int = 4
    # The once-per-start /device/0 GET of a per-href entry (_device0_answers).
    _READ_MODE_CHECK_TIMEOUT_S: float = 10.0
    # Times the awake href is asked before a TV coming on is read in full.
    _AWAKE_READ_TRIES: int = 3
    # One paced read on a live board: the transport's 5 requests/s plus the
    # round trip.
    _FLAT_READ_S: float = 0.3

    # First-discovery subdevice enumeration is part of config-entry setup, so
    # it must have a finite wall-clock cost. A UUID-prefixed AC whose
    # /<uuid>/device/0 Collection is absent falls back to individual property
    # probes; some firmware silently drops unknown prefixed paths instead of
    # returning 4.04, making the old 10s-per-href scan take several minutes.
    # Keep enough time for a real blockwise Collection response, then use
    # short timeouts for the small Property resources, all under one budget.
    _SUBDEVICE_ENUMERATION_BUDGET_S: float = 15.0
    # A MIM-H04EN with ten units listed needed ~45 s to answer every seed
    # (issue #1060), so the budget grows with the units the bridge lists.
    _SUBDEVICE_ENUMERATION_PER_UNIT_S: float = 4.5
    _SUBDEVICE_ENUMERATION_MAX_BUDGET_S: float = 90.0
    _SUBDEVICE_COLLECTION_TIMEOUT_S: float = 10.0
    _SUBDEVICE_PROPERTY_TIMEOUT_S: float = 1.0

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        # Per-device logger so every log line (including the base
        # coordinator's and ObserveManager's) identifies which device it's
        # about, instead of a shared module-level logger.
        self._log = logging.getLogger(f"{__name__}.{entry.data[CONF_HOST]}")
        super().__init__(
            hass,
            self._log,
            config_entry=entry,
            name=f"{DOMAIN}_{entry.data[CONF_HOST]}",
            update_interval=timedelta(seconds=SUMMARY_INTERVAL_S),
        )
        self._entry = entry
        self._session: Transport | None = None
        self._identity: DeviceIdentity | None = None
        self._discovered = False
        self.bound = []
        self._registration_evidence: dict[str, dict] = {}
        # Which bound entities platforms register, and which have anything
        # to show (issue #807) -- see registration.py.
        self.registration = Registration()
        # What was last banked, so a prune or a late decision can rewrite the
        # snapshot without a fresh discovery.
        self._banked_resources: dict[str, dict] = {}
        self._banked_candidates: list[Subdevice] = []
        # Banked hrefs this run hasn't heard from yet, by owning subdevice
        # key, and how many cycles each owner has answered -- see
        # _track_unconfirmed.
        self._unconfirmed: dict[str, str] = {}
        # Hrefs let go of this run: still swept last, and banked again by
        # _regrow if they answer.
        self._pruned: set[str] = set()
        # Per href, every field a partition has seen this run -- see _regrow.
        self._seen_fields: dict[str, frozenset[str]] = {}
        # Hrefs only writes have put in the cache, with how many of those
        # writes haven't failed -- see _write_value_only.
        self._write_only_values: dict[str, int] = {}
        self._owner_cycles: dict[str, int] = {}
        self._known_subdevices: list[Subdevice] = []
        # Per owner, what it answered on the read discovery ran on -- see
        # _owners_awake.
        self._awake_baseline: dict[str, frozenset[str]] = {}
        # Per dormant sub-unit key: the cycle its seed is next read at, and
        # the current backoff -- see _recover_dormant.
        self._cycles = 0
        self._dormant_due: dict[str, int] = {}
        self._dormant_backoff: dict[str, int] = {}
        self._snapshot_store = snapshot_store(hass, entry)
        self._mode_spec_store = mode_spec_store(hass, entry)
        self._last_state_store = last_state_store(hass, entry)
        self._power_scale_store = power_scale_store(hass, entry)
        # Restored by async_load_power_scale before the first refresh.
        self._power_scale = powerscale.PowerCalibrator()
        self._power_scale_dirty = False
        self._power_scale_saved_at = time.monotonic()
        # Set by async_restore_off_state: the cache holds the state saved at
        # the last close, carried through outages as a discovered device's is.
        self._carrying_off_state = False
        # A rehydrated board showed on from its awake href alone; the full
        # read that discovers it hasn't succeeded yet.
        self.awake_only = False
        # Removes the saved state once the appliance answers live; see
        # _mark_device_answered.
        self._last_state_discard: asyncio.Task[None] | None = None
        # Loaded by async_load_mode_specs before the first refresh.
        self._mode_specs: dict[str, Any] = {}
        self._mode_specs_lock = threading.Lock()
        # Set by async_close: a save queued from another thread after unload
        # would recreate the file async_remove_entry deletes.
        self._closed = False
        # Set only while this entry runs on a snapshot instead of a live poll
        # -- see async_rehydrate.
        self._rehydrate_resources: dict[str, dict] | None = None
        # Remembered reps first discovery stood in for a late_evidence gate
        # the live read couldn't decide (_registration_resources).
        self._discovery_extra: dict[str, dict] = {}
        # Sibling indoor subdevices on this connection (issue #177); set
        # once at first discovery, narrowed to the ones with live state (see
        # subdevices.discover_partitioned). Never includes MAIN itself.
        self.subdevices: list[Subdevice] = []
        # Candidates the liveness gate rejected (e.g. an unused SmartThings
        # slot that still answers its seed) -- surfaced in diagnostics.
        self._skipped_subdevices: list = []
        # Candidates the user switched off (CONF_DISABLED_SUBDEVICES); kept
        # so the options flow can offer them again. The keys are fixed for
        # this setup: changing them reloads the entry.
        self.disabled_subdevices: list[Subdevice] = []
        self.disabled_keys = disabled_subdevice_keys(entry.options)
        # Rejected candidates' raw reps, kept for diagnostics only (see
        # _live_subdevice_resources) -- never applied to the state cache, or
        # they'd sit frozen at first-discovery value looking live.
        self._skipped_subdevice_resources: dict[str, dict] = {}
        # /multidevice/vs/0's rep if this board answers it -- corroborates
        # the liveness gate without deciding it; kept outside `resources`.
        self._multidevice: dict = {}
        # What each subdevice probe found, keyed by seed href -- lets
        # diagnostics distinguish "checked, nothing there" from "never
        # checked".
        self._subdevice_probes: dict[str, bool] = {}
        # canonical_resources() memo; invalidated in _on_cache_changed so
        # climate.py's frequent per-property reads don't rebuild it from
        # scratch each time.
        self._canonical_cache: dict[tuple[str, str], dict] = {}
        # Localized {instance_name} labels keyed by instance-name id, loaded
        # at setup by entity.async_load_instance_names (issue #533).
        self.instance_names: dict[str, str] = {}
        self._observed_sensing: set[str] = set()
        self._cache = StateCache(_NoOpDescriptor())
        self._cache.set_on_change(self._on_cache_changed)
        self._observe = ObserveManager(self._cache, logger=self._log)
        # Modes this device reported itself in but never advertised as
        # supported (issue #327), restored from the entry so one learned
        # last week is still offered today. See learned.py.
        self._learned = LearnedModes(entry.data.get(CONF_LEARNED_MODES))
        # Cloud "Download" programs discovered on this device (issue #342).
        # Same restore-from-entry shape as _learned above; see cloudcourse.py.
        self._cloud = CloudCourses(entry.data.get(CONF_CLOUD_COURSES))
        # When each running cycle's remainingTime arrived (issue #772).
        self._finish = finish.FinishAnchors()
        # The freezer door on models that report it XOR the fridge door
        # (issue #1091); see freezerdoor.py.
        self._freezer_door = freezerdoor.FreezerDoor()
        self._freezer_door_recheck: asyncio.TimerHandle | None = None
        self._xor_detector = freezerdoor.XorDetector()
        # Apps a TV has been seen running, launchable by name; see tvapps.py.
        self._apps = tvapps.KnownApps(entry.data.get(CONF_KNOWN_APPS))
        # An oven cavity's mode/setpoint/cook time chosen while idle, held
        # until a start sends them (issue #473); see cook.HeldCook.
        self._held_cooks: dict[Subdevice, cook.HeldCook] = {}
        # Narrowed to this device's own climate hrefs once discovery has
        # run -- see _refresh_learnable_hrefs.
        self._learnable_hrefs: dict[str, frozenset[str] | None] = {}
        # When each subdevice's AI Energy Mode renewal was last tried.
        self._ai_energy_renewed_at: dict[str, float] = {}
        self._observe.set_on_applied(self._on_rep_applied)
        self._push_pending = False
        self._push_pending_lock = threading.Lock()
        # Identity is resolved once by the config flow's probe (issue #236).
        # device_key mints permanent registry keys, so it must be correct
        # before the first entity registers -- a placeholder corrected once
        # the first poll lands orphans the first device/entity pair instead.
        # Ordered so an entry that has not polled since upgrading still
        # loads under the key its registry rows already carry: the v4 UUID
        # (issue #381), else the pre-v4 serial, else the host (#83/#189).
        self.device_key = (
            entry.data.get(CONF_DEVICE_KEY) or entry.data.get(CONF_SERIAL) or entry.data[CONF_HOST]
        )
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, self.device_key)},
            connections=_mac_connections(entry.data.get(CONF_MAC)),
            name=device_display_name(
                entry.data.get(CONF_DEVICE_TYPE), entry.data.get(CONF_MODEL) or ""
            ),
            manufacturer=entry.data.get(CONF_MANUFACTURER) or "Samsung",
            model=entry.data.get(CONF_MODEL) or None,
        )
        self._session_lock = asyncio.Lock()
        self._subpoll_task: asyncio.Task | None = None
        self._hot_hrefs: list[str] = []
        self._warm_hrefs: list[str] = []
        # Coverage-only hrefs a flat board's full sweep re-reads, which
        # `bound` never carries.
        self._cold_hrefs: list[str] = []
        self.device_type_name: str | None = None
        self.one_ui_version: str = ""
        self._consecutive_poll_timeouts = 0
        self._probe_cycles = 0
        # Set by _poll_once when the failure was the DTLS handshake itself.
        # A switched-off appliance fails there every cycle, and there is no
        # session to tear down and re-establish -- see _async_update_data.
        self._handshake_failed = False
        # Secure-port rediscovery after a failed handshake (see
        # _connect_session): the next lookup's earliest time, and a
        # port followed but not yet written to the entry.
        self._next_rediscovery_ts = 0.0
        self._moved_port: int | None = None
        # Set by the last lookup that ran: the device advertised its secure
        # ports, so it is on the network however its handshake went.
        self._answered_lookup = False
        # The port search after a lookup that found nothing (#977), run off
        # the session lock. A find counts as one only once a session opens:
        # `_found_by_search` is the secure port it read, `_search_unproven`
        # that no session has opened since.
        self._search_gate = port_search.ReconnectGate()
        self._search_task: asyncio.Task | None = None
        self._search_cancel = threading.Event()
        self._found_by_search: int | None = None
        self._search_unproven = False
        # Whether it keeps refusing the handshake, and how long to leave it be.
        self._refusals = RefusalTracker()
        # The last values were dropped this outage, so they stay dropped until
        # the device answers again.
        self._stopped_carrying = False
        self._other_hosts: list[str] = []
        self._note_other_hosts()
        # The transport whose handshake is in flight (cancel_connect), and the
        # look a device announcing itself started (async_device_announced).
        self._connecting: Transport | None = None
        self._announce_task: asyncio.Task | None = None
        # The session opened on the identity already held (_known_identity).
        self._identity_due = False
        # The next handshake leaves from the spare source port: the last one was
        # cut, and a TV may still be answering it (spare_source_port).
        self._use_spare_port = False
        # This device's SSDP announcements reach Home Assistant.
        self._announces = False
        # The last cycle found the board in network standby, session open.
        self._standby_cycle = False
        self._ambient_light_confirmed = False
        self._standby_light: tuple[Transport, frozenset[str], float] | None = None
        self._cancel_standby_light_expiry: CALLBACK_TYPE | None = None
        # True while the poll holds the session lock (_poll_lock).
        self._polling = False
        # The last non-empty /oic/res answer: kept across a reconnect whose
        # identity read failed, since write-only hrefs are known only from it.
        self._last_oic_res: list = []
        self._advertised: tuple[list, frozenset[str]] | None = None
        # Write-only hrefs /oic/res doesn't list that a probe found
        # (_probe_write_only_blocking), kept in the snapshot like /oic/res.
        self._write_only_hrefs: frozenset[str] = frozenset()
        self.av = AVControl(self)
        self.playback = PlaybackController(self)
        # Consecutive cycles that ended with no data from the device, so an
        # outage is reported once rather than once per poll (issue #269).
        self._failed_cycles = 0
        # When a poll last got through. Entities keep their last values while
        # the device is dark (issue #295), so this is what tells them apart
        # from live ones (issue #648).
        self.last_response: datetime | None = None
        self._unbound_hrefs: list[str] = []
        self._reconnect_times: list[float] = []
        # See _maybe_retry_observe_mode: last_mode_change_ts alone doesn't
        # move on a failed attempt, so this tracks attempts too.
        self._last_observe_attempt_ts = 0.0
        # Set by both reconnect paths (poll and command) that hand back a
        # session with zero OBSERVE registrations while mode was still
        # observe; consumed once to trigger an immediate resubscribe
        # instead of waiting out _RECOVERY_RETRY_S.
        self._resubscribe_due = False
        # No /device/0 Collection (registry/flat.py): polled per href. Set
        # up from the entry (CONF_READ_MODE, decided at setup) and undone
        # only on proof, a /device/0 answering 2.05 (see _device0_answers).
        read_mode = self._entry.data.get(CONF_READ_MODE)
        self._flat = read_mode in (READ_MODE_PER_HREF, READ_MODE_MFL_PER_HREF)
        # A flat board on a fragment length (#504): read per href, but an
        # appliance in every other respect, and /oic/res isn't its whole list.
        self._mfl_reads = read_mode == READ_MODE_MFL_PER_HREF
        self._href_backoff = HrefBackoff() if uses_mfl(self._entry.data) else None
        self._fragment_limit_polls = 0
        # Where each href of an MFL per-href read came from (registry/mfl.py).
        self._mfl_sources: dict[str, str] = {}
        # Candidates discovery skipped while backed off: read again on full
        # sweeps until they answer or stop timing out, so _regrow binds them.
        self._mfl_retry_hrefs: list[str] = []
        self._read_mode_checked = False
        self._flat_poll = 0
        self._subpoll_turn = 0
        # Set per family at discovery (registry/by_type).
        self._subscribe_tiers: tuple[str, ...] = ("hot", "warm")
        self._read_per_href_lock = False
        self._keys_quiet_until = 0.0
        self._mode_writes: Counter[tuple[str, str]] = Counter()
        self._write_settle_s: float = self._POST_TIMEOUT_S + self._POLL_TIMEOUT_S

    # ------------------------------------------------------------------
    # Session management (all blocking — must run in executor)
    # ------------------------------------------------------------------

    @property
    def last_resources(self) -> dict:
        return self._cache.snapshot()

    def write_settling(self, href: str) -> bool:
        """Whether an optimistic write to `href` is still inside its settle
        window, so the cache holds what was written rather than a poll."""
        return self._observe._is_settling(href)

    def resource(self, href: str) -> dict:
        """A single href's rep. Cheaper than `last_resources.get(href)`,
        which copies every tracked href to build the snapshot dict."""
        return self._cache.get(href) or {}

    def cached_resource(self, href: str) -> dict | None:
        """Like `resource`, but None for an href the cache doesn't hold."""
        return self._cache.get(href)

    def transport_diagnostics(self) -> dict[str, Any]:
        return self._session.diagnostics() if self._session is not None else {}

    def entity_resources(self) -> dict[str, dict]:
        """The live snapshot as entity descriptors should see it: the device's
        own reps, plus this integration's discovered cloud programs merged
        onto /course/vs/0 under cloudcourse.FIELD (issue #342), the course
        that resource's own options[] array dropped (issue #1362, see
        laundry.with_reencoded_course), and for an oven the upper cavity's
        modeSpec shared with the lower one and each idle cavity's held cook
        choices (issue #473, see cook.py).

        Merged at read time rather than applied to the state cache, so the
        synthetic field can never be polled over or written to the device --
        `last_resources` stays exactly what the appliance reported. It rides
        on the rep instead of a resource of its own because rep_fn receives
        only its own href's rep: a sibling href would be invisible to it, and
        /course/vs/0 is the one resource every consumer of this data is
        already bound to.

        MAIN only, by construction: cloudcourse.COURSE_HREF is a canonical
        href and this snapshot is keyed by actual ones, so a composite
        appliance's second course resource (/<uuid>/course/vs/0 on the
        one-body washer-dryer) is not merged and not learned from. No device
        seen so far advertises cloud programs on anything but MAIN; making
        this per-subdevice means keying the store by actual href the way
        LearnedModes does, and migrating the persisted shape.
        """
        snapshot = self._with_held_cooks(self._cook_view(self.last_resources))
        for href, field in self._finish.fields().items():
            if rep := snapshot.get(href):
                snapshot[href] = {**rep, finish.FIELD: field}
        for href in tuple(self._observed_sensing):
            if rep := snapshot.get(href):
                snapshot[href] = {**rep, range_hood.SENSING_OBSERVED: True}
        if (rep := snapshot.get(freezerdoor.FREEZER_HREF)) and self._freezer_door_xor():
            snapshot[freezerdoor.FREEZER_HREF] = self._with_freezer_door(rep)
        if rep := snapshot.get(powerscale.HREF):
            snapshot[powerscale.HREF] = self._with_corrected_power(rep)
        launch_rep = snapshot.get(tvapps.LAUNCH_HREF)
        if launch_rep is not None:
            snapshot[tvapps.LAUNCH_HREF] = self._with_known_apps(launch_rep)
        rep = snapshot.get(cloudcourse.COURSE_HREF)
        if rep is None:
            return snapshot
        rep = with_reencoded_course(rep, snapshot)
        if view := self._cloud_view():
            rep = {**rep, cloudcourse.FIELD: view}
        snapshot[cloudcourse.COURSE_HREF] = rep
        return snapshot

    def _freezer_door_xor(self) -> bool:
        chosen = self._entry.options.get(CONF_FREEZER_DOOR_XOR)
        if chosen is None:
            return freezerdoor.xor_encoded(self.resource(freezerdoor.INFO_HREF))
        return bool(chosen)

    @property
    def has_freezer_door_pair(self) -> bool:
        """Whether this appliance reports the two doors CONF_FREEZER_DOOR_XOR
        is about."""
        resources = self.discovery_resources
        return freezerdoor.COOLER_HREF in resources and freezerdoor.FREEZER_HREF in resources

    def freezer_door_diagnostics(self) -> dict[str, Any]:
        return {
            "decoding": self._freezer_door_xor(),
            "option": self._entry.options.get(CONF_FREEZER_DOOR_XOR),
            "coupling_score": self._xor_detector.score,
        }

    def _detect_freezer_door_xor(self, href: str, rep: dict, source: str) -> None:
        """Runs from _on_rep_applied, on whichever thread applied `rep`."""
        coupled = self._xor_detector.observe(
            href, rep, source == "observe", self._freezer_door.clock()
        )
        if coupled is not None:
            self.hass.add_job(self._update_freezer_door_issue, coupled)

    @callback
    def _update_freezer_door_issue(self, coupled: bool) -> None:
        if self._closed:
            return
        issue_id = f"{FREEZER_DOOR_ISSUE}_{self._entry.entry_id}"
        if not coupled:
            self._withdraw_issue(issue_id)
        elif CONF_FREEZER_DOOR_XOR not in self._entry.options and not self._freezer_door_xor():
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                data={"entry_id": self._entry.entry_id},
                is_fixable=True,
                # The openings behind it aren't counted again after a restart.
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=FREEZER_DOOR_ISSUE,
                translation_placeholders={"device_name": self._entry.title},
            )

    @callback
    def _withdraw_issue(self, issue_id: str) -> None:
        """Delete a repair that no longer applies, unless the user ignored it:
        deleting that would forget the choice and let it be raised again."""
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
        if issue is not None and issue.dismissed_version is None:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def _note_refusal(self, e: Exception) -> None:
        """Count a cycle's failure towards a likely stuck appliance, and raise
        the repair when it is one. AV boards are left out: whether a TV in
        standby refuses for hours is not known."""
        if self._av_flat or isinstance(e, HandshakeHeldOff):
            return
        if not isinstance(e, HandshakeRefusedError):
            if self._refusals.failed_otherwise():
                # No longer refusing, so the repair's text doesn't describe it.
                self._withdraw_issue(f"{STUCK_ISSUE}_{self._entry.entry_id}")
            return
        # Either means a session has opened on this entry before; a restart
        # loads a stuck appliance from its snapshot.
        if not (self._discovered or self.rehydrated):
            return
        if not self._refusals.refused(time.monotonic()):
            return
        # It answers, so it isn't the switched-off appliance carrying is for.
        self._stopped_carrying = True
        self._log.warning(
            "the appliance has answered handshakes only with a refusal for %d minutes or more, "
            "so it is likely stuck; trying less often until it accepts one",
            self._refusals.STUCK_AFTER_S // 60,
        )
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"{STUCK_ISSUE}_{self._entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=STUCK_ISSUE,
            translation_placeholders={"device_name": self._entry.title},
        )

    def _hold_off_if_stuck(self) -> None:
        """Raise HandshakeHeldOff while a likely stuck appliance is left be,
        unless it shows signs of a restart. Blocking."""
        if not self._refusals.holding(time.monotonic()):
            return
        try:
            moved, answered = probing.moved_secure_port(
                self._entry.data[CONF_HOST],
                self._entry.data[CONF_PORT],
                self._entry.data.get(CONF_OCF_DEVICE_ID),
            )
        except Exception as e:
            self._log.debug("lookup of a likely stuck appliance failed: %s", e)
            moved, answered = None, False
        if self._refusals.restarted(answered, moved):
            self._log.debug("the appliance looks restarted; trying a handshake now")
            # So a stored port that went stale is followed in this same cycle.
            self._next_rediscovery_ts = 0.0
            return
        raise HandshakeHeldOff("likely stuck; no handshake tried this cycle")

    @callback
    def async_clear_answered_issues(self) -> None:
        """Drop the repairs whose question the saved options now answer."""
        self._refresh_power_issue()
        if CONF_FREEZER_DOOR_XOR in self._entry.options:
            ir.async_delete_issue(self.hass, DOMAIN, f"{FREEZER_DOOR_ISSUE}_{self._entry.entry_id}")

    async def async_test_freezer_door(
        self, judge: Callable[[freezerdoor.DoorReps, freezerdoor.DoorReps], str]
    ) -> str:
        """`judge`, one of freezerdoor's verdicts, on two live reads of both
        doors."""
        try:
            first = await self._async_read_doors()
            await asyncio.sleep(freezerdoor.SETTLE_S)
            return judge(first, await self._async_read_doors())
        except HomeAssistantError:
            return "cannot_read"

    async def _async_read_doors(self) -> freezerdoor.DoorReps:
        reps = []
        for href in (freezerdoor.COOLER_HREF, freezerdoor.FREEZER_HREF):
            code, rep, _body = await self.async_raw_read(href)
            reps.append(rep if _coap_accepted(code) else {})
        return reps[0], reps[1]

    # ------------------------------------------------------------------
    # Power correction (issue #1156) -- see powerscale.py
    # ------------------------------------------------------------------

    @property
    def can_correct_power(self) -> bool:
        family = self.device_type_name or self._entry.data.get(CONF_DEVICE_TYPE)
        return registry_for(family).calibrates_power and powerscale.HREF in self.discovery_resources

    @property
    def _power_correction_enabled(self) -> bool:
        return bool(self._entry.options.get(CONF_POWER_CORRECTION, DEFAULT_POWER_CORRECTION))

    def _with_corrected_power(self, rep: dict) -> dict:
        factor = self._power_scale.factor if self._power_correction_enabled else None
        return powerscale.corrected(rep, factor) if factor is not None else rep

    def power_correction_diagnostics(self) -> dict[str, Any]:
        return {"enabled": self._power_correction_enabled, **self._power_scale.diagnostics()}

    async def async_load_power_scale(self) -> None:
        try:
            stored = await self._power_scale_store.async_load()
        except Exception as e:  # corrupt or unreadable store
            self._log.warning("could not read the power calibration: %s", e)
            return
        self._power_scale = powerscale.PowerCalibrator(stored)
        self._refresh_power_issue()

    # A crash loses at most this much measuring; a clean stop loses none.
    _POWER_SCALE_SAVE_S = 3600.0

    @callback
    def _on_power_measured(self) -> None:
        """More power and energy was matched, which may have moved the factor."""
        if self._closed:
            return
        self._power_scale_dirty = True
        self._canonical_cache.clear()
        self._refresh_power_issue()
        if time.monotonic() - self._power_scale_saved_at >= self._POWER_SCALE_SAVE_S:
            # Tracked by the entry, for the same reason as the modeSpec save.
            self._entry.async_create_background_task(
                self.hass, self._async_save_power_scale(), "localthings_save_power_scale"
            )

    async def _async_save_power_scale(self) -> None:
        self._power_scale_saved_at = time.monotonic()
        self._power_scale_dirty = False
        try:
            await self._power_scale_store.async_save(self._power_scale.snapshot())
        except Exception as e:
            self._power_scale_dirty = True
            self._log.warning("could not write the power calibration: %s", e)

    @callback
    def _refresh_power_issue(self) -> None:
        issue_id = f"{POWER_ISSUE}_{self._entry.entry_id}"
        if not self._power_correction_enabled:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        elif self._power_scale.offerable:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                data={"entry_id": self._entry.entry_id},
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=POWER_ISSUE,
                translation_placeholders={"device_name": self._entry.title},
            )
        else:
            self._withdraw_issue(issue_id)

    async def async_accept_power_factor(self) -> bool:
        """Start dividing the power by the measured factor, as the user asked;
        False if the readings no longer support one."""
        accepted = self._power_scale.accept()
        await self._async_power_scale_changed()
        return accepted

    async def async_restart_power_calibration(self) -> None:
        """Forget the factor and everything measured for it."""
        self._power_scale.reset()
        await self._async_power_scale_changed()

    async def _async_power_scale_changed(self) -> None:
        await self._async_save_power_scale()
        ir.async_delete_issue(self.hass, DOMAIN, f"{POWER_ISSUE}_{self._entry.entry_id}")
        self._canonical_cache.clear()
        self._push_cache_snapshot()

    def _with_freezer_door(self, rep: dict) -> dict:
        return {**rep, freezerdoor.FIELD: self._freezer_door.value(self._freezer_door.clock())}

    @callback
    def _recheck_freezer_door(self) -> None:
        """Push again once the door pair has settled, as nothing else may
        arrive to re-read the decoded freezer door."""
        if self._closed:
            # The add_job hop can land after async_close cancelled the last one.
            return
        if self._freezer_door_recheck is not None:
            self._freezer_door_recheck.cancel()
        # A hair past the window, so value() sees it as settled.
        self._freezer_door_recheck = self.hass.loop.call_later(
            freezerdoor.SETTLE_S + 0.1, self._schedule_push
        )

    def _with_known_apps(self, launch_rep: dict) -> dict:
        """/sec/tv/launchapp's rep with the known apps merged in (tvapps.FIELD)."""
        known = tvapps.view(self._apps.snapshot(), self.resource(tvapps.CONTENT_HREF))
        return {**launch_rep, tvapps.FIELD: known}

    def _cloud_view(self) -> dict:
        """`self._cloud.view()`, or nothing while cloud_courses_enabled is
        off (issue #364) -- entity_resources/entity_rep's one gate so a
        previously-named program stops being offered the moment the option
        is turned off, symmetric with how it starts being offered again the
        moment it's turned back on. The store itself is untouched either
        way; only what these two hand to the registry changes."""
        return self._cloud.view() if self.cloud_courses_enabled else {}

    def entity_rep(self, href: str) -> dict:
        """One href's rep as descriptors see it -- `resource()` plus the
        merge `entity_resources` would have applied. Exists so the write path
        doesn't copy every tracked href to read one rep, which is the very
        thing `resource()` was added to avoid."""
        rep = self.resource(href)
        if rep and (field := self._finish.field(href)):
            rep = {**rep, finish.FIELD: field}
        if href in self._observed_sensing and rep:
            rep = {**rep, range_hood.SENSING_OBSERVED: True}
        if href == freezerdoor.FREEZER_HREF and rep and self._freezer_door_xor():
            rep = self._with_freezer_door(rep)
        if href == powerscale.HREF and rep:
            rep = self._with_corrected_power(rep)
        if href == tvapps.LAUNCH_HREF and rep:
            rep = self._with_known_apps(rep)
        if href != cloudcourse.COURSE_HREF or not rep:
            return rep
        view = self._cloud_view()
        return {**rep, cloudcourse.FIELD: view} if view else rep

    def device_resources(self, subdevice: Subdevice) -> dict[str, dict]:
        """`subdevice`'s canonical view of exactly what the appliance
        reported -- no integration state merged in.

        The counterpart to canonical_resources for everything that *exports*
        resources rather than rendering entities from them: diagnostics and
        the debug read service. Keeping this a separate call rather than
        filtering the merged view downstream is what makes "a dump is what the
        device said" a property of which method you call, instead of a
        convention every future exporter has to remember.
        """
        return canonical_view(subdevice, self.last_resources, self.subdevices)

    def canonical_resources(self, subdevice: Subdevice) -> dict[str, dict]:
        """`subdevice`'s view of the live snapshot, rewritten to canonical
        hrefs (issue #177, see subdevices.canonical_view). Any platform
        property that scans the whole resources dict (exists_fn,
        is_legacy_board, ...) must use this instead of `last_resources`, or a
        sibling subdevice's own `/mode/vs/1` could leak into MAIN's canonical
        `/mode/vs/0` view. Memoized per cache generation -- see
        _canonical_cache.
        """
        view_key = (subdevice.kind, subdevice.key)
        cached = self._canonical_cache.get(view_key)
        if cached is not None:
            return cached
        view = canonical_view(subdevice, self.entity_resources(), self.subdevices)
        self._canonical_cache[view_key] = view
        return view

    @property
    def rehydrated(self) -> bool:
        """True while this entry's entities came from a snapshot rather than
        a live poll (issue #295)."""
        return self._rehydrate_resources is not None

    @property
    def discovery_resources(self) -> dict[str, dict]:
        """What entity._is_included should judge an entity's existence
        against: the rehydration snapshot on an offline load, the live cache
        otherwise.

        Deliberately separate from `last_resources`, which stays empty until
        the device answers -- that emptiness is what keeps a rehydrated
        entity `unavailable` instead of rendering a snapshot's stale value.
        Only read while platforms are being forwarded; nothing consults it
        once the entities exist.
        """
        if self._rehydrate_resources is not None:
            return self._rehydrate_resources
        if self._discovery_extra:
            return {**self.last_resources, **self._discovery_extra}
        return self.last_resources

    def discovery_canonical(self, subdevice: Subdevice) -> dict[str, dict]:
        """`discovery_resources` in `subdevice`'s canonical view -- the
        exists_fn counterpart to canonical_resources."""
        if self._rehydrate_resources is None and not self._discovery_extra:
            return self.canonical_resources(subdevice)
        resources = self._cook_view(self.discovery_resources)
        return canonical_view(subdevice, resources, self.subdevices)

    def capability_canonical(self, subdevice: Subdevice) -> dict[str, dict]:
        """What `subdevice`'s capability attributes (option lists, setpoint
        bounds) are answered from: the live view, with the snapshot standing
        in for what hasn't answered yet. Values never read this.

        Home Assistant publishes capability attributes for an unavailable
        entity too, and HomeKit Bridge bakes them into its accessory once, so
        an answer from an empty view sticks for the run. Before the first
        live discovery the whole snapshot stands in (#295); after it, only
        the hrefs _track_unconfirmed still holds, missed rather than known
        gone (#807), so a sub-unit that is silent or answering short keeps
        its lists while an href let go of stays gone.
        """
        live = self.canonical_resources(subdevice)
        rehydrated = self._rehydrate_resources is not None
        held = {} if rehydrated else self._held_resources()
        # The awake href alone is live, but not a view to answer from.
        if (live and not self.awake_only) if rehydrated else not held:
            return live
        view_key = (f"capability:{subdevice.kind}", subdevice.key)
        cached = self._canonical_cache.get(view_key)
        if cached is not None:
            return cached
        if rehydrated:
            view = self.discovery_canonical(subdevice)
        else:
            # A silent sub-unit isn't in self.subdevices, but its held hrefs
            # still mustn't land in MAIN's view.
            owners = [
                *self.subdevices,
                *(
                    su
                    for su in self._known_subdevices
                    if su not in self.subdevices and any(su.owns(href) for href in held)
                ),
            ]
            view = canonical_view(subdevice, {**held, **self.entity_resources()}, owners)
        self._canonical_cache[view_key] = view
        return view

    def _held_resources(self) -> dict[str, dict]:
        """The banked reps of the hrefs _track_unconfirmed still holds. A
        dynamic_presence href is left out: it is never let go of, and its
        absence means the thing it reports is absent, not a short read."""
        if not self._unconfirmed:
            return {}
        cached = self._canonical_cache.get(("capability:held", ""))
        if cached is not None:
            return cached
        dynamic = {b.href for b in self.bound if b.desc.dynamic_presence}
        held = {
            href: self._banked_resources[href]
            for href in self._unconfirmed
            if href in self._banked_resources and href not in dynamic
        }
        self._canonical_cache[("capability:held", "")] = held
        return held

    # ------------------------------------------------------------------
    # Learned modes (issue #327)
    # ------------------------------------------------------------------

    @property
    def learning_enabled(self) -> bool:
        return bool(self._entry.options.get(CONF_LEARN_MODES, DEFAULT_LEARN_MODES))

    def learned_modes(self, actual_href: str) -> list[str]:
        """Codes learned for `actual_href`, or [] while the option is off.

        Gating the read here rather than only the write is what makes the
        option a single switch: turning it off restores stock behavior
        immediately, without also throwing away what was already learned
        (the options flow's reset step is for that)."""
        if not self.learning_enabled:
            return []
        return self._learned.codes(actual_href)

    def learned_snapshot(self) -> dict[str, list[str]]:
        """Everything learned, option state ignored -- for diagnostics and
        the options flow, both of which need to show what is remembered
        even when it isn't currently being offered."""
        return self._learned.snapshot()

    def forget_learned_modes(self) -> None:
        """Drop every learned mode, here and on the entry.

        Persists even when the in-memory store was already empty: a record
        _coerce rejected at startup exists only on the entry, and this is
        the one control that can clear it."""
        self._learned.clear()
        if self._entry.data.get(CONF_LEARNED_MODES):
            self._persist_learned()

    def _refresh_learnable_hrefs(self) -> None:
        """The actual hrefs learning applies to on this device: LEARNABLE's
        canonical set, narrowed to the ones a climate entity is bound to
        read back (climate._supported is the only consumer) and translated
        through that entity's own subdevice (issue #177).

        The href alone isn't a sufficient key here. `/mode/convenient/vs/0`
        is also declared by the dehumidifier registry (explicitly
        unmodeled) and the air purifier's (empty), so a global match would
        persist a code for a resource that family will never offer.
        """
        self._learnable_hrefs = {
            bound.subdevice.to_actual(href): only
            for bound in self.bound
            if isinstance(bound.desc, ClimateDesc)
            for href, only in LEARNABLE.items()
        }

    def _on_rep_applied(self, href: str, rep: dict, source: str) -> None:
        """ObserveManager.set_on_applied hook. Runs on whichever thread
        applied the update, so the persist goes through hass.add_job the
        same way _on_cache_changed marshals its state push.

        An 'optimistic' rep is the value this integration just wrote, not
        one the device reported, so there is nothing to learn from it."""
        if source == "optimistic":
            return
        if (
            href == tv.HREF_AMBIENT_LIGHT
            and source in ("poll", "sweep", "observe")
            and tv.ambient_light_readings(rep)
        ):
            self._ambient_light_confirmed = True
        if self._finish.observe(href, rep, source, dt_util.utcnow()):
            # The cache-change push may already have run without it.
            self._schedule_push()
        if (
            self._freezer_door.observe(href, rep, self._freezer_door.clock())
            and self._freezer_door_xor()
        ):
            self.hass.add_job(self._recheck_freezer_door)
        self._detect_freezer_door_xor(href, rep, source)
        if (
            href == powerscale.HREF
            and self.can_correct_power
            and self._power_correction_enabled
            and self._power_scale.observe(rep, self._power_scale.clock())
        ):
            self.hass.add_job(self._on_power_measured)
        if (
            href.endswith("/airlevelcheck/vs/0")
            and rep.get("x.com.samsung.da.autoExeState") == "Sensing"
        ):
            self._observed_sensing.add(href)
        if cook.MODE_SPEC in rep:
            self._remember_mode_spec(href, rep)
        if href == cloudcourse.COURSE_HREF:
            self._observe_cloud_courses(rep)
        if href == tvapps.CONTENT_HREF and (app := self._apps.observe(rep)):
            self._log.info("remembering app %s (%s) so it can be launched by name", *app)
            self.hass.add_job(self._persist_known_apps)
        # Read once: _refresh_learnable_hrefs can swap the dict on the event
        # loop while this runs on the applying thread.
        learnable = self._learnable_hrefs
        if href not in learnable:
            return
        if not self.learning_enabled:
            return
        if new := self._learned.observe(href, rep, learnable[href]):
            self._log.info(
                "%s reported mode(s) it does not advertise as supported; "
                "remembering %s so they stay selectable (issue #327)",
                href,
                new,
            )
            self.hass.add_job(self._persist_learned)

    @callback
    def _persist_learned(self) -> None:
        persist(self.hass, self._entry, self._learned.snapshot())

    @callback
    def _persist_known_apps(self) -> None:
        tvapps.persist(self.hass, self._entry, self._apps.snapshot())
        # A new app changes what entity_resources() hands the Open app select.
        self._canonical_cache.clear()
        self._push_cache_snapshot()

    def known_apps(self) -> dict[str, str]:
        """app_id -> name for every app the TV has been seen running."""
        return self._apps.snapshot()

    @callback
    def forget_known_apps(self) -> None:
        """Drop every remembered app, here and on the entry. The app in front
        is learned again by the next poll that sees it."""
        if (self.device_type_name or self._entry.data.get(CONF_DEVICE_TYPE)) != "tv":
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="apps_unsupported",
            )
        self._apps.clear()
        self._persist_known_apps()

    # ------------------------------------------------------------------
    # Cloud "Download" programs (issue #342) -- see cloudcourse.py
    # ------------------------------------------------------------------

    @property
    def simple_popups_enabled(self) -> bool:
        """Whether this TV gets notifications as plain pop-ups (CONF_SIMPLE_POPUPS)."""
        return bool(self._entry.options.get(CONF_SIMPLE_POPUPS, DEFAULT_SIMPLE_POPUPS))

    @property
    def camera_casting_enabled(self) -> bool:
        """Whether this TV casts cameras through camera_dash/camera_stream
        (CONF_CAMERA_CASTING); read live, so an options save applies at once."""
        family = self.device_type_name or self._entry.data.get(CONF_DEVICE_TYPE)
        return family == "tv" and bool(
            self._entry.options.get(CONF_CAMERA_CASTING, DEFAULT_CAMERA_CASTING)
        )

    @property
    def cloud_courses_enabled(self) -> bool:
        """Whether downloaded programs are offered as cycles and nagged
        about via the "not set up yet" Repair (issue #364).

        Deliberately does NOT gate `_observe_cloud_courses` below -- see
        CONF_CLOUD_COURSES_ENABLED's own comment for why passive recording
        keeps running (cheap, and what guided/manual setup depend on)
        while only the Repair and the entity offering stop.
        """
        return bool(
            self._entry.options.get(CONF_CLOUD_COURSES_ENABLED, DEFAULT_CLOUD_COURSES_ENABLED)
        )

    def _observe_cloud_courses(self, rep: dict) -> None:
        """Learn a downloaded program's replay payload from one applied
        /course/vs/0 rep. Runs on whichever thread applied the update, so
        both the persist and the Repairs refresh go through hass.add_job.

        Always records, regardless of cloud_courses_enabled: it records only
        payloads the appliance itself reports, and nothing is offered in the
        UI until both the option is on and the user has named it."""
        if not self._cloud.observe(rep):
            return
        self.hass.add_job(self._persist_cloud_courses)

    @callback
    def _persist_cloud_courses(self) -> None:
        cloud_persist(self.hass, self._entry, self._cloud.snapshot())
        self._on_cloud_courses_changed()

    @callback
    def _on_cloud_courses_changed(self) -> None:
        """Refresh everything that depends on the cloud-course store or the
        cloud_courses_enabled option: the canonical-view cache (a newly
        learned/named program, or the option flipping, changes what
        entity_resources() hands out), the live entities, and the Repair.

        Also the __init__.py options-update listener's one hook (issue
        #364): toggling cloud_courses_enabled changes _cloud_view()'s
        answer without touching last_resources, so a canonical view cached
        from before the toggle would otherwise keep answering with it.

        _push_cache_snapshot is what actually gets a change here in front
        of a user, not just correct on the next read: select.py's
        current_option comes from coordinator.data, which only moves on
        a poll or _publish_data, and nothing prompts Home Assistant to
        re-read a live `options` property (cycle's callable options included)
        without the state-changed signal that call sends. Without it, both
        this and a name applied through apply_cloud_courses -- which has
        called this same method since before this option existed -- would
        sit stale until whatever poll or observe happened to run next.
        """
        self._canonical_cache.clear()
        self._refresh_cloud_course_issue()
        self._push_cache_snapshot()

    @property
    def cloud_courses(self) -> CloudCourses:
        """The discovered-program store, for reads (snapshot/view/candidates).

        Mutations go through apply_cloud_courses below, not through this --
        the store itself doesn't persist or invalidate, and `_canonical_cache`
        now depends on its contents, so a caller that mutates it directly
        leaves entity options stale with no error to say so.
        """
        return self._cloud

    def cloud_course_rep(self) -> dict:
        """/course/vs/0's live rep -- what advertises the slot list."""
        return self.resource(cloudcourse.COURSE_HREF)

    async def async_probe_cloud_courses(self) -> str | None:
        """Live-read /course/vs/0, apply it, and report which program is loaded.

        /course/vs/0 is cold-tier, so passively a program selection can take
        a whole poll interval to show up -- far too slow for the guided setup
        flow, which is a person standing at the appliance waiting for Home
        Assistant to notice. The read goes through the normal apply path, so
        learning and persistence still happen in exactly one place.

        Returns None when the read fails; the caller is a retry loop and a
        single missed read is not worth surfacing.
        """
        read_since = time.monotonic()
        try:
            code, rep, _body = await self.async_raw_read(cloudcourse.COURSE_HREF)
        except Exception:
            # One missed probe; the caller is a retry loop.
            self._log.debug("cloud-course probe failed", exc_info=True)
            return None
        if not _coap_accepted(code) or not rep:
            return None
        self._observe.apply(cloudcourse.COURSE_HREF, rep, source="poll", read_since=read_since)
        return self._cloud.loaded_key(rep)

    def apply_cloud_courses(self, names: dict[str, str], download_course: object = _KEEP) -> None:
        """The one mutation path for the cloud-program store (issue #342).

        Takes the whole submission at once so a nine-program naming pass is
        one config-entry write rather than nine, and so persistence, the
        canonical-view invalidation and the Repairs refresh can't be done for
        one half of a change and skipped for the other.

        `download_course` defaults to "leave it alone" rather than None.
        Guided setup submits one name at a time and says nothing about the
        course; with None as the default that silently cleared a course the
        user had already confirmed, and since a program is only offerable
        once both are set, naming things made them disappear.
        """
        for slot, name in names.items():
            self._cloud.set_name(slot, name)
        if download_course is not _KEEP:
            self._cloud.set_download_course(cast("str | None", download_course))
        self._persist_cloud_courses()

    @callback
    def _refresh_cloud_course_issue(self) -> None:
        """Raise or clear the "you have downloaded programs Home Assistant
        can't offer yet" Repairs issue (issue #342).

        A downloaded program is only usable once the appliance has been seen
        sitting on it (that is the only time its replay payload is visible)
        and the user has given it a name. The device advertises how many it
        has, so the gap between that and what's usable is knowable -- and
        it can only be closed by the user walking the appliance through its
        own Download list, which is exactly what a Repair is for.

        Gated on having seen at least one payload, which is the only
        available evidence that this household uses downloaded programs at
        all. Without it, an appliance that merely advertises slots -- the
        DW5000C fixture reports four and has never loaded any -- would carry
        a permanent warning about a feature its owner may never touch, and
        nothing they do in Home Assistant could clear it. Running one
        downloaded program is what turns the nudge on, and naming them is
        what turns it off.

        Also gated on cloud_courses_enabled (issue #364): a device can seed a
        slot's payload before the owner has ever meant to use the feature --
        reporters observed one auto-populate from a SmartThings-provided
        example -- so "at least one payload seen" alone isn't proof of
        intent to use it. Checked here rather than skipping
        _observe_cloud_courses' recording, so turning the option back on
        re-evaluates against everything already learned instead of only
        what arrives afterward.

        Also a no-op with an empty cloud_course_rep (issue #364): this now
        runs from __init__.py's options-update listener on every entry
        save, including an unrelated one (CONF_BYPASS_REMOTE_CONTROL, say)
        made before this device's first poll or while it's rehydrated
        offline. /course/vs/0 unpolled reads as no advertised slots, which
        would otherwise delete a Repair a real poll had every reason to
        raise, on evidence that only means "haven't asked the device yet."
        Leaves whatever issue state already exists untouched rather than
        guess either way; the next real poll re-evaluates for real.
        """
        issue_id = f"cloud_courses_{self._entry.entry_id}"
        if not self.cloud_courses_enabled:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        rep = self.cloud_course_rep()
        if not rep:
            return
        record = self._cloud.snapshot()
        courses = cycle_options(self.canonical_resources(MAIN))
        pending = cloudcourse.undiscovered(rep, record, courses)
        slots = cloudcourse.known_slots(rep, courses, record)
        needs_course = bool(slots) and not record["download_course"]
        if record["slots"] and (pending or needs_course):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="cloud_courses_undiscovered",
                translation_placeholders={
                    "device_name": device_info_get(self.device_info, "name") or "This appliance",
                    "pending": str(len(pending)),
                    "total": str(len(slots)),
                },
                learn_more_url=f"{TROUBLESHOOTING_URL}#downloaded-cycles",
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def subdevice_identifier(self, key: str) -> tuple[str, str]:
        """The device-registry identifier of the subdevice keyed `key`."""
        return (DOMAIN, f"{self.device_key}_{key}")

    def device_info_for(self, subdevice: Subdevice) -> DeviceInfo:
        """DeviceInfo for one logical subdevice on this connection (issue
        #177): the master's own device_info for MAIN, or a linked child
        device otherwise.

        Identifiers derive from the master's serial plus this subdevice's
        stable key, never the subdevice's own reported serial -- deterministic
        across reconnects regardless of whether its identity resource
        answered yet. `serial_number` is set from it when it is a real one,
        but is informational only, not an identifier.
        """
        base_name = device_info_get(self.device_info, "name") or "Samsung Appliance"
        if subdevice.kind == "main":
            if label := _main_cavity_label(
                self.device_type_name,
                (self.discovery_canonical(child) for child in self.subdevices),
            ):
                return device_info_with(self.device_info, name=f"{base_name} {label}")
            return self.device_info
        resources = self.canonical_resources(subdevice)
        info = resources.get("/information/vs/0", {})
        model_num = info.get("x.com.samsung.da.modelNum", "")
        # A subdevice can report the main unit's board as its model, such as
        # the TP6X cooktop's paired hood (issue #676); its capability knows.
        model = self._device_model(subdevice, resources) or (
            model_num.split("|", 1)[0] if model_num else ""
        )
        serial = display_serial(info.get("x.com.samsung.da.serialNum"))
        # Discovery includes saved snapshots so cavity labels survive offline startup.
        if cavity := _cavity_label(self.discovery_canonical(subdevice)):
            # A dual-cavity oven reports the same modelNum on both cavities
            # (issue #490), so the model label below names them identically
            # and the two are indistinguishable in HA. The cavity says which
            # is which, and the device is the one saying it.
            label = cavity
        elif reported := info.get("x.com.samsung.da.deviceName"):
            # An 8888 sibling's own name, such as "Hood" (issue #676).
            label = reported
        elif model:
            label = model.replace("_", " ").title()
        else:
            # No identity resource yet (or ever) for this subdevice -- fall
            # back to a generic label. 'Subdevice <n>' only applies to an
            # indexed subdevice; UUID-prefixed ones are never more than one
            # per connection today.
            label = (
                f"Subdevice {subdevice.key}"
                if subdevice.kind == "indexed"
                else "Secondary Subdevice"
            )
        info = DeviceInfo(
            identifiers={self.subdevice_identifier(subdevice.key)},
            name=f"{base_name} {label}",
            manufacturer=device_info_get(self.device_info, "manufacturer") or "Samsung",
            model=model or None,
        )
        if serial:
            # As on the main card: a placeholder isn't shown, and a key left
            # out keeps what the registry has.
            device_info_set(info, "serial_number", serial)
        set_via_device(self.hass, self._entry.entry_id, info, (DOMAIN, self.device_key))
        return info

    def _device_model(self, subdevice: Subdevice, resources: dict[str, dict]) -> str | None:
        """A bound capability's model_fn's model for this subdevice, if any."""
        for bound in self.bound:
            model_fn = bound.capability.model_fn
            if bound.subdevice == subdevice and model_fn and (model := model_fn(resources)):
                return model
        return None

    @property
    def observe_mode(self) -> str:
        return self._observe.mode

    def _connect_session(self) -> None:
        """Open a session on the stored port, following it if it moved.

        A handshake that met silence or an unreachable port asks the device
        which secure port it now advertises (over plaintext; flat boards,
        which advertise nothing, by a ClientHello probe), and tries that one
        instead (#435: laundry ports move across a power cycle). An appliance
        that is simply off or asleep costs one lookup a minute, not one per
        poll. The new port is written to the entry by `_persist_moved_port`
        once a poll has come through on it. A port a search found is dialled
        straight away: the search only ran because the stored one was refused.
        """
        # A poll or write still in flight when async_close runs would
        # otherwise reconnect on its retry path, leaving a session that
        # nothing ever closes after unload or shutdown.
        if self._closed:
            raise RuntimeError("coordinator closed")
        port = self._entry.data[CONF_PORT]
        found, self._found_by_search = self._found_by_search, None
        if found is not None:
            self._follow_moved_port(port, found, "found by a port search")
        else:
            self._connect_stored_port(port)
        self._next_rediscovery_ts = 0.0
        if self._search_unproven:
            self._search_unproven = False
            self._search_gate.record(self._entry.data[CONF_HOST], True, time.monotonic())
        self.av.look_up_host_mac()

    def _connect_stored_port(self, port: int) -> None:
        try:
            self._open_session_retrying_collision(port)
            # The stored port answered, so a port followed earlier but never
            # proven by a poll must not be written over it.
            self._moved_port = None
        except (TimeoutError, EndpointError) as e:
            # Only silence or an unreachable endpoint suggests the port moved;
            # an appliance that answered with an alert is still on this one.
            moved = self._rediscover_port(port)
            if moved is None:
                raise
            if moved == port:
                # Up now, on the same port: it came on during the handshake.
                self._log.debug("port %d answers now; handshaking again", port)
                self._open_session_retrying_collision(port)
                self._moved_port = None
            else:
                self._follow_moved_port(port, moved, f"after {type(e).__name__}")

    def _follow_moved_port(self, stored: int, moved: int, why: str) -> None:
        self._log.info("secure port moved from %d to %d %s; reconnecting there", stored, moved, why)
        try:
            self._open_session_retrying_collision(moved)
        except (TimeoutError, EndpointError) as dead:
            moved = self._open_unadvertised_port(stored, moved, dead)
        self._moved_port = moved

    def _open_unadvertised_port(self, stored: int, advertised: int, dead: Exception) -> int:
        """Open a session on whichever port answers a ClientHello, for a device
        whose stored and advertised ports are both dead (#1218); returns it, or
        raises `dead`. Blocking."""
        if self._av_flat:
            raise dead  # its "advertised" port came from the same scan
        for port in probing.answering_secure_ports(
            self._entry.data[CONF_HOST], (stored, advertised)
        ):
            if self._closed:
                break
            self._log.info("advertised port %d is dead; trying %d, which answers", advertised, port)
            try:
                self._open_session_retrying_collision(port, prove_device=True)
            except Exception as e:
                # Unadvertised, so it may not be this device's: not its failure.
                self._log.debug("port %d did not open a session: %s", port, e)
            else:
                return port
        raise dead

    def _open_session_retrying_collision(self, port: int, *, prove_device: bool = False) -> None:
        """A handshake the appliance started at the same moment clears its
        peer, so one immediate retry normally succeeds (issue #567, the same
        rule as config_flow._worth_retrying)."""
        try:
            self._open_session(port, prove_device=prove_device)
        except PeerInitiatedHandshakeError as e:
            self._log.debug("handshake collided with the appliance's own; retrying: %s", e)
            self._open_session(port, prove_device=prove_device)

    def cancel_connect(self) -> None:
        """End the handshake in flight: one started before the device came up
        can only time out, holding the session lock until it does."""
        cancel = getattr(self._connecting, "cancel_connect", None)
        if cancel is not None:
            cancel()

    @callback
    def async_device_announced(self) -> None:
        """SSDP alive from the device: one that reads as dark is looked at now."""
        self._announces = True
        if self._closed or not self._failed_cycles:
            return
        if self._announce_task is not None and not self._announce_task.done():
            return
        self._log.debug("device announced itself; looking now")
        # A wake's own handshakes are short for a while, and the TV may be
        # answering one; a later one waits out the library's full timeout.
        short = self.av.coming_on.handshake_timeout() is not None
        self.av.coming_on.expect_on()
        if not (short and self.av.wake_running()):
            self.cancel_connect()
        self._announce_task = self.hass.async_create_background_task(
            self.av.coming_on.async_announced_look(), name="localthings_announced"
        )

    async def _async_look_now(self) -> None:
        async with self._session_lock:
            # A cycle that held the lock may have found it answering already.
            if self._closed or not self._failed_cycles:
                return
            # A session that just read standby still answers; any other is stale.
            if self._session is not None and not self._standby_cycle:
                await self.hass.async_add_executor_job(self._close_session)
            self._consecutive_poll_timeouts = 0
        self._next_rediscovery_ts = 0.0
        await self.async_refresh()

    def _rediscover_port(self, current: int) -> int | None:
        """The port the device now answers on, when a lookup is due (see
        probing.moved_secure_port). Blocking."""
        if self._entry.data.get(CONF_TRANSPORT) == TRANSPORT_LEGACY_HTTP:
            return None
        now = time.monotonic()
        if now < self._next_rediscovery_ts:
            return None
        self._next_rediscovery_ts = now + self._REDISCOVERY_INTERVAL_S
        try:
            moved, self._answered_lookup = probing.moved_secure_port(
                self._entry.data[CONF_HOST],
                current,
                self._entry.data.get(CONF_OCF_DEVICE_ID),
                # A per-href board advertises nothing in plaintext, so only a
                # ClientHello probe finds its moved port. It holds the session
                # lock for seconds, so only where needed.
                probe_scan=self._av_flat,
                # A TV comes up during a handshake that started while it was off.
                include_current=self.is_tv(),
            )
        except Exception as e:
            self._log.debug("secure port lookup failed: %s", e)
            return None
        if moved is None and not self._answered_lookup:
            self.hass.add_job(self._start_search, current)
        return moved

    def _port_search_mode(self) -> str:
        """CONF_PORT_SEARCH: see its comment."""
        return self._entry.options.get(CONF_PORT_SEARCH, DEFAULT_PORT_SEARCH)

    @callback
    def _start_search(self, stored_port: int) -> None:
        if (
            self._closed
            or self._port_search_mode() == PORT_SEARCH_OFF
            or (self._search_task is not None and not self._search_task.done())
        ):
            return
        self._search_task = self.hass.async_create_background_task(
            self._async_search(stored_port), name="localthings_port_search"
        )

    async def _async_search(self, stored_port: int) -> None:
        found = await self.hass.async_add_executor_job(self._search, stored_port)
        if found is None or self._closed:
            return
        self._found_by_search = found
        # The next connect follows it, instead of waiting out the lookup interval.
        await self.async_request_refresh()

    def _search(self, stored_port: int) -> int | None:
        """The secure port a warranted search found, if any. Blocking."""
        host = self._entry.data[CONF_HOST]
        if self._search_unproven:
            # The last find opened no session, so it counts as a miss.
            self._search_unproven = False
            self._search_gate.record(host, False, time.monotonic())
        if not self._search_gate.warranted(host, stored_port, time.monotonic()):
            return None
        found = port_search.search(
            host,
            self._entry.data.get(CONF_OCF_DEVICE_ID),
            self._search_cancel,
            slow=self._port_search_mode() == PORT_SEARCH_SLOW,
        )
        if self._search_cancel.is_set():
            return None
        port = next(
            (
                p
                for p in (found.secure_ports if found else ())
                if p not in (stored_port, MULTICAST_SECURE_PORT)
            ),
            None,
        )
        if port is None:
            self._search_gate.record(host, False, time.monotonic())
            return None
        self._search_unproven = True
        return port

    def fragment_length_diagnostics(self) -> dict[str, Any]:
        """An MFL entry's engine state, for the diagnostics download."""
        sources: dict[str, int] = {}
        for source in self._mfl_sources.values():
            sources[source] = sources.get(source, 0) + 1
        return {
            "engine": self._entry.data.get(CONF_DTLS_ENGINE),
            "negotiated": getattr(self._session, "negotiated_fragment_length", None),
            "href_sources": sources,
            "backed_off_hrefs": self._href_backoff.snapshot() if self._href_backoff else {},
        }

    @property
    def _av_flat(self) -> bool:
        """A flat board that is an AV board in behaviour: switched off rather
        than offline, and /oic/res its whole list. An MFL per-href appliance
        is read the same way but is neither."""
        return self._flat and not self._mfl_reads

    @callback
    def _persist_read_mode(self) -> None:
        """Store the read mode a poll proved: drop CONF_READ_MODE once
        _device0_answers proved it wrong, or record a switch to MFL per href."""
        stored = self._entry.data.get(CONF_READ_MODE)
        if self._mfl_reads and stored != READ_MODE_MFL_PER_HREF:
            data = {**self._entry.data, CONF_READ_MODE: READ_MODE_MFL_PER_HREF}
        elif self._flat or stored is None:
            return
        else:
            data = {
                k: v
                for k, v in self._entry.data.items()
                if k not in (CONF_READ_MODE, CONF_MFL_HREFS)
            }
        self.hass.config_entries.async_update_entry(self._entry, data=data)

    @callback
    def _persist_mfl_hrefs(self, hrefs: list[str]) -> None:
        """Add what an MFL discovery found to the entry's remembered hrefs, so
        the next start lists them even if /oic/res and its queries don't
        arrive. Only ever grows: a timeout this run isn't proof of absence."""
        if not self._mfl_reads:
            return
        stored = list(self._entry.data.get(CONF_MFL_HREFS) or ())
        merged = sorted({*stored, *hrefs})
        if merged == sorted(stored):
            return
        self.hass.config_entries.async_update_entry(
            self._entry, data={**self._entry.data, CONF_MFL_HREFS: merged}
        )

    @callback
    def _persist_moved_port(self) -> None:
        """Record a port `_connect_session` followed, once a poll proved it."""
        port, self._moved_port = self._moved_port, None
        if port is None or self._entry.data.get(CONF_PORT) == port:
            return
        self.hass.config_entries.async_update_entry(
            self._entry, data={**self._entry.data, CONF_PORT: port}
        )

    @callback
    def _note_other_hosts(self) -> None:
        """Snapshot the earlier entries' hosts on the event loop, for
        _open_session in the executor: no two sessions share a source port."""
        self._other_hosts = earlier_hosts(
            self.hass.config_entries.async_entries(DOMAIN), self._entry
        )

    def _open_session(self, port: int, *, prove_device: bool = False) -> None:
        host = self._entry.data[CONF_HOST]
        # Only an entry setup showed to need it skips the fixed source port
        # (config_flow._probe_psk); the fixed port stays the default (#504).
        local_port = (
            None
            if self._entry.data.get(CONF_EPHEMERAL_SOURCE_PORT)
            else (_spare_source_port if self._use_spare_port else _local_source_port)(
                host, self._other_hosts
            )
        )

        # Which credential this entry uses is decided from the entry
        # (transport.create_transport, session.py), not here -- adding a
        # carrier must not mean editing every place that opens a session
        # (issue #435).
        sess = create_transport(
            {**self._entry.data, CONF_PORT: port},
            on_observe_delivery=self._observe.on_delivery,
            local_port=local_port,
            href_backoff=self._href_backoff,
            handshake_timeout=self.av.coming_on.handshake_timeout(),
        )
        self._connecting = sess
        try:
            sess.connect()
        except (TimeoutError, SessionClosedError):
            self._use_spare_port = self.is_tv() and not self._use_spare_port
            raise
        finally:
            self._connecting = None
        identity = self._known_identity(sess)
        self._identity_due = identity is not None
        if identity is None:
            try:
                identity = read_identity(sess, None)
            except Exception as e:
                self._log.debug("read_identity failed: %s", e)
        # Before publishing the session, not after: a session that reached
        # the wrong appliance must never become the one polls and commands
        # run against, and `_close_session` reads `self._session`.
        try:
            self._check_device_binding(identity, prove_device=prove_device)
        except Exception:
            with contextlib.suppress(Exception):
                sess.close()
            raise
        self._session = sess
        # Checked after publishing: if async_close ran during the handshake,
        # its own _close_session found no session yet, so this one is ours
        # to close.
        if self._closed:
            self._close_session()
            raise RuntimeError("coordinator closed")
        self._identity = identity
        links = identity.raw.get("/oic/res") if identity is not None else None
        if isinstance(links, list) and links:
            self._last_oic_res = links
        self._log.debug("connected to %s:%d", host, port)

    def _known_identity(self, sess) -> DeviceIdentity | None:
        """The identity already held, once /oic/d proves `sess` is the same TV,
        or None to read it all. Blocking.

        A TV shows on from its switch read, and /oic/p and /oic/res ahead of
        it only delay that; _async_refresh_identity reads them with the full
        read, which has to go per href for that.
        """
        known, stored = self._identity, self._entry.data.get(CONF_OCF_DEVICE_ID)
        if not (self.is_tv() and self._av_flat and self._read_per_href_lock):
            return None
        if not (stored and known and known.raw.get("/oic/res")):
            return None
        try:
            identity = reread_device(sess, known)
        except Exception as e:
            self._log.debug("/oic/d read failed: %s", e)
            return None
        matched = check_device_binding(stored, proven_ocf_device_id(identity))
        return identity if matched is DeviceBinding.MATCHED else None

    async def _async_refresh_identity(self) -> None:
        """Read what _known_identity left out, one lock hold per read."""
        self._identity_due = False
        for reread in (reread_platform, reread_links):
            async with self._session_lock:
                await self.hass.async_add_executor_job(self._reread_identity, reread)

    def _reread_identity(
        self, reread: Callable[[Transport, DeviceIdentity], DeviceIdentity]
    ) -> None:
        """Blocking."""
        sess = self._session
        if sess is not None and self._identity is not None:
            self._identity = reread(sess, self._identity)
            links = self._identity.raw.get("/oic/res")
            if isinstance(links, list) and links:
                self._last_oic_res = links

    def _check_device_binding(
        self, identity: DeviceIdentity | None, *, prove_device: bool = False
    ) -> None:
        """Refuse a session that authenticated against a different appliance.

        Only the profiles that need it (issue #435): ECDHE-PSK has no server
        certificate to pin during the handshake, so an authenticated
        `/oic/d` read is the only binding available. The certificate path is
        unchanged -- it has never done this, and the library offers it a
        strictly better check via `SamsungServerProfile`.

        Compared against `CONF_OCF_DEVICE_ID`, never `CONF_DEVICE_KEY`: the
        key is resolved through a `di -> pi -> serial -> host` chain, so on
        the boards that fall past the first branch it would compare a
        platform UUID or a serial against a device UUID and report a
        mismatch on a correctly configured appliance.

        `UNPROVEN` proceeds. An entry connecting for the first time has
        nothing stored yet, and a device that authenticated but served no
        usable `di` has told us nothing either way -- neither is evidence of
        the wrong device, and `_persist_identity` records the `di` once a
        poll corroborates it.

        With `prove_device`, for a port the device never advertised (#1218),
        every profile is checked and only a match proceeds.
        """
        if not prove_device and not requires_authenticated_device_id(self._entry.data):
            return
        binding = check_device_binding(
            self._entry.data.get(CONF_OCF_DEVICE_ID),
            proven_ocf_device_id(identity),
        )
        if binding is DeviceBinding.MATCHED or (
            binding is DeviceBinding.UNPROVEN and not prove_device
        ):
            return
        if binding is DeviceBinding.UNPROVEN:
            raise DeviceIdentityMismatch(
                f"{self._entry.data[CONF_HOST]} did not prove it is this entry's OCF device"
            )
        # The credential is fine -- it completed a handshake. What is wrong
        # is which appliance answered, so this must not read as a rejected
        # credential and must not start a reauthentication the user cannot
        # fix by re-entering anything.
        raise DeviceIdentityMismatch(
            f"{self._entry.data[CONF_HOST]} authenticated as a different OCF device "
            f"than this entry is bound to"
        )

    def _close_session(self) -> None:
        # Blocking, run in an executor. As of smartthings-local 0.1.12,
        # close() actually puts the DTLS close_notify on the wire instead of
        # just building it (issue #417), and paces the OBSERVE deregisters
        # it now sends through the session rate limiter -- a few seconds for
        # an appliance with a dozen relations at the 5 req/s default.
        sess = self._session
        self._session = None
        self._observe.drop_partial()
        if sess is None:
            return
        started = time.monotonic()
        try:
            sess.close()
        except Exception as e:
            self._log.debug("closing the session failed: %r", e)
        else:
            self._log.debug("session closed in %.1f s", time.monotonic() - started)

    async def async_close(self) -> None:
        # Together with _close_session's lines, a log of a Core shutdown then
        # shows whether it got as far as the close_notify (#1395).
        self._log.debug("closing")
        await self._async_save_last_state()
        if self._power_scale_dirty:
            await self._async_save_power_scale()
        self._closed = True
        self._withdraw_issue(f"{STUCK_ISSUE}_{self._entry.entry_id}")
        self._clear_standby_light()
        if self._subpoll_task is not None:
            self._subpoll_task.cancel()
            self._subpoll_task = None
        if self._announce_task is not None:
            self._announce_task.cancel()
            self._announce_task = None
        self._search_cancel.set()
        if self._search_task is not None:
            self._search_task.cancel()
            self._search_task = None
        if self._freezer_door_recheck is not None:
            self._freezer_door_recheck.cancel()
            self._freezer_door_recheck = None
        self.cancel_connect()
        self.av.close()
        await self.playback.async_close()
        await self.hass.async_add_executor_job(self._observe.close)
        await self.hass.async_add_executor_job(self._close_session)

    async def _async_save_last_state(self) -> None:
        if self._closed or self._av_flat:
            return
        if self._last_state_discard is not None:
            # Never let a removal still in flight land after this save.
            await asyncio.shield(self._last_state_discard)
        resources = self._cache.snapshot()
        if not resources:
            return
        try:
            await self._last_state_store.async_save({"resources": json_safe(resources)})
        except Exception as e:
            self._log.debug("could not write the last state: %s", e)

    async def async_restore_off_state(self) -> bool:
        """Seed the cache from the state saved at the last close when it has
        the appliance powered off. A washer that powers itself off stops
        answering locally a few minutes later, so a restart after that would
        otherwise show it unavailable until someone wakes it by hand; carrying
        "off" is what an outage mid-run already shows. Any other saved state
        still loads unavailable."""
        if self._av_flat:
            return False
        try:
            stored = await self._last_state_store.async_load()
        except Exception as e:  # corrupt or unreadable store
            self._log.debug("could not read the last state: %s", e)
            return False
        if not stored or not stored.get("resources"):
            return False
        resources = from_json_safe(stored["resources"])
        if not _powered_off(resources):
            return False
        # Unhooked so seeding doesn't schedule a push before any entity exists.
        self._cache.set_on_change(lambda _changed, _source: None)
        try:
            for href, rep in resources.items():
                # /oic/* is never in /device/0, so once saved nothing ever
                # answers it and it was re-saved at every close (issue #1004).
                if href.startswith("/oic/"):
                    continue
                self._cache.apply_rep(href, rep, "restored")
        finally:
            self._cache.set_on_change(self._on_cache_changed)
        self._carrying_off_state = True
        self.data = flatten(self.bound, self.entity_resources())
        self._log.info("restored the last known state (powered off) until the device answers")
        return True

    def _on_cache_changed(self, changed: bool, source: str) -> None:
        """StateCache.set_on_change callback. Runs on whatever thread
        applied the update (DTLS reader thread for observe notifications,
        an executor thread for poll/sweep) — never the event loop, so the
        HA push must be scheduled thread-safely. A sweep/poll cycle can
        call apply_rep for dozens of hrefs in a tight loop; coalesce those
        into a single push instead of one hass.add_job per href."""
        if source == "observe":
            # A notification is the device answering too (issue #648).
            self.last_response = dt_util.utcnow()
        if source == "standby":
            # The poll publishes the reading together with its availability.
            self._canonical_cache.clear()
            return
        if changed:
            self._schedule_push()

    def _schedule_push(self) -> None:
        """Drop the memoized view and push once, from any thread."""
        self._canonical_cache.clear()
        with self._push_pending_lock:
            if self._push_pending:
                return
            self._push_pending = True
        self.hass.add_job(self._push_cache_snapshot)

    @callback
    def _push_cache_snapshot(self) -> None:
        with self._push_pending_lock:
            self._push_pending = False
        if self.bound:
            self._publish_data()

    @callback
    def _publish_data(self) -> None:
        """Hand listeners the current state without async_set_updated_data,
        which also reschedules the next poll a full interval out: an
        appliance pushing changes more often than every 30 s would postpone
        the summary poll (sweep, liveness check, resubscribe) indefinitely.
        Availability stays the poll's verdict."""
        self.data = flatten(self.bound, self.entity_resources())
        self.async_update_listeners()

    def _poll_once(self) -> dict[str, dict]:
        """GET /device/0, return parsed resources. Blocking.

        A `TimeoutError` here means one block's ACK didn't arrive in time,
        which is either a slow transfer or a session the appliance has
        stopped answering. After discovery, one small GET tells them apart
        (issue #507): if it answers, the `TimeoutError` is re-raised with the
        session left open, and `_async_update_data` decides whether repeated
        timeouts warrant a reconnect. If it doesn't, or on any other
        exception, the session is closed immediately.

        smartthings-local >= 0.1.6 tells those two cases apart itself now:
        a reader thread that has actually died raises `SessionClosedError`
        (a ConnectionError, not a TimeoutError) the moment the next request
        notices, instead of the old behavior of quietly hanging out to this
        call's own timeout and surfacing as an ambiguous `TimeoutError`.
        See `_defer_reconnect_for` for what that changes about how soon a
        confirmed-dead session gets reconnected.

        Sets `_handshake_failed` so `_async_update_data` can tell a broken
        session from one that never opened -- a switched-off appliance fails
        in `_connect_session` every cycle, with nothing to reconnect.
        """
        if self._session is None:
            try:
                self._hold_off_if_stuck()
                self._connect_session()
            except Exception:
                self._handshake_failed = True
                raise
        self._handshake_failed = False
        sess = self._session
        assert sess is not None
        # A poll that may end on the awake read leaves this to the next one.
        if (
            self._flat
            and not self._read_mode_checked
            and not self._shows_on_before_discovery(self._awake_href())
        ):
            self._read_mode_checked = True
            self._flat = not self._device0_answers(sess)
            if not self._flat:
                self._mfl_reads = False
            elif _fragment_lost(sess):
                # /device/0 still doesn't fit, and took the session with it.
                self._close_session()
                self._connect_session()
                sess = self._session
                assert sess is not None
        if self._flat:
            try:
                return self._poll_flat_blocking(sess)
            finally:
                if _fragment_lost(sess):
                    # Whatever answered is kept; the next cycle reconnects.
                    self._close_session()
        try:
            # 35s gives a slow blockwise transfer room to finish instead of
            # raising TimeoutError every cycle on an otherwise-fine device.
            code, body = sess.read(_SEED_PATH, timeout=self._POLL_TIMEOUT_S)
        except FragmentLimitTimeoutError:
            if _fragment_lost(sess):
                self._close_session()
            self._fragment_limit_polls += 1
            if self._fragment_limit_polls >= self._MFL_SWITCH_AFTER:
                self._log.info(
                    "/device/0 doesn't fit the fragment length; reading one href at a time"
                )
                self._flat = self._mfl_reads = self._read_mode_checked = True
                self.hass.add_job(self._persist_read_mode)
            raise
        except TimeoutError as e:
            # Before discovery a timeout reconnects anyway (see
            # _defer_reconnect_for), so the probe would only add its wait.
            if self._discovered and not self._session_answers(sess):
                self._close_session()
                raise DeviceSilent(f"poll timed out and the session no longer answers: {e}") from e
            raise
        except AuthRejected:
            raise
        except DecodeError as e:
            # The device answered; its answer is what could not be read.
            # Left open for the same reason a timeout is -- nothing about
            # the session itself is in question.
            raise RuntimeError(f"poll cbor decode: {e}") from e
        except Exception as e:
            self._close_session()
            raise RuntimeError(f"poll GET failed: {e}") from e
        if code != 0x45 or body is None:
            self._close_session()
            reason = f" ({body})" if isinstance(body, str) else ""
            raise RuntimeError(f"poll: unexpected code {code:#04x}{reason}")
        self._fragment_limit_polls = 0
        # Sibling seeds are read after this, see _async_poll_subdevice_seeds.
        return parse_device0_batch(body) if isinstance(body, list) else {}

    def _session_answers(self, sess: Transport) -> bool:
        """True if `sess` still answers a request, whatever the answer.

        A range's session goes half-dead after about a minute (issue #507):
        its reader stays up and notifies keep arriving, but no request is
        answered again, so only asking can tell it from a slow transfer.
        Blocking."""
        try:
            sess.pace()
            sess.read(_LIVENESS_PATH, timeout=self._LIVENESS_PROBE_TIMEOUT_S)
        except DecodeError:
            return True
        except Exception as e:
            self._log.debug("liveness probe got no answer: %s", e)
            return False
        return True

    async def _async_poll_subdevice_seeds(self, resources: dict[str, dict]) -> None:
        """Refresh every enumerated sibling's seed into `resources` (issue
        #177), taking the session lock per sibling rather than for the whole
        pass. On an 8-unit multi-split kit (MIM-H04N) the poll held the lock
        ~13 s, so a write could wait that long; now it waits for one seed. A seed
        read before a write that lands mid-pass is dropped by its settle
        window, like any other stale poll."""
        for subdevice in list(self.subdevices):
            async with self._session_lock:
                resources.update(
                    await self.hass.async_add_executor_job(self._poll_subdevice_seed, subdevice)
                )

    def _poll_subdevice_seed(self, subdevice: Subdevice) -> dict[str, dict]:
        """GET one subdevice's seed Collection, normalized to real hrefs. A
        sibling failing to answer is a debug log, never a failed poll -- the
        issue #177 reporter's /device/2 (an unused SmartThings slot) may not
        always respond, and the master must not go unavailable for that.
        Blocking."""
        sess = self._session
        if sess is None:
            return {}
        if subdevice.flat_hrefs:
            return self._poll_subdevice_flat_hrefs(subdevice, sess)
        try:
            code, body = sess.read(list(subdevice.seed_path), timeout=10.0)
            if code == 0x45 and isinstance(body, list):
                return normalize_seed_batch(subdevice, parse_device0_batch(body))
        except Exception as e:
            self._log.debug("subdevice %s seed poll failed: %s", subdevice.key, e)
        return {}

    def _poll_subdevice_flat_hrefs(self, subdevice: Subdevice, sess) -> dict[str, dict]:
        """Re-poll a flat-mode subdevice's hrefs individually (issue #205) --
        it has no Collection endpoint to batch-refresh through (see
        enumerate_subdevices' fallback). A failing href just drops out of
        the result, same posture as the Collection path above.

        Takes `sess` from the caller rather than re-reading self._session --
        async_close() can null it without holding _session_lock. Skips hrefs
        already covered by the hot/warm sub-poll tiers, which _run_subpolls
        refreshes every 3s/6s."""
        skip = set(self._hot_hrefs) | set(self._warm_hrefs)
        hrefs = [subdevice.to_actual(href) for href in subdevice.flat_hrefs]
        return dict(
            iter_resources(
                sess, [href for href in hrefs if href not in skip], timeout=10.0, logger=self._log
            )
        )

    def _oic_res(self) -> list:
        """This session's /oic/res answer, else the last non-empty one (a
        failed identity read answers nothing)."""
        links = self._identity.raw.get("/oic/res") if self._identity else None
        return links if isinstance(links, list) and links else self._last_oic_res

    def _advertised_hrefs(self) -> frozenset[str]:
        # Cached per /oic/res answer: has_href runs on every registration check.
        links = self._oic_res()
        cached = self._advertised
        if cached is None or cached[0] is not links:
            hrefs = frozenset(link.get("href") for link in _iter_oic_res_hrefs(links))
            cached = self._advertised = (links, hrefs)
        return cached[1]

    def _device0_answers(self, sess: Transport) -> bool:
        """True when a per-href entry's /device/0 answers 2.05 after all.
        Blocking.

        Asked once per coordinator start (_read_mode_checked), on the first
        poll that has a session. Only that answer moves the entry back to
        the Collection (_persist_read_mode): a 4.04, no answer, an error or an
        empty Collection keeps it per href, so a board that is off at
        startup stays so.
        """
        try:
            # Small blocks under a fragment length take longer to arrive.
            timeout = self._READ_MODE_CHECK_TIMEOUT_S * (3 if self._mfl_reads else 1)
            code, body = sess.read(_SEED_PATH, timeout=timeout)
        except Exception as e:
            self._log.debug("/device/0 check: %s", e)
            return False
        if code != 0x45 or not isinstance(body, list) or not parse_device0_batch(body):
            return False
        self._log.info("/device/0 answered 2.05; polling the Collection again")
        return True

    def _reported_off(self) -> bool:
        """True when the family's awake href last read off."""
        awake = self._awake_href()
        return awake is not None and reads_off(self.resource(awake))

    def is_tv(self) -> bool:
        """True for the TV family, the live one or the one the entry stored."""
        return (self.device_type_name or self._entry.data.get(CONF_DEVICE_TYPE)) == "tv"

    def is_monitor(self) -> bool:
        return (self.device_type_name or self._entry.data.get(CONF_DEVICE_TYPE)) == "monitor"

    def _waking_monitor(self) -> bool:
        return self.is_monitor() and self.av.wake_running()

    def _unread_hrefs(self) -> frozenset[str]:
        """The family's advertised hrefs that discovery doesn't read."""
        family = self.device_type_name or self._entry.data.get(CONF_DEVICE_TYPE)
        return registry_for(family).unread_hrefs

    def _empty_hrefs(self) -> frozenset[str]:
        """Command anchors that may answer 2.05 with an empty body on OIC 1.1."""
        family = self.device_type_name or self._entry.data.get(CONF_DEVICE_TYPE)
        return registry_for(family).empty_hrefs

    def _registry_pushed_hrefs(self) -> Mapping[str, frozenset[str]]:
        family = self.device_type_name or self._entry.data.get(CONF_DEVICE_TYPE)
        return registry_for(family).pushed_hrefs

    def _family_pushed_hrefs(self) -> Mapping[str, frozenset[str]]:
        """The family's pushed_hrefs while CONF_PUSH_INPUT_CHANGES is on; read
        live, so an options save applies from the next poll."""
        if not self._entry.options.get(CONF_PUSH_INPUT_CHANGES, DEFAULT_PUSH_INPUT_CHANGES):
            return {}
        return self._registry_pushed_hrefs()

    def _hold_pushed_hrefs(self) -> None:
        """Hold the family's pushed_hrefs the device advertises on the live
        session (ObserveManager partial mode). Blocking."""
        sess = self._session
        if sess is None:
            return
        pushed = self._family_pushed_hrefs()
        hrefs = {h: pushed[h] for h in sorted(pushed) if self.has_href(h)}
        self._observe.enter_partial_mode(sess, hrefs)

    async def async_release_pushed_hrefs(self) -> None:
        """Deregister the held pushed_hrefs once CONF_PUSH_INPUT_CHANGES is off.
        Checked under the session lock: a poll holding it may be subscribing."""
        if not self._registry_pushed_hrefs():
            return
        async with self._session_lock:
            if self._observe.partial_hrefs and not self._family_pushed_hrefs():
                await self.hass.async_add_executor_job(self._observe.leave_partial_mode)

    def _awake_href(self) -> str | None:
        """The family's DeviceRegistry.awake_href, once an entity is bound
        to it (before discovery, read_all checks it against /oic/res)."""
        family = self.device_type_name or self._entry.data.get(CONF_DEVICE_TYPE)
        href = registry_for(family).awake_href
        # Check the monitor's switch first only during a requested wake.
        # Otherwise a reachable monitor stays available even when off.
        if self._discovered and self._waking_monitor():
            href = tv.HREF_SWITCH
        if href is None or not self._discovered:
            return href
        return href if any(bound.href == href for bound in self.bound) else None

    def _shows_on_before_discovery(self, awake: str | None) -> bool:
        """Whether this poll may end on the awake read, though the board
        hasn't been discovered this run: its entities came from the snapshot
        and the session proved it is this entry's device. Once per time it
        comes back; the next poll does the full read."""
        return (
            awake is not None
            and self.rehydrated
            and (not self.awake_only or bool(self._failed_cycles))
            and check_device_binding(
                self._entry.data.get(CONF_OCF_DEVICE_ID), proven_ocf_device_id(self._identity)
            )
            is DeviceBinding.MATCHED
        )

    def _read_awake(self, sess, awake: str | None) -> _AwakeOnly:
        """The awake href's rep, empty without an answer. Blocking.
        Raises `BoardInStandby` when it reads off."""
        if awake is None:
            return _AwakeOnly()
        first = _AwakeOnly(
            iter_resources(
                sess,
                [awake],
                timeout=self._FLAT_TIMEOUT_S,
                logger=self._log,
                links=self._oic_res(),
            )
        )
        if awake in first and reads_off(first[awake]):
            raise BoardInStandby(f"{awake} reads off")
        return first

    def _can_poll_standby_light(self) -> bool:
        return (
            self._flat
            and self._discovered
            and self.is_tv()
            and self._ambient_light_confirmed
            and any(
                bound.href == tv.HREF_AMBIENT_LIGHT and bound_from(bound, tv.AMBIENT_LIGHT)
                for bound in self.bound
            )
        )

    def _read_power_blocking(self, sess: Transport, href: str) -> dict | None:
        links = self._oic_res() if self._av_flat else None
        if not self._can_poll_standby_light():
            return dict(
                iter_resources(
                    sess, [href], timeout=self._FLAT_TIMEOUT_S, logger=self._log, links=links
                )
            ).get(href)
        # A timeout or 4.04 is how some TVs report off (#1313). A refused
        # or broken session must still go through the regular recovery path.
        try:
            code, rep = sess.read(href.strip("/").split("/"), timeout=self._FLAT_TIMEOUT_S)
        except TimeoutError:
            code, rep = 0x84, None
        if code == 0x84:
            raise _TvPowerSilent(f"flat poll: liveness read of {href} got no answer")
        if code == 0x45 and isinstance(rep, dict):
            return _with_link_meta(href, _without_secrets(rep), _link_meta(links))
        self._log.debug("flat read %s: answered %d.%02d", href, code >> 5, code & 0x1F)
        return None

    def _poll_flat_blocking(self, sess) -> dict[str, dict]:
        """Poll a flat board (self._flat) one href at a time. Blocking.

        Before discovery this reads everything /oic/res advertises; after it,
        bound and cold-tier hrefs minus hot/warm ones, which _run_subpolls
        refreshes. A family with `read_per_href_lock` returns those unread, as
        `_Polled.deferred`, for reads after the poll one per lock hold. No
        answer at all is a dead session, and so is none from the family's awake
        href, which is read first; its answer saying off raises
        `BoardInStandby`.
        """
        awake = self._awake_href()
        if not self._discovered and self._mfl_reads:
            results = self._read_mfl_candidates(sess)
        elif not self._discovered:
            if self._shows_on_before_discovery(awake):
                # A TV still starting up can miss the first read or two, and
                # the full read below takes half a minute.
                for _ in range(self._AWAKE_READ_TRIES):
                    if first := self._read_awake(sess, awake):
                        self.awake_only = True
                        self.av.coming_on.defer_full_read()
                        return first
                    if self._closed:
                        break
            if self.awake_only and self._read_per_href_lock:
                # Shown on already, so a command may come: the rest follows
                # per href (_async_discovery_read).
                first = self._read_awake(sess, awake)
                self.av.coming_on.full_read_done()
                if not first:
                    raise DeviceSilent(f"flat poll: liveness read of {awake} got no answer")
                return _Polled(first, [])
            results = read_all(
                sess,
                self._oic_res(),
                logger=self._log,
                awake=awake,
                unread=self._unread_hrefs(),
                empty_ok=self._empty_hrefs(),
            )
            if self.awake_only:
                # A full read that fell short is run again at the summary
                # interval; the board stays on while its awake href says so.
                self.av.coming_on.full_read_done()
                if not results and (first := self._read_awake(sess, awake)):
                    return first
        else:
            # A board back from off (failed cycles) is read in full at once:
            # its settings may have changed while it was dark. A board with an
            # awake href (the TV) shows on from that read first, and the full
            # read is the next cycle's.
            back = bool(self._failed_cycles)
            self._flat_poll = (
                0
                if back or self.av.coming_on.full_read_due
                else (self._flat_poll + 1) % self._FLAT_FULL_EVERY_N_POLLS
            )
            results = {}
            if awake is not None:
                read_since = time.monotonic()
                power = self._read_power_blocking(sess, awake)
                if power is None:
                    raise DeviceSilent(
                        f"flat poll: liveness read of {awake} got no answer (network standby)"
                    )
                results[awake] = power
                if reads_off(results[awake]):
                    if self.is_monitor() and "oic.if.a" not in (results[awake].get("if") or ()):
                        return results
                    with contextlib.suppress(Exception):
                        self._observe.apply(
                            awake, results[awake], source="poll", read_since=read_since
                        )
                    raise BoardInStandby(f"{awake} reads off")
                if back:
                    self.av.coming_on.defer_full_read()
                    return results
            if self._flat_poll != 0:
                # One liveness GET. No answer fails the cycle, so a device
                # switched off by its own remote reads as unreachable on the
                # next poll. The awake href when the family has one, whose
                # answer is kept; otherwise any answer to /oic/d counts.
                if awake is not None or self._session_answers(sess):
                    return results
                raise DeviceSilent("flat poll: liveness read got no answer")
            skip = set(self._hot_hrefs) | set(self._warm_hrefs) | {awake}
            # Hrefs not heard from this run go last, so their timeouts can't
            # use up the budget before the ones that answer are read.
            hrefs = sorted(
                (
                    {bound.href for bound in self.bound}
                    | set(self._cold_hrefs)
                    | set(self._mfl_retry_hrefs)
                )
                - skip,
                key=lambda href: (
                    href in self._unconfirmed
                    or href in self._pruned
                    or href in self._mfl_retry_hrefs,
                    href,
                ),
            )
            if hrefs and self._read_per_href_lock:
                if not results:
                    # No awake href (a soundbar): the first answer stands in for it.
                    first = next(
                        iter_resources(
                            sess,
                            hrefs,
                            timeout=self._FLAT_TIMEOUT_S,
                            budget=self._FLAT_BUDGET_S,
                            logger=self._log,
                            stop=lambda: self._session is not sess or _fragment_lost(sess),
                            links=self._oic_res() if self._av_flat else None,
                            empty_ok=self._empty_hrefs() if self._av_flat else frozenset(),
                        ),
                        None,
                    )
                    if first is None:
                        raise DeviceSilent("flat poll: no resource answered")
                    results = dict([first])
                    hrefs = hrefs[hrefs.index(first[0]) + 1 :]
                # The board answered: the rest follows per href.
                self.av.coming_on.full_read_done()
                return _Polled(results, hrefs)
            if hrefs:
                if results:
                    sess.pace()
                unsettled = self._backed_off(self._mfl_retry_hrefs)
                results.update(
                    iter_resources(
                        sess,
                        hrefs,
                        timeout=self._FLAT_TIMEOUT_S,
                        budget=self._FLAT_BUDGET_S,
                        logger=self._log,
                        # async_close drops the session without the lock.
                        stop=lambda: self._session is not sess or _fragment_lost(sess),
                        unsettled=unsettled,
                        links=self._oic_res() if self._av_flat else None,
                        empty_ok=self._empty_hrefs() if self._av_flat else frozenset(),
                    )
                )
                self._mfl_retry_hrefs = [
                    href for href in self._mfl_retry_hrefs if href in unsettled
                ]
            elif not results:
                return {}
            self.av.coming_on.full_read_done()
        if not results:
            raise DeviceSilent("flat poll: no resource answered")
        return results

    def _read_mfl_candidates(self, sess) -> dict[str, dict]:
        """Every href an MFL per-href board might have, for discovery. Blocking.

        A reply that didn't fit fails the read rather than discovering from
        part of it: the next cycle starts on a new session, with that href
        backed off, and gets further.
        """
        family = registry_for(self.device_type_name or self._entry.data.get(CONF_DEVICE_TYPE))
        self._mfl_sources = candidate_hrefs(
            sess,
            links=self._oic_res(),
            registry=family,
            remembered=self._entry.data.get(CONF_MFL_HREFS, ()),
            logger=self._log,
            backoff=self._href_backoff,
            # Same transport, so the reads below and their stop check go on
            # with it; no settle wait while the session lock is held.
            reconnect=lambda: self._reconnect_in_place(sess),
        )
        unsettled = self._backed_off(self._mfl_sources)
        results = dict(
            iter_resources(
                sess,
                list(self._mfl_sources),
                timeout=self._FLAT_TIMEOUT_S,
                budget=MFL_ENUMERATION_BUDGET_S,
                logger=self._log,
                stop=lambda: self._session is not sess or _fragment_lost(sess),
                unsettled=unsettled,
            )
        )
        if _fragment_lost(sess):
            raise DeviceSilent(
                f"{sess.last_fragment_limit_href} didn't fit the fragment length; "
                "reading again on a new session"
            )
        self._mfl_retry_hrefs = sorted(unsettled - results.keys())
        # A registry href is listed on every start anyway; remembering one that
        # never answered would only move it ahead of those that did.
        found = {h for h in self._mfl_retry_hrefs if self._mfl_sources[h] != SOURCE_REGISTRY}
        self.hass.add_job(self._persist_mfl_hrefs, sorted({*results, *found}))
        return results

    def _reconnect_in_place(self, sess) -> bool:
        """A new session on `sess` after a filtered query took it. Blocking."""
        if self._session is not sess:
            return False
        try:
            sess.close()
            sess.connect()
        except Exception as e:
            self._log.debug("reconnect after a filtered query failed: %s", e)
            return False
        return True

    def _backed_off(self, hrefs: Iterable[str]) -> set[str]:
        """Those of `hrefs` a read would answer without asking the board."""
        backoff = self._href_backoff
        return {href for href in hrefs if backoff is not None and backoff.blocked(href)}

    def _poll_hrefs_blocking(
        self,
        hrefs: list[str],
        timeout: float = 10.0,
        apply: bool = True,
        budget: float | None = None,
        stop: threading.Event | None = None,
    ) -> dict[str, dict]:
        """GET individual hrefs sequentially. Does not reconnect on failure. Blocking.

        `timeout` is per href. The probe tier raises it: a usage file is a
        few KB and arrives blockwise, where a hot/warm resource is a small
        Property map (issue #301).

        `apply=False` returns the reps without writing them to the state
        cache, for the one caller that must hand them to discovery *before*
        a rejected subdevice candidate's resources could reach a cache with
        no eviction -- see the first-discovery probe in _async_update_data.

        `budget`, when set, caps the whole pass rather than each href, and
        each remaining GET is clamped to what is left of it. Without one, a
        long href list multiplies `timeout` by its length while holding the
        session.

        `stop`, once set, skips the hrefs not yet read.
        """
        session = self._session
        if session is None:
            return {}

        def cancelled() -> bool:
            # async_close cancels the sub-poll without waiting for this
            # thread, then drops the session; reading on would hit None.
            return (stop is not None and stop.is_set()) or self._session is not session

        results = {}
        # A push during the pass is newer than what it read (issue #1091).
        read_since = time.monotonic()
        try:
            reps = list(
                iter_resources(
                    session,
                    hrefs,
                    timeout=timeout,
                    budget=budget,
                    logger=self._log,
                    stop=lambda: cancelled() or _fragment_lost(session),
                    links=self._oic_res() if self._av_flat else None,
                    empty_ok=self._empty_hrefs() if self._av_flat else frozenset(),
                )
            )
        finally:
            if _fragment_lost(session) and self._session is session:
                self._close_session()
        for href, rep in reps:
            try:
                if apply:
                    self._observe.apply(href, rep, source="poll", read_since=read_since)
            except Exception as e:  # one bad rep mustn't end the pass
                self._log.debug("sub-poll %s: %s", href, e)
                continue
            results[href] = rep
        return results

    async def _async_probe_write_only(self, resources: dict[str, dict]) -> None:
        """Probe the write-only hrefs behind the resources this read found
        (by_type.WRITE_ONLY_PROBES). Only a found href or a 4.04 decides; any
        other answer keeps what the snapshot remembered, which on a first
        setup is nothing, so the controls stay away rather than guess."""
        hrefs = [href for href, behind in WRITE_ONLY_PROBES.items() if behind in resources]
        if not hrefs:
            return
        try:
            found, absent = await self.hass.async_add_executor_job(
                self._probe_write_only_blocking, hrefs
            )
        except Exception as e:
            self._log.debug("write-only probe failed on first discovery: %s", e)
            found, absent = set(), set()
        known = self._write_only_hrefs
        if not self.rehydrated and set(hrefs) - found - absent:
            known = await self._stored_write_only_hrefs()
        self._write_only_hrefs = frozenset((known - absent) | found)

    def _probe_write_only_blocking(self, hrefs: list[str]) -> tuple[set[str], set[str]]:
        """Probe each href: those that exist, and those that answered 4.04.
        Blocking; the caller holds the session lock.

        A GET answers 4.05 on these hrefs (#1042). Under a negotiated
        max_fragment_length, though, the library primes every read with a
        Block2 request, which the OT80H30 answers neither, losing the
        session; there the probe writes a field no board knows instead,
        which needs no primer and draws 2.04 or 4.04, the field dropped.

        Reconnects first if the reads before it lost the session: on a
        max_fragment_length board, first discovery's subdevice enumeration
        can time out on /device/1 and the probe pass after it then closes
        the session, which left this with nothing to ask (an OT80H30)."""
        found: set[str] = set()
        absent: set[str] = set()
        if self._session is not None and _fragment_lost(self._session):
            self._close_session()
        if self._session is None:
            try:
                self._connect_session()
            except Exception as e:
                self._log.debug("write-only probe: reconnect failed: %s", e)
                return found, absent
        session = self._session
        if session is None:
            return found, absent
        by_write = bool(getattr(session, "negotiated_fragment_length", None))
        for href in hrefs:
            path = href.strip("/").split("/")
            try:
                session.pace()
                if by_write:
                    code, _ = session.write(
                        path, dict(_WRITE_ONLY_PROBE_BODY), timeout=self._PROBE_TIMEOUT_S
                    )
                else:
                    code, _ = session.read(path, timeout=self._PROBE_TIMEOUT_S)
            except Exception as e:
                self._log.debug("write-only probe %s: %s", href, e)
                continue
            if (code >> 5 == 2) if by_write else (code == _COAP_METHOD_NOT_ALLOWED):
                found.add(href)
            elif code == _COAP_NOT_FOUND:
                absent.add(href)
            else:
                self._log.debug("write-only probe %s: code %#04x", href, code)
        return found, absent

    async def _stored_write_only_hrefs(self) -> frozenset[str]:
        try:
            stored = await self._snapshot_store.async_load()
        except Exception as e:  # corrupt or unreadable store
            self._log.debug("could not read discovery snapshot: %s", e)
            return frozenset()
        hrefs = stored.get("write_only_hrefs") if isinstance(stored, dict) else None
        return frozenset(hrefs or ())

    def _probe_blocking(self, subdevices: list[Subdevice], apply: bool = True) -> dict[str, dict]:
        """GET the hrefs no /device/0 batch carries (registry.PROBE_HREFS),
        once per subdevice in `subdevices`.

        A 4.04 is the expected answer on boards without the resource, so a
        failure per href is a debug log and an absent key, never a failed
        poll -- same posture as a sibling subdevice going quiet.

        Per subdevice rather than MAIN only, because on a multi-head system
        the per-head file is the whole point: issue #329 read three heads of
        one multi-split and got three distinct blobs, each carrying the
        shared outdoor-unit energy counter alongside *that head's own*
        runtime hours. Those heads were three config entries on three IPs,
        so MAIN would have covered them -- but a composite board (issue #177)
        puts the same several indoor units behind one IP as subdevices, and
        `/oic/res` on the FAC_BORA fixtures advertises
        `/<uuid>/file/transfer/vs/0` for exactly that. Probing MAIN alone
        there would read the master's file and silently miss every sibling's,
        losing the one number that is genuinely per-unit.
        """
        hrefs = [su.to_actual(href) for su in subdevices for href in PROBE_HREFS]
        if self._av_flat:
            # /oic/res lists everything a flat board has; probing anything
            # else only waits out a timeout.
            advertised = set(flat_hrefs(self._oic_res()))
            hrefs = [href for href in hrefs if href in advertised]
        return self._poll_hrefs_blocking(
            hrefs, timeout=self._PROBE_TIMEOUT_S, apply=apply, budget=self._PROBE_BUDGET_S
        )

    # ------------------------------------------------------------------
    # Sub-poll loop (runs between summary polls)
    # ------------------------------------------------------------------

    async def _run_subpolls(self, force: bool = False) -> None:
        """Poll hot/warm hrefs in the gaps between summary polls.

        In observe-primary mode this is a no-op for hrefs the device is
        actually pushing, unless `force` is set (sweep disagreed with the
        cache -- see log_sweep_discrepancies). Hrefs that push isn't known
        to cover (issue #92) stay on the hot/warm cadence via
        `fallback_hrefs`.
        """
        if self._observe.mode == MODE_OBSERVE and not force:
            silent = self._observe.fallback_hrefs
            if not silent:
                return
            hot = [h for h in self._hot_hrefs if h in silent]
            warm = [h for h in self._warm_hrefs if h in silent]
        else:
            hot = self._hot_hrefs
            warm = self._warm_hrefs
        if not hot and not warm:
            return
        step = self._SUBPOLL_STEP_S
        started = time.monotonic()
        for i in range(1, 10):  # slots 1..9  (T+3 s … T+27 s)
            # Sleeping a whole step after each pass read a range's door every
            # 4 to 6 s, since its passes take 1 to 3 s. A pass a whole slot
            # late (a multi-split's ~14 s) still rests a step, or its reads
            # would run back to back; so does a flat board, whose pass can
            # hold the lock a volume step waits on.
            late = time.monotonic() - (started + i * step)
            await asyncio.sleep(step if self._flat or late >= step else max(0.0, -late))
            if self._keys_quiet():
                continue
            hrefs = list(hot) + (list(warm) if i % 2 == 0 else [])
            if not hrefs:
                continue
            if self._flat:
                # Each pass starts one href later, so a budget spent on hrefs
                # that time out can't starve the ones behind them for good.
                turn = self._subpoll_turn % len(hrefs)
                self._subpoll_turn += 1
                hrefs = hrefs[turn:] + hrefs[:turn]
            # A flat board that went dark mustn't hold the lock 10 s per
            # href: short reads, and a budget of two timeouts on top of the
            # paced reads a live board needs.
            limits = (
                {
                    "timeout": self._FLAT_TIMEOUT_S,
                    "budget": 2 * self._FLAT_TIMEOUT_S + self._FLAT_READ_S * len(hrefs),
                }
                if self._flat
                else {}
            )
            if self._flat and self._read_per_href_lock:
                await self._async_read_per_href(hrefs, limits, yield_to_keys=True)
                continue
            if self._flat:
                await self._async_subpoll_batch(hrefs, limits)
                continue
            # One lock hold per href, not per pass: a forced pass on an 8-unit
            # multi-split reads ~60 hrefs (~14 s), and a write waited out all
            # of it. Same reasoning as _async_poll_subdevice_seeds.
            for href in hrefs:
                await self._async_subpoll_batch([href], limits)

    async def _async_read_per_href(
        self,
        hrefs: list[str],
        limits: dict,
        *,
        apply: bool = True,
        yield_to_keys: bool = False,
        stop: Callable[[], bool] | None = None,
    ) -> dict[str, dict]:
        """Flat reads, one lock hold per href: a key or write waits for
        one read (~0.3 s) rather than the pass (up to 2.8 s). The budget counts
        the reads, not the waits for the lock between them. With
        `yield_to_keys`, a sub-poll stops before its next href once a key goes
        out (note_key); `stop` ends the pass before any href."""
        results: dict[str, dict] = {}
        left = limits["budget"]
        for index, href in enumerate(hrefs):
            if stop is not None and stop():
                break
            if left <= 0:
                self._log.debug("flat read budget spent; skipping %d hrefs", len(hrefs) - index)
                break
            if yield_to_keys and self._keys_quiet():
                self._log.debug("keys going out; sub-poll leaves %d hrefs", len(hrefs) - index)
                break
            read, held = await self._async_subpoll_batch(
                [href], {**limits, "budget": left}, apply=apply
            )
            results.update(read)
            left -= held
        return results

    async def _async_discovery_read(self, polled: _Polled) -> dict[str, dict]:
        """read_all's enumeration for a TV already shown on, one lock hold per
        href; as there, less than half answering is not ready. Ends early once
        the TV is switched off."""
        results = dict(polled)
        skip = self._unread_hrefs() | set(polled)
        hrefs = [href for href in flat_hrefs(self._oic_res()) if href not in skip]
        limits = {"timeout": self._FLAT_TIMEOUT_S, "budget": FLAT_ENUMERATION_BUDGET_S}
        results.update(
            await self._async_read_per_href(hrefs, limits, apply=False, stop=self._reported_off)
        )
        if self._reported_off() or 2 * len(results) < len(polled) + len(hrefs):
            self._log.debug("only %d resources answered; not ready", len(results))
            return _AwakeOnly(polled)
        return results

    async def _async_subpoll_batch(
        self, hrefs: list[str], limits: dict, *, apply: bool = True
    ) -> tuple[dict[str, dict], float]:
        """Read `hrefs` under one hold of the session lock; returns the reps
        and the time held."""
        async with self._session_lock:
            started = time.monotonic()
            stop = threading.Event()
            job = self.hass.async_add_executor_job(
                functools.partial(
                    self._poll_hrefs_blocking, hrefs, stop=stop, apply=apply, **limits
                )
            )
            results: dict[str, dict] = {}
            try:
                results = await asyncio.shield(job)
            except asyncio.CancelledError:
                # Cancelling doesn't stop the thread, and the summary poll
                # takes the lock straight after cancelling this task: hold
                # it until the read in flight returns, skipping the rest.
                stop.set()
                await asyncio.wait({job})
                raise
            except Exception as e:
                self._log.debug("read of %s failed: %s", ", ".join(hrefs), e)
            return results, time.monotonic() - started

    # ------------------------------------------------------------------
    # Discovery (runs once on first successful poll)
    # ------------------------------------------------------------------

    def _subdevice_probe_priority(
        self,
        resources: dict[str, dict],
    ) -> tuple[str, ...]:
        """Return live primary-entity hrefs in hot/warm-first order.

        A prefixed subdevice without a Collection endpoint has to be probed
        one Property href at a time. Resolve the master through the same
        registry used by discovery and put resources that produce primary
        entities first. This is metadata-driven rather than an AC-specific
        list: a future composite appliance gets the priority its own registry
        declares, while unknown devices simply retain the normal href order.
        """
        registry = resolve_registry(
            resources,
            device_types=self._identity.device_types if self._identity else (),
        )
        if registry is None:
            return ()

        tier_rank = {"hot": 0, "warm": 1, "cold": 2}
        ranked = []
        for order, href in enumerate(resources):
            primary_caps = [
                capability
                for capability in registry.capabilities.get(href, ())
                if any(desc.entity_category is None for desc in capability.entities)
            ]
            if not primary_caps:
                continue
            rank = min(tier_rank.get(capability.poll_tier, 2) for capability in primary_caps)
            ranked.append((rank, order, href))
        return tuple(href for _, _, href in sorted(ranked))

    @classmethod
    def _subdevice_enumeration_budget(cls, resources: dict[str, dict]) -> float:
        """The enumeration deadline, scaled by how many units
        /subdevices/vs/0 lists (its id list, else its items)."""
        rep = resources.get("/subdevices/vs/0") or {}
        ids = rep.get("x.com.samsung.da.subdeviceIdList")
        items = rep.get("x.com.samsung.da.items")
        listed = ids if isinstance(ids, list) else items if isinstance(items, list) else []
        return min(
            cls._SUBDEVICE_ENUMERATION_MAX_BUDGET_S,
            max(
                cls._SUBDEVICE_ENUMERATION_BUDGET_S,
                cls._SUBDEVICE_ENUMERATION_PER_UNIT_S * len(listed),
            ),
        )

    def _enumerate_subdevices_blocking(self, resources: dict[str, dict]) -> dict[str, dict]:
        """One-time (first discovery only) probe for sibling indoor
        subdevices on this connection (issue #177) -- see
        registry.subdevices.enumerate_subdevices for the two detection
        patterns. Runs in executor, under the session lock.

        Sets self.subdevices to every candidate found and returns
        `resources` merged with each candidate's seed, so this cycle's
        _run_discovery sees every candidate without a second round trip.
        _run_discovery is what narrows this down to the ones actually live
        (see discover_partitioned) -- this method can't tell an unused
        SmartThings slot from a real sibling, only that something answered.
        """
        if self._session is None:
            self._connect_session()
        sess = self._session
        if sess is None:
            return resources
        oic_res = self._oic_res()
        probes: dict[str, bool] = {}
        subdevices, extra = enumerate_subdevices(
            sess,
            resources,
            oic_res,
            probe_log=lambda href, found: probes.__setitem__(href, found),
            preferred_hrefs=self._subdevice_probe_priority(resources),
            time_budget=self._subdevice_enumeration_budget(resources),
            collection_timeout=self._SUBDEVICE_COLLECTION_TIMEOUT_S,
            property_timeout=self._SUBDEVICE_PROPERTY_TIMEOUT_S,
        )
        # A sibling the snapshot knew already answered its seed on this poll;
        # a probe that ran out of time on a slow bridge doesn't undo that.
        # Dropped, its hrefs would fall into the master's view unbound.
        answered = [
            su
            for su in self.subdevices
            if su not in subdevices and any(su.owns(href) for href in resources)
        ]
        self.subdevices = [*subdevices, *answered]
        self._subdevice_probes = probes
        # /multidevice/vs/0 is corroborating metadata, not appliance state,
        # and is probed on every device -- it must not join `resources`, or
        # it would bind to nothing on families that don't ignore the href
        # (raising a spurious coverage-gap repair) and freeze in the cache
        # since it's never polled again (see _live_subdevice_resources).
        # Kept aside for diagnostics and the numofsubdevice cross-check in
        # _run_discovery instead.
        self._multidevice = extra.pop("/multidevice/vs/0", {})
        return {**resources, **extra}

    def _without_disabled(self, resources: dict[str, dict]) -> dict[str, dict]:
        """`resources` minus every href of a subdevice the user switched off,
        so it binds nothing and isn't left over as a coverage gap."""
        if not self.disabled_subdevices:
            return resources
        return {
            href: rep
            for href, rep in resources.items()
            if not any(sub.owns(href) for sub in self.disabled_subdevices)
        }

    def _live_subdevice_resources(self, resources: dict[str, dict]) -> dict[str, dict]:
        """`resources` minus every href belonging to a rejected subdevice
        candidate (issue #177). Called once, between _run_discovery and the
        first cache apply, so a rejected slot's reps are seen by the gate
        and then dropped rather than frozen into the cache forever. Kept in
        _skipped_subdevice_resources for diagnostics.
        """
        resources = self._without_disabled(resources)
        if not self._skipped_subdevices:
            return resources
        kept: dict[str, dict] = {}
        skipped: dict[str, dict] = {}
        for href, rep in resources.items():
            bucket = (
                skipped
                if any(skip.subdevice.owns(href) for skip in self._skipped_subdevices)
                else kept
            )
            bucket[href] = rep
        self._skipped_subdevice_resources = skipped
        return kept

    def _resolve_identity(self, polled_serial: str, *, from_snapshot: bool) -> tuple[str, str]:
        """The (key, serial) this entry should be registered under, re-keying
        the registries if the key has moved.

        Key and serial are returned together because they have to agree: the
        serial corroborates a later change of key, so adopting it while
        *defending* the stored key would hand a different appliance the
        corroboration it needs to win the next poll.

        Nothing changes a key without calling `rekey_entry` in the same
        breath, or the existing registry rows are orphaned (issue #236).
        Two things are therefore never treated as a change of identity: a
        snapshot replay (issue #295), which never reached the device, and a
        poll that read no UUID, since the device saying nothing is not the
        device saying something different.

        A genuine difference is either the registered appliance under a new
        identity -- the move onto the OCF device UUID (issue #381), or a
        `di` regenerated by a hard reset -- or a different appliance on this
        address, and the serialNum is what tells them apart. That test is
        deliberately the same before and after an entry has adopted a UUID:
        a pre-v4 entry has been running longest, so it is the last one that
        should lose its rows to whatever now answers at its address.
        """
        host = self._entry.data[CONF_HOST]
        stored_serial = self._entry.data.get(CONF_SERIAL)
        if from_snapshot:
            return self.device_key, stored_serial or polled_serial

        polled_ocf = ocf_device_key(self._identity)
        stored_key = self._entry.data.get(CONF_DEVICE_KEY)
        # What this entry's rows carry today: a pre-v4 entry has no
        # CONF_DEVICE_KEY, so it is whatever __init__ fell back to.
        current_key = stored_key if stored_key is not None else (stored_serial or host)
        polled_key = polled_ocf or polled_serial

        if polled_key == current_key:
            # Returned rather than short-circuited so a pre-v4 entry records
            # the key it has always had, and the next poll sees no change.
            return current_key, polled_serial

        if stored_key is not None and polled_ocf is None:
            return stored_key, stored_serial or polled_serial

        # Excluding the host answer keeps this from firing on two *different*
        # placeholder-serial units: an address is not an identity and can't
        # corroborate anything.
        same_unit = polled_serial == stored_serial and polled_serial != host
        # A host-keyed entry (issues #83/#189) is registered against whatever
        # answers at this address, so it has no claim to defend and needs no
        # corroboration -- demanding it would strand exactly the
        # placeholder-serial boards this exists to rescue. Same for an entry
        # with no stored serial to compare against.
        if not (current_key == host or same_unit or stored_serial is None):
            self._log.warning(
                "device at %s identifies as %r but this entry is registered as %r "
                "(serial %r, registered %r); keeping the registered identity",
                host,
                polled_key,
                current_key,
                polled_serial,
                stored_serial,
            )
            return current_key, stored_serial or polled_serial

        # Corroborated: a pre-v4 entry moving onto its UUID, the same unit
        # with a regenerated `di`, or a host-keyed entry learning a real
        # identity. Following it keeps the user's entity_ids and history.
        self._log.info(
            "device %s (serial %r) changed key from %r to %r; following it",
            host,
            polled_serial,
            current_key,
            polled_key,
        )
        rekey_entry(self.hass, self._entry, current_key, polled_key)
        return polled_key, polled_serial

    def _persist_identity(
        self,
        device_key: str | None,
        serial: str,
        model: str,
        manufacturer: str,
        device_type_name: str | None,
        ocf_device_id: str | None = None,
        mac: str | None = None,
    ) -> None:
        """Write this device's resolved identity back onto the config entry.

        A no-op for an entry the current config flow already fully stored.
        Matters for an entry migrated from before identity was stored: the
        first poll is where model/type become known, and persisting them
        means the next restart names the device fully instead of renaming it
        again once a poll lands.

        `device_key` is what the registries are keyed on; `serial` is stored
        alongside it rather than replaced by it, because it is what
        `_resolve_identity` corroborates a changed UUID against on a later
        poll.
        None leaves whatever key is already stored untouched -- see the
        caller for why a snapshot replay must not write one.

        `ocf_device_id` is the `di` this poll actually proved, recorded
        beside the key rather than folded into it (const.CONF_OCF_DEVICE_ID).
        None leaves the stored value alone, so one read that fails to report
        a usable `di` doesn't erase what an earlier authenticated read
        established. Nothing acts on a change here yet -- what a *different*
        `di` means is the credential profiles' decision (issue #435); this
        only has to have recorded the value by the time they land.

        `mac` is treated the same way, and for the same reason: half the
        boards in tests/fixtures report no MAC at all, so one poll that
        reads none must not discard what another one did (issue #469).

        Runs on the event loop, which async_update_entry requires.
        """
        identity = {
            **({CONF_DEVICE_KEY: device_key} if device_key is not None else {}),
            **({CONF_OCF_DEVICE_ID: ocf_device_id} if ocf_device_id is not None else {}),
            **({CONF_MAC: mac} if mac is not None else {}),
            CONF_SERIAL: serial,
            CONF_MODEL: model,
            CONF_MANUFACTURER: manufacturer,
            CONF_DEVICE_TYPE: device_type_name,
        }
        if all(self._entry.data.get(k) == v for k, v in identity.items()):
            return
        self.hass.config_entries.async_update_entry(
            self._entry, data={**self._entry.data, **identity}
        )

    # ------------------------------------------------------------------
    # Entity registration and the discovery snapshot (issues #295, #807)
    # ------------------------------------------------------------------
    #
    # Registration only grows on a read; registration.py says why. The one
    # reload left is a device type that differs from the snapshot's.

    def registrable(self, bound: BoundEntity) -> bool:
        """Whether a platform should register `bound` now; entity.py adds
        each entity once."""
        return self.registration.registrable(bound, lambda: is_included(bound, self, live=True))

    def provides(self, bound: BoundEntity, ident: tuple[str, str, str] | None = None) -> bool:
        """Whether a registered entity has anything to show this run."""
        return self.registration.provides(bound, lambda: is_included(bound, self, live=True), ident)

    def has_standby_light_reading(self, bound: BoundEntity) -> bool:
        """Whether this entity has a current reading on the standby session."""
        if self._closed or not self._standby_cycle or self._standby_light is None:
            return False
        session, fields, deadline = self._standby_light
        return (
            bound.href == tv.HREF_AMBIENT_LIGHT
            and bound.desc.field in fields
            and bound_from(bound, tv.AMBIENT_LIGHT)
            and self._session is session
            and time.monotonic() < deadline
            and bound.desc.field in tv.ambient_light_readings(self.resource(bound.href))
        )

    def evidence_canonical(self, evidence: dict[str, dict], subdevice: Subdevice) -> dict:
        """`subdevice`'s canonical view of a discovery's evidence."""
        return canonical_view(subdevice, self._cook_view(evidence), self.subdevices)

    def _judged(self, resources: dict[str, dict]) -> Callable[[BoundEntity], bool]:
        """is_included against one discovery's evidence, which the state
        cache doesn't hold yet. Each subdevice's canonical view is built once
        for the pass rather than once per entity, so callers must use the
        result before `resources` changes."""
        views: dict[Subdevice, dict] = {}

        def view(subdevice: Subdevice) -> dict:
            if subdevice not in views:
                views[subdevice] = self.evidence_canonical(resources, subdevice)
            return views[subdevice]

        return lambda bound: is_included(bound, self, evidence=resources, evidence_view=view)

    def _judge_registration(self, resources: dict[str, dict]) -> None:
        self.registration.judge(self.bound, self._late_bound(), self._judged(resources))

    def _retain(self, registered: list[BoundEntity], previous: Registration) -> None:
        """Keep what was registered from the snapshot but this live
        discovery didn't include, with the registration it had. A short
        read misses an entity more ways than a silent href: its twin binds
        on another href and is excluded there, its exists_fn reads a
        resource that was silent, or its href answered without its field.
        Each shows whatever live data shows (Registration.provides) until a
        later read includes it (_grow)."""
        reg = self.registration
        live = {bound_id(b) for b in self.bound}
        # Decided this run: an included entity, and every late_evidence one,
        # which live evidence keeps deciding. A dynamic_presence entity
        # bound live follows its own live rep.
        settled = (
            set(reg.static)
            | set(reg.late)
            | {bound_id(b) for b in self.bound if b.desc.dynamic_presence}
        )
        # Everything the snapshot bound that this read didn't, and what it
        # registered that this read bound but excluded. One the snapshot's
        # own evidence excluded wasn't registered, so a live exclusion of it
        # agrees and changes nothing.
        was = set(previous.static) | set(previous.retained)
        was |= {ident for ident, decided in previous.late.items() if decided}
        retained = [
            b
            for b in registered
            if bound_id(b) not in live or (bound_id(b) in was and bound_id(b) not in settled)
        ]
        if not retained:
            return
        ids = {bound_id(b) for b in retained}
        # The snapshot's binding stands in for a live one that excluded it.
        self.bound = [*(b for b in self.bound if bound_id(b) not in ids), *retained]
        self.registration.retain(retained, previous)
        self._refresh_learnable_hrefs()
        self._log.info(
            "keeping %d entities from the last snapshot that this read didn't "
            "include (%d bound elsewhere); they stay unavailable until their "
            "resources answer",
            len(retained),
            len(ids & live),
        )

    def _reload_for_type(self, previous: str | None) -> bool:
        """Reload an entry whose device type changed since the snapshot:
        nothing registered for the old type belongs to this appliance. Once
        per entry per run, so a type that flips between reads can't loop."""
        reloaded = self.hass.data.setdefault(_TYPE_RELOADS, set())
        if self._entry.entry_id in reloaded:
            return False
        reloaded.add(self._entry.entry_id)
        self._log.info(
            "device type changed from %s to %s since the last snapshot; reloading",
            previous,
            self.device_type_name,
        )
        self.hass.config_entries.async_schedule_reload(self._entry.entry_id)
        return True

    @callback
    def async_watch_late_evidence(self) -> None:
        self._entry.async_on_unload(self.async_add_listener(self._update_late_decisions))
        self._update_late_decisions()

    def _late_bound(self) -> list[BoundEntity]:
        return [b for b in self.bound if is_late(b)]

    @callback
    def _update_late_decisions(self) -> None:
        """Follow live evidence for a late_evidence gate: register an entity
        it now includes, make one it now excludes unavailable, and bank the
        deciding rep so the next start registers the same way."""
        if self._closed or self.rehydrated:
            return
        late = self._late_bound()
        if not late:
            return
        evidence = self._registration_evidence
        resources = self._registration_resources({**evidence, **self.last_resources}, evidence)
        included = self._judged(resources)
        # An href that hasn't answered decides nothing.
        changed = {
            b.href
            for b in late
            if b.href in resources and self.registration.decide_late(bound_id(b), included(b))
        }
        if not changed:
            return
        decisive = {href: resources[href] for href in changed}
        self._registration_evidence = {**evidence, **decisive}
        self._entry.async_create_background_task(
            self.hass, self._async_rebank(update=decisive), "localthings_late_evidence"
        )
        # Listeners that already ran this update judged the old decision.
        self.async_update_listeners()

    def _registration_resources(
        self, live: dict[str, dict], remembered: dict[str, dict]
    ) -> dict[str, dict]:
        """Stand in remembered evidence for a late_evidence gate that can't
        decide yet: a stub, or a live state whose vocabulary is missing (a
        partial /device/0 entry, issue #27) and fits the remembered one. `{}`
        is a confirmed empty answer (#127), and a missing state field is never
        filled, so a field the board stopped reporting can't keep its entity."""

        found = dict(live)
        for bound in self._late_bound():
            desc = bound.desc
            rep = live.get(bound.href)
            previous = remembered.get(bound.href)
            if rep is None or not previous or not desc.field or desc.field not in previous:
                continue
            options = getattr(desc, "options_field", None)
            current = found[bound.href]
            if is_stub_rep(rep):
                found[bound.href] = {**previous, **current}
            elif (
                options
                and desc.field in rep
                and not rep.get(options)
                and isinstance(previous.get(options), list)
                and rep[desc.field] in previous[options]
            ):
                found[bound.href] = {**current, options: previous[options]}
        return found

    async def _async_save_snapshot(
        self, resources: dict[str, dict], candidates: list[Subdevice]
    ) -> bool:
        """Bank what the next restart registers from while the appliance
        is unreachable.

        `candidates` is the pre-narrowing subdevice list (issue #177):
        `discover_partitioned` takes candidates and returns the live ones, so
        replaying against the narrowed list would rediscover nothing for a
        composite appliance's siblings.

        Written now rather than through `async_delay_save`, because a pending
        delayed write outlives whatever queued it: it lands after
        `async_remove_entry` has deleted the file and recreates it orphaned.
        """
        self._banked_resources = dict(resources)
        self._banked_candidates = list(candidates)
        ident = self._identity
        if ident is not None and not ident.raw.get("/oic/res") and self._last_oic_res:
            # A reconnect whose /oic/res read failed: write-only hrefs are
            # known only from it (has_href), so bank the last good answer.
            ident = replace(ident, raw={**ident.raw, "/oic/res": self._last_oic_res})
        try:
            await self._snapshot_store.async_save(
                {
                    # json_safe/from_json_safe on the way out and back in
                    # (registry/encode.py): a rep the JSON encoder rejects
                    # used to fail this write entirely, and the only
                    # symptom was this entry losing its offline load.
                    "resources": json_safe(dict(resources)),
                    "subdevice_candidates": [asdict(su) for su in candidates],
                    "identity": asdict(ident) if ident is not None else None,
                    "write_only_hrefs": sorted(self._write_only_hrefs),
                }
            )
        except Exception as e:
            # Never fail a poll over the snapshot -- a board reporting
            # something the JSON encoder rejects would otherwise break
            # polling outright. Worst case this entry can't load offline,
            # which is where it was before any of this existed.
            self._log.warning("could not write discovery snapshot: %s", e)
            return False
        return True

    async def _async_rebank(
        self, update: dict[str, dict] | None = None, drop: Iterable[str] = ()
    ) -> None:
        if self._closed:
            return
        resources: dict[str, dict] = {**self._banked_resources, **(update or {})}
        for href in drop:
            resources.pop(href, None)
        await self._async_save_snapshot(resources, self._banked_candidates)

    def _owner_key(self, href: str) -> str:
        return next(
            (su.key for su in self._known_subdevices if su.owns(href)),
            MAIN.key,
        )

    def _track_unconfirmed(self, resources: dict[str, dict]) -> None:
        """Count this cycle for every owner that answered it, and let go of
        a banked href whose owner has answered _PRUNE_AFTER_CYCLES cycles
        without it. Only the owner's answers count: an indoor unit switched
        off for the season keeps its entities however long the outdoor unit
        keeps answering."""
        self._pruned = {h for h in self._pruned if self._cache.get(h) is None}
        if not self._unconfirmed:
            return
        for owner in self._owners_awake(resources):
            self._owner_cycles[owner] = self._owner_cycles.get(owner, 0) + 1
        answered = [h for h in self._unconfirmed if self._cache.get(h) is not None]
        for href in answered:
            del self._unconfirmed[href]
        if answered:
            self._canonical_cache.clear()
        # A dynamic_presence entity's resource is absent for as long as the
        # thing it reports is (an unplugged oven probe), so absence never
        # lets it go.
        dynamic = {b.href for b in self.bound if b.desc.dynamic_presence}
        gone = sorted(
            href
            for href, owner in self._unconfirmed.items()
            if href not in dynamic and self._owner_cycles.get(owner, 0) >= self._PRUNE_AFTER_CYCLES
        )
        if not gone:
            return
        for href in gone:
            del self._unconfirmed[href]
        self._pruned |= set(gone)
        # capability_canonical held these, and a cycle with no value change
        # wouldn't drop its memo otherwise.
        self._canonical_cache.clear()
        self._log.info(
            "%s didn't answer in %d polls; entities only it backed won't be "
            "provided after the next restart",
            gone,
            self._PRUNE_AFTER_CYCLES,
        )
        self._entry.async_create_background_task(
            self.hass, self._async_rebank(drop=gone), "localthings_snapshot_prune"
        )

    def _read_baseline(self, resources: dict[str, dict]) -> dict[str, frozenset[str]]:
        """What each owner answered on a read it gave in full enough to
        discover from, as later cycles read it again: probe hrefs are read
        every _PROBE_EVERY_N_CYCLES, and a flat board's sweep reads only
        bound and cold hrefs, leaving hot and warm ones to the sub-polls."""
        probes = {su.to_actual(h) for su in (MAIN, *self._known_subdevices) for h in PROBE_HREFS}
        swept = None
        if self._flat:
            tiers = set(self._hot_hrefs) | set(self._warm_hrefs)
            swept = ({b.href for b in self.bound} | set(self._cold_hrefs)) - tiers
        baseline: dict[str, set[str]] = {}
        for href in resources:
            if href not in probes and (swept is None or href in swept):
                baseline.setdefault(self._owner_key(href), set()).add(href)
        return {owner: frozenset(hrefs) for owner, hrefs in baseline.items()}

    def _owners_awake(self, resources: dict[str, dict]) -> set[str]:
        """Owners that answered this cycle the way an awake device does: at
        least half of what they answered on the read discovery ran on, the
        bar read_all sets for discovery itself. A board in network standby
        completes the handshake and lets most reads time out; counting that
        would age out an href over a night the board spent asleep. Measured
        against that read rather than everything bound, so an owner that
        really lost most of its resources still counts."""
        return {
            owner
            for owner, hrefs in self._awake_baseline.items()
            # An owner with nothing to measure against never counts.
            if hrefs and 2 * len(hrefs.intersection(resources)) >= len(hrefs)
        }

    async def _recover_dormant(self) -> None:
        """Read the seed of a known sub-unit that isn't live, and add it if
        it answers with live state. Discovery runs once per load, so
        without this an indoor unit switched on mid-run would stay
        unavailable until the next restart, though its entities are kept.
        One sub-unit per cycle, on a short timeout: the read holds the
        session lock that writes wait on, and a unit that's off only ever
        times out."""
        self._cycles += 1
        live = {su.key for su in self.subdevices}
        due = next(
            (
                su
                for su in self._known_subdevices
                if su.key not in live
                and su.key not in self.disabled_keys
                and self._dormant_due.setdefault(su.key, self._DORMANT_RETRY_CYCLES) <= self._cycles
            ),
            None,
        )
        if due is None:
            return
        async with self._session_lock:
            seed = await self.hass.async_add_executor_job(self._read_dormant_seed, due)
        try:
            if seed and await self._materialize(due, seed):
                return
        except Exception as e:
            # A recovery attempt must never fail the poll it rides on.
            self._log.warning("could not add subdevice %s: %s", due.key, e, exc_info=True)
        backoff = min(
            2 * self._dormant_backoff.get(due.key, self._DORMANT_RETRY_CYCLES // 2),
            self._DORMANT_RETRY_MAX_CYCLES,
        )
        self._dormant_backoff[due.key] = backoff
        self._dormant_due[due.key] = self._cycles + backoff

    def _read_dormant_seed(self, su: Subdevice) -> dict[str, dict]:
        """One read of a dormant sub-unit's seed, on a short timeout and,
        for a per-href seed, a short budget. Blocking."""
        sess = self._session
        if sess is None:
            return {}
        if su.flat_hrefs:
            hrefs = [su.to_actual(href) for href in su.flat_hrefs]
            return dict(
                iter_resources(
                    sess,
                    hrefs,
                    timeout=self._DORMANT_SEED_TIMEOUT_S,
                    budget=self._DORMANT_SEED_TIMEOUT_S,
                    logger=self._log,
                )
            )
        try:
            code, body = sess.read(list(su.seed_path), timeout=self._DORMANT_SEED_TIMEOUT_S)
            if code == 0x45 and isinstance(body, list):
                return normalize_seed_batch(su, parse_device0_batch(body))
        except Exception as e:
            self._log.debug("dormant subdevice %s didn't answer: %s", su.key, e)
        return {}

    def _grown_hrefs(self, resources: dict[str, dict]) -> list[str]:
        """Hrefs the state cache holds with a field no partition has seen
        yet: an unconfirmed href answering, a probe answering for the first
        time, a rep that came back fuller than the one discovery saw."""
        grown = []
        for href, rep in resources.items():
            seen = self._seen_fields.get(href)
            if seen is None or (isinstance(rep, dict) and not seen.issuperset(rep)):
                grown.append(href)
        return grown

    def _see(self, resources: dict[str, dict]) -> None:
        for href, rep in resources.items():
            fields = frozenset(rep) if isinstance(rep, dict) else frozenset()
            self._seen_fields[href] = self._seen_fields.get(href, frozenset()) | fields

    async def _regrow(self) -> None:
        """Bind again over the state cache when it holds something no
        partition saw, and add what that brings (_grow). This is how a run
        that started on a short read catches up without a reload (#807)."""
        resources = {
            href: rep
            for href, rep in self.last_resources.items()
            if not self._write_value_only(href)
        }
        grown = self._grown_hrefs(resources)
        if not grown:
            return
        try:
            await self._grow(
                self._registration_resources(resources, self._registration_evidence),
                list(self.subdevices),
                bank={href: resources[href] for href in grown},
            )
        except Exception as e:
            # Growing must never fail the poll it rides on; the fields stay
            # seen, so a rep that breaks discovery isn't retried every cycle.
            self._log.warning("could not bind what %s brought: %s", grown, e, exc_info=True)
        self._see(resources)

    async def _grow(
        self,
        resources: dict[str, dict],
        subdevices: list[Subdevice],
        *,
        bank: dict[str, dict],
        unit: Subdevice | None = None,
    ) -> bool:
        """Partition `resources` again and add what it binds that this run
        doesn't provide: a new entity, or a retained one it now includes.
        The tiers and OBSERVE subscriptions grow with what answered. Never
        removes or rebinds an entity already provided, and leaves identity
        and device info to first discovery (registration.py). With `unit`,
        False unless that sub-unit passes the liveness gate. Everything that
        can fail runs before any state changes, so a failed attempt leaves
        the run as it was."""
        tiers: dict[str, set[str]] = {"hot": set(), "warm": set(), "cold": set()}

        def _tier_log(href: str, tier: str) -> None:
            if tier in tiers and href in resources:
                tiers[tier].add(href)

        unbound: list[str] = []
        bound, device_type_name, materialized, _ = self._partition(
            resources, subdevices, log=unbound.append, tier_log=_tier_log
        )
        if unit is not None and unit not in materialized:
            return False
        # A first read that missed /information/vs/0 resolves no type, and
        # binds only the common capabilities; the type it resolves later is
        # growth. Any other change is a different appliance, not growth: the
        # next start's first discovery handles it (_reload_for_type).
        resolved = self.device_type_name is None and device_type_name is not None
        if device_type_name != self.device_type_name and not resolved:
            self._log.debug(
                "re-binding found type %s, not %s; leaving it to the next start",
                device_type_name,
                self.device_type_name,
            )
            return False
        reg = self.registration
        provided = (set(reg.static) | set(reg.late)) - set(reg.retained)
        current = {bound_id(b) for b in self.bound}
        judged = self._judged(resources)
        decisions: dict[tuple[str, str, str], bool] = {}
        grown: list[BoundEntity] = []
        # One per id: an excluded alternative mustn't decide for the one
        # this read includes (#879).
        for b in by_id((b for b in bound if bound_id(b) not in provided), judged).values():
            ident = bound_id(b)
            decisions[ident] = judged(b)
            # A known entity is rebound only onto evidence that includes it.
            if ident not in current or decisions[ident]:
                grown.append(b)
        bank = self._keep_registered_fields(bank)

        grown_by_id = {bound_id(b): b for b in grown}
        self.bound = [
            *(grown_by_id.pop(bound_id(b), b) for b in self.bound),
            *grown_by_id.values(),
        ]
        self.subdevices = [
            *self.subdevices,
            *(su for su in materialized if su not in self.subdevices),
        ]
        reg.grow(grown, lambda b: decisions[bound_id(b)])
        added = {
            "hot": tiers["hot"] - set(self._hot_hrefs),
            "warm": tiers["warm"] - set(self._warm_hrefs),
            "cold": tiers["cold"] - set(self._cold_hrefs),
        }
        self._hot_hrefs = sorted(set(self._hot_hrefs) | added["hot"])
        self._warm_hrefs = sorted(set(self._warm_hrefs) | added["warm"])
        self._cold_hrefs = sorted(set(self._cold_hrefs) | added["cold"])
        self._refresh_learnable_hrefs()
        self._registration_evidence = {**self._registration_evidence, **bank}
        if resolved:
            self._log.info("a later read resolved the device type: %s", device_type_name)
            self.device_type_name = device_type_name
            family = registry_for(device_type_name)
            self._subscribe_tiers = family.subscribe_tiers
            self._read_per_href_lock = family.read_per_href_lock
            if family.write_settle_s is not None:
                self._write_settle_s = family.write_settle_s
        # This partition saw the whole run, so its unbound list replaces the
        # first pass's: a sibling that materialized since binds hrefs that pass
        # reported (#911), and a type resolved since clears the unknown-type
        # gap. A skipped sub-unit this growth didn't partition keeps its hrefs
        # out of the list, as first discovery kept them. The device name stays
        # generic until the next start.
        quiet = [s.subdevice for s in self._skipped_subdevices if s.subdevice not in subdevices]
        unbound = [href for href in unbound if not any(q.owns(href) for q in quiet)]
        if resolved or sorted(unbound) != sorted(self._unbound_hrefs):
            self._unbound_hrefs = unbound
            self._update_coverage_gap_issue(
                self.device_type_name is None,
                unbound,
                device_info_get(self.device_info, "name") or "This appliance",
            )
        if grown or any(added.values()):
            self._log.info(
                "a later read bound %d more entities; hot+%s warm+%s",
                sum(decisions[bound_id(b)] for b in grown),
                sorted(added["hot"]),
                sorted(added["warm"]),
            )
        if self._observe.mode == MODE_OBSERVE:
            # Subscriptions are made once, after first discovery.
            subscribe = [
                *(added["hot"] if "hot" in self._subscribe_tiers else ()),
                *(added["warm"] if "warm" in self._subscribe_tiers else ()),
            ]
            async with self._session_lock:
                if subscribe and self._session is not None:
                    await self.hass.async_add_executor_job(
                        self._observe.add_hrefs, self._session, subscribe
                    )
        if any(decisions[bound_id(b)] for b in grown):
            # The pass the first live cycle runs (see _async_update_data): a
            # replaces_siblings winner added here mustn't run beside the row
            # it replaces.
            async_notify_removed(
                self.hass, self._entry, async_reconcile_entities(self.hass, self._entry, self)
            )
        if unit is not None and unit not in self._banked_candidates:
            self._banked_candidates = [*self._banked_candidates, unit]
        await self._async_rebank(update=bank)
        return True

    def _keep_registered_fields(
        self,
        update: dict[str, dict],
        banked: dict[str, dict] | None = None,
        bounds: Iterable[BoundEntity] | None = None,
    ) -> dict[str, dict]:
        """`update` with a field kept from the banked rep wherever dropping
        it would exclude an entity registered on that href: a rep that
        answered short mustn't take entities away from the next start
        either. late_evidence and dynamic_presence entities are left out,
        since their reps decide them on purpose."""
        banked = self._banked_resources if banked is None else banked
        bounds = self.bound if bounds is None else bounds
        by_href: dict[str, list[BoundEntity]] = {}
        for b in bounds:
            if not is_late(b) and not b.desc.dynamic_presence:
                by_href.setdefault(b.href, []).append(b)
        out = dict(update)
        context = {**banked, **update}
        for href, rep in update.items():
            old = banked.get(href)
            if not (isinstance(old, dict) and isinstance(rep, dict) and by_href.get(href)):
                continue
            if set(old) <= set(rep):
                continue
            merged = {**old, **rep}
            now = self._judged({**context, href: rep})
            kept = self._judged({**context, href: merged})
            if any(kept(b) and not now(b) for b in by_href[href]):
                out[href] = merged
        return out

    async def _materialize(self, su: Subdevice, seed: dict[str, dict]) -> bool:
        """Add a sub-unit that came back, if its seed passes the liveness
        gate, through the same path as any later read (_grow), then poll it
        from the next cycle."""
        if not await self._grow(
            {**self.last_resources, **seed}, [*self.subdevices, su], bank=seed, unit=su
        ):
            return False
        self._skipped_subdevices = [s for s in self._skipped_subdevices if s.subdevice != su]
        self._awake_baseline[su.key] = self._read_baseline(seed).get(su.key, frozenset())
        self._dormant_due.pop(su.key, None)
        self._dormant_backoff.pop(su.key, None)
        self._log.info("subdevice %s answered with live state; adding it", su.key)
        for href, rep in seed.items():
            self._observe.apply(href, rep, source="poll")
        self._see(seed)
        return True

    async def _adopt_live_discovery(
        self,
        resources: dict[str, dict],
        candidates: list[Subdevice],
        registered: list[BoundEntity],
        snapshot_type: str | None,
    ) -> bool:
        """First live discovery: discover from this read alone, keep what
        the snapshot registered, and bank the union. True when it scheduled
        a reload instead."""
        remembered, stored_candidates = await self._remembered_snapshot()
        if not self._flat:
            # /device/0 leaves out `if`, and a power rep without it reads as
            # writable, so an NE6516A range got a Power switch beside its
            # read-only sensor until a direct reply. In place: the caller
            # caches `resources`, which registry cleanup judges next.
            for href, rep in list(resources.items()):
                known = remembered.get(href) or {}
                if rep and not is_stub_rep(rep) and "if" not in rep and "if" in known:
                    resources[href] = {**rep, "if": known["if"]}
        previous = replace(self.registration, late=dict(self.registration.late))

        def _discover(found: dict[str, dict]) -> None:
            # _run_discovery narrows self.subdevices to the materialized
            # ones; a repeat pass starts from this cycle's candidates, or it
            # would lose the disabled ones and the rejected ones' gate.
            self.subdevices = list(candidates)
            self._run_discovery(found)

        _discover(resources)
        found = self._registration_resources(resources, remembered)
        if found != resources:
            _discover(found)
        self._discovery_extra = {
            href: rep for href, rep in found.items() if rep != resources.get(href)
        }
        self._registration_evidence = found
        self._rehydrate_resources = None

        # A type that didn't resolve is a short read, not a different
        # appliance; a refused reload falls through to the usual union.
        # Banked before the reload, so the entry comes back up on this
        # discovery; if the write fails, reloading would only replay the
        # old type, so it falls through instead.
        if (
            registered
            and self.device_type_name is not None
            and snapshot_type != self.device_type_name
            and await self._async_save_snapshot(found, candidates)
            and self._reload_for_type(snapshot_type)
        ):
            return True

        kept = {
            href: rep
            for href, rep in remembered.items()
            if href not in found and isinstance(rep, dict)
        }
        advertised = set(flat_hrefs(self._oic_res())) if self._av_flat else set()
        if advertised:
            # A flat board's /oic/res is the whole list it serves, so an href
            # it stopped listing is gone, not short: keeping it would cost a
            # read timeout on every sweep.
            kept = {href: rep for href, rep in kept.items() if href in advertised}
            registered = [b for b in registered if b.href in advertised or b.href in found]
        self._retain(registered, previous)
        self._known_subdevices = [
            *candidates,
            *(su for su in stored_candidates if su not in candidates),
        ]
        self._unconfirmed = {href: self._owner_key(href) for href in kept}
        self._awake_baseline = self._read_baseline(resources)
        await self._async_save_snapshot(
            {**kept, **self._keep_registered_fields(found, remembered, [*registered, *self.bound])},
            [
                *candidates,
                *(
                    su
                    for su in stored_candidates
                    if su not in candidates and any(su.owns(href) for href in kept)
                ),
            ],
        )
        return False

    async def _remembered_snapshot(self) -> tuple[dict[str, dict], list[Subdevice]]:
        """The last snapshot's resources and subdevice candidates, read once
        per first discovery. A load from the snapshot already holds its
        resources; the candidates are read back either way."""
        try:
            stored = await self._snapshot_store.async_load()
        except Exception as e:  # corrupt or unreadable store
            self._log.debug("could not read discovery snapshot: %s", e)
            stored = None
        stored = stored if isinstance(stored, dict) else {}
        remembered = self._rehydrate_resources
        if remembered is None:
            remembered = from_json_safe(stored["resources"]) if stored.get("resources") else {}
        candidates: list[Subdevice] = []
        for su in stored.get("subdevice_candidates") or ():
            try:
                candidates.append(
                    Subdevice(
                        kind=su["kind"],
                        key=su["key"],
                        seed_path=tuple(su.get("seed_path") or ()),
                        flat_hrefs=tuple(su.get("flat_hrefs") or ()),
                    )
                )
            except (KeyError, TypeError):
                continue
        return remembered, candidates

    async def async_rehydrate(self) -> bool:
        """Register the last known entity set without reaching the device.

        Replays the stored snapshot through `_run_discovery`, which is what
        makes this faithful: same code path, same registry resolution, so an
        offline load produces the entity set the device last actually
        reported rather than a guess reconstructed from a parallel format.

        Returns False when there's nothing stored (an entry that has never
        polled successfully) or the replay produced nothing usable -- the
        caller raises ConfigEntryNotReady in that case, exactly as before.
        """
        try:
            stored = await self._snapshot_store.async_load()
        except Exception as e:  # corrupt or unreadable store
            self._log.warning("could not read discovery snapshot: %s", e)
            return False
        if not stored or not stored.get("resources"):
            return False

        resources = from_json_safe(stored["resources"])
        try:
            ident = stored.get("identity")
            if ident is not None:
                self._identity = DeviceIdentity(
                    manufacturer=ident.get("manufacturer") or "",
                    model=ident.get("model") or "",
                    name=ident.get("name") or "",
                    serial=ident.get("serial"),
                    # Absent from a snapshot written before these fields
                    # existed; _resolve_identity never re-keys from a
                    # replay, so a missing UUID here costs nothing beyond
                    # diagnostics.
                    device_id=ident.get("device_id"),
                    platform_id=ident.get("platform_id"),
                    device_types=tuple(ident.get("device_types") or ()),
                    raw=ident.get("raw") or {},
                )
            # JSON gives lists back where Subdevice declares tuples, and it's
            # a frozen (hashable) dataclass used as a dict key in flatten().
            self.subdevices = [
                Subdevice(
                    kind=su["kind"],
                    key=su["key"],
                    seed_path=tuple(su.get("seed_path") or ()),
                    flat_hrefs=tuple(su.get("flat_hrefs") or ()),
                )
                for su in stored.get("subdevice_candidates") or ()
            ]
            self._write_only_hrefs = frozenset(stored.get("write_only_hrefs") or ())
            self._run_discovery(resources, from_snapshot=True)
            self._registration_evidence = resources
        except Exception as e:
            # A snapshot written by an older release can outlive both the
            # stored shape and the registry it was discovered against. This
            # has to catch the rebuild as well as the replay: an exception
            # escaping here reaches async_setup_entry, which only handles
            # ConfigEntryNotReady, so the entry would land in SETUP_ERROR --
            # never retried, and with its session left open.
            self._log.warning("discovery snapshot could not be replayed: %s", e, exc_info=True)
            self.bound = []
            self.subdevices = []
            return False

        # _run_discovery sets _discovered; put it back. The snapshot only
        # supplied an entity set to register -- the first live poll must
        # still enumerate subdevices and rediscover for real.
        self._discovered = False
        self._rehydrate_resources = resources
        if not self.bound:
            return False
        self._log.info(
            "restored %d entities from the last discovery snapshot; "
            "connecting to the device every %ds until it answers",
            len(self.bound),
            SUMMARY_INTERVAL_S,
        )
        return True

    def _partition(
        self,
        resources: dict[str, dict],
        subdevices: list[Subdevice],
        log: Callable[[str], None] | None = None,
        tier_log: Callable[[str, str], None] | None = None,
    ):
        """discover_partitioned over the enabled subdevices: binding alone,
        without _run_discovery's identity and device side effects."""
        enabled = self._without_disabled(resources)
        return discover_partitioned(
            enabled,
            [s for s in subdevices if s.key not in self.disabled_keys],
            resolve_registry,
            CAPABILITIES,
            log=log,
            tier_log=tier_log,
            oic_device_types=self._identity.device_types if self._identity else (),
            # Remembered specs are keyed by real href, so they go in before
            # each subdevice's canonical view is taken, as in _cook_view.
            type_resources=cook.with_cached_specs(enabled, self._mode_specs),
        )

    def _run_discovery(self, resources: dict[str, dict], from_snapshot: bool = False) -> None:
        # Diagnostics only -- names the firmware generation (e.g. '7.0 Air
        # conditioner' is Tizen Lite); doesn't route, since every device
        # that reports it is already typed by modelNum.
        self.one_ui_version = (
            resources.get("/otninformation/vs/0", {})
            .get("swVersionInfo", {})
            .get("oneUiVersion", "")
        )
        info = resources.get("/information/vs/0", {})
        unbound: list[str] = []
        hot, warm, cold = set(), set(), set()

        def _tier_log(href: str, tier: str) -> None:
            if tier == "hot":
                hot.add(href)
            elif tier == "warm":
                warm.add(href)
            elif tier == "cold":
                cold.add(href)

        model_num = info.get("x.com.samsung.da.modelNum", "")
        description = info.get("x.com.samsung.da.description", "")

        # Partitioned discovery (issue #177): the main pass binds every href
        # owned by no subdevice; one further pass per candidate subdevice
        # binds its own canonical view (see subdevices.discover_partitioned),
        # gated on whether it actually produced live primary state (an
        # unused SmartThings slot answers its seed but never does). A device
        # with no candidates behaves exactly like the old single discover()
        # call.
        self.disabled_subdevices = [s for s in self.subdevices if s.key in self.disabled_keys]
        bound, device_type_name, materialized, skipped = self._partition(
            resources, self.subdevices, log=unbound.append, tier_log=_tier_log
        )
        self.subdevices = materialized
        self._skipped_subdevices = skipped
        for skip in skipped:
            self._log.info(
                "subdevice %s (%s) answered its seed but produced no live "
                "primary state; not materialized (hrefs=%s)",
                skip.subdevice.key,
                skip.subdevice.kind,
                list(skip.hrefs),
            )
        # Corroborating signal, not a gate: log, don't raise, on a
        # disagreement -- only one known board family exposes
        # numofsubdevice at all, so a mismatch is a triage signal, not proof
        # either side is wrong.
        numofsubdevice = self._multidevice.get("x.com.samsung.da.numofsubdevice")
        if numofsubdevice is not None:
            try:
                reported = int(numofsubdevice)
            except (TypeError, ValueError):
                reported = None
            subdevice_count = len(materialized) + 1  # +1 for the master itself
            if reported is not None and reported != subdevice_count:
                self._log.debug(
                    "/multidevice/vs/0 reports numofsubdevice=%r but %d "
                    "subdevice(s) materialized (including the master)",
                    numofsubdevice,
                    subdevice_count,
                )
        if device_type_name is not None:
            self._log.debug("device type: %s (modelNum=%r)", device_type_name, model_num)
        else:
            # modelNum alone doesn't identify every type, and device_types
            # is often empty even on hardware we don't map yet -- log all
            # three so a user can paste this into an issue. An entry typed
            # before was given a read that named nothing, not a new appliance
            # (DONGLE_0260, #882), so that is only worth a debug line.
            known_type = self._entry.data.get(CONF_DEVICE_TYPE)
            (self._log.debug if known_type else self._log.warning)(
                "unknown device type modelNum=%r description=%r device_types=%r; "
                "using common caps%s",
                model_num,
                description,
                self._identity.device_types if self._identity else (),
                f" (set up as {known_type})" if known_type else "",
            )
        self.device_type_name = device_type_name
        self.bound = bound
        self._unbound_hrefs = unbound
        self._refresh_learnable_hrefs()
        self._judge_registration(resources)
        if not from_snapshot:
            self._seen_fields = {}
            self._see(resources)

        polled_serial = resolve_serial(
            info.get("x.com.samsung.da.serialNum"), self._entry.data[CONF_HOST]
        )
        key, serial = self._resolve_identity(polled_serial, from_snapshot=from_snapshot)
        self.device_key = key

        ident = self._identity
        # Only a poll this entry adopted contributes a MAC, the gate `proven`
        # gets below and for the same reason: following the lease of an
        # appliance `_resolve_identity` refused to re-key onto would be
        # following the wrong device. A snapshot replay is this entry's own
        # last reading, so it does contribute -- which is how an entry
        # already broken by a moved lease learns its MAC while the appliance
        # is unreachable (issue #295).
        adopted = from_snapshot or (ocf_device_key(ident) or polled_serial) == key
        mac = resolve_mac(resources) if adopted else None

        model = resolve_model(model_num, ident)
        name = device_display_name(device_type_name, model)
        mfr = (ident.manufacturer if ident else "") or "Samsung"

        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, key)},
            connections=_mac_connections(mac or self._entry.data.get(CONF_MAC)),
            name=name,
            manufacturer=mfr,
            model=model,
        )
        if adopted:
            # Only what the device reported: a key left out keeps the
            # registry's value, where None would clear it. The polled serial,
            # not `serial`, which can be the host fallback.
            if serial_number := display_serial(info.get("x.com.samsung.da.serialNum")):
                device_info_set(self.device_info, "serial_number", serial_number)
            if firmware := resolve_firmware(ident, resources):
                device_info_set(self.device_info, "sw_version", firmware)
        # A snapshot replay passes None: it never reached the device, so
        # writing a key here would freeze a pre-v4 entry's legacy key in as
        # if a poll had confirmed it, and the real UUID would later look
        # like an identity to defend against rather than one to adopt.
        #
        # The proven `di` gets the same None for the same reason, and one
        # more: only when this entry actually *is* the device that answered.
        # `_resolve_identity` returns the registered key unchanged when an
        # uncorroborated appliance answers at this address ("keeping the
        # registered identity"), and it withholds that appliance's serial
        # for exactly this reason -- recording its `di` instead would hand
        # the intruder the very field issue #435's credential binding is
        # meant to catch it with. When a poll does report a usable `di`
        # that is the whole of `_resolve_identity`'s answer, so key equality
        # is precisely "this entry adopted what just answered".
        proven = None if from_snapshot else proven_ocf_device_id(ident)
        self._persist_identity(
            None if from_snapshot else key,
            serial,
            model,
            mfr,
            device_type_name,
            proven if proven == key else None,
            mac,
        )
        if not from_snapshot:
            # A coverage gap is a claim about what the device reports, so only
            # a live poll gets to make it. Replaying a snapshot would restate
            # last run's conclusion while pointing the user at a diagnostics
            # download that is empty until the appliance answers, and any
            # drift in the device name between the two would churn the issue.
            self._update_coverage_gap_issue(device_type_name is None, unbound, name)

        self._hot_hrefs = sorted(hot)
        self._warm_hrefs = sorted(warm)
        self._cold_hrefs = sorted(cold)
        family = registry_for(device_type_name)
        self._subscribe_tiers = family.subscribe_tiers
        self._read_per_href_lock = family.read_per_href_lock
        if family.write_settle_s is not None:
            self._write_settle_s = family.write_settle_s

        self._discovered = True
        self._log.info(
            "discovered %d entities (key=%s) hot=%s warm=%s subdevices=%s",
            len(bound),
            key,
            self._hot_hrefs,
            self._warm_hrefs,
            [su.key for su in self.subdevices],
        )

    def _update_coverage_gap_issue(
        self,
        unknown_type: bool,
        unbound_hrefs: list[str],
        device_name: str,
    ) -> None:
        """Raise or clear a Repairs issue when capability coverage is
        incomplete -- unrecognized device type or unbound resources.
        Diagnostics (diagnostics.py) is what a user downloads to help; this
        just tells them there's something to send.
        """
        issue_id = f"device_gap_{self._entry.entry_id}"
        if unknown_type or unbound_hrefs:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="device_gap",
                translation_placeholders={"device_name": device_name},
                learn_more_url=DEVICE_SUPPORT_ISSUE_URL,
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def _attempt_observe_mode(self) -> None:
        """Called once, right after first discovery, after a reconnect
        downgrades from observe, and periodically while polling. Two
        phases: subscribing holds `_session_lock` (each send is fire-and-
        forget, not a network round trip); the grace wait that follows
        does not, so a concurrent command write isn't blocked for the
        whole ~15s wait (issue #294) -- only the brief subscribe burst.

        The wait can outlast a reconnect elsewhere (the poll path's own
        recovery, or a command retry), which would otherwise let a stale
        success commit observe mode against a session that's already been
        replaced -- claiming "Push" with nothing left to notice it's dead.
        `self._session is sess` re-checked under the lock right before
        committing closes that: `sess` keeps the old object alive, so
        identity can't be recycled onto a new one.
        """
        # An empty scope means no OBSERVE at all (the AV boards).
        hrefs = [
            *(self._hot_hrefs if "hot" in self._subscribe_tiers else ()),
            *(self._warm_hrefs if "warm" in self._subscribe_tiers else ()),
        ]
        if not hrefs:
            return
        sess = self._session
        if sess is not None and not sess.supports_observe:
            # A request/response transport has no OBSERVE to attempt, and
            # `supports_observe` is how it says so. Without this the burst
            # below still runs every cycle and each href logs a warning for
            # a capability the transport never claimed -- on the 8888 bridge
            # that was four warnings every ten minutes, forever.
            self._observe.abandon_observe_attempt()
            return
        self._last_observe_attempt_ts = time.monotonic()
        async with self._session_lock:
            if self._session is None:
                # _poll_once already connects on a real poll; only fires if
                # the session was closed out from under us concurrently.
                try:
                    await self.hass.async_add_executor_job(self._connect_session)
                except Exception as e:
                    # Not a poll failure -- the poll that reached this line
                    # already succeeded, and observe mode is only an
                    # optimization on top of it. Give up on push this cycle
                    # the same way the two branches below do, rather than
                    # letting this escape _async_update_data uncaught: none
                    # of this integration's reconnect bookkeeping would run,
                    # and the base coordinator logs an ERROR traceback in
                    # place of the deliberately quiet "poll failed,
                    # reconnecting" voice used everywhere else in this file.
                    #
                    # Not counted by _reconnect_is_frequent() (that window
                    # records reconnects the poll path itself performed --
                    # feeding it a secondary path's failure would push the
                    # next routine poll reconnect over the warn threshold),
                    # and nothing to _close_session(): _connect_session only
                    # publishes self._session once connect() and
                    # start_reader() have both already succeeded, so it's
                    # still None here. No _resubscribe_due either -- that
                    # flag means "a live session nothing has tried yet",
                    # and setting it would re-enter this doomed handshake
                    # every cycle; _last_observe_attempt_ts (stamped above)
                    # already paces the retry to _RECOVERY_RETRY_S.
                    self._log.info(
                        "observe-mode reconnect failed (%s), staying on polling: %s",
                        type(e).__name__,
                        e,
                    )
                    self._observe.abandon_observe_attempt()
                    return
            sess = self._session
            if sess is None:
                return
            if not sess.supports_observe:
                # Known only once connected: a negotiated fragment length.
                self._observe.abandon_observe_attempt()
                return
            subscribed = await self.hass.async_add_executor_job(
                self._observe.subscribe_hrefs, sess, hrefs
            )
        if not subscribed:
            self._observe.abandon_observe_attempt()
            return
        reached = await self.hass.async_add_executor_job(
            self._observe.await_observe_notifies, subscribed, self._OBSERVE_GRACE_PERIOD_S
        )
        async with self._session_lock:
            stale_session = self._session is not sess
            if not reached or stale_session:
                self._observe.abandon_observe_attempt()
                if stale_session:
                    # A reconnect elsewhere replaced the session while this
                    # attempt waited -- that session has never been tried,
                    # so retry it next cycle instead of leaving it
                    # unsubscribed for up to _RECOVERY_RETRY_S, which
                    # _last_observe_attempt_ts (already stamped above, for
                    # the now-abandoned session) would otherwise throttle
                    # for (issue #294).
                    self._resubscribe_due = True
                return
            self._observe.enter_observe_mode(sess, subscribed)

    async def _maybe_retry_observe_mode(self) -> None:
        """While in poll-only mode, periodically re-attempt observe mode
        so a device that gains internet access recovers push automatically.

        Gated on the more recent of the two timestamps, not just
        `last_mode_change_ts`: `_set_mode` only stamps that on an actual
        transition, so a device that never successfully enters observe
        mode would otherwise leave this throttle open forever after the
        first `_RECOVERY_RETRY_S` window -- re-attempting (and paying the
        subscribe-burst lock) on every single poll cycle instead of every
        `_RECOVERY_RETRY_S`.
        """
        last_attempt = max(self._observe.last_mode_change_ts, self._last_observe_attempt_ts)
        if time.monotonic() - last_attempt < _RECOVERY_RETRY_S:
            return
        await self._attempt_observe_mode()

    def _defer_reconnect_for(self, e: Exception) -> bool:
        """True if this poll failure should NOT trigger a reconnect this
        cycle.

        A `TimeoutError` that reaches here means the session still answered
        `_poll_once`'s liveness probe, so the transfer was slow rather than
        the session dead. Defer until `_POLL_TIMEOUT_LIMIT` consecutive
        timeouts pile up. Any other exception reconnects immediately.

        A recent OBSERVE notify no longer defers anything or resets the
        count (issue #507): a range kept pushing notifies on a session that
        had stopped answering requests, which stretched the outage instead
        of ending it. Only a sweep that gets through resets the count.

        That includes `SessionClosedError`, which is the point: before
        smartthings-local 0.1.6, a reader thread that had actually died was
        indistinguishable from a slow transfer -- both surfaced here only as
        a `TimeoutError`, so this tolerance was the only thing standing
        between a truly dead session and a reconnect, worst case about
        `_POLL_TIMEOUT_LIMIT` poll cycles (~2 minutes at the default 30s
        interval). 0.1.6 confirms reader death directly and raises a
        ConnectionError subclass for it instead, which isn't a TimeoutError
        and so skips this tolerance entirely -- a genuinely dead session now
        reconnects on the very first occurrence. Intended (see this repo's
        README, "Known device behavior"), not a regression, but a real
        change in observed reconnect timing for that one failure mode.

        Never defers before first discovery (issue #254): deferring returns
        an empty dict, which the base coordinator treats as a successful
        first refresh -- and since platforms enumerate `bound` once, the
        entry would load with zero entities and stay that way.
        """
        if not self._discovered:
            return False
        if not isinstance(e, TimeoutError):
            return False
        # A flat board's reads never raise one (iter_resources swallows them,
        # the liveness GET fails as RuntimeError), so a TimeoutError here is
        # its handshake: the board is off. Deferring would carry its last
        # state on as live every other cycle (see _device_unreachable). An
        # MFL per-href board is an appliance, whose state is carried anyway.
        if self._av_flat:
            return False
        self._consecutive_poll_timeouts += 1
        return self._consecutive_poll_timeouts < self._POLL_TIMEOUT_LIMIT

    def _reconnect_is_frequent(self) -> bool:
        """True once this cycle's reconnect is the Nth within the trailing
        warn window -- see _RECONNECT_WARN_WINDOW_S/_RECONNECT_WARN_THRESHOLD."""
        now = time.monotonic()
        self._reconnect_times = [
            t for t in self._reconnect_times if now - t < self._RECONNECT_WARN_WINDOW_S
        ]
        self._reconnect_times.append(now)
        return len(self._reconnect_times) >= self._RECONNECT_WARN_THRESHOLD

    def _mark_device_answered(self) -> None:
        """Clear the bookkeeping a poll getting through invalidates."""
        self.last_response = dt_util.utcnow()
        self._persist_moved_port()
        self._persist_read_mode()
        self.av.store_host_mac()
        self._consecutive_poll_timeouts = 0
        self._answered_lookup = False
        self._stopped_carrying = False
        self._refusals.reset()
        self._withdraw_issue(f"{STUCK_ISSUE}_{self._entry.entry_id}")
        if self._last_state_discard is None and not self._av_flat:
            # Only the most recent close may be restored. Once the appliance
            # answers live, a state saved at an earlier close is stale: if HA
            # then stopped without async_close (a crash or power loss) while
            # the appliance was dark, the next start would bring it back.
            self._last_state_discard = self.hass.async_create_task(
                self._last_state_store.async_remove(), "localthings discard last state"
            )
        if self._failed_cycles:
            self._log.info("device answered again after %d failed cycles", self._failed_cycles)
            self._failed_cycles = 0
            self.update_interval = timedelta(seconds=SUMMARY_INTERVAL_S)
        self.av.coming_on.pace_polls()

    def _device_unreachable(self, what: str, e: Exception) -> dict[str, Any]:
        """End a cycle that got no data, either degraded or as a failure.

        Reported once per outage rather than once per cycle: an appliance
        that is switched off fails identically every 30s for as long as it
        stays off (issue #269), and this integration is built to sit through
        exactly that (issue #295). Home Assistant logs the transition into
        and out of a failed update on its own.

        Raises `UpdateFailed` unless there are bound entities and cached
        state to carry the last-known values on -- same precondition as
        `_defer_reconnect_for` (issue #254).
        """
        self._failed_cycles += 1
        self._power_scale.interrupt()
        self._note_refusal(e)
        self._pace_dark_polls(e)
        if self._failed_cycles == 1:
            self._log.info("%s: %s", what, e)
        else:
            self._log.debug("%s (%d cycles): %s", what, self._failed_cycles, e)
        # Without this, a fully unreachable device left the connection-mode
        # sensor stuck on "Push" forever -- only a successful poll ever
        # downgraded it (issue #287). No just_downgraded_from_observe here:
        # there's no live session this cycle to resubscribe on.
        if self._observe.mode == MODE_OBSERVE:
            self._observe.downgrade_to_poll()
        # A TV reads as off from here (av.reads_as_off), but the base class
        # doesn't notify listeners of a failure after a failure, as on an
        # offline load whose entities registered before this first one.
        if self._failed_cycles == 1 and self._av_flat:
            self.hass.loop.call_soon(self.async_update_listeners)
        carried = self._discovered or self._carrying_off_state or self.awake_only
        if carried and self._cache.snapshot():
            # A device going quiet (a timeout, a refused or closed session,
            # standby) is routine; only an unexpected error gets its trace.
            if not isinstance(e, _ROUTINE_UNREACHABLE):
                self._log.debug("Full error:", exc_info=e)
            # A flat board that stops answering is switched off or gone: its
            # last state isn't carried on as an appliance's is. A TV switched
            # off is still not a failed update: its entities read unavailable
            # through av.unreachable(), and no error is logged.
            if (not self._av_flat and self._carries_last_values()) or (
                self.last_update_success and (self.is_tv() or self._waking_monitor())
            ):
                return flatten(self.bound, self.entity_resources())
        raise UpdateFailed(f"{what}: {e}") from e

    def _carries_last_values(self) -> bool:
        """Whether this cycle may stand the appliance's last values in for
        live ones.

        An appliance that stops answering is normally switched off, and off
        is what its last values read, so they carry on until it answers --
        the same state a restart restores (async_restore_off_state). One
        that still advertises its secure port is not off, though, so past
        `_AWAKE_CARRY_CYCLES` its entities go unavailable rather than keep
        reporting state nothing can confirm: a dryer whose DTLS port wedged
        after a router reboot ran a full load while its entities read idle
        (issue #1298). A later unanswered lookup doesn't bring them back.
        """
        if self._answered_lookup and self._failed_cycles > self._AWAKE_CARRY_CYCLES:
            self._stopped_carrying = True
        return not self._stopped_carrying

    def _pace_dark_polls(self, e: Exception) -> None:
        """Poll a dark TV whose announcements reach HA less often. A refused
        session (a fatal alert) is a TV that answers, so it is not dark."""
        refused = isinstance(e, SessionError) and not isinstance(e, SessionClosedError)
        seconds = SUMMARY_INTERVAL_S
        if self.is_tv() and self._announces and not refused:
            doublings = min(self._failed_cycles - 1, 8)
            seconds = min(SUMMARY_INTERVAL_S * 2**doublings, self._DARK_POLL_MAX_S)
        self.update_interval = timedelta(seconds=seconds)

    # ------------------------------------------------------------------
    # DataUpdateCoordinator hook
    # ------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _poll_lock(self):
        """The session lock, held by the poll; `_polling` is true meanwhile."""
        async with self._session_lock:
            self._polling = True
            try:
                yield
            finally:
                self._polling = False

    def is_known_off(self) -> bool:
        """The awake href read off, no handshake completed, or two cycles
        failed; one failed cycle of a board that answers is not enough."""
        return (
            self._standby_cycle
            or (self._session is None and self._handshake_failed)
            or self._failed_cycles >= 2
        )

    def note_key(self) -> None:
        """A key or volume step is going out: sub-polls hold off for _KEY_QUIET_S."""
        self._keys_quiet_until = time.monotonic() + self._KEY_QUIET_S

    def _keys_quiet(self) -> bool:
        return time.monotonic() < self._keys_quiet_until

    async def async_wait_for_poll(self) -> None:
        """Return once the poll holding the session lock, if one is, is done."""
        if self._polling:
            async with self._session_lock:
                pass

    async def _async_read_standby_light(self) -> tuple[Transport, frozenset[str]] | None:
        session = self._session
        if self._closed or session is None:
            return None

        href = tv.HREF_AMBIENT_LIGHT

        def read():
            session.pace()
            return session.read(href.strip("/").split("/"), timeout=self._FLAT_TIMEOUT_S)

        read_since = time.monotonic()
        try:
            code, rep = await self.hass.async_add_executor_job(read)
        except (TimeoutError, DecodeError) as e:
            if _fragment_lost(session) and self._session is session:
                await self.hass.async_add_executor_job(self._close_session)
            self._log.debug("standby ambient light read failed: %s", e)
            return None
        if self._closed or self._session is not session:
            return None
        if code != 0x45 or not isinstance(rep, dict):
            self._log.debug("standby ambient light: no valid reading (CoAP %#04x)", code)
            return None
        readings = tv.ambient_light_readings(rep)
        accepted: set[str] = set()
        self._observe.apply(
            href,
            readings,
            source="standby",
            read_since=read_since,
            accepted_fields=accepted,
        )
        # An omitted level can clear the cache, and Observe can supersede
        # either field independently. Only accepted readings are fresh.
        fields = frozenset(accepted.intersection(readings))
        if tv.AMBIENT_LUX_FIELD in fields:
            self._log.debug("standby illuminance: %s lx", readings[tv.AMBIENT_LUX_FIELD])
        if tv.AMBIENT_LEVEL_FIELD in fields:
            self._log.debug("standby ambient light level: %s", readings[tv.AMBIENT_LEVEL_FIELD])
        return (session, fields) if fields else None

    @callback
    def _clear_standby_light(self, *, notify: bool = True) -> None:
        had_reading = self._standby_light is not None
        self._standby_light = None
        if self._cancel_standby_light_expiry is not None:
            self._cancel_standby_light_expiry()
            self._cancel_standby_light_expiry = None
        if notify and had_reading and not self._closed and not self.last_update_success:
            self.hass.loop.call_soon(self.async_update_listeners)

    @callback
    def _expire_standby_light(self, _now: datetime) -> None:
        self._standby_light = None
        self._cancel_standby_light_expiry = None
        self.async_update_listeners()

    def _finish_standby(
        self, error: BoardInStandby, reading: tuple[Transport, frozenset[str]] | None
    ) -> dict[str, Any]:
        self._standby_cycle = True
        had_reading = self._standby_light is not None
        self._clear_standby_light(notify=False)
        try:
            return self._device_unreachable("device in standby", error)
        finally:
            if reading is not None and not self._closed:
                session, fields = reading
                assert self.update_interval is not None
                # Allow the next scheduled poll its power and light reads.
                lifetime = self.update_interval.total_seconds() + 3 * self._FLAT_TIMEOUT_S
                self._standby_light = (session, fields, time.monotonic() + lifetime)
                self._cancel_standby_light_expiry = async_call_later(
                    self.hass, lifetime, self._expire_standby_light
                )
            if (reading is not None or had_reading) and not self.last_update_success:
                self.hass.loop.call_soon(self._publish_data)

    async def _async_update_data(self) -> dict[str, Any]:
        # Stop any in-flight sub-poll before taking the session lock.
        if self._subpoll_task is not None:
            self._subpoll_task.cancel()
            self._subpoll_task = None
        self._note_other_hosts()

        async with self._poll_lock():
            read_standby_light = self._can_poll_standby_light()
            standby_reading: tuple[Transport, frozenset[str]] | None = None

            async def poll() -> dict[str, dict]:
                nonlocal read_standby_light, standby_reading
                try:
                    return await self.hass.async_add_executor_job(self._poll_once)
                except (BoardInStandby, _TvPowerSilent) as e:
                    if read_standby_light:
                        read_standby_light = False
                        standby_reading = await self._async_read_standby_light()
                        if standby_reading is not None and isinstance(e, _TvPowerSilent):
                            raise BoardInStandby("power read silent; ambient light answered") from e
                    raise

            # Before the read: a push after this is newer than what the
            # sweep returns for that href (issue #1091).
            read_since = time.monotonic()
            # _standby_cycle keeps the last cycle's outcome until this one ends:
            # a key sent during the poll is judged by it (av._known_off).
            try:
                resources = await poll()
                self._clear_standby_light()
                self._standby_cycle = False
                self._mark_device_answered()
                # Not in a cycle ending a failed update: a push would publish
                # before it ends, while availability still reads failed.
                if self.last_update_success and self._family_pushed_hrefs():
                    await self.hass.async_add_executor_job(self._hold_pushed_hrefs)
            except AuthRejected as e:
                self._clear_standby_light()
                self._standby_cycle = False
                await self.hass.async_add_executor_job(self._close_session)
                raise ConfigEntryAuthFailed(str(e)) from e
            except BoardInStandby as e:
                return self._finish_standby(e, standby_reading)
            except Exception as e:
                self._clear_standby_light()
                self._standby_cycle = False
                if self._closed:
                    # async_close closed the session under this read: nothing
                    # to reconnect, and no device failure to report.
                    await self.hass.async_add_executor_job(self._close_session)
                    return flatten(self.bound, self.entity_resources())
                if self._defer_reconnect_for(e):
                    self._log.debug(
                        "poll failed (%s), not yet treated as session "
                        "death; skipping this cycle: %s",
                        type(e).__name__,
                        e,
                    )
                    self._note_refusal(e)
                    if self._stopped_carrying:
                        # The last values were dropped; don't show them as live.
                        raise UpdateFailed(f"poll failed: {e}") from e
                    return flatten(self.bound, self.entity_resources())
                self._consecutive_poll_timeouts = 0
                if self._handshake_failed:
                    # The handshake never completed, so there is no session
                    # to close and no association for the device to clean
                    # up: reconnecting would just repeat the same doomed
                    # handshake five seconds later. That doubled what a
                    # switched-off appliance costs -- two handshake timeouts
                    # per cycle, and the same wait again on every setup
                    # attempt while it stays dark (issue #269).
                    return self._device_unreachable("device unreachable", e)
                if self._failed_cycles or self._reported_off():
                    # Already reported dark, so the retry below can only
                    # repeat the failure. The 8888 transport needs this
                    # guard: its connect() never touches the network, so
                    # `_handshake_failed` never fires and a switched-off
                    # washer warned and polled twice every cycle (issue #269).
                    # A board whose awake href last read off has gone from
                    # standby to dark the same way.
                    await self.hass.async_add_executor_job(self._close_session)
                    return self._device_unreachable("device unreachable", e)
                # A lone reconnect is routine (README's "Known device
                # behavior"); only warn once they pile up. Pause first so
                # the device can clean up its DTLS state before we knock
                # again.
                if self._reconnect_is_frequent():
                    self._log.warning("poll failed, reconnecting: %s", e)
                else:
                    self._log.info("poll failed, reconnecting: %s", e)
                await self.hass.async_add_executor_job(self._close_session)
                await asyncio.sleep(self._RECONNECT_PAUSE_S)
                read_since = time.monotonic()
                try:
                    resources = await poll()
                except BoardInStandby as e2:
                    return self._finish_standby(e2, standby_reading)
                except Exception as e2:
                    return self._device_unreachable("poll failed after reconnect", e2)
                else:
                    self._mark_device_answered()
                    # A fresh session has zero OBSERVE registrations; if we
                    # were in observe mode that state is now stale. Tear it
                    # down and resubscribe immediately below instead of
                    # waiting for the poll-mode retry timer, which exists to
                    # throttle devices that never had observe working at all
                    # -- a reconnect just proved this session is healthy.
                    if self._observe.mode == MODE_OBSERVE:
                        self._log.debug(
                            "reconnect while in observe mode; downgrading to "
                            "poll and resubscribing on the new session"
                        )
                        self._observe.downgrade_to_poll()
                        self._resubscribe_due = True
                    if self.last_update_success and self._family_pushed_hrefs():
                        await self.hass.async_add_executor_job(self._hold_pushed_hrefs)

        if not self._flat:
            await self._async_poll_subdevice_seeds(resources)
        if isinstance(resources, _Polled) and self._identity_due:
            await self._async_refresh_identity()
        if isinstance(resources, _Polled) and not self._discovered:
            resources = await self._async_discovery_read(resources)
        if isinstance(resources, _AwakeOnly):
            for href, rep in resources.items():
                self._observe.apply(href, rep, source="poll", read_since=read_since)
            return flatten(self.bound, self.entity_resources())
        if isinstance(resources, _Polled):
            hrefs, resources = resources.deferred, dict(resources)
            limits = {"timeout": self._FLAT_TIMEOUT_S, "budget": self._FLAT_BUDGET_S}
            resources.update(await self._async_read_per_href(hrefs, limits, apply=False))

        if not self._discovered:
            # One-time (issue #177): find sibling subdevices before the
            # first discovery pass, folding their seed resources into this
            # cycle's snapshot so discovery sees every subdevice on the
            # first poll rather than waiting a cycle.
            async with self._session_lock:
                try:
                    resources = await self.hass.async_add_executor_job(
                        self._enumerate_subdevices_blocking, resources
                    )
                except Exception as e:
                    # _connect_session() inside here only runs at all if the
                    # session the poll above just used got closed out from
                    # under us within this same cycle -- rare, but not
                    # impossible, and unguarded before this. Losing the
                    # subdevice probe isn't losing first discovery: `resources`
                    # keeps the value _poll_once already returned, so
                    # discovery below still runs on the master's own data,
                    # same posture _poll_subdevice_seed takes for one sibling
                    # going quiet.
                    #
                    # Enumeration isn't retried this run. A sibling the last
                    # snapshot knew is read again by _recover_dormant; one it
                    # didn't is missing until a reload probes again, so this
                    # is a warning rather than a debug line.
                    self._log.warning(
                        "subdevice enumeration failed on first discovery; a "
                        "sibling subdevice not in the last snapshot will be "
                        "missing until this config entry is reloaded: %s",
                        e,
                    )
                # Folded in before _run_discovery so a probe href is bound
                # on the first cycle like any batch href -- and so it is
                # registered as covered rather than surfacing as a coverage
                # gap the moment it appears in `resources`.
                try:
                    # Candidates as well as MAIN, and before _run_discovery:
                    # discovery is what binds an href to an entity and it runs
                    # exactly once, so a sibling's file probed after it would
                    # be cached forever and never surface as the per-head
                    # runtime issue #329 is about. apply=False keeps a
                    # rejected candidate's reps out of the eviction-free
                    # cache; the apply loop below re-adds the live ones from
                    # `resources` after _live_subdevice_resources filters it.
                    enabled = [s for s in self.subdevices if s.key not in self.disabled_keys]
                    resources.update(
                        await self.hass.async_add_executor_job(
                            self._probe_blocking, [MAIN, *enabled], False
                        )
                    )
                except Exception as e:
                    self._log.debug("probe failed on first discovery: %s", e)
                if WRITE_ONLY_PROBES:
                    await self._async_probe_write_only(resources)

        source = "sweep" if self._discovered else "poll"
        first_cycle = not self._discovered
        came_up_on_snapshot = first_cycle and self.rehydrated
        if not first_cycle and PROBE_HREFS:
            # Counter rather than a timer: a probe is only meaningful on a
            # cycle that already reached the device, and this rides one that
            # just did.
            self._probe_cycles += 1
            if self._probe_cycles >= self._PROBE_EVERY_N_CYCLES:
                self._probe_cycles = 0
                async with self._session_lock:
                    try:
                        await self.hass.async_add_executor_job(
                            self._probe_blocking, [MAIN, *self.subdevices]
                        )
                    except Exception as e:
                        self._log.debug("probe cycle failed: %s", e)
        if first_cycle:
            # Discovery runs before the apply loop so a rejected candidate's
            # resources never reach the state cache (issue #177) --
            # StateCache has no eviction, so the only way to keep them out
            # is to not put them in. Safe to reorder: _run_discovery reads
            # the passed dict, never the cache.
            # A snapshot replay narrowed self.subdevices to the materialized
            # ones; if enumeration then failed, keep the disabled ones anyway.
            candidates = [
                *self.subdevices,
                *(s for s in self.disabled_subdevices if s not in self.subdevices),
            ]
            # What the platforms registered from the snapshot, if this load
            # came up on one; empty on a cold start.
            registered = list(self.bound) if self.rehydrated else []
            if await self._adopt_live_discovery(
                resources, candidates, registered, self.device_type_name
            ):
                # The reload closes this session; subscribing on it would
                # only fail every href with "no session".
                return flatten(self.bound, self.entity_resources())
            resources = self._live_subdevice_resources(resources)
        sweep_mismatch = False
        if self._observe.mode == MODE_OBSERVE:
            # A mismatch never tears down a still-live OBSERVE session (see
            # log_sweep_discrepancies) -- the sweep below re-applies
            # authoritative state regardless. It only triggers extra
            # hot/warm subpolls this cycle so a channel gone silent without
            # a reconnect still gets fresher-than-30s data.
            sweep_mismatch = self._observe.log_sweep_discrepancies(resources, read_since)
        for href, rep in resources.items():
            self._observe.apply(href, rep, source=source, read_since=read_since)
        if first_cycle:
            # What was carried for an appliance that was off ends here. Older
            # releases saved a refused write's value with it, on an href the
            # appliance doesn't have, and no read would replace that (#1268).
            self._drop_cached("restored")

        if not first_cycle:
            await self._recover_dormant()
            await self._regrow()
            self._track_unconfirmed(resources)
            self._maybe_renew_ai_energy()
        if came_up_on_snapshot:
            # Setup cleaned the registry against the snapshot; entities this
            # discovery added in place need the same pass against live data,
            # or a replaces_siblings winner would run beside the row it
            # replaces.
            async_notify_removed(
                self.hass, self._entry, async_reconcile_entities(self.hass, self._entry, self)
            )
        if first_cycle:
            # The apply loop above has just fed this poll's /course/vs/0 to
            # the cloud-program store, so the gap is knowable now. Explicit
            # rather than left to _persist_cloud_courses: a device whose
            # programs are all already named learns nothing on this cycle and
            # would otherwise never get its stale Repair cleared.
            self._refresh_cloud_course_issue()

        if first_cycle or self._resubscribe_due:
            self._resubscribe_due = False
            await self._attempt_observe_mode()
        elif self._observe.mode == MODE_POLL:
            await self._maybe_retry_observe_mode()

        # Background task, not async_create_task: self-limiting (cancelled
        # and recreated every cycle, see above) and owned entirely by the
        # coordinator, so it shouldn't be tied into HA's startup/shutdown
        # sequencing -- a subpoll in flight (up to ~27s) would delay both
        # (issue #207).
        if self._hot_hrefs or self._warm_hrefs:
            self._subpoll_task = self.hass.async_create_background_task(
                self._run_subpolls(force=sweep_mismatch), name="localthings_subpoll"
            )

        return flatten(self.bound, self.entity_resources())

    # A failed renewal is retried on a later poll, but not on every one.
    _AI_ENERGY_RETRY_S = 600.0

    def _maybe_renew_ai_energy(self) -> None:
        """Renew a washer's AI Energy Mode event before it lapses (#946).

        Runs after the poll, as a background task, because the write takes the
        session lock and asks for a refresh of its own."""
        for bound in self.bound:
            if bound.desc.key != "ai_energy_mode":
                continue
            key = bound.subdevice.key
            last = self._ai_energy_renewed_at.get(key, -math.inf)
            if time.monotonic() - last < self._AI_ENERGY_RETRY_S:
                continue
            resources = self.canonical_resources(bound.subdevice)
            if not ai_energy_renewal_due(resources, dt_util.utcnow()):
                continue
            self._ai_energy_renewed_at[key] = time.monotonic()
            self._entry.async_create_background_task(
                self.hass, self._renew_ai_energy(bound), "localthings AI Energy Mode renewal"
            )

    async def _renew_ai_energy(self, bound: BoundEntity) -> None:
        try:
            await self.async_send_command(bound, "On")
        except Exception as err:
            self._log.warning("renewing AI Energy Mode failed: %s", err)

    # ------------------------------------------------------------------
    # Command dispatch (called by entity platforms in Task 5)
    # ------------------------------------------------------------------

    def mode_writes(self, href: str, groups: Iterable[str]) -> int:
        """How many `<group>_` tokens any entity has written to `href`, so one
        following up on its own command can tell that a newer one went out."""
        return sum(self._mode_writes[href, group] for group in groups)

    async def async_send_command(
        self,
        bound_entity: BoundEntity,
        payload: Any,
        *,
        optimistic_body: dict | None = None,
        prepare_payload: Callable[[], Any | None] | None = None,
        refresh: bool = True,
    ) -> bool:
        """Write a value to the device. Retries once on a dead session
        (issue #294); raises HomeAssistantError if that retry fails too.
        Returns whether a write was sent (or a cook parameter held).

        refresh=False leaves the confirming refresh to the caller, for one
        that serializes its commands and shouldn't hold its lock for a poll.

        optimistic_body overrides the cache update when the command payload
        differs from readable state; it is never sent to the device.
        prepare_payload recalculates the payload once the session is ready,
        for a command relative to fast-moving state (a seek), or returns None
        if it no longer applies. It must resolve to the same path.

        optimistic_body overrides the cache update when the command payload
        differs from readable state; it is never sent to the device.

        A description-level validate_fn rejects
        a write with a user-facing message ahead of write_fn's silent
        no-op. The remote-control check runs first, unconditionally, unless
        the user opted out via CONF_BYPASS_REMOTE_CONTROL (issue #54: some
        devices accept some writes even while reporting remote control off),
        the laundry firmware declares itself writable without Smart Control,
        or the write's own descriptor doesn't need it (needs_remote_control)."""
        desc = bound_entity.desc
        cook_param = getattr(desc, "cook_param", None)
        if cook_param == cook.PARAM_START:
            await self.async_start_cooking(bound_entity.subdevice)
            return True
        if cook_param is not None and self._holds_cook(bound_entity.subdevice):
            # Nothing reaches the appliance, so Remote Control is only
            # checked at the start.
            self._hold_cook(bound_entity.subdevice, desc, cook_param, payload)
            return True
        write_fn = getattr(desc, "write_fn", None)
        if write_fn is None:
            return False
        href = bound_entity.href
        # Through entity_rep(), not the bare cache: write_fn must see the
        # same rep exists_fn/rep_fn were handed, including the merged
        # cloud-program field (issue #342). Identical to the cache entry for
        # every href that field doesn't touch, and without copying the whole
        # tree to read one rep.
        rep = self.entity_rep(href or "")
        # The remote-control gate below keys off the raw on-the-wire href
        # and a raw snapshot (see _remote_control_enabled). write_fn/
        # validate_fn, by contrast, are written against canonical hrefs
        # (same convention as exists_fn/rep_fn -- see entity.py's
        # _resources), so they get this entity's own subdevice view instead
        # of the raw snapshot: without it, a composite device's write_fn
        # reading resources.get(some canonical href) (e.g.
        # airconditioner._temperature_step) would silently see the master's
        # resource instead of its own subdevice's.
        raw_resources = self._cache.snapshot()
        bypass_remote_control = self._entry.options.get(CONF_BYPASS_REMOTE_CONTROL, False)
        remote_control_off = (
            not bypass_remote_control
            and remote_control_required_for_write(raw_resources, href or "")
            and not self._remote_control_enabled(bound_entity.subdevice)
        )
        if remote_control_off and desc.needs_remote_control:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="remote_control_disabled",
            )
        resources = self.canonical_resources(bound_entity.subdevice)
        validate_fn = desc.validate_fn
        if validate_fn is not None:
            error = validate_fn(payload, rep, resources)
            if error:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key=error,
                )

        def _resolve(payload: Any) -> tuple[list[str], dict] | None:
            current_rep = self.entity_rep(href or "")
            current_resources = self.canonical_resources(bound_entity.subdevice)
            try:
                return write_fn(payload, current_rep, href, current_resources)
            except TypeError:
                return write_fn(payload, current_rep, href)

        result = _resolve(payload)
        if result is None:
            self._log.warning("write_fn rejected payload %r for %s", payload, href)
            return False
        path_segs, body = result
        canonical_path = list(path_segs)

        # The write's actual target, not necessarily bound_entity.href -- a
        # composite entity (the AC's ClimateDesc) drives writes to sibling
        # resources via path_segs (see airconditioner._climate_write).
        # Applying the optimistic value to bound_entity.href instead caused
        # the 20-60s lag in issues #17/#53: the wrong resource got the
        # optimistic merge while the one HA actually displays from never
        # did.
        #
        # path_segs are canonical (issue #177); translate through this
        # entity's own subdevice so a subdevice's actual href (e.g.
        # /mode/vs/1) is targeted instead -- identity transform for MAIN.
        write_href = bound_entity.subdevice.to_actual("/" + "/".join(path_segs))
        path_segs = [s for s in write_href.strip("/").split("/") if s]
        if getattr(desc, "merges_modes", False):
            self._mode_writes.update(
                (write_href, token.rpartition("_")[0]) for token in body.get(_MODES_FIELD) or ()
            )

        # Apply readable writes optimistically before starting the settle
        # guard -- guard and apply share the same gate (mark_write_pending),
        # so reversing the order would drop the very update it exists to
        # protect (issue #27). A write-only button has no readable field to
        # protect: merging its command body would manufacture state the
        # appliance can never confirm, so it skips both operations.
        #
        # settle_s must outlast the PUT plus the confirming refresh, not
        # DEFAULT_SETTLE_S's fixed few seconds: the refresh is a full
        # summary poll that can legitimately take tens of seconds (see
        # _poll_once), and some writes (issue #9's washer course/detergent/
        # softener selection) settle on-device well after that. A short
        # fixed window let a stale confirm poll land unprotected and revert
        # the optimistic value, read by users as the write "reverting, then
        # re-applying" itself a few seconds later. Releasing the guard early
        # (right after the first confirming refresh) was tried and reverted
        # for the same reason, plus races on overlapping writes to the same
        # href.
        #
        # write_fn bodies touching options/items now carry only the changed
        # token(s) (issue #54), not the whole array -- but apply()'s
        # field-level merge doesn't know that and would wipe every sibling
        # option/item for the settle window. Pre-merge here the way the
        # device does, so the optimistic cache entry stays complete; the
        # wire `body` stays minimal.
        write_only = getattr(desc, "write_only", False) or bool(
            desc.command_fn and desc.command_fn(payload)
        )
        settle_s = getattr(desc, "write_settle_s", None)
        if settle_s is None:
            settle_s = self._write_settle_s
        previous_settle = self._observe.settle_deadline(write_href)
        previous_confirm = self._observe.settle_confirm(write_href)
        armed_settle = 0.0
        # A prepared payload is only known once sent, so its cache update
        # waits for the acknowledgement, built from the body that went out.
        cache_after_ack = prepare_payload is not None or bool(
            desc.cache_after_ack_fn and desc.cache_after_ack_fn(payload)
        )
        cache_write = not write_only and not desc.skip_optimistic
        cache_before_send = cache_write and not cache_after_ack
        retry = not (desc.resend_unsafe_fn and desc.resend_unsafe_fn(payload))
        explicit_optimistic = optimistic_body

        def _optimistic(body: dict) -> dict:
            optimistic: dict
            if explicit_optimistic is not None:
                optimistic = explicit_optimistic
            else:
                optimistic_fn = getattr(desc, "optimistic_fn", None)
                optimistic = optimistic_fn(body) if optimistic_fn else body
            # From optimistic_body, or the merge drops what optimistic_fn added.
            new_options = optimistic.get("x.com.samsung.da.options")
            if isinstance(new_options, list):
                cached_options = (self._cache.get(write_href) or {}).get("x.com.samsung.da.options")
                optimistic = {
                    **optimistic,
                    "x.com.samsung.da.options": merge_options_field(cached_options, new_options),
                }
            new_modes = optimistic.get(_MODES_FIELD)
            if getattr(desc, "merges_modes", False) and isinstance(new_modes, list):
                cached_modes = (self._cache.get(write_href) or {}).get(_MODES_FIELD)
                optimistic = {
                    **optimistic,
                    _MODES_FIELD: merge_options_field(cached_modes, new_modes),
                }
            # Same fact for row lists (see airconditioner._climate_write's
            # vendor temperature write, soundbar.CHANNEL_LEVEL).
            for rows, key in _MERGED_ROWS:
                new_rows = optimistic.get(rows)
                if isinstance(new_rows, list):
                    cached_rows = (self._cache.get(write_href) or {}).get(rows)
                    optimistic = {
                        **optimistic,
                        rows: merge_items_field(cached_rows, new_rows, key),
                    }
            return optimistic

        prior = self._cache.get(write_href) or {}

        def _arm_settle() -> float:
            echoes = {"prior": prior, "written": body} if desc.settle_yields_to_change else {}
            confirmed_by = desc.settle_confirmed_by
            confirm = (lambda rep: confirmed_by(rep, body)) if confirmed_by else None
            return self._observe.mark_write_pending(
                write_href, settle_s=settle_s, confirm=confirm, **echoes
            )

        counted = cache_before_send and (
            self._cache.get(write_href) is None or self._write_value_only(write_href)
        )
        if counted:
            pending = self._write_only_values.get(write_href, 0)
            self._write_only_values[write_href] = pending + 1

        def _write_failed() -> None:
            self._observe.restore_write_pending(
                write_href, previous_settle, armed_settle, confirm=previous_confirm
            )
            if counted:
                self._forget_failed_write(write_href)

        if cache_before_send:
            self._observe.apply(write_href, _optimistic(body), source="optimistic")
            armed_settle = _arm_settle()

        def _rearm() -> None:
            nonlocal armed_settle
            # The window may have run out during the reconnect and let the old
            # value back in. Not over a newer write's value.
            if cache_before_send and self._observe.settle_deadline(write_href) in (
                None,
                armed_settle,
            ):
                self._observe.apply(write_href, _optimistic(body), source="optimistic")
            # The retry's own reconnect pause + second PUT can eat well
            # into the settle window armed above, leaving too little of it
            # for the confirming poll below and reviving the
            # revert-then-reapply symptom settle_s exists to prevent (issue
            # #9). Re-arm it fresh now that the write actually landed.
            if cache_before_send:
                armed_settle = _arm_settle()

        def _prepare_body() -> dict | None:
            nonlocal body
            assert prepare_payload is not None
            prepared = prepare_payload()
            result = _resolve(prepared) if prepared is not None else None
            if result is None:
                return None
            if result[0] != canonical_path:
                self._log.error(
                    "prepared %r for %s resolved to %s instead", prepared, write_href, result[0]
                )
                return None
            # What actually goes out, for the confirming read and the cache.
            body = result[1]
            return body

        def _preflight(session: Transport) -> None:
            # A cook may have started since the last poll. Check live state
            # under the write lock on every attempt, including reconnects.
            fresh = {}
            for canonical in desc.validation_hrefs:
                actual = bound_entity.subdevice.to_actual(canonical)
                try:
                    session.pace()
                    code, data = session.read(
                        _href_to_path_segs(actual), timeout=self._POST_TIMEOUT_S
                    )
                except Exception as err:
                    self._log.debug("Preflight read %s failed: %s", actual, err)
                    break
                if not _coap_accepted(code) or not isinstance(data, dict):
                    break
                fresh[canonical] = data
            if validate_fn is not None:
                error = validate_fn(payload, fresh.get(bound_entity.capability.href, {}), fresh)
                if error:
                    raise ServiceValidationError(translation_domain=DOMAIN, translation_key=error)

        canonical_href = "/" + "/".join(canonical_path)
        restated = desc.restate_fn(resources) if desc.restate_fn is not None else {}
        if desc.restate_fn is not None and restated:
            try:
                live = await self._async_read_restated(
                    bound_entity.subdevice, restated, {write_href: previous_settle}
                )
            except asyncio.CancelledError:
                if cache_before_send:
                    _write_failed()
                raise
            restated = desc.restate_fn({**resources, **live})
        attempts = self._with_restated(bound_entity.subdevice, canonical_href, body, restated)

        async def _send(path: list[str], payload: dict | list) -> bool:
            return await self._async_put(
                path,
                payload,
                write_href,
                on_retry=_rearm,
                retry=retry,
                prepare_body=_prepare_body if prepare_payload is not None else None,
                confirm_on_refusal=desc.confirm_on_refusal and not write_only,
                control_response=desc.control_response or not write_only,
                confirm_control_refusal=not (write_only or desc.control_response),
                preflight=_preflight if desc.validation_hrefs else None,
            )

        try:
            sent_as = len(attempts) - 1
            for index, (path, payload_out) in enumerate(attempts[:-1]):
                try:
                    sent = await _send(path, payload_out)
                    sent_as = index
                    break
                except HomeAssistantError as err:
                    if err.translation_key != "command_refused":
                        raise
                    self._log.debug("combined write to /%s refused; sending less", "/".join(path))
            else:
                # With nothing restated, `body` as it is now: a prepared one
                # replaces it once the session is up.
                sent = await _send(path_segs, body)
            if not sent:
                if cache_before_send:
                    _write_failed()
                return False
            # Only where the settings fit beside the option, or it has none on
            # its own resource: a board that refuses them there keeps its own.
            if desc.put_back_fn is not None and sent_as == 1 and isinstance(attempts[0][1], list):
                settings = {
                    **restated,
                    canonical_href: {**restated.get(canonical_href, {}), **body},
                }
                put_back = desc.put_back_fn(canonical_href, settings)
                await self._async_put_back(bound_entity.subdevice, put_back, settle_s)
                # Writes to another resource may have changed the option in
                # turn; what was asked for has the last word.
                if canonical_href not in dict(put_back) and not await self._took_effect(
                    path_segs, body
                ):
                    self._log.debug("%s changed again; writing it once more", write_href)
                    sent = await _send(path_segs, body)
            if (
                remote_control_off
                and not write_only
                and not await self._took_effect(path_segs, body)
            ):
                # Sent only because the descriptor waives Remote Control. Some
                # boards answer 2.04 and drop a write with it off
                # (docs/investigations/oven-cycle-start.md); others take it
                # but are still winding down (a drain) when read back. A
                # write-only resource (the clock) never reads back what it
                # took, so there is nothing to confirm.
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="command_not_confirmed",
                    translation_placeholders={"href": write_href},
                )
        except (HomeAssistantError, asyncio.CancelledError) as err:
            # Not known to have landed: let the next poll replace the
            # optimistic value instead of holding it for the settle window.
            if cache_before_send:
                _write_failed()
            if getattr(err, "translation_key", None) in _APPLIANCE_ANSWERED:
                await self.async_request_refresh()
            raise
        if cache_after_ack and cache_write:
            self._observe.apply(write_href, _optimistic(body), source="optimistic")
            armed_settle = _arm_settle()
        self._observe.write_acknowledged(write_href, armed_settle)
        follow_up_fn = getattr(desc, "follow_up_fn", None)
        if follow_up_fn is not None and not self._is_legacy_http():
            await self._async_follow_up_write(
                bound_entity, payload, write_href, follow_up_fn, settle_s
            )
        # A key press changes nothing a poll would read back promptly, and
        # awaiting one per key stalls a send_command burst behind it.
        if refresh and not isinstance(desc, RemoteDesc):
            await self.async_request_refresh()
        return True

    async def _async_read_restated(
        self,
        subdevice: Subdevice,
        hrefs: Iterable[str],
        armed_before: dict[str, float | None],
    ) -> dict[str, dict]:
        """Live reps of `hrefs`, since a setting the appliance just changed
        itself may not be cached yet and would be written back (#1317). One we
        wrote ourselves moments ago stays as cached: a read can still answer
        with the value before it. `armed_before` holds the settle deadlines
        from before the current write armed its own."""
        now = time.monotonic()
        wanted = {}
        for href in hrefs:
            actual = subdevice.to_actual(href)
            until = armed_before.get(actual, self._observe.settle_deadline(actual))
            if until is None or until <= now:
                wanted[href] = _href_to_path_segs(actual)

        def _read() -> dict[str, dict]:
            session = self._session
            live: dict[str, dict] = {}
            if session is None:
                return live
            for href, path in wanted.items():
                session.pace()
                code, rep = session.read(path, timeout=self._POST_TIMEOUT_S)
                if _coap_accepted(code) and isinstance(rep, dict):
                    live[href] = rep
            return live

        if not wanted:
            return {}
        async with self._session_lock:
            try:
                return await self.hass.async_add_executor_job(_read)
            except Exception as err:
                # The write that follows replaces a dead session.
                self._log.debug("reading the settings to keep failed: %s", err)
                return {}

    async def _async_put_back(
        self, subdevice: Subdevice, writes: list[tuple[str, dict]], settle_s: float
    ) -> None:
        """Send a descriptor's put_back_fn writes, holding their values in the
        cache as any write does, or the next option would read back what the
        board had before them. The option itself has landed, so a failure is
        only logged; the caller checks the option."""
        for href, body in writes:
            actual = subdevice.to_actual(href)
            before = self._observe.settle_deadline(actual)
            self._observe.apply(actual, body, source="optimistic")
            armed = self._observe.mark_write_pending(actual, settle_s=settle_s)
            try:
                await self._async_put(_href_to_path_segs(actual), body, actual)
            except (HomeAssistantError, asyncio.CancelledError) as err:
                self._observe.restore_write_pending(actual, before, armed)
                if isinstance(err, asyncio.CancelledError):
                    raise
                self._log.warning("restoring settings on %s failed: %s", actual, err)
                return
            self._observe.write_acknowledged(actual, armed)

    def _with_restated(
        self, subdevice: Subdevice, href: str, body: dict, restated: dict[str, dict]
    ) -> list[tuple[list[str], dict | list]]:
        """What to send, each tried when the board refuses the one before, to
        write `body` to canonical `href` together with the settings a
        descriptor's restate_fn returned: one Collection write where they span
        several hrefs, then those on `href` itself, then `body` alone.

        The Collection keeps restate_fn's order: the board may apply it that
        way."""
        reps = dict(restated)
        written = {**reps.get(href, {}), **body}
        if _OPTIONS_FIELD in reps.get(href, {}) and _OPTIONS_FIELD in body:
            written[_OPTIONS_FIELD] = merge_options_field(
                reps[href][_OPTIONS_FIELD], body[_OPTIONS_FIELD]
            )
        reps[href] = written
        attempts: list[tuple[list[str], dict | list]] = []
        if len(reps) > 1 and subdevice == MAIN and not self._flat and not self._is_legacy_http():
            # With the bare marker, as measured (see CookPlan.batch).
            elements: list[dict] = [{"href": "/devices/0"}]
            elements += [{"href": h, "rep": rep} for h, rep in reps.items()]
            attempts.append((list(_SEED_PATH), elements))
        own_path = _href_to_path_segs(subdevice.to_actual(href))
        if written != body:
            attempts.append((own_path, written))
        attempts.append((own_path, body))
        return attempts

    def _write_value_only(self, href: str) -> bool:
        """Whether no read has answered `href` and the cache holds only what
        a write put there. That makes the href look real (#1268)."""
        return href in self._write_only_values and self._cache.source.get(href) == "optimistic"

    def _forget_failed_write(self, href: str) -> None:
        """Drop a failed write's value from an href no read has answered,
        unless another write there is in flight or was accepted."""
        pending = self._write_only_values.get(href, 0) - 1
        if pending > 0:
            self._write_only_values[href] = pending
            return
        if self._write_value_only(href):
            self._drop_cached("optimistic", href)
        self._write_only_values.pop(href, None)

    def _drop_cached(self, source: str, href: str | None = None) -> None:
        """Forget what `source` last wrote to the cache, on `href` or all."""
        cache = self._cache
        with cache._lock:
            hrefs = [h for h, s in cache.source.items() if s == source and href in (None, h)]
            for gone in hrefs:
                for held in (cache.links, cache.last_updated, cache.source):
                    held.pop(gone, None)
        if hrefs:
            self._schedule_push()

    def _is_legacy_http(self) -> bool:
        return self._entry.data.get(CONF_TRANSPORT) == TRANSPORT_LEGACY_HTTP

    async def _async_follow_up_write(
        self,
        bound_entity: BoundEntity,
        payload: Any,
        write_href: str,
        follow_up_fn: Callable[[Any, dict, dict], tuple[list[str], dict] | None],
        settle_s: float,
    ) -> None:
        """Best-effort secondary write after a primary command succeeded.

        Its failure is only logged: the primary command (an oven Stop) has
        already succeeded and must not be reported as failed because a
        follow-up cleanup write was refused or timed out.
        """
        resources = self.canonical_resources(bound_entity.subdevice)
        try:
            result = follow_up_fn(payload, self.entity_rep(write_href), resources)
        except Exception as err:
            self._log.warning("follow-up write_fn failed for %s: %s", write_href, err)
            return
        if result is None:
            return
        path_segs, body = result
        follow_href = bound_entity.subdevice.to_actual("/" + "/".join(path_segs))
        follow_segs = [s for s in follow_href.strip("/").split("/") if s]
        try:
            sent = await self._async_put(follow_segs, body, follow_href)
        except Exception as err:
            self._log.warning("best-effort follow-up write to %s failed: %s", follow_href, err)
            return
        if sent:
            self._observe.apply(follow_href, body, source="optimistic")
            self._observe.mark_write_pending(follow_href, settle_s=settle_s)

    async def _took_effect(
        self, path_segs: list[str], body: dict | list, *, strict: bool = False
    ) -> bool:
        """Whether a fresh read shows `body`; strict confirmation requires a successful read."""
        await asyncio.sleep(self._CONFIRM_DELAY_S)

        def _read() -> Any:
            sess = self._session
            if sess is None:
                return None
            code, rep = sess.read(path_segs, timeout=self._POST_TIMEOUT_S)
            return rep if _coap_accepted(code) and isinstance(rep, dict) else None

        async with self._session_lock:
            try:
                rep = await self.hass.async_add_executor_job(_read)
            except Exception as err:
                self._log.debug("confirming read of %s failed: %s", path_segs, err)
                return not strict
        return (not strict) if rep is None else _payload_present_in(body, rep)

    async def _async_put(
        self,
        path_segs: list[str],
        body: dict | list,
        write_href: str,
        on_retry: Callable[[], None] | None = None,
        *,
        retry: bool = True,
        prepare_body: Callable[[], dict | None] | None = None,
        confirm_on_refusal: bool = False,
        control_response: bool = False,
        confirm_control_refusal: bool = False,
        preflight: Callable[[Transport], None] | None = None,
    ) -> bool:
        """PUT `body`, reconnecting and retrying once on a dead session.
        Raises HomeAssistantError if the retry fails too.

        With retry=False the session is proven live with one GET first, so
        a session the firmware closed between polls is replaced before the
        write rather than after it; a write that may then have reached the
        device is not resent.

        prepare_body, when given, replaces `body` once the session is up, and
        again before a retry; None means the command no longer applies, and
        nothing is sent (returns False).

        control_response reads a refusal inside a 2.04. With
        confirm_control_refusal that refusal stands only if a live GET
        doesn't show the value, since a value already set can be refused too
        (#607, #834)."""
        sent = False

        def _do_put():
            nonlocal sent
            if self._session is None:
                self._connect_session()
            sess = self._session
            if sess is None:
                raise RuntimeError("no session")
            if preflight is not None:
                try:
                    preflight(sess)
                except ServiceValidationError as err:
                    raise _PrepareFailed(err) from err
            sent = True
            code, response = sess.write(path_segs, body, timeout=self._POST_TIMEOUT_S)
            self._log.info("PUT %s → code %#04x", write_href, code)
            return code, response

        def _ready_session():
            fresh = self._session is None
            if fresh:
                self._connect_session()
            sess = self._session
            if sess is None:
                raise RuntimeError("no session")
            # A session that just finished its handshake needs no proof.
            if not retry and not fresh and not self._session_answers(sess):
                raise RuntimeError("session did not answer before a resend-unsafe write")

        async def _attempt() -> tuple[int, Any] | None:
            nonlocal body
            if prepare_body is not None or not retry:
                await self.hass.async_add_executor_job(_ready_session)
            if prepare_body is not None:
                try:
                    prepared = prepare_body()
                except Exception as err:
                    raise _PrepareFailed(err) from err
                if prepared is None:
                    return None
                body = prepared
            return await self.hass.async_add_executor_job(_do_put)

        # Mirrors the poll path's reconnect-and-retry (issue #294): a PUT
        # landing on a session Samsung's firmware closed between polls used
        # to be silently lost -- no retry, no user-facing error.
        async with self._session_lock:
            try:
                result = await _attempt()
            except _PrepareFailed as e:
                # A bug in the payload, not a dead session.
                raise e.error from None
            except Exception as e:
                await self.hass.async_add_executor_job(self._close_session)
                # The session is dead the moment it's closed, so any OBSERVE
                # subscriptions on it are too -- downgrade here, before the
                # retry, so a retry that also fails doesn't leave mode
                # claiming "Push" on a session that no longer exists
                # (issue #294; the poll path handles the same fact for its
                # own reconnect the same way, unconditionally on close).
                if self._observe.mode == MODE_OBSERVE:
                    self._observe.downgrade_to_poll()
                    self._resubscribe_due = True
                if isinstance(e, OvenStartUnconfirmed):
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="cook_start_unconfirmed",
                        translation_placeholders={"error": str(e)},
                    ) from e
                # Only a write that went out is ambiguous: one that failed
                # before it was sent is retried like any other.
                if not retry and sent:
                    self._log.warning("command failed for %s, not resent: %s", write_href, e)
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="command_failed",
                        translation_placeholders={"href": write_href, "error": str(e)},
                    ) from e
                self._log.warning("command failed for %s, reconnecting: %s", write_href, e)
                await asyncio.sleep(self._RECONNECT_PAUSE_S)
                try:
                    result = await _attempt()
                except _PrepareFailed as e2:
                    raise e2.error from None
                except Exception as e2:
                    if isinstance(e2, OvenStartUnconfirmed):
                        raise HomeAssistantError(
                            translation_domain=DOMAIN,
                            translation_key="cook_start_unconfirmed",
                            translation_placeholders={"error": str(e2)},
                        ) from e2
                    self._log.error("command failed for %s after reconnect: %s", write_href, e2)
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="command_failed",
                        translation_placeholders={"href": write_href, "error": str(e2)},
                    ) from e2
                if on_retry is not None and result is not None:
                    on_retry()
        if result is None:
            return False
        code, response = result
        # An opted-in control may apply a write while replying 4.00 (#714).
        # A failed GET cannot overturn an explicit refusal.
        control_refused = control_response and _coap_accepted(code) and _control_refused(response)
        confirm = (
            confirm_on_refusal or confirm_control_refusal
            if control_refused
            else confirm_on_refusal and code == _COAP_BAD_REQUEST
        )
        if confirm and await self._took_effect(path_segs, body, strict=True):
            self._log.debug("PUT %s refused, but confirmed by live GET", write_href)
            return True

        if not _coap_accepted(code) or control_refused:
            # A refusal is the appliance's answer, not a dead session, so it
            # is reported rather than retried.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_refused",
                translation_placeholders={"href": write_href, "error": _refusal(code, response)},
            )
        return True

    # ------------------------------------------------------------------
    # Resource availability (av.py's commands check it first).
    def has_href(self, href: str) -> bool:
        """True when the device has `href`: it answered a read (now, or in
        the snapshot an offline load started from), or /oic/res advertises
        it (a write-only resource never answers a read)."""
        if self._cache.get(href) is not None:
            return True
        if self._rehydrate_resources is not None and href in self._rehydrate_resources:
            return True
        return href in self._write_only_hrefs or href in self._advertised_hrefs()

    def has_resource_type(self, href: str, resource_type: str) -> bool:
        """True when `href` reports `resource_type` in its rt, in its last
        read or in its /oic/res link."""
        rt = self.resource(href).get("rt")
        if isinstance(rt, list) and resource_type in rt:
            return True
        return any(
            link.get("href") == href
            and isinstance(link.get("rt"), list)
            and resource_type in link["rt"]
            for link in _iter_oic_res_hrefs(self._oic_res())
        )

    # ------------------------------------------------------------------
    # Oven and microwave cook start (issue #473). See cook.py.
    # ------------------------------------------------------------------

    def _cook_view(self, resources: dict[str, dict]) -> dict[str, dict]:
        """`resources` with remembered modeSpecs filled in and the upper
        cavity's shared with the others (see cook.py)."""
        resources = cook.with_cached_specs(resources, self._mode_specs)
        siblings = [sub.to_actual for sub in self.subdevices if sub != MAIN]
        return cook.share_mode_spec(resources, siblings)

    async def async_load_mode_specs(self) -> None:
        try:
            stored = await self._mode_spec_store.async_load()
        except Exception as e:  # corrupt or unreadable store
            self._log.warning("could not read remembered modeSpecs: %s", e)
            return
        if isinstance(stored, dict):
            self._mode_specs = {
                href: spec for href, spec in stored.items() if cook.has_entries(spec)
            }

    def remembered_mode_specs(self) -> dict[str, dict[str, Any]]:
        """For diagnostics: each remembered spec, and whether the device's
        own rep for that href currently lacks one."""
        live = self.last_resources
        return {
            href: {
                "in_use": href in live and not cook.has_entries(live[href].get(cook.MODE_SPEC)),
                "spec": spec,
            }
            for href, spec in sorted(self._mode_specs.items())
        }

    def _remember_mode_spec(self, href: str, rep: dict) -> None:
        """Runs from _on_rep_applied, on whichever thread applied `rep`."""
        spec = rep.get(cook.MODE_SPEC)
        if not cook.has_entries(spec):
            return
        with self._mode_specs_lock:
            if self._mode_specs.get(href) == spec:
                return
            self._mode_specs = {**self._mode_specs, href: spec}
        self.hass.loop.call_soon_threadsafe(self._schedule_mode_spec_save)

    @callback
    def _schedule_mode_spec_save(self) -> None:
        if self._closed:
            return
        # Tracked by the entry, so unloading it cancels a save that would
        # otherwise land after async_remove_entry deleted the file.
        self._entry.async_create_background_task(
            self.hass, self._async_save_mode_specs(), "localthings_save_mode_specs"
        )

    async def _async_save_mode_specs(self) -> None:
        try:
            await self._mode_spec_store.async_save(dict(self._mode_specs))
        except Exception as e:
            self._log.warning("could not write remembered modeSpecs: %s", e)

    def _cavity_resources(self, subdevice: Subdevice) -> dict[str, dict]:
        """What the appliance reported for one cavity, in its canonical
        view, with the upper cavity's modeSpec shared -- the cook checks'
        input. Held choices are not in it."""
        return canonical_view(subdevice, self._cook_view(self.last_resources), self.subdevices)

    def _with_held_cooks(self, snapshot: dict[str, dict]) -> dict[str, dict]:
        """Each idle cavity's held choices, written over its own actual
        hrefs in `snapshot` (a copy this method may change)."""
        for subdevice, held in self._held_cooks.items():
            if not held.values:
                continue
            view = canonical_view(subdevice, snapshot, self.subdevices)
            overlaid = held.overlay(view)
            if overlaid is view:
                continue
            for href in (cook.MODE_HREF, cook.TEMPERATURES_HREF, cook.OPERATION_HREF):
                if href in overlaid:
                    snapshot[subdevice.to_actual(href)] = overlaid[href]
        return snapshot

    def _remote_control_enabled(self, subdevice: Subdevice) -> bool:
        """Smart Control for the subdevice being written. Each cavity of a
        dual-cavity oven reports its own /remotectrl (the NV75N's
        /remotectrl/vs/1, #300's /remotectrl/vs/2), so a subdevice's own
        copy decides; one that reports none falls back to MAIN's."""
        raw = self._cache.snapshot()
        if subdevice != MAIN:
            own = {
                href: raw[actual]
                for href in REMOTE_CONTROL_HREFS
                if (actual := subdevice.to_actual(href)) in raw
            }
            if own:
                return remote_control_enabled(own)
        return remote_control_enabled(raw)

    def _holds_cook(self, subdevice: Subdevice) -> bool:
        """Whether a mode/setpoint/cook-time write is held rather than sent:
        an idle cavity that can start one of its modes. Anything else writes
        through as before -- mid-cook changes hold on the board, and a board
        that can't be started keeps the plain write."""
        resources = self._cavity_resources(subdevice)
        return cook.is_idle(resources) and bool(cook.startable_modes(resources))

    def _hold_cook(self, subdevice: Subdevice, desc: Any, param: str, payload: Any) -> None:
        validate_fn = getattr(desc, "validate_fn", None)
        resources = self._cavity_resources(subdevice)
        if validate_fn is not None and (error := validate_fn(payload, {}, resources)):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key=error)
        # The cook-time number is in minutes; the plan counts seconds.
        value = round(float(payload) * 60) if param == cook.PARAM_DURATION else payload
        try:
            self._held_cooks.setdefault(subdevice, cook.HeldCook()).hold(param, value, resources)
        except cook.CookStartError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=err.key,
                translation_placeholders=err.placeholders,
            ) from err
        self._log.info("holding %s=%r until the cook starts", param, value)
        self._canonical_cache.clear()
        self._publish_data()

    async def async_start_cooking(
        self,
        subdevice: Subdevice = MAIN,
        *,
        mode: str | None = None,
        temperature: float | None = None,
        duration: int | None = None,
        require_idle: bool = False,
    ) -> None:
        """Start a cook in one Collection write to the cavity's own
        collection (`/device/0`, or `/device/1` for a lower cavity).

        With no arguments this starts what the cavity's mode/setpoint/
        cook-time entities hold; with any, it starts exactly those
        (`temperature` in the oven's own unit, `duration` in seconds) and
        fills the rest from the mode's own defaults. Either way it is
        checked against the board's modeSpec first, and a rejected start
        raises before anything is sent.

        A repeated Start with nothing held leaves a running cook alone.
        The start_cooking action sets require_idle to retain its error.
        """
        if not subdevice.seed_path:
            # A prefixed subdevice with no collection of its own (#205): no
            # collection to send the batch to.
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="cook_start_not_supported"
            )
        if not self._entry.options.get(
            CONF_BYPASS_REMOTE_CONTROL, False
        ) and not self._remote_control_enabled(subdevice):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="remote_control_disabled"
            )
        resources = self._cavity_resources(subdevice)
        held = self._held_cooks.setdefault(subdevice, cook.HeldCook())
        try:
            if mode is None and temperature is None and duration is None:
                if (
                    not require_idle
                    and not held.values
                    and (resources.get(cook.OPERATION_HREF) or {}).get("x.com.samsung.da.state")
                    == "Run"
                ):
                    self._log.info(
                        "cook already running on /%s; ignoring Start", "/".join(subdevice.seed_path)
                    )
                    return
                plan = held.plan(resources)
            else:
                plan = cook.plan_start(resources, mode, temperature, duration)
        except cook.CookStartError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=err.key,
                translation_placeholders=err.placeholders,
            ) from err
        path = list(subdevice.seed_path)
        # Inner hrefs as this cavity's reads and writes already spell them,
        # which started the NV7B6665IAA's lower zone (#597).
        body = plan.batch(
            None if subdevice == MAIN else subdevice.to_actual,
            stage_only=cook.using_cached_modes(resources),
        )
        self._log.info("starting cook on /%s: %s", "/".join(path), plan)
        # No readback after the write: smartthings-local found the
        # fetch-back itself is what reverts some boards, and neither
        # measured start had one.
        await self._async_put(path, body, "/" + "/".join(path))
        held.clear()
        self._canonical_cache.clear()
        await self.async_request_refresh()

    # ------------------------------------------------------------------
    # Debug raw write/read (issue #54, extended for issue #300): a
    # power-user escape hatch shared by the options-flow debug panel and
    # the write_resource/read_resource services (services.py) for probing
    # a device's write contract directly. Deliberately bypasses the
    # remote-control block and all write_fn/validate_fn above -- use with
    # care.
    # ------------------------------------------------------------------

    def _raw_write_blocking(
        self, path_segs: list[str], body: dict | list, href: str, readback: bool = True
    ) -> tuple[int, dict, Any]:
        """Debug primitive: POST an arbitrary patch, then read the href
        back for ground truth. Blocking -- runs in executor.

        Returns `(code, new_rep, response_body)`. `response_body` is the
        POST's own decoded body, which used to be discarded: the fridge answers with
        a verbatim echo worth nothing (docs/investigations/filter-reset.md,
        trap 2), but the laundry firmware answers `"Control fail, <...>"`
        and no oven board has ever been checked -- a board's own reason for
        refusing a write is not something to throw away on the floor.

        `readback=False` skips the follow-up GET entirely, leaving
        `new_rep` empty. `smartthings-local`'s bridge avoids that GET
        deliberately, on the grounds that the fetch-back is itself what
        triggers some boards' revert -- so on a resource that reverts, the
        readback is a variable in the experiment and has to be removable.

        On a Collection the readback answers a batch list rather than a
        Property map, so `new_rep` is that batch parsed to `{href: rep}` --
        the state of the resources the write named, which is the only
        reading of "after" a batch has. A caller tells the two apart by the
        payload it sent, the same way it already tells apart which fields
        to look for.
        """
        if self._session is None:
            self._connect_session()
        sess = self._session
        if sess is None:
            raise RuntimeError("no session")
        code, response_body = sess.write(path_segs, body, timeout=self._POST_TIMEOUT_S)
        self._log.warning("DEBUG raw write POST %s %r → code %#04x", href, body, code)
        new_rep: dict = {}
        if readback:
            try:
                sess.pace()
                read_since = time.monotonic()
                rcode, rep = sess.read(path_segs, timeout=10.0)
                if rcode == 0x45 and isinstance(rep, dict):
                    self._observe.apply(href, rep, source="poll", read_since=read_since)
                    new_rep = rep
                elif rcode == 0x45 and isinstance(rep, list):
                    # Reported, never applied. A prefixed subdevice's
                    # batch may omit its own prefix (see
                    # subdevices.normalize_seed_batch), and this
                    # primitive has no subdevice to normalize against,
                    # so applying would land a sibling's reps on the
                    # master's hrefs. The sequence's own refresh picks
                    # them up correctly a moment later.
                    new_rep = parse_device0_batch(rep)
            except Exception as e:
                self._log.debug("raw write follow-up read failed: %s", e)
        return code, new_rep, response_body

    # read_resource's default and longest live read, in seconds. A read
    # given longer than the default also lifts the library's 64 KB Block2
    # cap: the POWERbot's file transfer was still arriving at block 58 when
    # the 10 s ran out (#659). Blocks come at about five a second, so the
    # caps cover what the longest timeout can fetch.
    RAW_READ_TIMEOUT_S: float = 10.0
    RAW_READ_TIMEOUT_MAX_S: float = 600.0
    _LARGE_READ_MAX_BLOCKS: int = 4096
    _LARGE_READ_MAX_BYTES: int = 4096 * 1024

    def _raw_read_blocking(
        self,
        path_segs: list[str],
        href: str,
        query: Sequence[str] = (),
        timeout: float = RAW_READ_TIMEOUT_S,
    ) -> tuple[int, dict, Any]:
        """Debug primitive: a live GET, deliberately bypassing the cache
        (issue #300) -- the cache can be up to a poll interval stale,
        exactly the staleness that makes testing whether a write held or
        got silently reverted by the board unreliable. Blocking -- runs in
        executor.

        Returns `(code, rep, body)`. `rep` is the decoded body only when it
        is a Property map, since that's the shape the observe cache and
        every capability are written against. `body` is whatever CBOR
        actually decoded to, and exists because a Collection answers a
        *list*, not a map: `/device/0` and its `x.com.samsung.devcol`
        siblings return the `[devcol rep, {href, rep}, ...]` batch
        `parse_device0_batch` reads. Reporting only `rep` rendered those as
        an accepted-but-empty `2.05 {}`, which reads as "the resource is
        there and has nothing in it" -- the opposite of what a full batch
        means, and how issue #335's `/sec/devices` was nearly written off.

        `query` is sent as URI-Query options (e.g. `if=oic.if.b`). A rep read
        under one is kept out of the cache, since an interface query can
        change which properties the appliance returns.
        """
        if self._session is None:
            self._connect_session()
        sess = self._session
        if sess is None:
            raise RuntimeError("no session")
        rep: dict = {}
        body: Any = None
        caps: dict[str, int] = {}
        if timeout > self.RAW_READ_TIMEOUT_S:
            caps = {
                "max_payload_bytes": self._LARGE_READ_MAX_BYTES,
                "max_blocks": self._LARGE_READ_MAX_BLOCKS,
            }
        read_since = time.monotonic()
        try:
            code, body = sess.read(path_segs, timeout=timeout, query=query, **caps)
        except DecodeError as e:
            # A body that will not decode is itself what a debug read exists
            # to surface, so it is reported raw rather than raised.
            self._log.debug("raw read decode failed for %s: %s", href, e)
            code, body = e.code, e.payload
        if code == 0x45 and isinstance(body, dict):
            if not query:
                self._observe.apply(href, body, source="poll", read_since=read_since)
            rep = body
        return code, rep, body

    async def async_raw_read(
        self, href: str, query: Sequence[str] = (), read_timeout: float = RAW_READ_TIMEOUT_S
    ) -> tuple[int, dict, Any]:
        """Debug-only live GET (issue #300, backs the read_resource
        service). Same href validation as async_raw_write. Three-tuple --
        see `_raw_read_blocking` for why the raw body comes back alongside
        the Property-map `rep`."""
        path_segs = _href_to_path_segs(href)
        if not path_segs:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="resource_href_required",
            )
        norm_href = "/" + "/".join(path_segs)
        async with self._session_lock:
            try:
                return await self.hass.async_add_executor_job(
                    self._raw_read_blocking, path_segs, norm_href, query, read_timeout
                )
            except Exception as e:
                # Unlike async_raw_write_sequence, there's nothing to
                # reconnect-and-retry here -- a live debug read either lands
                # or it doesn't, and a service call is the one place on this
                # path a raw session exception would otherwise reach a user
                # untranslated (write_resource already goes through
                # HomeAssistantError; this brings read_resource in line).
                if not isinstance(e, (TimeoutError, ValueError, TypeError)):
                    # Same TimeoutError-vs-anything-else split as
                    # _poll_once: a block-ACK timeout alone doesn't prove
                    # the session is dead, but anything else does -- and
                    # leaving a confirmed-dead one installed would fail
                    # every read/write identically until the next real
                    # poll cycle's own reconnect notices. ValueError and
                    # TypeError are the library refusing a malformed path
                    # or query before sending, which says nothing about it.
                    await self.hass.async_add_executor_job(self._close_session)
                self._log.warning("debug read failed for %s: %s", norm_href, e)
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="debug_read_failed",
                    translation_placeholders={"href": norm_href, "error": str(e)},
                ) from e

    # observe_resource's listening window, in seconds, and how many
    # notifications one call keeps.
    OBSERVE_DURATION_MAX_S: float = 120.0
    _OBSERVE_KEEP: int = 200

    async def async_observe_resource(
        self, href: str, query: Sequence[str] = (), duration: float = 30.0
    ) -> dict[str, Any]:
        """Debug-only OBSERVE on one href for `duration` seconds, after one
        live GET of it (issue #607: whether a board pushes fields its GET
        leaves out). Backs the observe_resource service.

        The session lock is held only to subscribe and unsubscribe, so polls
        and writes carry on while it listens. An href this coordinator
        observes is only listened to: unsubscribing retires every relation
        on the path, its own included."""
        path_segs = _href_to_path_segs(href)
        if not path_segs:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="resource_href_required",
            )
        if not 0 < duration <= self.OBSERVE_DURATION_MAX_S:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="observe_duration_out_of_range",
                translation_placeholders={"max": str(int(self.OBSERVE_DURATION_MAX_S))},
            )
        if self._entry.data.get(CONF_TRANSPORT) == TRANSPORT_LEGACY_HTTP:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="observe_not_supported",
            )
        norm_href = "/" + "/".join(path_segs)
        query_refused = ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="observe_query_while_observed",
            translation_placeholders={"href": norm_href},
        )
        if query and self._observe.coordinator_observes(norm_href):
            raise query_refused
        tap = self._observe.reserve_tap(norm_href, limit=self._OBSERVE_KEEP, isolate=bool(query))
        if tap is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="observe_in_progress",
                translation_placeholders={"href": norm_href},
            )
        sess = None
        subscribed = False
        try:
            code, rep, body = await self.async_raw_read(norm_href, query)
            async with self._session_lock:
                # Decided here, not above: the GET and the lock wait give
                # the coordinator time to subscribe or drop the href.
                already_observed = self._observe.coordinator_observes(norm_href)
                if already_observed and query:
                    raise query_refused

                def _subscribe():
                    if self._session is None:
                        self._connect_session()
                    live = self._session
                    if live is None:
                        raise RuntimeError("no session")
                    self._observe.start_tap(tap)
                    if not already_observed:
                        live.subscribe(path_segs, query=tuple(query))
                    return live

                try:
                    sess = await self.hass.async_add_executor_job(_subscribe)
                except Exception as e:
                    self._log.warning("debug observe failed for %s: %s", norm_href, e)
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="debug_observe_failed",
                        translation_placeholders={"href": norm_href, "error": str(e)},
                    ) from e
                subscribed = not already_observed
            await asyncio.sleep(duration)
            session_dropped = self._session is not sess
        finally:
            self._observe.release_tap(norm_href, tap)
            # Also on cancellation: a query-qualified relation left behind
            # would keep pushing into the cache once nothing isolates it.
            if subscribed:
                await self._retire_debug_relation(sess, path_segs, norm_href)
        started = tap.started or 0.0
        return {
            "get": (code, rep, body),
            "already_observed": already_observed,
            "session_dropped": session_dropped,
            "notifications": [(round(at - started, 2), item) for at, item in tap.items],
            "truncated": tap.dropped > 0,
        }

    async def _retire_debug_relation(self, sess, path_segs: list[str], href: str) -> None:
        """Unsubscribe observe_resource's relation, unless its session is gone
        (the relation went with it) or the coordinator now holds one on the
        same path, which an unsubscribe would retire too."""
        async with self._session_lock:
            if self._session is not sess or self._observe.coordinator_observes(href):
                return
            try:
                await self.hass.async_add_executor_job(sess.unsubscribe, path_segs)
            except Exception as e:
                self._log.debug("debug observe: unsubscribe %s failed: %s", href, e)

    async def async_raw_write_sequence(
        self,
        writes: list[dict],
        *,
        verify_after: float = 0.0,
        hold_session_lock: bool = True,
    ) -> dict[str, Any]:
        """Debug-only ordered multi-write (issue #300): a Samsung wall oven
        board discards settings writes while idle and only keeps them once
        a cycle is already running, which no single-write debug pass can
        probe for.

        `hold_session_lock` (default) keeps `_session_lock` for the whole
        sequence, settle waits included, so nothing interleaves between
        steps and blurs which write the appliance reacted to -- at the cost
        of blocking polls and entity writes for the sequence's full length
        (up to 10 x 30s). Pass False to take the lock per write and release
        it across the waits, for a long sequence where a stalled poll costs
        more than an interleaved read.

        `writes` are already on-the-wire hrefs: subdevice translation
        (canonical -> actual) is services.py's job, not this method's --
        this primitive has no notion of subdevices, same as the original
        single-write async_raw_write never did. That applies to the *write's
        own* href only: a batch payload's inner hrefs are never translated
        by anyone, since which spelling a board accepts inside a batch is
        itself under test (issue #473).

        `async_raw_write` below delegates here with a one-item sequence, so
        its signature/return and tests/test_coordinator_raw_write.py stay
        unchanged.
        """
        if not writes or len(writes) > _DEBUG_MAX_WRITES:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="debug_too_many_writes",
            )
        if not 0 <= verify_after <= _DEBUG_MAX_VERIFY_AFTER_S:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="debug_verify_after_out_of_range",
            )
        # Validate every item before touching the session -- a rejected
        # call must fail before any write goes out (same posture the
        # single-write path has always had; see
        # test_raw_write_validation_errors_do_not_touch_the_session).
        parsed = [_validate_debug_write_item(w) for w in writes]

        results: list[dict[str, Any]] = []
        last_payload_by_href: dict[str, dict | list] = {}
        # Exactly one of these is the real lock, never both -- asyncio.Lock
        # isn't reentrant, so nesting the same one would deadlock.
        outer_lock = self._session_lock if hold_session_lock else contextlib.nullcontext()
        try:
            async with outer_lock:
                for i, (path_segs, href, payload, settle, readback) in enumerate(parsed):
                    per_write_lock = (
                        contextlib.nullcontext() if hold_session_lock else self._session_lock
                    )
                    async with per_write_lock:
                        before = self.resource(href)
                        code, after, response_body = await self.hass.async_add_executor_job(
                            self._raw_write_blocking, path_segs, payload, href, readback
                        )
                    last_payload_by_href[href] = payload
                    results.append(
                        {
                            "href": href,
                            "code": _coap_code_str(code),
                            "raw_code": code,
                            "accepted": _coap_accepted(code),
                            "response_body": response_body,
                            "before": before,
                            "readback": readback,
                            "after": after,
                            # None, not False, without a readback: nothing
                            # was compared. Same "couldn't verify" posture
                            # `held` already takes below.
                            "changed": _payload_present_in(payload, after) if readback else None,
                        }
                    )
                    # Under the default this wait happens inside the lock, so
                    # nothing lands between two writes to blur which one the
                    # appliance reacted to; see hold_session_lock above.
                    if settle and i < len(parsed) - 1:
                        await asyncio.sleep(settle)
        except Exception as err:
            # A drop partway leaves the appliance holding whatever already
            # landed, so the error has to say which writes got through.
            done = ", ".join(r["href"] for r in results) or "none"
            self._log.warning(
                "raw write sequence failed after %d of %d writes (completed: %s): %s",
                len(results),
                len(parsed),
                done,
                err,
            )
            await self.async_request_refresh()
            raise HomeAssistantError(
                f"Raw write sequence failed after {len(results)} of {len(parsed)} writes "
                f"(completed: {done}). The appliance may be holding a partial sequence."
            ) from err

        response: dict[str, Any] = {"results": results}
        if verify_after > 0:
            # Released, not held, across this wait: holding _session_lock
            # through up to 60s would stall the summary poll for that whole
            # window (same reasoning as _attempt_observe_mode's grace wait,
            # issue #294). A poll interleaving here is harmless -- just
            # another read of the same hrefs.
            await asyncio.sleep(verify_after)
            verified: dict[str, Any] = {}
            async with self._session_lock:
                for href in dict.fromkeys(r["href"] for r in results):
                    read_error: str | None = None
                    try:
                        vcode, vrep, vbody = await self.hass.async_add_executor_job(
                            self._raw_read_blocking, _href_to_path_segs(href), href
                        )
                        # A Collection answers a batch list, which
                        # `_raw_read_blocking` reports as `body` and leaves
                        # out of `rep` -- one GET of it verifies every
                        # element the batch named.
                        if isinstance(vbody, list):
                            vrep = parse_device0_batch(vbody)
                    except Exception as e:
                        # The write already landed -- see `results` above,
                        # built before this wait ever started. A failed
                        # confirmation read (the session dying in the gap
                        # verify_after just waited out, say) must not lose
                        # that outcome behind a raised exception here, and
                        # one href's failure shouldn't stop the rest of the
                        # batch from being checked. Same "couldn't verify"
                        # posture as a 4.04/empty read below: held stays
                        # None, not False -- but raw_code 0 alone is also
                        # what a 4.04 produces, so read_error is what tells
                        # the two apart for a caller inspecting the response.
                        self._log.debug("raw write verification read failed for %s: %s", href, e)
                        vcode, vrep = 0, {}
                        read_error = str(e)
                    # None, not False, when the re-read brought back nothing
                    # to compare: every comparison against an empty rep is
                    # False, which would report a 4.04 as a revert -- the one
                    # distinction verify_after exists to draw.
                    read_ok = _coap_accepted(vcode) and bool(vrep)
                    last_payload = last_payload_by_href[href]
                    entry: dict[str, Any] = {
                        "code": _coap_code_str(vcode),
                        "raw_code": vcode,
                        "rep": vrep,
                        "held": (_payload_present_in(last_payload, vrep) if read_ok else None),
                        "read_error": read_error,
                    }
                    if isinstance(last_payload, list):
                        # Which element held, not just whether all of them
                        # did: a batch whose mode stuck and whose run
                        # command didn't is the result this whole path
                        # exists to tell apart from a flat refusal.
                        entry["elements"] = {
                            element_href: (
                                _payload_present_in(rep, vrep.get(element_href) or {})
                                if read_ok
                                else None
                            )
                            for element_href, rep in _batch_element_reps(last_payload).items()
                        }
                    verified[href] = entry
            response["verified"] = verified

        # Hasten a summary poll so entities on other resources catch up
        # too -- a debug write can affect siblings, not just its href. Once
        # per sequence, not per write: the whole point of ordering writes
        # under one lock hold is to control exactly what the device sees
        # and when, which a refresh racing in mid-sequence would undermine.
        await self.async_request_refresh()
        return response

    async def async_raw_write(self, href: str, body: dict) -> tuple[int, dict]:
        """Debug-only arbitrary write (issue #54). Bypasses remote-control
        and write_fn/validate_fn; sends `body` verbatim as a partial-rep
        PATCH to `href`. Returns (coap_code, new_rep) read back right
        after -- a thin single-write wrapper over async_raw_write_sequence
        (issue #300)."""
        sequence = await self.async_raw_write_sequence([{"href": href, "payload": body}])
        only = sequence["results"][0]
        return only["raw_code"], only["after"]
