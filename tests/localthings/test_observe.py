"""Tests for ObserveManager: write-settle guard and mode defaults."""

from __future__ import annotations

import threading
import time

import cbor2
from smartthings_local.ocf.state_cache import StateCache
from smartthings_local.protocol.dtls_session import ObserveDelivery

from custom_components.localthings.observe import (
    MODE_POLL,
    STALE_SWEEPS_TO_FALLBACK,
    ObserveManager,
    _rep_diff,
)


class _NullDescriptor:
    def on_observation(self, state, href, rep):
        return None


def _manager() -> ObserveManager:
    return ObserveManager(StateCache(_NullDescriptor()))


def test_starts_in_poll_mode():
    mgr = _manager()
    assert mgr.mode == MODE_POLL


def test_apply_writes_through_when_not_settling():
    mgr = _manager()
    assert mgr.apply("/oven/vs/0", {"a": 1}, source="poll") is True
    assert mgr.cache.get("/oven/vs/0") == {"a": 1}


def test_apply_merges_partial_update_onto_prior_rep():
    """Regression test for issue #27: a Bespoke fridge's /mode/vs/0 notify
    (and even a later sweep entry for that href) can carry only `modes`,
    omitting `supportedOptions` entirely. A full replace would wipe
    `supportedOptions` from the cache the moment that partial update
    arrives, even though the device's supported options didn't change --
    which is exactly what made the flex-zone select disappear."""
    mgr = _manager()
    full = {
        "x.com.samsung.da.modes": ["CVN_CONVERTIBLE_ZONE", "CV_FDR_MEAT"],
        "x.com.samsung.da.supportedOptions": ["CV_FDR_WINE", "CV_FDR_MEAT"],
    }
    mgr.apply("/mode/vs/0", full, source="poll")

    partial = {"x.com.samsung.da.modes": ["CVN_CONVERTIBLE_ZONE", "WATERFILTER_ENABLE"]}
    mgr.apply("/mode/vs/0", partial, source="observe")

    cached = mgr.cache.get("/mode/vs/0")
    assert cached is not None
    assert cached["x.com.samsung.da.modes"] == ["CVN_CONVERTIBLE_ZONE", "WATERFILTER_ENABLE"]
    assert cached["x.com.samsung.da.supportedOptions"] == ["CV_FDR_WINE", "CV_FDR_MEAT"]


_WASHER_OPTIONS = [
    "Course_1B",
    "AvailableDelayTime_87",
    "DetergentLevelCtrl_2",
    "SoftenerLevelCtrl_2",
    "BubbleSoak_Off",
    "DrumCleanLog_2026-09-30T10:00:00",
]


def test_observe_notify_merges_partial_options_by_prefix():
    """Issue #579: on a dial change a washer's /course/vs/0 notify carries
    only the tokens that changed. Replacing the cached array with it wiped
    Course_ and every sibling setting until the next sweep."""
    mgr = _manager()
    mgr.apply("/course/vs/0", {"x.com.samsung.da.options": list(_WASHER_OPTIONS)}, source="poll")

    mgr.apply(
        "/course/vs/0", {"x.com.samsung.da.options": ["AvailableDelayTime_25"]}, source="observe"
    )
    mgr.apply("/course/vs/0", {"x.com.samsung.da.options": ["Course_1E"]}, source="observe")

    cached = mgr.cache.get("/course/vs/0")
    assert cached is not None
    options = cached["x.com.samsung.da.options"]
    assert options == [
        "Course_1E",
        "AvailableDelayTime_25",
        "DetergentLevelCtrl_2",
        "SoftenerLevelCtrl_2",
        "BubbleSoak_Off",
        "DrumCleanLog_2026-09-30T10:00:00",
    ]


def test_poll_still_replaces_the_whole_options_array():
    """A poll or sweep reads the complete array, so a token the device has
    dropped (one the new course doesn't support) must go with it."""
    mgr = _manager()
    mgr.apply("/course/vs/0", {"x.com.samsung.da.options": list(_WASHER_OPTIONS)}, source="poll")

    mgr.apply(
        "/course/vs/0",
        {"x.com.samsung.da.options": ["Course_22", "SoftenerLevelCtrl_2"]},
        source="poll",
    )

    cached = mgr.cache.get("/course/vs/0")
    assert cached is not None
    assert cached["x.com.samsung.da.options"] == ["Course_22", "SoftenerLevelCtrl_2"]


def test_apply_fully_replaces_alarms_href_instead_of_merging():
    """Regression test for issue #348: /alarms/vs/0's `items` array is a
    complete snapshot of every currently-active alarm, not a partial field
    update like /mode/vs/0 (issue #27). A washer's board reports a cleared
    alarm by omitting `items` entirely -- a live read_resource GET showed
    `{}` -- so merging that onto the prior rep (as every other href does)
    left the stale ErrorCode_DC entry in the cache forever. This must
    instead behave like a full replace: the empty rep wins outright."""
    mgr = _manager()
    active = {
        "x.com.samsung.da.items": [
            {"x.com.samsung.da.code": "ErrorCode_DC", "x.com.samsung.da.state": "Created"}
        ]
    }
    mgr.apply("/alarms/vs/0", active, source="poll")
    assert mgr.cache.get("/alarms/vs/0") == active

    cleared = mgr.apply("/alarms/vs/0", {}, source="poll")

    assert cleared is True
    assert mgr.cache.get("/alarms/vs/0") == {}


def test_alarms_stub_does_not_wipe_cached_items():
    """A /device/0 sweep on stub-only fridges sends /alarms/vs/0 as a bare
    {"href"}: "exists, not fetched", not "cleared". Replacing the cache with
    it made a firing alarm flip to "none" on every sweep."""
    mgr = _manager()
    active = {
        "x.com.samsung.da.items": [
            {"x.com.samsung.da.code": "ErrorCode_DC", "x.com.samsung.da.state": "Created"}
        ]
    }
    mgr.apply("/alarms/vs/0", active, source="poll")
    mgr.apply("/alarms/vs/0", {"href": "/alarms/vs/0"}, source="poll")
    cached = mgr.cache.get("/alarms/vs/0") or {}
    assert cached.get("x.com.samsung.da.items") == active["x.com.samsung.da.items"]


