"""When an appliance that keeps refusing the handshake is likely stuck (#1358).

A refusal is an answer, so the appliance is on the network, and its owner's
power cycle is what has cleared it (#1242). Each attempt costs its firmware a
new certificate setup, so attempts are spaced out once it is taken for stuck.
"""

from __future__ import annotations

import random


class HandshakeHeldOff(ConnectionError):
    """No handshake was tried this cycle: the appliance is likely stuck."""


class RefusalTracker:
    """One outage's refusals, and when the next handshake is due. Times are
    `time.monotonic()` seconds."""

    STUCK_AFTER_S: float = 600.0
    # So a few slow cycles don't add up to a stuck appliance on time alone.
    STUCK_MIN_REFUSALS: int = 10
    # A stuck AC also timed out now and then (#1242), so only a run of other
    # failures says it is off or gone rather than refusing.
    OTHER_FAILURES_END: int = 3
    FIRST_HOLD_S: float = 60.0
    MAX_HOLD_S: float = 600.0
    JITTER: float = 0.1
    # A stuck AC missed single plaintext lookups too (#1358).
    MISSED_LOOKUPS_OFF: int = 2

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.stuck = False
        self._since: float | None = None
        self._refusals = 0
        self._other_failures = 0
        self._hold_s = self.FIRST_HOLD_S
        self._next_attempt = 0.0
        self._missed_lookups = 0
        self._moved: int | None = None

    def refused(self, now: float) -> bool:
        """Count a refusal; True when it is the one that makes it stuck."""
        self._other_failures = 0
        self._refusals += 1
        if self._since is None:
            self._since = now
        became_stuck = (
            not self.stuck
            and self._refusals >= self.STUCK_MIN_REFUSALS
            and now - self._since >= self.STUCK_AFTER_S
        )
        if became_stuck:
            self.stuck = True
        if self.stuck:
            spread = random.uniform(1 - self.JITTER, 1 + self.JITTER)
            self._next_attempt = now + self._hold_s * spread
            self._hold_s = min(self._hold_s * 2, self.MAX_HOLD_S)
        return became_stuck

    def failed_otherwise(self) -> bool:
        """Count a failure that wasn't a refusal, such as a timeout; True when
        a run of them ends a stuck appliance's outage."""
        self._other_failures += 1
        if self._other_failures < self.OTHER_FAILURES_END:
            return False
        was_stuck = self.stuck
        self.reset()
        return was_stuck

    def holding(self, now: float) -> bool:
        return self.stuck and now < self._next_attempt

    def restarted(self, answered: bool, moved: int | None) -> bool:
        """Note a plaintext lookup made while holding; True when it looks like
        the power cycle the repair asks for: an answer after a silence, or a
        newly advertised port. One that stays advertised says nothing new: an
        entry can store a port its appliance doesn't advertise (#1218)."""
        if not answered:
            self._missed_lookups += 1
            return False
        missed, self._missed_lookups = self._missed_lookups, 0
        new_port = moved is not None and moved != self._moved
        self._moved = moved
        if not new_port and missed < self.MISSED_LOOKUPS_OFF:
            return False
        # It may not take a handshake yet, so the wait is over until it refuses.
        self._next_attempt = 0.0
        return True
