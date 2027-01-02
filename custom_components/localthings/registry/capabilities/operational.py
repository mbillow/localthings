"""Operational-state capability: machine state, progress, remaining-time.

Shared by dryer/dishwasher/oven/washer families.
"""

import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from ...catalog import translated_states
from ...finish import remaining_raw, running_finish
from ...finish import remaining_seconds as _remaining_seconds
from ..capability import Capability
from ..entities import BinarySensorDesc, ButtonDesc, NumberDesc, SensorDesc, TimeDesc

_DELAY_END = "x.com.samsung.da.delayEndTime"

_SAMSUNG_STATE_TO_OCF = {
    "Ready": "idle",
    "Run": "active",
    "Running": "active",
    "Pause": "pause",
    "Paused": "pause",
    "End": "idle",
    "Stop": "idle",
}


def _to_ocf(v):
    return _SAMSUNG_STATE_TO_OCF.get(v, v) if v is not None else None


def _reports_state(rep, body):
    """A board can spell the state it was sent differently (Run, Running)."""
    field = "x.com.samsung.da.state"
    return field in rep and _to_ocf(rep[field]) == _to_ocf(body[field])


def _progress(v):
    return "idle" if v in (None, "None") else str(v).lower()


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _state_is_active(rep):
    return _SAMSUNG_STATE_TO_OCF.get(rep.get("x.com.samsung.da.state")) == "active"


def _is_active(rep):
    """Check if appliance is actively running and cycle is not finished."""
    return _state_is_active(rep) and rep.get("x.com.samsung.da.progress") != "Finish"


def _just_finished(rep):
    """progress/progress_percentage's sticky_fn (issue #345, see sensor.py's
    _apply_sticky): arms their grace window the moment `progress` reads
    'Finish'.

    Deliberately not also requiring `state == 'active'` in the same rep,
    unlike _is_active above: #345 reports a washer whose `state` can
    already read idle by the time `progress` is observed at 'Finish' --
    the same-family dryer's firmware apparently keeps `state` at 'active'
    longer, per the report -- so requiring both together risked the arm
    condition never actually firing on the one device this fixes.
    _apply_sticky's edge-triggering (only a fresh False->True transition
    (re)arms) is what keeps a `progress` stuck at 'Finish' indefinitely
    (the same class of quirk `_completion_minutes` below already works
    around) from holding this open forever instead."""
    return rep.get("x.com.samsung.da.progress") == "Finish"


def _new_cycle_running(rep):
    """progress/progress_percentage's sticky_bypass_fn: drop the #345 hold
    early once a new cycle is genuinely running.

    Gated on `state == 'active'`, unlike _just_finished's arm condition
    above: issue #358's dryer resets `progress` to its course's first
    stage ('Drying') in the same moment `state` goes idle, ~4s before
    settling to 'None' -- confirmed by the reporter's machine_state
    history, which flips to idle on the exact second progress reads
    'Drying', in both captured cycles. A bypass keyed on the progress
    code alone read that as a new cycle and republished it. Releasing
    late costs nothing -- an unreleased hold still expires on its own --
    so this side takes the stronger signal."""
    v = rep.get("x.com.samsung.da.progress")
    return _state_is_active(rep) and v is not None and v not in ("None", "Finish")


def _delay_hours(v):
    """delayStartTime is a duration until the cycle starts, not a
    wall-clock time -- "01:00" means "1 hour from when you press start",
    not "1 AM"."""
    total_seconds = _remaining_seconds(v)
    if total_seconds is None:
        return 0.0 if not v else None
    return total_seconds / 3600.0


def _format_delay(hours):
    total_minutes = round(max(float(hours), 0) * 60)
    h, m = divmod(total_minutes, 60)
    return f"{h:02d}:{m:02d}:00"


def _delay_field(rep):
    """The delay key this device actually uses, for reads and writes alike.

    Dishwashers report `delayStartTime`, laundry reports `delayEndTime`, and
    no dump carries both, so the preference between them decides nothing real.
    It prefers delayStartTime because that is the field whose meaning matches
    this entity: a delay until the cycle *starts*.

    The fallback is the branch that does get taken: the A51_20 WW6500 washer
    reports neither key, and falls to delayEndTime because every laundry dump
    that reports one at all reports that one. Dishwashers never reach it.

    The two are not synonyms, which #427 asked about and this file used to
    assert they were. `delayEndTime` counts down to the cycle's *end*,
    measured on hardware in #427: a WD80T634DBE/S7 given a 5 h delay reported
    `remainingTime` of 05:00:00 during `Delaywash`, not 5 h plus the course.
    Both still hold a duration rather than a wall-clock time (see
    _delay_hours). See docs/investigations/laundry-delay-end.md.
    """
    return (
        "x.com.samsung.da.delayStartTime"
        if "x.com.samsung.da.delayStartTime" in rep
        else _DELAY_END
    )