def test_apply_fully_replaces_alarms_href_for_subdevice_shapes():
    """The same full-replace behavior must hold for both hrefs
    `Subdevice.to_actual` can produce: an indexed subdevice renumbers only
    the trailing '0' (/alarms/vs/1), and a prefixed one prepends a UUID
    (/<uuid>/alarms/vs/0) -- neither ever touches the 'alarms/vs' stem
    itself (registry/subdevices.py)."""
    for href in ("/alarms/vs/1", "/6c2dff6d-ee5c-dad1-6a5e-000000000001/alarms/vs/0"):
        mgr = _manager()
        mgr.apply(
            href,
            {"x.com.samsung.da.items": [{"x.com.samsung.da.code": "ErrorCode_UB"}]},
            source="poll",
        )

        cleared = mgr.apply(href, {}, source="poll")

        assert cleared is True
        assert mgr.cache.get(href) == {}


def test_apply_drops_update_during_settle_window():
    mgr = _manager()
    mgr.cache.apply_rep("/oven/vs/0", {"a": 1}, source="seed")
    mgr.mark_write_pending("/oven/vs/0", settle_s=1.0)

    result = mgr.apply("/oven/vs/0", {"a": 2}, source="poll")

    assert result is False
    assert mgr.cache.get("/oven/vs/0") == {"a": 1}


def test_an_update_confirming_the_write_passes_the_settle_window():
    """Progress sits on the href Start writes, so it stayed idle for the whole
    window (#1099). A stale read still can't undo the press."""
    mgr = _manager()
    href = "/operational/state/vs/0"
    mgr.cache.apply_rep(href, {"state": "Ready", "progress": "None"}, source="seed")
    mgr.apply(href, {"state": "Run"}, source="optimistic")
    mgr.mark_write_pending(href, settle_s=30.0, confirm=lambda rep: rep["state"] == "Run")

    assert mgr.apply(href, {"state": "Ready", "progress": "None"}, source="poll") is False
    assert mgr.apply(href, {"state": "Run", "progress": "Drying"}, source="observe") is True
    assert mgr.cache.get(href) == {"state": "Run", "progress": "Drying"}
    assert mgr.apply(href, {"state": "Ready", "progress": "None"}, source="poll") is False

    # A later write without it holds everything back again.
    mgr.mark_write_pending(href, settle_s=30.0)
    assert mgr.apply(href, {"state": "Run", "progress": "Cooling"}, source="poll") is False


def test_a_confirmed_press_keeps_an_earlier_writes_value():
    """A delay set just before Start: the confirming read may still hold the
    old delay, so nothing passes until both have settled."""
    mgr = _manager()
    href = "/operational/state/vs/0"
    mgr.cache.apply_rep(href, {"state": "Ready", "delay": "0"}, source="seed")
    mgr.apply(href, {"delay": "5"}, source="optimistic")
    mgr.mark_write_pending(href, settle_s=30.0)
    mgr.apply(href, {"state": "Run"}, source="optimistic")
    for _ in range(2):  # a resend after a reconnect arms it again
        mgr.mark_write_pending(href, settle_s=30.0, confirm=lambda rep: rep["state"] == "Run")
        assert mgr.apply(href, {"state": "Run", "delay": "0"}, source="poll") is False
    assert mgr.cache.get(href) == {"state": "Run", "delay": "5"}


def test_a_refused_press_gives_back_the_earlier_confirmation():
    """Pause refused right after Start: Start's updates still pass, and
    Pause's don't."""
    mgr = _manager()
    href = "/operational/state/vs/0"
    mgr.mark_write_pending(href, settle_s=30.0, confirm=lambda rep: rep["state"] == "Run")
    previous, confirm = mgr.settle_deadline(href), mgr.settle_confirm(href)
    armed = mgr.mark_write_pending(href, settle_s=30.0, confirm=lambda rep: rep["state"] == "Pause")
    mgr.restore_write_pending(href, previous, armed, confirm=confirm)

    assert mgr.apply(href, {"state": "Pause"}, source="poll") is False
    assert mgr.apply(href, {"state": "Run", "progress": "Wash"}, source="poll") is True


def test_apply_optimistic_bypasses_an_in_progress_settle_window():
    """Regression for issue #9: /course/vs/0 backs several independent
    washer selects (cycle, detergent quantity, softener quantity, ...).
    Picking a second one while the first's settle window is still open
    (now sized to tens of seconds -- see coordinator._POST_TIMEOUT_S/
    _POLL_TIMEOUT_S) is a normal sequence, not a stale echo of the first
    write, and must land in the cache immediately -- not get silently
    dropped by a guard that exists to protect optimistic writes, not
    suppress them."""
    mgr = _manager()
    mgr.cache.apply_rep("/course/vs/0", {"Course": "1C", "Detergent": "1"}, source="seed")
    mgr.mark_write_pending("/course/vs/0", settle_s=30.0)

    result = mgr.apply("/course/vs/0", {"Detergent": "2"}, source="optimistic")

    assert result is True
    assert mgr.cache.get("/course/vs/0") == {"Course": "1C", "Detergent": "2"}

    # A poll/sweep/observe update racing in right behind it is still
    # gated -- the second write's own guard (re-armed by mark_write_pending,
    # not exercised directly here) is what protects it going forward.
    assert mgr.apply("/course/vs/0", {"Detergent": "1"}, source="poll") is False


def test_a_refused_write_keeps_an_earlier_writes_settle_window():
    mgr = _manager()
    mgr.cache.apply_rep("/oven/vs/0", {"a": 1}, source="seed")
    mgr.mark_write_pending("/oven/vs/0", settle_s=30.0)
    previous = mgr.settle_deadline("/oven/vs/0")
    armed = mgr.mark_write_pending("/oven/vs/0", settle_s=30.0)

    mgr.restore_write_pending("/oven/vs/0", previous, armed)

    assert mgr.settle_deadline("/oven/vs/0") == previous


