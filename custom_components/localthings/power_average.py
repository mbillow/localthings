"""Average power from a cumulative energy counter and the time the appliance stamped it.

Some boards report no instantaneousPower but move cumulativePower (whole Wh) every
40-50 s under load, with cumulativeDate giving the moment in Unix seconds (seen on a
TP1X_DA-AC-RAC-01001). The difference of two readings is the average power between them.
"""

from __future__ import annotations

# No step for this long reads as 0 W: 1 Wh in 300 s is 12 W.
IDLE_AFTER_S = 300.0


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class AveragePower:
    """Feed every reading to update(); it returns watts, or None while unknown."""

    def __init__(self) -> None:
        self._watt_hours: float | None = None
        self._stamp: float | None = None
        self._stepped_at = 0.0
        self.watts: int | None = None

    def update(self, watt_hours, stamp, now: float) -> int | None:
        """`now` is a monotonic clock in seconds; `stamp` is the appliance's own."""
        watt_hours = _number(watt_hours)
        stamp = _number(stamp)
        # 0 and below are the "no reading" values of lifetime_wh_to_kwh.
        if watt_hours is None or stamp is None or watt_hours <= 0:
            return self.watts
        idle = now - self._stepped_at >= IDLE_AFTER_S
        if self._watt_hours is None or watt_hours < self._watt_hours:
            self.watts = None
        elif watt_hours == self._watt_hours:
            if idle:
                self.watts = 0
            return self.watts
        elif idle:
            # The interval includes the pause, so this step says nothing about the
            # power now: take it as the new starting point.
            self.watts = None if self.watts is None else 0
        elif self._stamp is not None and stamp > self._stamp:
            self.watts = round((watt_hours - self._watt_hours) * 3600 / (stamp - self._stamp))
        self._watt_hours = watt_hours
        self._stamp = stamp
        self._stepped_at = now
        return self.watts
