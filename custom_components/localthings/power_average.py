"""Average power from a cumulative energy counter and the time the appliance stamped it.

Some boards report no instantaneousPower but move cumulativePower (whole Wh), with
cumulativeDate in Unix seconds. The stamp advances about every 32 s whether or not the
counter moved, and the counter itself moves unevenly, so one step swings between a
third and one and a half times the real draw (seen on a TP1X_DA-AC-RAC-01001). The
power is therefore averaged over a trailing window of readings.
"""

from __future__ import annotations

from collections import deque

# Shortest span a value is computed over, by the appliance's stamps.
WINDOW_S = 150.0
# A stamp that stops advancing for this long reads as 0 W.
IDLE_AFTER_S = 300.0


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class AveragePower:
    """Feed every reading to update(); it returns watts, or None while unknown."""

    def __init__(self) -> None:
        self._readings: deque[tuple[float, float]] = deque()  # (stamp, watt hours)
        self._stamped_at = 0.0
        self.watts: int | None = None

    def update(self, watt_hours, stamp, now: float) -> int | None:
        """`now` is a monotonic clock in seconds; `stamp` is the appliance's own."""
        watt_hours = _number(watt_hours)
        stamp = _number(stamp)
        # 0 and below are the "no reading" values of lifetime_wh_to_kwh.
        if watt_hours is None or stamp is None or watt_hours <= 0:
            return self.watts
        if self._readings:
            last_stamp, last_watt_hours = self._readings[-1]
            if stamp == last_stamp:
                if now - self._stamped_at >= IDLE_AFTER_S:
                    self.watts = 0
                return self.watts
            # A counter reset, a clock change or a gap: nothing to average across.
            if watt_hours < last_watt_hours or not 0 < stamp - last_stamp <= WINDOW_S:
                self._readings.clear()
                self.watts = None
        self._readings.append((stamp, watt_hours))
        self._stamped_at = now
        while len(self._readings) > 2 and stamp - self._readings[1][0] >= WINDOW_S:
            self._readings.popleft()
        first_stamp, first_watt_hours = self._readings[0]
        span = stamp - first_stamp
        if span >= WINDOW_S:
            self.watts = round((watt_hours - first_watt_hours) * 3600 / span)
        return self.watts