def test_a_refused_write_alone_ends_its_settle_window():
    mgr = _manager()
    mgr.cache.apply_rep("/oven/vs/0", {"a": 1}, source="seed")
    armed = mgr.mark_write_pending("/oven/vs/0", settle_s=30.0)

    mgr.restore_write_pending("/oven/vs/0", None, armed)

    assert mgr.apply("/oven/vs/0", {"a": 2}, source="poll") is True


def test_a_refused_write_leaves_a_newer_writes_settle_window():
    """Two writes queued on one href: the first is refused after the second
    armed its window, which must survive."""
    mgr = _manager()
    first = mgr.mark_write_pending("/oven/vs/0", settle_s=30.0)
    second = mgr.mark_write_pending("/oven/vs/0", settle_s=31.0)

    mgr.restore_write_pending("/oven/vs/0", None, first)

    assert mgr.settle_deadline("/oven/vs/0") == second


def test_apply_accepts_update_after_settle_window_elapses():
    mgr = _manager()
    mgr.mark_write_pending("/oven/vs/0", settle_s=0.05)
    time.sleep(0.1)

    result = mgr.apply("/oven/vs/0", {"a": 2}, source="poll")

    assert result is True
    assert mgr.cache.get("/oven/vs/0") == {"a": 2}


class _FakeSession:
    """Minimal stand-in for DtlsCoapSession.subscribe(), for observe tests.

    `notify_after_subscribe` maps href -> cbor-encodable rep. Call
    `subscribe()` records the href; the test then calls
    `mgr.on_notification(href, payload)` itself to simulate delivery,
    since real notify delivery is async/threaded in production.
    """

    def __init__(self):
        self.subscribed: list[str] = []
        self.fail_hrefs: set[str] = set()

    def subscribe(self, path_segs):
        href = "/" + "/".join(path_segs)
        if href in self.fail_hrefs:
            raise ConnectionError("subscribe failed")
        self.subscribed.append(href)
        return b"\x01"


def test_try_enter_observe_mode_succeeds_when_all_hrefs_notify(monkeypatch):
    mgr = _manager()
    session = _FakeSession()
    hrefs = ["/oven/vs/0", "/power/vs/0"]

    subscribe = session.subscribe

    def subscribe_and_notify(path_segs):
        token = subscribe(path_segs)
        mgr.on_notification("/" + "/".join(path_segs), cbor2.dumps({"x": 1}))
        return token

    monkeypatch.setattr(session, "subscribe", subscribe_and_notify)

    try:
        entered = mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0)

        assert entered is True
        assert mgr.mode == "observe"
        assert mgr.subscribed_hrefs == set(hrefs)
        assert mgr.fallback_hrefs == set()
    finally:
        mgr.close()


def test_try_enter_observe_mode_falls_back_when_no_notifies_arrive():
    mgr = _manager()
    session = _FakeSession()
    hrefs = ["/oven/vs/0", "/power/vs/0"]

    entered = mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0.01)

    assert entered is False
    assert mgr.mode == "poll"
    assert mgr.subscribed_hrefs == set()


def test_try_enter_observe_mode_falls_back_when_subscribe_fails_for_all():
    mgr = _manager()
    session = _FakeSession()
    session.fail_hrefs = {"/oven/vs/0", "/power/vs/0"}
    hrefs = ["/oven/vs/0", "/power/vs/0"]

    entered = mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0.01)

    assert entered is False
    assert mgr.mode == "poll"


def test_enter_observe_mode_keeps_silent_hrefs_on_fallback():
    """Issue #92: subscribed hrefs that never notified stay on the poll
    cadence via fallback_hrefs, rather than being treated as push-covered."""
    mgr = _manager()
    session = _FakeSession()
    subscribed = {"/a/vs/0", "/b/vs/0", "/c/vs/0"}
    mgr.on_notification("/a/vs/0", cbor2.dumps({"x": 1}))
    mgr.on_notification("/b/vs/0", cbor2.dumps({"x": 1}))
    try:
        mgr.enter_observe_mode(session, subscribed)
        assert mgr.mode == "observe"
        assert mgr.subscribed_hrefs == subscribed
        assert mgr.fallback_hrefs == {"/c/vs/0"}
    finally:
        mgr.close()


def test_on_notification_drops_href_from_fallback():
    """A late first notify (after the 80% snapshot) self-corrects
    fallback_hrefs so a slow-but-pushing href is not polled for the rest
    of the session -- multi-block resources being the reliable victim."""
    mgr = _manager()
    session = _FakeSession()
    subscribed = {"/a/vs/0", "/b/vs/0", "/c/vs/0"}
    mgr.on_notification("/a/vs/0", cbor2.dumps({"x": 1}))
    mgr.on_notification("/b/vs/0", cbor2.dumps({"x": 1}))
    try:
        mgr.enter_observe_mode(session, subscribed)
        assert mgr.fallback_hrefs == {"/c/vs/0"}
        mgr.on_notification("/c/vs/0", cbor2.dumps({"x": 1}))
        assert mgr.fallback_hrefs == set()
    finally:
        mgr.close()


class _AnsweringSession(_FakeSession):
    """Answers every subscription with the current rep, as a server must
    (RFC 7641), and pushes nothing by itself. `unanswered` hrefs stay silent."""

    def __init__(self, mgr: ObserveManager, unanswered: set[str] | None = None) -> None:
        super().__init__()
        self._mgr = mgr
        self._unanswered = unanswered or set()

    def subscribe(self, path_segs):
        token = super().subscribe(path_segs)
        href = "/" + "/".join(path_segs)
        if href not in self._unanswered:
            self.deliver(href, {"x": 0}, registration=True)
        return token

    def deliver(self, href: str, rep: dict, *, registration: bool = False) -> None:
        self._mgr.on_delivery(ObserveDelivery(href, cbor2.dumps(rep), registration=registration))


