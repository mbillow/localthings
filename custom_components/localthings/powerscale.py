"""A correction for refrigerators whose power reads about 15 times too high.

Family Hubs report the energy of a roughly 15-minute block as if it were watts
(issue #1156). The factor is measured on the appliance itself: reported power
integrated over time, divided by what cumulativePower gained over the same
time. It is a ratio of totals, because the two fields lag each other by a
block and short windows scatter widely.

Totals only grow by whole windows, from one step of the energy counter to a
later one, so power and energy always cover the same time. A gap, an invalid
reading or a counter drop discards the open window.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from typing import Any

HREF = "/energy/consumption/vs/0"
POWER = "x.com.samsung.da.instantaneousPower"
POWER_UNIT = "x.com.samsung.da.instantaneousPowerUnit"
ENERGY = "x.com.samsung.da.cumulativePower"
ENERGY_UNIT = "x.com.samsung.da.cumulativeUnit"

# The longest a reading stands in for the next one. A board read per href
# refreshes this resource every fourth poll, about 2 minutes.
MAX_HOLD_S = 300.0
# A counter that stops for longer isn't counting (#668), or is too coarse.
MAX_WINDOW_S = 3600.0
# More than a refrigerator draws in one window: a counter jump, not use.
MAX_STEP_WH = 1000.0
# Placeholders such as an air conditioner's 65278.
MAX_REPORTED_W = 20000.0
# Rollbacks reach 100 Wh; a bigger drop is a counter that started over.
COUNTER_RESET_WH = 1000.0

DAY_S = 24 * 3600.0
OFFER_WH = 1000.0
LOCK_WH = 10000.0
FACTOR_RANGE = (10.0, 20.0)
# No refrigerator averages this much, so a factor can't come from a correct
# power next to a counter in the wrong unit.
MIN_REPORTED_AVERAGE_W = 300.0


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _reading(rep: dict) -> tuple[float, float] | None:
    """(watts, lifetime Wh), or None if either isn't a real reading."""
    if rep.get(POWER_UNIT, "W") != "W" or rep.get(ENERGY_UNIT, "Wh") != "Wh":
        return None
    watts, energy = _number(rep.get(POWER)), _number(rep.get(ENERGY))
    if watts is None or not 0 <= watts <= MAX_REPORTED_W:
        return None
    # 0 stands for "unknown" (common.lifetime_wh_to_kwh).
    return (watts, energy) if energy is not None and energy > 0 else None


def corrected(rep: dict, factor: float) -> dict:
    """`rep` with its power divided by `factor`."""
    watts = _number(rep.get(POWER))
    if watts is None or watts < 0:
        return rep
    return {**rep, POWER: round(watts / factor, 1)}


@dataclass
class _Totals:
    """What is kept across restarts."""

    power_wh: float = 0.0
    energy_wh: float = 0.0
    seconds: float = 0.0
    # How often the reported power moved; a stuck value never does (#1241).
    changes: int = 0
    # The counter's highest reading, so that a restart during a rollback
    # doesn't count its recovery.
    peak: float | None = None
    factor: float | None = None
    # `seconds` when the factor was last set.
    factor_at: float = 0.0
    locked: bool = False


@dataclass
class _Window:
    started: float
    power_wh: float = 0.0
    changes: int = 0


def _restore(stored: Any) -> _Totals:
    """The stored totals, or fresh ones if anything about them is off."""
    if not isinstance(stored, dict):
        return _Totals()
    try:
        totals = _Totals(**{f.name: stored[f.name] for f in fields(_Totals)})
    except KeyError:
        return _Totals()
    numbers = (totals.power_wh, totals.energy_wh, totals.seconds, totals.changes, totals.factor_at)
    optional = [n for n in (totals.peak, totals.factor) if n is not None]
    if any(
        isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) or n < 0
        for n in (*numbers, *optional)
    ):
        return _Totals()
    low, high = FACTOR_RANGE
    if totals.factor is not None and not low <= totals.factor <= high:
        return _Totals()
    return totals