def _delay_translation_key(resources):
    """Laundry's delay counts down to the cycle's end (see _delay_field), so
    it is named "Delay end" there (#1078). Only the name moves: the key, and
    with it the entity ID, stays delay_start_hours."""
    rep = resources.get("/operational/state/vs/0")
    if not rep or _delay_field(rep) != _DELAY_END:
        return "delay_start_hours"
    return "delay_end_hours"


def _delay_finish_at(rep):
    """The clock time a pending delay currently points at.

    Only fixed once the countdown is running: before Start the appliance
    holds a static duration, so this walks forward with the clock -- which is
    what the appliance will do, finishing `delayEndTime` after whenever Start
    is pressed. Reads None during the cycle itself, where the field drops to
    00:00:00 (#427) and `finish_time` takes over.
    """
    total_s = _remaining_seconds(rep.get(_DELAY_END))
    if not total_s:
        return None
    # Whole minutes, so the clock's seconds don't make a new state each poll.
    return (datetime.now(UTC) + timedelta(seconds=total_s)).replace(second=0, microsecond=0)


def _delay_until(target, now):
    """Picked wall-clock finish -> the delay in hours that reaches it.

    A target at or before the current minute can only mean tomorrow's; there
    is no way to express "no delay" from a time picker, which is what
    delay_start_hours' 0 is for.
    """
    now = now.replace(second=0, microsecond=0)
    finish = now.replace(hour=target.hour, minute=target.minute)
    if finish <= now:
        finish += timedelta(days=1)
    # Both sides carry the same tzinfo, and datetime subtraction skips the
    # utcoffset adjustment in that case -- so an overnight delay across a DST
    # change would come out a wall-clock hour off the real elapsed time the
    # appliance counts down. Convert first; _delay_finish_at reads back in
    # real time too, so the two would otherwise disagree by that hour.
    if finish.tzinfo is not None:
        finish, now = finish.astimezone(UTC), now.astimezone(UTC)
    return (finish - now).total_seconds() / 3600


def _finish_time(rep):
    """Timed from when the reading arrived (see finish.py, #772)."""
    return running_finish(rep, _is_active(rep))


def _completion_minutes(rep):
    """Parse remaining time into minutes directly from device payload.
    During a laundry delay that is the time to the delayed finish (#1128)."""
    raw = remaining_raw(rep) or rep.get("remainingTime")
    total_s = _remaining_seconds(raw)
    if total_s is None:
        return None

    # Avoid the firmware bug where it freezes at 1 minute post-cycle
    if rep.get("x.com.samsung.da.progress") == "Finish":
        return 0

    # Once idle, laundry reloads remainingTime with the selected course's
    # full duration, so the countdown reached 0 and then jumped back up to
    # e.g. 169. Nothing is running, so nothing remains. Only an explicit idle
    # state counts: a paused cycle keeps its remaining time, and a rep with
    # no state at all is not evidence that the appliance is idle.
    if _to_ocf(rep.get("x.com.samsung.da.state")) == "idle":
        return 0

    return math.ceil(total_s / 60)


# Shared by dryer/dishwasher/oven/washer -- oven.py imports this directly
# rather than keeping its own copy, since both wrote the identical
# state='Ready' RMW. Stopping is the safe direction, and the NV51K777OS
# takes it with Remote Control off for a cook started at the panel (#572).
STOP_BUTTON = ButtonDesc(
    key="stop",
    field="",
    payload="Ready",
    icon="mdi:stop",
    settle_confirmed_by=_reports_state,
    needs_remote_control=False,
    write_fn=lambda p, rep, href=None: (
        ["operational", "state", "vs", "0"],
        {"x.com.samsung.da.state": p},
    ),
)


def _finished_but_active(rep):
    return _state_is_active(rep) and rep.get("x.com.samsung.da.progress") == "Finish"


def _start_write(p, rep, href=None):
    """Stop first when a finished cycle stays active, then restart it.

    A dryer that keeps state='Run' after progress='Finish' ignores another
    Run (#463). Stop then Start restarts it; its optimistic Ready state
    triggers the follow-up below.
    """
    state = "Ready" if _finished_but_active(rep) else p
    return ["operational", "state", "vs", "0"], {"x.com.samsung.da.state": state}


def _legacy_start_write(p, rep, href=None):
    """8888 appliances skip follow-up writes, so they keep the plain Run."""
    return ["operational", "state", "vs", "0"], {"x.com.samsung.da.state": p}


def _start_follow_up(payload, rep, resources):
    if (
        rep.get("x.com.samsung.da.state") == "Ready"
        and rep.get("x.com.samsung.da.progress") == "Finish"
    ):
        return ["operational", "state", "vs", "0"], {"x.com.samsung.da.state": "Run"}
    return None


def _start_follow_up_ready(rep):
    """Wait for a live read showing the stop took effect before starting."""
    state = rep.get("x.com.samsung.da.state")
    return state is not None and not _state_is_active(rep)