def test_an_appliance_that_only_answers_keeps_every_href_on_fallback():
    """A range with no internet access answers every subscription, then pushes
    nothing. Reading the replies as pushes left its door to the 30 s sweep,
    which missed openings of 5 to 10 s."""
    mgr = _manager()
    session = _AnsweringSession(mgr)
    hrefs = ["/doors/vs/0", "/power/vs/0"]
    try:
        assert mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0) is True
        assert mgr.mode == "observe"
        assert mgr.cache.get("/doors/vs/0") == {"x": 0}
        assert mgr.fallback_hrefs == set(hrefs)

        # The 6-hourly refresh registers again, which is no push either.
        session.deliver("/doors/vs/0", {"x": 0}, registration=True)
        assert mgr.fallback_hrefs == set(hrefs)
    finally:
        mgr.close()


def test_one_pushed_change_takes_every_answered_href_off_fallback():
    """One push shows that the appliance pushes, so an href that rarely
    changes isn't sub-polled for the whole session."""
    mgr = _manager()
    session = _AnsweringSession(mgr, unanswered={"/late/vs/0"})
    hrefs = ["/doors/vs/0", "/power/vs/0", "/late/vs/0"]
    try:
        mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0, success_fraction=0.5)
        session.deliver("/doors/vs/0", {"x": 1})
        assert mgr.fallback_hrefs == {"/late/vs/0"}

        # From here a reply is trusted as it arrives.
        session.deliver("/late/vs/0", {"x": 0}, registration=True)
        assert mgr.fallback_hrefs == set()
    finally:
        mgr.close()


def test_a_change_pushed_before_observe_mode_begins_counts():
    mgr = _manager()
    session = _AnsweringSession(mgr)
    hrefs = ["/doors/vs/0", "/power/vs/0"]
    try:
        subscribed = mgr.subscribe_hrefs(session, hrefs)
        session.deliver("/doors/vs/0", {"x": 1})
        mgr.enter_observe_mode(session, subscribed)
        assert mgr.fallback_hrefs == set()
    finally:
        mgr.close()


def test_first_push_leaves_an_href_the_sweep_keeps_finding_stale_on_fallback():
    mgr = _manager()
    session = _AnsweringSession(mgr)
    hrefs = ["/doors/vs/0", "/power/vs/0", "/temperatures/vs/0"]
    try:
        mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0)
        for _ in range(2):
            mgr.log_sweep_discrepancies({"/temperatures/vs/0": {"x": 9}})
        session.deliver("/doors/vs/0", {"x": 1})
        assert mgr.fallback_hrefs == {"/temperatures/vs/0"}

        session.deliver("/temperatures/vs/0", {"x": 9})
        assert mgr.fallback_hrefs == set()
    finally:
        mgr.close()


def test_a_push_on_the_last_subscription_is_no_evidence_for_the_next():
    """A reconnect subscribes afresh, and the appliance may have lost its
    internet access in between."""
    mgr = _manager()
    session = _AnsweringSession(mgr)
    hrefs = ["/doors/vs/0", "/power/vs/0"]
    try:
        mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0)
        session.deliver("/doors/vs/0", {"x": 1})
        assert mgr.fallback_hrefs == set()

        mgr.downgrade_to_poll()
        mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0)
        assert mgr.fallback_hrefs == set(hrefs)
    finally:
        mgr.close()


def test_try_enter_observe_mode_meets_success_fraction_with_partial_notifies():
    mgr = _manager()
    session = _FakeSession()
    hrefs = ["/a/vs/0", "/b/vs/0", "/c/vs/0", "/d/vs/0"]

    def _notify_partial():
        # Simulate partial notifications arriving during grace period
        time.sleep(0.005)
        for href in hrefs[:3]:  # 3/4 = 0.75
            mgr.on_notification(href, cbor2.dumps({"x": 1}))

    notifier = threading.Thread(target=_notify_partial, daemon=True)
    notifier.start()

    try:
        entered = mgr.try_enter_observe_mode(
            session,
            hrefs,
            grace_period_s=0.02,
            success_fraction=0.7,
        )
        notifier.join()

        assert entered is True
        assert mgr.mode == "observe"
        assert mgr.fallback_hrefs == {hrefs[3]}
    finally:
        mgr.close()


def test_on_notification_ignores_malformed_cbor():
    mgr = _manager()
    mgr.on_notification("/oven/vs/0", b"\xff\xff\xff not cbor")
    assert mgr.cache.get("/oven/vs/0") is None


def test_try_enter_observe_mode_clears_stale_notifications_on_retry():
    """Regression test: verify second call to try_enter_observe_mode() doesn't
    get polluted by notifications from the first call. This happens in real
    usage when poll-only mode periodically retries entering observe mode."""
    mgr = _manager()
    session = _FakeSession()
    hrefs = ["/a/vs/0", "/b/vs/0"]

    try:
        # First call: all hrefs notify -> succeeds and enters observe mode
        def _notify_all_first():
            time.sleep(0.005)
            for href in hrefs:
                mgr.on_notification(href, cbor2.dumps({"x": 1}))

        notifier1 = threading.Thread(target=_notify_all_first, daemon=True)
        notifier1.start()
        entered = mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0.02)
        notifier1.join()
        assert entered is True
        assert mgr.mode == "observe"

        # Second call: retry with same hrefs, but only one notifies.
        # Without the fix (missing self._notified.clear()), the old notifications
        # would leak in, making this appear successful (2/2 instead of 1/2).
        # With the fix, it should fail because only 1/2 < 0.8.
        session.subscribed = []  # reset for clean test

        def _notify_partial_second():
            time.sleep(0.005)
            mgr.on_notification(hrefs[0], cbor2.dumps({"x": 2}))  # only one notifies

        notifier2 = threading.Thread(target=_notify_partial_second, daemon=True)
        notifier2.start()
        entered = mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0.02)
        notifier2.join()

        assert entered is False
        assert mgr.mode == "poll"
        assert mgr.subscribed_hrefs == set()
    finally:
        mgr.close()


