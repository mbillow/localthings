"""Observe-mode (CoAP OBSERVE) support layered on top of StateCache.

Owns mode selection (push vs. poll), the write-settle guard (drops a
just-written href's incoming updates for a few seconds so a slow-to-settle
device doesn't revert an optimistic write), and missed-notification
detection. `smartthings_local`'s StateCache/DtlsCoapSession/ObserveRefreshTask
are an external pip dependency we don't own, so behavior that would
naturally live inside StateCache.apply_rep lives here instead, gating
whether apply_rep is called at all.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any

import cbor2
from smartthings_local.ocf.observe_refresh import ObserveRefreshTask
from smartthings_local.ocf.state_cache import StateCache
from smartthings_local.protocol.dtls_session import ObserveDelivery

from .registry.batch import is_stub_rep
from .registry.capabilities.common import merge_options_field
from .registry.capabilities.tv import AMBIENT_LEVEL_FIELD, HREF_AMBIENT_LIGHT

_LOGGER = logging.getLogger(__name__)

REFRESH_INTERVAL_S = 6 * 3600.0
# The thread exits as soon as its stop event is set unless a refresh is in
# flight. It's a daemon, so one that outlives this simply dies with HA.
REFRESH_JOIN_TIMEOUT_S = 5.0

MODE_OBSERVE = "observe"
MODE_POLL = "poll"
# The family's pushed_hrefs held on the live session; polling is unchanged.
MODE_PARTIAL = "partial"

DEFAULT_SETTLE_S = 4.0
# Partial mode: the shortest gap between two registrations of one href again
# after a missed push, so a field that changes unpushed cannot register it
# every poll.
PARTIAL_REHOLD_S = 300.0
GRACE_PERIOD_S = 15.0
# Fields every rep carries, which say nothing about the resource's state.
_META_FIELDS = frozenset({"rt", "if", "href"})

_OPTIONS_FIELD = "x.com.samsung.da.options"


@dataclass
class Tap:
    """One observe_resource call's recording of an href's notifications.
    `started` is stamped as the subscription goes out; nothing before it is
    kept. `isolate` keeps what a query-qualified relation pushes out of the
    cache, since another interface can push another shape."""

    limit: int
    isolate: bool
    started: float | None = None
    items: list[tuple[float, object]] = field(default_factory=list)
    dropped: int = 0


def _rep_diff(cached: dict, sweep: dict) -> dict:
    """Fields present in BOTH reps whose values differ, as
    {field: (cached_value, sweep_value)}.

    The batch `/device/0` sweep and an individual GET/notify can return
    genuinely different-shaped reps for the same href (e.g. Samsung's
    batch interface omits `rt`/`if` baseline fields that a direct GET
    includes) — that's a representation-shape difference, not a missed
    state change. Only comparing shared fields keeps the diff (and the
    caller's miss detection) about real content changes.
    """
    common = set(cached) & set(sweep)
    return {k: (cached[k], sweep[k]) for k in common if cached[k] != sweep[k]}


SUCCESS_FRACTION = 0.8

# Changes the sweep finds first before an href goes back on the sub-poll
# cadence. Two, so one missed notify doesn't demote an href that otherwise
# pushes fine; an href that never pushed a change of its own gets one.
STALE_SWEEPS_TO_FALLBACK = 2


_ITEMS_FIELD = "x.com.samsung.da.items"
_ITEM_ID_FIELD = "x.com.samsung.da.id"
_ALARM_TIME_FIELD = "x.com.samsung.da.triggeredTime"


def _without_alarm_times(rep: dict) -> dict:
    """An alarms rep without its items' triggeredTime. An 8-unit MIM-H04N kit
    re-stamps it every few seconds with no alarm change, so every sweep read
    as a missed notify and forced a full hot/warm sub-poll each cycle."""
    items = rep.get(_ITEMS_FIELD)
    if not isinstance(items, list):
        return rep
    return {
        **rep,
        _ITEMS_FIELD: [
            {k: v for k, v in item.items() if k != _ALARM_TIME_FIELD}
            if isinstance(item, dict)
            else item
            for item in items
        ],
    }


def _segments(href: str) -> list[str]:
    return [seg for seg in href.split("/") if seg]


def _is_alarms_href(href: str) -> bool:
    """True for /alarms/vs/<index> in any subdevice-translated shape --
    the canonical MAIN form (/alarms/vs/0), an indexed subdevice's
    renumbered instance (/alarms/vs/<key>), or a prefixed subdevice's
    UUID-qualified form (/<uuid>/alarms/vs/0). `Subdevice.to_actual`
    (registry/subdevices.py) only ever rewrites the trailing index
    segment or prepends a prefix -- it never touches the 'alarms/vs'
    stem -- so matching that fixed segment plus a wildcard tail catches
    every shape without this module needing to be subdevice-aware.

    See `ObserveManager.apply`'s use of this for why the href matters:
    unlike most resources, /alarms/vs/0's `x.com.samsung.da.items` array
    is a complete snapshot of every currently-active alarm, not a
    possibly-partial field update -- so it must never be merged onto a
    stale prior rep (issue #348).
    """
    head, _, _ = href.rpartition("/")
    return head.endswith("/alarms/vs")


def _scalar_fields(rep: dict) -> dict[tuple[str, ...], Any]:
    """`rep`'s plain, non-blank values by path, with items[] rows keyed by
    their id. Numbers compare as numbers: boards mix "22" and 22.0."""
    fields: dict[tuple[str, ...], Any] = {}

    def _add(path: tuple[str, ...], values: dict) -> None:
        for name, value in values.items():
            if value == "" or not isinstance(value, (str, int, float)):
                continue
            try:
                fields[(*path, name)] = float(value)
            except ValueError:
                fields[(*path, name)] = value

    _add((), rep)
    rows = rep.get(_ITEMS_FIELD)
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and _ITEM_ID_FIELD in row:
            _add((_ITEMS_FIELD, str(row[_ITEM_ID_FIELD])), row)
    return fields


class ObserveManager:
    """Per-device observe-mode state: mode, write-settle guard, and (later)
    subscription/staleness tracking. Pure sync logic — safe to call from
    any thread; callers on the event loop must still marshal any HA state
    push through `hass.add_job`, this class does not touch asyncio."""

    def __init__(self, cache: StateCache, logger: logging.Logger | None = None):
        self.cache = cache
        self.log = logger or _LOGGER
        self.mode = MODE_POLL
        self.last_mode_change_ts = time.monotonic()
        self.last_mode_change_wall = time.time()
        self._settle_until: dict[str, float] = {}
        # Per settling href, the values each written field may still echo, for
        # writes armed with `prior` and `written`. Guarded by _settle_lock.
        self._settle_echoes: dict[str, dict[tuple[str, ...], set]] = {}
        # Per settling href, whether an update reports the write that armed it.
        # Guarded by _settle_lock.
        self._settle_confirm: dict[str, Callable[[dict], bool]] = {}
        # When the write that armed each window was acknowledged; absent until
        # then. Guarded by _settle_lock.
        self._settle_acked: dict[str, float] = {}
        self._settle_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        # Per href, when a push last carried each field, so a read that
        # started before then can't apply its older value over it (issue
        # #1091). Per field because a push can be partial (#579). Guarded by
        # _cache_lock.
        self._pushed_at: dict[str, dict[str, float]] = {}
        # Hrefs whose last push the settle guard dropped, so the change the
        # next sweep finds there wasn't missed. Guarded by _cache_lock.
        self._dropped_push: set[str] = set()
        self.subscribed_hrefs: set[str] = set()
        # Partial mode: the relations held on _partial_session; see
        # enter_partial_mode.
        self.partial_hrefs: frozenset[str] = frozenset()
        self._partial_session: Any = None
        # Per held href, the fields whose changes it pushes.
        self._partial_fields: dict[str, frozenset[str]] = {}
        # Held hrefs a read found changed without a push (another observer
        # replaced the relation), and when each was last registered again.
        self._partial_missed: set[str] = set()
        self._partial_reheld_at: dict[str, float] = {}
        self._notified: set[str] = set()
        # Whether the appliance has pushed a change of its own since the last
        # subscribe burst; see on_notification. Guarded by _notify_cond.
        self._pushes = False
        # Per href, how many sweeps found it stale since it last pushed a
        # change of its own, and the hrefs that ever have; see
        # log_sweep_discrepancies. Both outlive the session: which hrefs a
        # board pushes is its firmware's doing. Guarded by _notify_cond like
        # fallback_hrefs.
        self._stale_sweeps: dict[str, int] = {}
        self._pushed_own: set[str] = set()
        # Wakes try_enter_observe_mode's grace wait early once enough hrefs
        # have notified. Guards `_notified` mutations, the `wait_for`, and
        # fallback_hrefs (enter_observe_mode assignment, on_notification
        # discard).
        self._notify_cond = threading.Condition()
        # Idle while polling, except after downgrade_to_poll (every href
        # that was subscribed). While in observe mode this is the set of
        # subscribed hrefs that have not yet notified (issue #92), or all of
        # them until the appliance pushes a first change, plus any the sweep
        # has shown to miss changes (issue #507) -- they stay on the hot/warm
        # sub-poll cadence. on_notification discards an href once it pushes
        # a change of its own, so a late notify self-corrects.
        self.fallback_hrefs: set[str] = set()
        self._on_applied: Callable[[str, dict, str], None] | None = None
        self._refresh_task: ObserveRefreshTask | None = None
        self._refresh_stop: threading.Event | None = None
        self._refresh_thread: threading.Thread | None = None
        # observe_resource's recordings, at most one per href. Guarded by
        # _notify_cond, like _attempting.
        self._taps: dict[str, Tap] = {}
        # Hrefs a subscribe burst has registered whose attempt hasn't been
        # committed or abandoned yet, so not in subscribed_hrefs.
        self._attempting: set[str] = set()

    def reserve_tap(self, href: str, *, limit: int, isolate: bool) -> Tap | None:
        """A recording for `href`, or None if another call already holds
        one. It records nothing until start_tap."""
        with self._notify_cond:
            if href in self._taps:
                return None
            tap = self._taps[href] = Tap(limit=limit, isolate=isolate)
            return tap

    def start_tap(self, tap: Tap) -> None:
        with self._notify_cond:
            tap.started = time.monotonic()

    def release_tap(self, href: str, tap: Tap) -> None:
        with self._notify_cond:
            if self._taps.get(href) is tap:
                del self._taps[href]

    def coordinator_observes(self, href: str) -> bool:
        """Whether this coordinator holds, or is setting up, a relation on
        `href` -- one an unsubscribe of the path would also retire."""
        with self._notify_cond:
            return (
                href in self.subscribed_hrefs
                or href in self._attempting
                or href in self.partial_hrefs
            )

    def set_on_applied(self, callback: Callable[[str, dict, str], None]) -> None:
        """Hook run after every accepted rep, on the applying thread.

        Unlike StateCache.set_on_change it carries the href and rep, and
        fires even when the rep is unchanged -- which learned.py needs, a
        device sitting in an unadvertised mode re-sending the same rep
        every poll.
        """
        self._on_applied = callback

    def mark_write_pending(
        self,
        href: str,
        settle_s: float = DEFAULT_SETTLE_S,
        *,
        prior: dict | None = None,
        written: dict | None = None,
        confirm: Callable[[dict], bool] | None = None,
    ) -> float:
        """Arm the settle window; returns its deadline.

        With `written` (the body sent) and `prior` (the rep it replaced), an
        update where a written field holds neither value ends the window: no
        echo of this write reads that way, so it was changed at the appliance
        (#1230). That counts only from write_acknowledged on: before it, the
        value may be an older one the cache never saw. A write armed without
        them keeps the whole window.

        An update that `confirm` accepts is applied, and the window stays open
        for a later stale one (#1099). Not while an earlier write without it is
        settling: the update could still hold that one's old value."""
        now = time.monotonic()
        with self._settle_lock:
            self._settle_acked.pop(href, None)
            open_until = self._settle_until.get(href)
            settling = open_until is not None and now < open_until
            if confirm is not None and (not settling or href in self._settle_confirm):
                self._settle_confirm[href] = confirm
            else:
                self._settle_confirm.pop(href, None)
            known = self._settle_echoes.pop(href, None)
            if written is not None and (known is not None or not settling):
                # Values from writes still settling can echo late as well.
                echoes = known if known is not None and settling else {}
                before = _scalar_fields(prior or {})
                for name, value in _scalar_fields(written).items():
                    if name in before:
                        echoes.setdefault(name, set()).update((before[name], value))
                self._settle_echoes[href] = echoes
            deadline = now + settle_s
            self._settle_until[href] = deadline
            return deadline

    def write_acknowledged(self, href: str, armed: float) -> None:
        """The write that armed the window ending at `armed` has landed. A
        newer write's window still waits for its own."""
        with self._settle_lock:
            if self._settle_until.get(href) == armed:
                self._settle_acked[href] = time.monotonic()

    def _changed_at_appliance(self, href: str, rep: dict, read_since: float | None) -> bool:
        """Whether `rep` holds a value no echo of the settling writes could;
        ends the window if so. A value from before the acknowledgement is one
        the write replaced, so it is remembered as an echo instead."""
        with self._settle_lock:
            echoes = self._settle_echoes.get(href)
            if not echoes:
                return False
            fields = _scalar_fields(rep)
            acked = self._settle_acked.get(href)
            if acked is None or (read_since is not None and read_since < acked):
                for f, seen in echoes.items():
                    if f in fields:
                        seen.add(fields[f])
                return False
            if not any(f in fields and fields[f] not in seen for f, seen in echoes.items()):
                return False
            self._settle_until.pop(href, None)
            del self._settle_echoes[href]
            self._settle_confirm.pop(href, None)
            return True

    def _confirms_write(self, href: str, rep: dict) -> bool:
        with self._settle_lock:
            confirm = self._settle_confirm.get(href)
        return confirm is not None and confirm(rep)

    def _echoes_write(self, href: str, rep: dict) -> bool:
        """Whether a push of `rep` may only repeat a write still settling."""
        return self._is_settling(href) and not self._changed_at_appliance(href, rep, None)

    def _note_miss(self, href: str) -> None:
        with self._notify_cond:
            misses = self._stale_sweeps.get(href, 0) + 1
            self._stale_sweeps[href] = misses
            if self._misses_changes(href) and href not in self.fallback_hrefs:
                self.fallback_hrefs.add(href)
                self.log.debug("%s stale on %d sweeps; sub-polling it again", href, misses)

    def _misses_changes(self, href: str) -> bool:
        """Whether the sweep has shown that push doesn't cover `href`. Call
        under _notify_cond."""
        allowed = STALE_SWEEPS_TO_FALLBACK if href in self._pushed_own else 1
        return self._stale_sweeps.get(href, 0) >= allowed

    def settle_deadline(self, href: str) -> float | None:
        with self._settle_lock:
            return self._settle_until.get(href)

    def settle_confirm(self, href: str) -> Callable[[dict], bool] | None:
        with self._settle_lock:
            return self._settle_confirm.get(href)

    def restore_write_pending(
        self,
        href: str,
        previous: float | None,
        armed: float,
        *,
        confirm: Callable[[dict], bool] | None = None,
    ) -> None:
        """Undo the window a refused write armed (`armed`), back to what it
        replaced, `confirm` included. A newer write that has armed its own
        since keeps it."""
        with self._settle_lock:
            if self._settle_until.get(href) != armed:
                return
            if confirm is None:
                self._settle_confirm.pop(href, None)
            else:
                self._settle_confirm[href] = confirm
            if previous is None or previous <= time.monotonic():
                self._settle_until.pop(href, None)
                self._settle_echoes.pop(href, None)
            else:
                self._settle_until[href] = previous

    def _is_settling(self, href: str) -> bool:
        with self._settle_lock:
            until = self._settle_until.get(href)
            if until is None:
                return False
            if time.monotonic() >= until:
                del self._settle_until[href]
                self._settle_echoes.pop(href, None)
                self._settle_confirm.pop(href, None)
                return False
            return True

    def apply(
        self,
        href: str,
        rep: dict,
        source: str,
        *,
        read_since: float | None = None,
        accepted_fields: set[str] | None = None,
    ) -> bool:
        """Gate a StateCache.apply_rep call through the write-settle guard.

        `read_since` is when the read that returned `rep` started. A field a
        notify has carried since then is newer than the read's, so it is left
        out and the rest applied: a door closed mid-sweep otherwise read open
        again until the next sweep (issue #1091).

        `accepted_fields` records the incoming fields written to the cache,
        including values that repeat a previous reading.

        Merges the incoming rep onto whatever's already cached for this
        href rather than handing it to StateCache.apply_rep verbatim --
        apply_rep does a full replace, and Samsung devices don't always
        repeat every field on every update (issue #27: a /mode/vs/0
        OBSERVE notify -- and, on at least one Bespoke fridge, even the
        /device/0 sweep entry for that href -- can carry just `modes`,
        omitting `supportedOptions`/`supportedModes` entirely). A full
        replace would silently wipe fields a select entity's
        exists_fn/options_field gates on the moment one partial update
        comes through, even though nothing about the device's actual
        supported options changed.

        `_is_alarms_href` is the one exception to that merge (issue #348):
        /alarms/vs/0's `items` array is always sent as a complete
        snapshot of every currently-active alarm, never a partial delta
        -- confirmed by a live `read_resource` GET returning `{}` (no
        `items` key at all) the moment a washer's board actually clears
        an alarm, which entity.py already documents as this resource's
        normal no-alarm shape. Merging that `{}` onto the prior rep the
        same way as everywhere else silently kept the stale `items`
        entry forever: an absent key merges as "unchanged" everywhere
        else, but on this href absent specifically means "cleared".
        Every family that exposes an alarm sensor binds this href through
        common.ALARMS, so this is a full replace for all of them, not a
        washer-specific carve-out.

        `apply()` is the sole path StateCache mutations flow through in
        this component (poll, sweep, and OBSERVE notify all funnel here),
        so `_cache_lock` serializes the read-then-write across those
        threads (DTLS reader for notifies, executor threads for poll/
        sweep) -- without it, two concurrent updates for the same href
        could each read the same prior rep and the second writer would
        silently lose the first's fields, reintroducing the exact bug
        this merge fixes.

        `source == 'optimistic'` always bypasses the settle gate below,
        even while this href is already settling from an earlier write.
        Several independent selects can share one href -- issue #9's washer
        packs cycle, detergent, and softener settings onto the same
        /course/vs/0 -- so a second, different write to the same href
        while the first's settle window is still open (up to
        _POST_TIMEOUT_S + _POLL_TIMEOUT_S, tens of seconds -- see
        coordinator.async_send_command) is an expected, normal sequence,
        not a stale echo of the first write. Gating it the same as a
        poll/sweep/observe update would silently drop the user's own
        second selection from the cache until the first write's guard
        happened to expire, i.e. the exact symptom this guard exists to
        prevent, just relocated to whichever write loses the race.
        """
        if (
            source != "optimistic"
            and self._is_settling(href)
            and not self._changed_at_appliance(href, rep, read_since)
            and not self._confirms_write(href, rep)
        ):
            self.log.debug("dropping %s update for %s (settling)", source, href)
            if source == "observe":
                with self._cache_lock:
                    self._dropped_push.add(href)
            return False
        with self._cache_lock:
            prior = self.cache.get(href) or {}
            if (
                href == HREF_AMBIENT_LIGHT
                and source in ("poll", "sweep", "standby")
                and prior.get(AMBIENT_LEVEL_FIELD) is not None
                and AMBIENT_LEVEL_FIELD not in rep
            ):
                # A GET omitting the optional level leaves no new reading.
                rep = {**rep, AMBIENT_LEVEL_FIELD: None}
            if read_since is not None:
                unpushed = self._unpushed(href, rep, read_since)
                if unpushed is None:
                    self.log.debug(
                        "dropping %s update for %s (pushed during the read)", source, href
                    )
                    return False
                rep = unpushed
            if source == "observe":
                now = time.monotonic()
                pushed = self._pushed_at.setdefault(href, {})
                for field_name in rep:
                    pushed[field_name] = now
            self._dropped_push.discard(href)
            # Only held hrefs have pushed fields: every other apply skips the
            # comparison.
            fields = self._partial_fields.get(href)
            unpushed = (
                bool(fields)
                and source not in ("observe", "optimistic")
                and bool(fields & set(_rep_diff(prior, rep)))
            )
            # A stub ({"href"} only, as a /device/0 sweep sends on some
            # fridges) carries no alarm state, so it mustn't wipe the items a
            # sub-poll filled in.
            replace = _is_alarms_href(href) and not is_stub_rep(rep)
            merged = dict(rep) if replace else {**prior, **rep}
            # A notify's options[] carries only the tokens that changed (a
            # washer dial change pushes just ["AvailableDelayTime_87"], issue
            # #579), so merge it by prefix; polls and sweeps read the whole
            # array and still replace it.
            if (
                source == "observe"
                and isinstance(rep.get(_OPTIONS_FIELD), list)
                and isinstance(prior.get(_OPTIONS_FIELD), list)
            ):
                merged[_OPTIONS_FIELD] = merge_options_field(
                    prior[_OPTIONS_FIELD], rep[_OPTIONS_FIELD]
                )
            changed = self.cache.apply_rep(href, merged, source=source)
            if accepted_fields is not None:
                accepted_fields.update(rep)
        if unpushed:
            # A mark left by a session dropped meanwhile is cleared when the
            # next one is held.
            with self._notify_cond:
                self._partial_missed.add(href)
        # Outside the cache lock -- the hook takes locks of its own and
        # never reads the cache back. `source` is passed along rather than
        # filtered here: which sources are worth acting on is the hook's
        # policy, not this manager's.
        if self._on_applied is not None:
            self._on_applied(href, merged, source)
        return changed

    def on_delivery(self, delivery: ObserveDelivery) -> None:
        """Wired as DtlsCoapSession.on_observe_delivery."""
        self.on_notification(delivery.href, delivery.payload, registration=delivery.registration)

    def on_notification(self, href: str, payload: bytes, *, registration: bool = False) -> None:
        """Runs on the DTLS reader thread — must not touch asyncio.

        `registration` marks the reply to the subscription itself. It counts
        toward entering observe mode, but doesn't show that the appliance
        pushes: a range with no internet access answered every subscription
        and then pushed nothing. The echo of our own write shows no more: a
        microwave pushes the fan speed Home Assistant sets, but not one set
        on its panel (#1146). So both take an href off fallback only once
        some href has pushed a change of its own, and never one the sweep has
        shown to miss changes.
        """
        try:
            rep = cbor2.loads(payload)
        except Exception as e:
            self.log.warning("observe %s: cbor decode failed: %s", href, e)
            rep = None
        isolated = False
        with self._notify_cond:
            tap = self._taps.get(href)
            if tap is not None and tap.started is not None:
                # Before the checks below: what was pushed is the point.
                if len(tap.items) < tap.limit:
                    tap.items.append((time.monotonic(), payload if rep is None else rep))
                else:
                    tap.dropped += 1
                isolated = tap.isolate and not (
                    href in self.subscribed_hrefs
                    or href in self._attempting
                    or href in self.partial_hrefs
                )
        if isolated or not isinstance(rep, dict):
            return
        if self._resource_type_mismatch(href, rep):
            return
        own_change = not registration and not self._echoes_write(href, rep)
        with self._notify_cond:
            self._notified.add(href)
            if not registration:
                # The push came after a read that found the change first. A
                # registration reply is no push, so it leaves the mark.
                self._partial_missed.discard(href)
            if own_change:
                self._pushed_own.add(href)
                self._stale_sweeps.pop(href, None)
                if not self._pushes:
                    self._pushes = True
                    # The replies so far count from now on, except where the
                    # sweep has already shown that push misses changes.
                    self.fallback_hrefs = {
                        h
                        for h in self.fallback_hrefs
                        if h not in self._notified or self._misses_changes(h)
                    }
            if self._pushes and not self._misses_changes(href):
                # Snapshot in enter_observe_mode is at the 80% quorum, not the
                # full grace period -- a late first push (blockwise refetch)
                # must drop the href so we don't keep GET-polling a live one.
                self.fallback_hrefs.discard(href)
            self._notify_cond.notify_all()
        self.log.debug("observe %s: %s", "subscribed" if registration else "notify", href)
        self.apply(href, rep, source="observe")

    def _resource_type_mismatch(self, href: str, rep: dict) -> bool:
        """True when a notify's `rt` names a different resource type than the
        one already cached for `href`, so it was filed under the wrong href.

        Observe tokens are one byte and appliances appear to keep observers
        across sessions, so a stale relation can likely share a token with a
        new one -- the best explanation for a CAC cassette logging its
        /wind/direction/vs/0 modes against /mode/vs/0 (issue #509). Such a
        notify says nothing about `href`, so it is dropped before it counts
        as that href's push. Either side lacking `rt` is no evidence.
        """
        rt = rep.get("rt")
        cached_rt = (self.cache.get(href) or {}).get("rt")
        if not isinstance(rt, list) or not isinstance(cached_rt, list):
            return False
        if set(rt) == set(cached_rt):
            return False
        self.log.debug(
            "observe %s: dropping notify with rt %s, cached rt is %s", href, rt, cached_rt
        )
        return True

    def subscribe_hrefs(self, session, hrefs: list[str]) -> set[str]:
        """Register OBSERVE on every href; returns the ones that took.
        Blocking — run in an executor.

        Split from the grace wait below (issue #294) so the coordinator can
        hold its session lock for just these sends -- each is fire-and-forget
        (DtlsCoapSession.subscribe doesn't wait for the device's ack), but
        since smartthings-local 0.1.9 it goes through the session's rate
        limiter, so the hold is now about one limiter interval per href
        (~200ms at the 5 req/s default). Still bounded, unlike the wait,
        which can block for the whole grace period and must not hold a lock
        a command write is also waiting on.
        """
        with self._notify_cond:
            self._notified.clear()
            self._pushes = False
            self._attempting = set(hrefs)
        subscribed: set[str] = set()
        for href in hrefs:
            segs = [s for s in href.strip("/").split("/") if s]
            try:
                session.subscribe(segs)
                subscribed.add(href)
            except Exception as e:
                self.log.warning("subscribe %s failed: %s", href, e)
        return subscribed

    def add_hrefs(self, session, hrefs: list[str]) -> None:
        """Subscribe hrefs that joined after observe mode began (a sub-unit
        that came back mid-run). Blocking. Each stays on the poll cadence
        as a fallback until it pushes, like a subscribed-but-silent href."""
        subscribed: set[str] = set()
        for href in hrefs:
            segs = [s for s in href.strip("/").split("/") if s]
            try:
                session.subscribe(segs)
                subscribed.add(href)
            except Exception as e:
                self.log.warning("subscribe %s failed: %s", href, e)
        self.subscribed_hrefs = self.subscribed_hrefs | subscribed
        with self._notify_cond:
            self.fallback_hrefs = self.fallback_hrefs | set(hrefs)

    def await_observe_notifies(
        self,
        subscribed: set[str],
        grace_period_s: float = GRACE_PERIOD_S,
        success_fraction: float = SUCCESS_FRACTION,
    ) -> bool:
        """Blocking — waits up to `grace_period_s`, returning early once
        `success_fraction` of `subscribed` have notified. Touches no
        session; safe to run without holding a session lock."""
        if not subscribed:
            return False

        def _fraction_reached() -> bool:
            return len(set(self._notified) & subscribed) / len(subscribed) >= success_fraction

        with self._notify_cond:
            return self._notify_cond.wait_for(_fraction_reached, timeout=grace_period_s)

    def enter_observe_mode(self, session, subscribed: set[str]) -> None:
        """Commit a successful attempt. Caller must have re-confirmed
        `session` is still the live one under its session lock (issue
        #294) -- committing against a session a reconnect already replaced
        would claim observe mode with nothing left to notice it's dead."""
        self.subscribed_hrefs = set(subscribed)
        # Issue #92: subscribed-but-silent hrefs are counted as covered by
        # push if we drop this, but they never emit a notify. Keep them on
        # the poll cadence via fallback_hrefs (otherwise idle in observe).
        # Same lock as on_notification's discard so a notify in this window
        # cannot land on a set object that is about to be replaced.
        with self._notify_cond:
            covered = self._notified if self._pushes else set()
            self.fallback_hrefs = {
                h for h in subscribed if h not in covered or self._misses_changes(h)
            }
            self._attempting = set()
        self._set_mode(MODE_OBSERVE)
        self.start_refresh_task(session)

    def abandon_observe_attempt(self) -> None:
        """Drop a failed or stale attempt: no subscriptions worth keeping."""
        self._stop_refresh_task()
        self.subscribed_hrefs = set()
        with self._notify_cond:
            self._attempting = set()
        self._set_mode(MODE_POLL)

    def try_enter_observe_mode(
        self,
        session,
        hrefs: list[str],
        grace_period_s: float = GRACE_PERIOD_S,
        success_fraction: float = SUCCESS_FRACTION,
    ) -> bool:
        """Blocking — subscribes to every href then waits up to
        `grace_period_s`, returning early once `success_fraction` of hrefs
        have notified. Caller must run this in an executor, never on the
        event loop.

        Single-threaded convenience wrapper around the phase split above
        (subscribe_hrefs / await_observe_notifies / enter_observe_mode /
        abandon_observe_attempt) for callers -- direct and most existing
        tests -- that don't need the lock-scoping those phases exist for."""
        subscribed = self.subscribe_hrefs(session, hrefs)
        if not subscribed:
            self.abandon_observe_attempt()
            return False
        if self.await_observe_notifies(subscribed, grace_period_s, success_fraction):
            self.enter_observe_mode(session, subscribed)
            return True
        self.abandon_observe_attempt()
        return False

    def enter_partial_mode(self, session, hrefs: Mapping[str, Collection[str]]) -> set[str]:
        """OBSERVE `hrefs` (href -> the fields whose changes it pushes) on
        `session` once, outside observe mode; returns the ones held. Blocking.
        Polling goes on unchanged; a push only lands sooner. A session already
        tried is left as it is, refusals included, except that the relations
        are registered again after a read finds a pushed field changed without
        a push (see _rehold_missed). The relations last until drop_partial:
        the session's close sends their deregisters."""
        if session is self._partial_session:
            self._rehold_missed(session)
            return set(self.partial_hrefs)
        if not hrefs or not getattr(session, "supports_observe", False):
            return set()
        self._partial_session = session
        held: set[str] = set()
        for href in hrefs:
            try:
                session.subscribe(_segments(href))
            except Exception as e:
                self.log.debug("subscribe %s failed: %s", href, e)
            else:
                held.add(href)
        with self._notify_cond:
            self._partial_fields = {href: frozenset(hrefs[href]) for href in held}
            self.partial_hrefs = frozenset(held)
            self._partial_missed.clear()
            self._partial_reheld_at.clear()
        if held:
            self._set_mode(MODE_PARTIAL)
        return held

    def _rehold_missed(self, session) -> None:
        """Register every held href again once a read found a pushed field
        changed unpushed: another observer (the SmartThings cloud
        reconnecting) replaced ours. All of them, since an href with no
        pushed fields is never found missed. At most once per
        PARTIAL_REHOLD_S per missed href. Blocking."""
        now = time.monotonic()
        with self._notify_cond:
            due = sorted(
                href
                for href in self._partial_missed
                if href not in self._partial_reheld_at
                or now - self._partial_reheld_at[href] >= PARTIAL_REHOLD_S
            )
            if not due:
                return
            hrefs = sorted(self.partial_hrefs)
            self._partial_missed.clear()
            for href in hrefs:
                self._partial_reheld_at[href] = now
        self.log.debug(
            "no push for a change on %s; observing %s again", ", ".join(due), ", ".join(hrefs)
        )
        try:
            session.refresh_observes([_segments(href) for href in hrefs])
        except Exception as e:
            self.log.debug("observing %s again failed: %s", ", ".join(hrefs), e)

    def leave_partial_mode(self) -> None:
        """Deregister the partial relations on their still-open session.
        Blocking."""
        session = self._partial_session
        for href in sorted(self.partial_hrefs):
            try:
                session.unsubscribe(_segments(href))
            except Exception as e:
                self.log.debug("unsubscribe %s failed: %s", href, e)
        self.drop_partial()

    def drop_partial(self) -> None:
        """Forget the partial relations; their session has closed."""
        with self._notify_cond:
            self.partial_hrefs = frozenset()
            self._partial_fields = {}
        self._partial_session = None
        if self.mode == MODE_PARTIAL:
            self._set_mode(MODE_POLL)

    def _set_mode(self, mode: str) -> None:
        if mode != self.mode:
            # Partial mode follows every TV session, so its transitions are routine.
            level = logging.DEBUG if MODE_PARTIAL in (mode, self.mode) else logging.INFO
            self.log.log(level, "observe-mode transition: %s -> %s", self.mode, mode)
            self.mode = mode
            self.last_mode_change_ts = time.monotonic()
            self.last_mode_change_wall = time.time()

    def _unpushed(self, href: str, rep: dict, since: float) -> dict | None:
        """`rep` without the fields a push has carried since `since`, or None
        when that leaves no state to apply. Call under _cache_lock."""
        pushed = self._pushed_at.get(href)
        fresh = {f for f, at in pushed.items() if at >= since} if pushed else set()
        if not fresh:
            return rep
        # Always a whole snapshot (see apply), so part of one would clear
        # the alarms the push left out.
        if _is_alarms_href(href):
            return None
        rest = {f: v for f, v in rep.items() if f not in fresh}
        return rest if set(rest) - _META_FIELDS else None

    def log_sweep_discrepancies(
        self, sweep_resources: dict[str, dict], read_since: float | None = None
    ) -> bool:
        """Log any subscribed href where the safety-net sweep disagrees
        with the cache, on fields present in both reps (see `_rep_diff`
        for why only shared fields count). Returns True if any
        discrepancy was found (False if not in observe mode).

        An href found stale `STALE_SWEEPS_TO_FALLBACK` times since it last
        pushed a change of its own joins `fallback_hrefs`, the same as one
        that never pushed (issue #92): it has gone quiet, like a range's
        /temperatures/vs/0 through a preheat (issue #507). A clean sweep in
        between doesn't restart the count. It only says nothing changed, and
        a value that changes once a minute gives one every other time (#406).

        This never changes mode or subscriptions. The sweep already
        re-applies the full /device/0 result to the cache every cycle
        regardless of mode, so a missed notify never leaves data stale
        beyond one sweep interval — there's nothing to correct here. And
        a still-live OBSERVE session should never be torn down over a
        data-drift inference: some resources (e.g. an alarm's derived
        "triggeredTime") appear to update without ever emitting a notify
        even when the channel is otherwise perfectly healthy, so treating
        a mismatch as proof of channel death produces false positives.
        Downgrading also throws away working push coverage for every
        *other* subscribed href just to react to one that isn't the
        problem.

        The return value lets the caller respond more cheaply: without
        an activity signal there's no way to tell "idle device, healthy
        channel, nothing to notify about" from "dead channel, nothing
        gets through" — both look the same here. So instead of guessing,
        the coordinator uses a discrepancy as a trigger for extra hot/warm
        subpolls this cycle (see `_run_subpolls`'s `force` parameter) —
        a bounded, self-limiting response to a channel that's gone silent
        for a reason OTHER than a reconnect (e.g. the device's OBSERVE
        relay loses its internet connection while the local DTLS session
        stays up), without tearing down subscriptions that will recover
        on their own once notifies resume.
        """
        if self.mode != MODE_OBSERVE:
            return False
        found = False
        for href in self.subscribed_hrefs:
            if href not in sweep_resources or self._is_settling(href):
                continue
            cached = self.cache.get(href)
            if cached is None:
                continue
            swept = sweep_resources[href]
            if read_since is not None:
                # Fields pushed during the sweep are newer; see apply().
                with self._cache_lock:
                    swept = self._unpushed(href, swept, read_since)
                if swept is None:
                    continue
            if _is_alarms_href(href):
                cached, swept = _without_alarm_times(cached), _without_alarm_times(swept)
            diff = _rep_diff(cached, swept)
            if not diff:
                continue
            with self._cache_lock:
                dropped = href in self._dropped_push
            if not dropped:
                self._note_miss(href)
            found = True
            self.log.debug(
                "observe missed a change on %s (sweep disagrees with cache): %s",
                href,
                diff,
            )
        return found

    def downgrade_to_poll(self) -> None:
        self.fallback_hrefs = set(self.subscribed_hrefs)
        self.subscribed_hrefs = set()
        self._stop_refresh_task()
        self._set_mode(MODE_POLL)

    def start_refresh_task(self, session) -> None:
        self._stop_refresh_task()
        paths = [tuple(h.strip("/").split("/")) for h in self.subscribed_hrefs]
        self._refresh_task = ObserveRefreshTask(
            session,
            paths,
            interval_s=REFRESH_INTERVAL_S,
            logger=self.log,
        )
        self._refresh_stop = threading.Event()
        self._refresh_thread = threading.Thread(
            target=self._refresh_task.run_forever,
            args=(self._refresh_stop,),
            daemon=True,
            name="localthings-observe-refresh",
        )
        self._refresh_thread.start()

    def _stop_refresh_task(self) -> threading.Thread | None:
        if self._refresh_stop is not None:
            self._refresh_stop.set()
        thread = self._refresh_thread
        self._refresh_thread = None
        self._refresh_task = None
        self._refresh_stop = None
        return thread

    def close(self) -> None:
        """Stop the refresh thread and wait for it. Blocks for as long as an
        in-flight refresh takes, so call it off the event loop."""
        thread = self._stop_refresh_task()
        if thread is not None and thread is not threading.current_thread():
            thread.join(REFRESH_JOIN_TIMEOUT_S)