OPERATIONAL_STATE = Capability(
    href="/operational/state/vs/0",
    poll_tier="hot",
    entities=(
        SensorDesc(
            key="machine_state",
            field="x.com.samsung.da.state",
            device_class="enum",
            options=("idle", "active", "pause"),
            translation_key="machine_state",
            value_fn=_to_ocf,
        ),
        # cycle_active is a bool derived from machine_state, gated on
        # progress too since firmware keeps state='Run' after progress
        # reaches 'Finish' (a stuck 'Running' indication otherwise). Named
        # 'Running' in the catalog, not 'Cycle active' -- this href is
        # shared with oven, and 'cycle' is laundry-specific vocabulary.
        BinarySensorDesc(
            key="cycle_active",
            device_class="running",
            rep_fn=_is_active,
            settle_off_fn=_just_finished,
        ),
        # sticky_* (issue #345): once progress reads 'Finish', keep
        # showing Finish/100 for a grace window even after machine_state
        # reverts, rather than falling to Idle/0 the instant it does --
        # see sensor.py's _apply_sticky. rep_fn below is unchanged and
        # stays the only definition of a live value -- the hold decides
        # only *whether* to freeze. A second, ungated one here is what
        # let issue #358's post-Finish tail reach the entity.
        SensorDesc(
            key="progress",
            icon="mdi:progress-wrench",
            device_class="enum",
            options=tuple(sorted(translated_states("sensor", "progress"))),
            rep_fn=lambda rep: (
                "idle"
                if not _state_is_active(rep)
                else _progress(rep.get("x.com.samsung.da.progress"))
            ),
            sticky_fn=_just_finished,
            # The catalog key, not the device's 'Finish': rep_fn is normalized
            # now, and a held value outside `options` is what HA rejects.
            sticky_value_fn=lambda rep: "finish",
            sticky_bypass_fn=_new_cycle_running,
        ),
        SensorDesc(
            key="progress_percentage",
            icon="mdi:progress-clock",
            unit="%",
            state_class="measurement",
            rep_fn=lambda rep: (
                0
                if not _state_is_active(rep)
                else _int(rep.get("x.com.samsung.da.progressPercentage"))
            ),
            sticky_fn=_just_finished,
            sticky_value_fn=lambda rep: 100,
            sticky_bypass_fn=_new_cycle_running,
        ),
        # Only show finish time while actively running -- firmware leaves a
        # stale remainingTime after a cycle ends, frozen at '00:01:00'.
        SensorDesc(
            key="finish_time", device_class="timestamp", hysteresis=True, rep_fn=_finish_time
        ),
        SensorDesc(
            key="completion_minutes",
            icon="mdi:clock-outline",
            unit="min",
            device_class="duration",
            state_class="measurement",
            exists_fn=lambda rep, resources: _completion_minutes(rep) is not None,
            rep_fn=_completion_minutes,
        ),
        NumberDesc(
            key="delay_start_hours",
            translation_key=_delay_translation_key,
            icon="mdi:timer-plus-outline",
            device_class="duration",
            unit="h",
            native_min=0,
            native_max=24,
            step=1,
            # Same field the write targets: reading one key while writing
            # another would show a stale value after every set.
            rep_fn=lambda rep: _delay_hours(rep.get(_delay_field(rep))),
            write_fn=lambda p, rep, href=None: (
                ["operational", "state", "vs", "0"],
                {_delay_field(rep): _format_delay(p)},
            ),
        ),
        TimeDesc(
            key="delay_finish_at",
            icon="mdi:clock-end",
            # Laundry only. Dishwashers delay the start, so on them a finish
            # picker would be asking for something the field cannot express.
            exists_fn=lambda rep, resources: _DELAY_END in rep,
            rep_fn=_delay_finish_at,
            payload_fn=_delay_until,
            write_fn=lambda p, rep, href=None: (
                ["operational", "state", "vs", "0"],
                {_DELAY_END: _format_delay(p)},
            ),
        ),
        # Progress shares this href: held back for the settle window, it read
        # idle for as long as an automation kept pressing Start (#1099).
        ButtonDesc(
            key="start",
            field="",
            settle_confirmed_by=_reports_state,
            payload="Run",
            icon="mdi:play",
            write_fn=_start_write,
            legacy_write_fn=_legacy_start_write,
            follow_up_fn=_start_follow_up,
            follow_up_wait_fn=_start_follow_up_ready,
            follow_up_required=True,
        ),
        ButtonDesc(
            key="pause",
            field="",
            settle_confirmed_by=_reports_state,
            payload="Pause",
            icon="mdi:pause",
            write_fn=lambda p, rep, href=None: (
                ["operational", "state", "vs", "0"],
                {"x.com.samsung.da.state": p},
            ),
        ),
        STOP_BUTTON,
    ),
)


def with_delays_free_of_remote_control(cap: Capability) -> Capability:
    """Return a copy of cap whose delay writes don't need Remote Control.

    For washers and dryers only: a WF50A8600 washer and a DVE50A8800 dryer
    both held a delay written with Smart Control off. Start still needs it,
    and a board that drops the write is caught by the read-back. Dishwashers
    and air dressers keep the shared capability, untested without it.
    """
    return replace(
        cap,
        entities=tuple(
            replace(e, needs_remote_control=False)
            if e.key in ("delay_start_hours", "delay_finish_at")
            else e
            for e in cap.entities
        ),
    )