def test_log_sweep_discrepancies_noop_when_not_in_observe_mode(caplog):
    mgr = _manager()
    with caplog.at_level("DEBUG"):
        mgr.log_sweep_discrepancies({"/oven/vs/0": {"a": 2}})
    assert "observe missed a change" not in caplog.text


def test_log_sweep_discrepancies_never_changes_mode():
    """A sweep/cache mismatch is diagnostic-only — a still-live OBSERVE
    session is never torn down over a data-drift inference. The 30s sweep
    already re-applies the authoritative state to the cache regardless of
    mode, so there's nothing a downgrade would fix; it would only throw
    away working push coverage on every other subscribed href."""
    mgr = _manager()
    session = _FakeSession()
    hrefs = ["/oven/vs/0", "/power/vs/0"]

    def _notify_during_grace_period():
        time.sleep(0.005)
        for href in hrefs:
            mgr.on_notification(href, cbor2.dumps({"a": 1}))

    notifier = threading.Thread(target=_notify_during_grace_period, daemon=True)
    notifier.start()

    try:
        mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0.02)
        notifier.join()
        assert mgr.mode == "observe"

        # Sweep sees values the cache never got via notify on BOTH hrefs.
        mgr.log_sweep_discrepancies({hrefs[0]: {"a": 2}, hrefs[1]: {"a": 2}})

        assert mgr.mode == "observe"
    finally:
        mgr.close()


def _observing(mgr: ObserveManager, hrefs: list[str]) -> None:
    """Enter observe mode with every href having pushed once."""
    for href in hrefs:
        mgr.on_notification(href, cbor2.dumps({"t": 0}))
    mgr.enter_observe_mode(_FakeSession(), set(hrefs))
    assert mgr.fallback_hrefs == set()


def _sweep(mgr: ObserveManager, resources: dict[str, dict]) -> None:
    """What the coordinator does with each sweep: compare, then apply."""
    mgr.log_sweep_discrepancies(resources)
    for href, rep in resources.items():
        mgr.apply(href, rep, source="sweep")


def test_an_alarm_re_stamped_with_no_change_is_not_a_missed_notify():
    """An 8-unit MIM-H04N kit re-stamps each alarm's triggeredTime every few
    seconds with the same alarms. Counting that as a miss forced a full
    hot/warm sub-poll every cycle and put the href back on fallback."""
    mgr = _manager()
    href = "/0a1b2c3d-0000-4000-8000-000001200007/alarms/vs/0"
    _observing(mgr, [href])

    def alarms(stamp: str) -> dict:
        return {
            "x.com.samsung.da.items": [
                {
                    "x.com.samsung.da.code": "FilterAlarm_Off",
                    "x.com.samsung.da.triggeredTime": stamp,
                }
            ]
        }

    try:
        mgr.apply(href, alarms("2026-11-26 10:13:25"), source="poll")
        for stamp in ("2026-11-26 10:13:37", "2026-11-26 10:14:12"):
            assert mgr.log_sweep_discrepancies({href: alarms(stamp)}) is False
            mgr.apply(href, alarms(stamp), source="sweep")
        assert href not in mgr.fallback_hrefs

        cleared = {"x.com.samsung.da.items": []}
        assert mgr.log_sweep_discrepancies({href: cleared}) is True
    finally:
        mgr.close()


def test_href_the_sweep_keeps_finding_stale_goes_back_on_fallback():
    """Issue #507: a range's /temperatures/vs/0 pushes once, then climbs
    through a preheat without another notify. Once the sweep has found it
    stale enough times in a row, it is sub-polled again like an href that
    never pushed (issue #92)."""
    mgr = _manager()
    href = "/temperatures/vs/0"
    _observing(mgr, [href, "/power/vs/0"])
    try:
        for t in range(1, STALE_SWEEPS_TO_FALLBACK):
            _sweep(mgr, {href: {"t": t}, "/power/vs/0": {"t": 0}})
            assert mgr.fallback_hrefs == set()
        _sweep(mgr, {href: {"t": STALE_SWEEPS_TO_FALLBACK}, "/power/vs/0": {"t": 0}})
        assert mgr.fallback_hrefs == {href}
        assert mgr.mode == "observe"
    finally:
        mgr.close()


def test_a_clean_sweep_between_misses_does_not_restart_the_count():
    """A dryer's remaining time ticks once a minute, so every other sweep
    finds nothing new (#406). Those sweeps don't show that push covers it."""
    mgr = _manager()
    href = "/operational/state/vs/0"
    _observing(mgr, [href])
    try:
        for t in range(1, STALE_SWEEPS_TO_FALLBACK + 1):
            assert mgr.fallback_hrefs == set()
            _sweep(mgr, {href: {"t": t}})
            _sweep(mgr, {href: {"t": t}})
        assert mgr.fallback_hrefs == {href}
    finally:
        mgr.close()


def test_a_push_between_misses_restarts_the_count():
    """An href that misses a change now and then stays push-covered."""
    mgr = _manager()
    href = "/temperatures/vs/0"
    _observing(mgr, [href])
    try:
        for t in range(1, STALE_SWEEPS_TO_FALLBACK * 2):
            _sweep(mgr, {href: {"t": t}})
            mgr.on_notification(href, cbor2.dumps({"t": t + 0.5}))
        assert mgr.fallback_hrefs == set()
    finally:
        mgr.close()


FAN = "/hood/fanspeed/vs/0"


def _microwave(mgr: ObserveManager) -> _AnsweringSession:
    """Observe mode on a microwave that pushes its door and the fan speeds
    Home Assistant sets, but not a speed set on its panel (#1146)."""
    session = _AnsweringSession(mgr)
    assert mgr.try_enter_observe_mode(session, ["/doors/vs/0", FAN], grace_period_s=0)
    session.deliver("/doors/vs/0", {"x": 1})
    assert mgr.fallback_hrefs == set()
    return session