class PowerCalibrator:
    """Measures the factor, and holds it once the user accepted it.

    `now` is a monotonic time in seconds; callers read it from `clock`, which
    tests replace. Thread-safe: reps arrive on executor threads.
    """

    def __init__(self, stored: Any = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._totals = _restore(stored)
        self._last: tuple[float, float, float] | None = None
        self._window: _Window | None = None

    @property
    def factor(self) -> float | None:
        return self._totals.factor

    def observe(self, rep: dict, now: float) -> bool:
        """Take one reading; True if the totals grew."""
        reading = _reading(rep)
        with self._lock:
            if self._done():
                return False
            if reading is None:
                self._interrupt()
                return False
            watts, energy = reading
            last, self._last = self._last, (now, watts, energy)
            if last is None or now - last[0] > MAX_HOLD_S:
                # Any step was missed, so it can't open a window either.
                self._window = None
                self._totals.peak = max(self._totals.peak or 0.0, energy)
                return self._restarted_counter(energy)
            if self._window is not None:
                self._window.power_wh += last[1] * (now - last[0]) / 3600
                self._window.changes += watts != last[1]
                if now - self._window.started > MAX_WINDOW_S:
                    self._window = None
            return self._step(energy, now)

    def interrupt(self) -> None:
        """The appliance stopped answering: drop the open window."""
        with self._lock:
            self._interrupt()

    def _interrupt(self) -> None:
        self._last = self._window = None

    def _restarted_counter(self, energy: float) -> bool:
        if (self._totals.peak or 0.0) - energy > COUNTER_RESET_WH:
            self._totals.peak = energy
        return False

    def _step(self, energy: float, now: float) -> bool:
        totals, window = self._totals, self._window
        peak = totals.peak if totals.peak is not None else energy
        if energy < peak:
            self._window = None
            return self._restarted_counter(energy)
        if energy == peak:
            return False
        totals.peak = energy
        self._window = _Window(started=now)
        if window is None or energy - peak > MAX_STEP_WH:
            return False
        totals.power_wh += window.power_wh
        totals.energy_wh += energy - peak
        totals.seconds += now - window.started
        totals.changes += window.changes
        self._refine()
        return True

    def _done(self) -> bool:
        """Locked, or measured long enough without the factor being accepted."""
        totals = self._totals
        return totals.locked or (totals.factor is None and totals.energy_wh >= LOCK_WH)

    def _ratio(self) -> float | None:
        totals = self._totals
        return totals.power_wh / totals.energy_wh if totals.energy_wh else None

    def _in_range(self) -> bool:
        ratio = self._ratio()
        return ratio is not None and FACTOR_RANGE[0] <= ratio <= FACTOR_RANGE[1]

    def _refine(self) -> None:
        totals = self._totals
        if totals.factor is None or totals.seconds - totals.factor_at < DAY_S:
            return
        self._set_factor()

    def _set_factor(self) -> None:
        totals = self._totals
        if self._in_range():
            totals.factor = self._ratio()
        totals.factor_at = totals.seconds
        totals.locked = totals.energy_wh >= LOCK_WH

    def _offerable(self) -> bool:
        totals = self._totals
        return (
            totals.factor is None
            and totals.seconds >= DAY_S
            and totals.energy_wh >= OFFER_WH
            and self._in_range()
            and totals.power_wh * 3600 / totals.seconds >= MIN_REPORTED_AVERAGE_W
            # At least one change an hour; a Family Hub makes four or more.
            and totals.changes >= totals.seconds / 3600
        )

    @property
    def offerable(self) -> bool:
        """Whether the user should be asked to apply the measured factor."""
        with self._lock:
            return self._offerable()

    def accept(self) -> bool:
        """Start applying the measured factor; False if there is none."""
        with self._lock:
            if not self._offerable():
                return False
            self._set_factor()
            return True

    def reset(self) -> None:
        with self._lock:
            self._totals = _Totals()
            self._interrupt()

    def snapshot(self) -> dict[str, Any]:
        """What to persist, and what `stored` restores."""
        with self._lock:
            return asdict(self._totals)

    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            totals, ratio = self._totals, self._ratio()
            hours = totals.seconds / 3600
            return {
                "factor": round(totals.factor, 3) if totals.factor is not None else None,
                "locked": totals.locked,
                "measured_ratio": round(ratio, 3) if ratio is not None else None,
                "measured_hours": round(hours, 1),
                "measured_kwh": round(totals.energy_wh / 1000, 3),
                "reported_average_w": round(totals.power_wh / hours, 1) if hours else None,
                "counter_average_w": round(totals.energy_wh / hours, 1) if hours else None,
                "power_changes": totals.changes,
            }