def _write_fan(mgr: ObserveManager, session: _AnsweringSession, speed: int) -> None:
    """A Home Assistant write, its echo and the end of its settle window."""
    prior = dict(mgr.cache.get(FAN) or {})
    mgr.apply(FAN, {"x": speed}, source="optimistic")
    armed = mgr.mark_write_pending(FAN, settle_s=30.0, prior=prior, written={"x": speed})
    mgr.write_acknowledged(FAN, armed)
    session.deliver(FAN, {"x": speed})
    mgr.restore_write_pending(FAN, None, armed)


def test_one_miss_is_enough_for_an_href_that_never_pushed_its_own_change():
    mgr = _manager()
    try:
        _microwave(mgr)
        _sweep(mgr, {FAN: {"x": 3}})
        assert mgr.fallback_hrefs == {FAN}
    finally:
        mgr.close()


def test_the_echo_of_a_write_does_not_take_a_missed_href_off_fallback():
    mgr = _manager()
    try:
        session = _microwave(mgr)
        _write_fan(mgr, session, 2)
        _sweep(mgr, {FAN: {"x": 2}})
        assert mgr.fallback_hrefs == set()

        # The echo was no push of its own either, so one miss still counts.
        _sweep(mgr, {FAN: {"x": 0}})
        assert mgr.fallback_hrefs == {FAN}

        _write_fan(mgr, session, 2)
        assert mgr.fallback_hrefs == {FAN}
    finally:
        mgr.close()


def test_the_echo_of_a_write_is_no_evidence_that_the_appliance_pushes():
    """One fan speed set from Home Assistant took a microwave's door and
    every other href off the sub-polls, before it had pushed anything."""
    mgr = _manager()
    session = _AnsweringSession(mgr)
    hrefs = ["/doors/vs/0", FAN]
    try:
        mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0)
        _write_fan(mgr, session, 2)
        assert mgr.fallback_hrefs == set(hrefs)
    finally:
        mgr.close()


def test_a_subscription_reply_does_not_take_a_missed_href_off_fallback():
    """The 6-hourly refresh registers again."""
    mgr = _manager()
    try:
        session = _microwave(mgr)
        _sweep(mgr, {FAN: {"x": 3}})
        session.deliver(FAN, {"x": 3}, registration=True)
        assert mgr.fallback_hrefs == {FAN}
    finally:
        mgr.close()


def test_a_change_pushed_while_a_write_settles_counts_as_a_push():
    """No echo of the write reads that way, so it was made at the appliance."""
    mgr = _manager()
    try:
        session = _microwave(mgr)
        _sweep(mgr, {FAN: {"x": 3}})
        armed = mgr.mark_write_pending(FAN, settle_s=30.0, prior={"x": 3}, written={"x": 2})
        mgr.write_acknowledged(FAN, armed)

        session.deliver(FAN, {"x": 4})
        assert mgr.cache.get(FAN) == {"x": 4}
        assert mgr.fallback_hrefs == set()
    finally:
        mgr.close()


def test_a_missed_href_stays_on_fallback_after_a_reconnect():
    mgr = _manager()
    try:
        session = _microwave(mgr)
        _sweep(mgr, {FAN: {"x": 3}})
        mgr.downgrade_to_poll()
        mgr.try_enter_observe_mode(session, ["/doors/vs/0", FAN], grace_period_s=0)
        session.deliver("/doors/vs/0", {"x": 0})
        assert mgr.fallback_hrefs == {FAN}
    finally:
        mgr.close()


def test_a_push_the_settle_guard_dropped_is_not_a_miss():
    """A write that changes more than it sets is pushed in full, but dropped
    while it settles, so the sweep finds the rest first."""
    mgr = _manager()
    href = "/course/vs/0"
    _observing(mgr, [href])
    try:
        for t in range(1, STALE_SWEEPS_TO_FALLBACK + 2):
            armed = mgr.mark_write_pending(href, settle_s=30.0)
            mgr.on_notification(href, cbor2.dumps({"t": t}))
            assert mgr.cache.get(href) != {"t": t}
            mgr.restore_write_pending(href, None, armed)
            _sweep(mgr, {href: {"t": t}})
        assert mgr.fallback_hrefs == set()
    finally:
        mgr.close()


def test_a_notify_takes_a_stale_href_back_off_fallback():
    mgr = _manager()
    href = "/temperatures/vs/0"
    _observing(mgr, [href])
    try:
        for t in range(1, STALE_SWEEPS_TO_FALLBACK + 1):
            _sweep(mgr, {href: {"t": t}})
        assert mgr.fallback_hrefs == {href}

        mgr.on_notification(href, cbor2.dumps({"t": 99}))
        assert mgr.fallback_hrefs == set()
        # The count restarted with the notify, so one stale sweep is not
        # enough to demote it again.
        _sweep(mgr, {href: {"t": 100}})
        assert mgr.fallback_hrefs == set()
    finally:
        mgr.close()


def test_rep_diff_reports_only_shared_fields_that_differ():
    """Fields present on only one side (a shape difference, e.g. batch
    sweep vs. individual GET/notify returning different fields for the
    same href) must not be reported — only shared fields with different
    values."""
    diff = _rep_diff({"a": 1, "b": 2, "c": 3}, {"a": 1, "b": 5, "d": 9})

    assert diff == {"b": (2, 5)}


def test_log_sweep_discrepancies_ignores_shape_only_differences(caplog):
    """A sweep rep missing/adding fields the cache doesn't have (or vice
    versa) is a representation-shape difference, not a missed change —
    must not be logged as a discrepancy."""
    mgr = _manager()
    session = _FakeSession()
    href = "/oven/vs/0"

    def _notify_during_grace_period():
        time.sleep(0.005)
        mgr.on_notification(href, cbor2.dumps({"a": 1, "rt": ["x"], "if": ["y"]}))

    notifier = threading.Thread(target=_notify_during_grace_period, daemon=True)
    notifier.start()

    try:
        mgr.try_enter_observe_mode(session, [href], grace_period_s=0.02)
        notifier.join()
        assert mgr.mode == "observe"

        # Sweep rep has the same 'a' value but lacks rt/if and adds 'href' —
        # a shape difference (batch interface), not a missed content change.
        with caplog.at_level("DEBUG"):
            mgr.log_sweep_discrepancies({href: {"a": 1, "href": href}})
    finally:
        mgr.close()

    assert "observe missed a change" not in caplog.text


def test_log_sweep_discrepancies_includes_the_diff(caplog):
    """The log line must include what actually differed, not just that it
    did."""
    mgr = _manager()
    session = _FakeSession()
    hrefs = ["/oven/vs/0", "/power/vs/0"]

    def _notify_during_grace_period():
        time.sleep(0.005)
        for href in hrefs:
            mgr.on_notification(href, cbor2.dumps({"a": 1, "b": 2}))

    notifier = threading.Thread(target=_notify_during_grace_period, daemon=True)
    notifier.start()

    try:
        mgr.try_enter_observe_mode(session, hrefs, grace_period_s=0.02)
        notifier.join()
        assert mgr.mode == "observe"

        with caplog.at_level("DEBUG"):
            mgr.log_sweep_discrepancies({hrefs[0]: {"a": 1, "b": 5}, hrefs[1]: {"a": 1, "b": 9}})

        assert "{'b': (2, 5)}" in caplog.text
        assert mgr.mode == "observe"
    finally:
        mgr.close()


def test_log_sweep_discrepancies_ignores_href_during_settle_window(caplog):
    mgr = _manager()
    session = _FakeSession()
    href = "/oven/vs/0"
    mgr.on_notification(href, cbor2.dumps({"a": 1}))
    mgr.try_enter_observe_mode(session, [href], grace_period_s=0.01)
    mgr.mark_write_pending(href, settle_s=5.0)

    with caplog.at_level("DEBUG"):
        mgr.log_sweep_discrepancies({href: {"a": 2}})

    assert "observe missed a change" not in caplog.text


def test_downgrade_to_poll_moves_subscribed_to_fallback():
    mgr = _manager()
    session = _FakeSession()
    href = "/oven/vs/0"

    def _notify_during_grace_period():
        time.sleep(0.005)
        mgr.on_notification(href, cbor2.dumps({"a": 1}))

    notifier = threading.Thread(target=_notify_during_grace_period, daemon=True)
    notifier.start()

    mgr.try_enter_observe_mode(session, [href], grace_period_s=0.02)
    notifier.join()

    mgr.downgrade_to_poll()

    assert mgr.mode == "poll"
    assert mgr.subscribed_hrefs == set()
    assert mgr.fallback_hrefs == {href}


def test_start_refresh_task_spawns_a_daemon_thread():
    mgr = _manager()
    mgr.subscribed_hrefs = {"/oven/vs/0"}
    session = _FakeSession()

    mgr.start_refresh_task(session)
    try:
        assert mgr._refresh_thread is not None
        assert mgr._refresh_thread.is_alive()
        assert mgr._refresh_thread.daemon is True
    finally:
        mgr.close()


def test_close_stops_the_refresh_thread():
    mgr = _manager()
    mgr.subscribed_hrefs = {"/oven/vs/0"}
    session = _FakeSession()
    mgr.start_refresh_task(session)
    thread = mgr._refresh_thread
    assert thread is not None

    mgr.close()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert mgr._refresh_thread is None


def test_downgrade_to_poll_stops_refresh_task():
    mgr = _manager()
    mgr.subscribed_hrefs = {"/oven/vs/0"}
    session = _FakeSession()
    mgr.start_refresh_task(session)
    thread = mgr._refresh_thread
    assert thread is not None

    mgr.downgrade_to_poll()
    thread.join(timeout=2.0)

    assert not thread.is_alive()
    assert mgr._refresh_thread is None


def test_try_enter_observe_mode_exits_early_when_fraction_reached():
    """The grace wait returns as soon as enough hrefs notify, not after the
    whole grace ceiling. Production data (fridge TP2X_REF_20K, 2026-07-30):
    all subscribed hrefs notify within ~0.34s of subscribe, yet the old fixed
    time.sleep(15) waited the remaining ~14.6s anyway — every successful
    first-refresh / observe-retry fetch paid that dead time."""
    mgr = _manager()
    session = _FakeSession()
    hrefs = ["/a/vs/0", "/b/vs/0"]

    def _notify_after_subscribe():
        # Let try_enter clear _notified + subscribe first (matches the existing
        # test pattern's 0.005 lead), then notify well before the 2s ceiling.
        time.sleep(0.01)
        for href in hrefs:
            mgr.on_notification(href, cbor2.dumps({"x": 1}))

    notifier = threading.Thread(target=_notify_after_subscribe, daemon=True)
    notifier.start()

    try:
        t0 = time.monotonic()
        entered = mgr.try_enter_observe_mode(session, hrefs, grace_period_s=2.0)
        elapsed = time.monotonic() - t0
        notifier.join()

        assert entered is True
        assert mgr.mode == "observe"
        # Early exit: returns near the notify (~0.01s), not the 2.0s ceiling.
        # The old fixed sleep would make this >= 2.0.
        assert elapsed < 0.5
    finally:
        mgr.close()


def test_try_enter_observe_mode_waits_full_ceiling_when_fraction_not_reached():
    """Early-exit must NOT fire below the success fraction. A partial set of
    notifies that doesn't meet the threshold waits the full grace ceiling,
    then falls back to poll — identical to the old fixed sleep. Guards
    against an over-eager predicate that enters observe on too few notifies."""
    mgr = _manager()
    session = _FakeSession()
    hrefs = ["/a/vs/0", "/b/vs/0", "/c/vs/0", "/d/vs/0"]  # 4 hrefs

    def _notify_one():
        time.sleep(0.01)
        mgr.on_notification(hrefs[0], cbor2.dumps({"x": 1}))  # 1/4 = 0.25

    notifier = threading.Thread(target=_notify_one, daemon=True)
    notifier.start()

    try:
        t0 = time.monotonic()
        entered = mgr.try_enter_observe_mode(
            session,
            hrefs,
            grace_period_s=0.2,
            success_fraction=0.8,
        )
        elapsed = time.monotonic() - t0
        notifier.join()

        assert entered is False
        assert mgr.mode == "poll"
        assert mgr.subscribed_hrefs == set()
        # Waited the full 0.2s ceiling (1/4 = 0.25 < 0.8); did not early-exit.
        assert elapsed >= 0.18
    finally:
        mgr.close()


def test_on_notification_drops_rep_whose_rt_names_another_resource():
    """Issue #509: a /wind/direction/vs/0 rep filed under /mode/vs/0 (a
    shared Observe token) must not overwrite the mode rep, nor count as
    /mode/vs/0 having pushed."""
    mgr = _manager()
    mode = {
        "x.com.samsung.da.modes": ["Cool"],
        "x.com.samsung.da.supportedModes": ["Auto", "Cool", "Dry", "Fan", "Heat"],
        "rt": ["x.com.samsung.da.mode"],
    }
    mgr.apply("/mode/vs/0", mode, source="poll")
    mgr.fallback_hrefs = {"/mode/vs/0"}

    wind = {
        "x.com.samsung.da.modes": "Fix",
        "x.com.samsung.da.supportedModes": ["Up_And_Low", "Fix", "Individual"],
        "rt": ["x.com.samsung.da.wind.direction"],
    }
    mgr.on_notification("/mode/vs/0", cbor2.dumps(wind))

    assert mgr.cache.get("/mode/vs/0") == mode
    assert mgr.fallback_hrefs == {"/mode/vs/0"}
    assert "/mode/vs/0" not in mgr._notified


def test_on_notification_applies_rep_when_rt_matches_or_is_absent():
    mgr = _manager()
    mgr.apply(
        "/mode/vs/0",
        {"x.com.samsung.da.modes": ["Cool"], "rt": ["x.com.samsung.da.mode"]},
        source="poll",
    )

    mgr.on_notification(
        "/mode/vs/0",
        cbor2.dumps({"x.com.samsung.da.modes": ["Heat"], "rt": ["x.com.samsung.da.mode"]}),
    )
    assert (mgr.cache.get("/mode/vs/0") or {}).get("x.com.samsung.da.modes") == ["Heat"]

    mgr.on_notification("/mode/vs/0", cbor2.dumps({"x.com.samsung.da.modes": ["Dry"]}))
    assert (mgr.cache.get("/mode/vs/0") or {}).get("x.com.samsung.da.modes") == ["Dry"]


def test_a_sweep_never_applies_over_a_push_that_landed_during_it(caplog):
    """#1091: a freezer door closed while the sweep was reading it, and the
    sweep's older Open overwrote the pushed Close until the next sweep."""
    mgr = _manager()
    href = "/door/freezer/0"
    _observing(mgr, [href])
    try:
        mgr.apply(href, {"openState": "Open"}, source="observe")

        read_since = time.monotonic()
        mgr.on_notification(href, cbor2.dumps({"openState": "Close"}))
        sweep = {href: {"openState": "Open"}}
        with caplog.at_level("DEBUG"):
            assert mgr.log_sweep_discrepancies(sweep, read_since) is False
            assert mgr.apply(href, sweep[href], source="sweep", read_since=read_since) is False

        assert (mgr.cache.get(href) or {})["openState"] == "Close"
        assert "observe missed a change" not in caplog.text
    finally:
        mgr.close()


def test_a_sweep_started_after_the_last_push_still_applies():
    mgr = _manager()
    href = "/door/freezer/0"
    _observing(mgr, [href])
    try:
        mgr.on_notification(href, cbor2.dumps({"openState": "Close"}))

        read_since = time.monotonic()
        sweep = {href: {"openState": "Open"}}
        assert mgr.log_sweep_discrepancies(sweep, read_since) is True
        mgr.apply(href, sweep[href], source="sweep", read_since=read_since)

        assert (mgr.cache.get(href) or {})["openState"] == "Open"
    finally:
        mgr.close()


def test_a_partial_push_during_a_sweep_keeps_only_the_fields_it_carried():
    """A push can carry one field (#579's options[]): the sweep's other
    fields still apply, and still count when they disagree."""
    mgr = _manager()
    href = "/course/vs/0"
    _observing(mgr, [href])
    try:
        mgr.apply(href, {"options": ["A_1"], "course": "Cotton"}, source="observe")

        read_since = time.monotonic()
        mgr.on_notification(href, cbor2.dumps({"options": ["A_2"]}))
        sweep = {href: {"options": ["A_1"], "course": "Wool"}}
        assert mgr.log_sweep_discrepancies(sweep, read_since) is True
        mgr.apply(href, sweep[href], source="sweep", read_since=read_since)

        cached = mgr.cache.get(href) or {}
        assert cached["options"] == ["A_2"]
        assert cached["course"] == "Wool"
    finally:
        mgr.close()


def test_a_sweep_of_only_metadata_besides_the_pushed_field_is_dropped():
    mgr = _manager()
    href = "/door/freezer/0"
    try:
        read_since = time.monotonic()
        mgr.apply(href, {"openState": "Close"}, source="observe")
        rep = {"rt": ["oic.r.door"], "if": ["oic.if.s"], "openState": "Open"}
        assert mgr.apply(href, rep, source="sweep", read_since=read_since) is False
        assert mgr.cache.get(href) == {"openState": "Close"}
    finally:
        mgr.close()


def test_an_alarms_push_during_a_sweep_drops_the_whole_swept_snapshot():
    """/alarms/vs/0 is replaced whole, so applying part of the sweep's
    snapshot would clear alarms the push still reports."""
    mgr = _manager()
    href = "/alarms/vs/0"
    try:
        read_since = time.monotonic()
        pushed = {"items": [{"code": "E1"}], "x.com.samsung.da.count": 1}
        mgr.apply(href, pushed, source="observe")
        swept = {"items": [], "other": 1}
        assert mgr.apply(href, swept, source="sweep", read_since=read_since) is False
        assert mgr.cache.get(href) == pushed
    finally:
        mgr.close()
