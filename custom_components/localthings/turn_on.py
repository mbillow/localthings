"""A Samsung TV coming on: short handshakes, repeated announced looks, and
the full read after the switch read (see docs/samsung-tv.md)."""

from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from typing import TYPE_CHECKING

from homeassistant.exceptions import ConfigEntryAuthFailed

from .const import SUMMARY_INTERVAL_S

if TYPE_CHECKING:
    from .coordinator import LocalThingsCoordinator


class TvTurnOn:
    """The coordinator's turn-on state for a TV; AVControl owns it."""

    # A TV coming on took a handshake in up to 3.5 s from the look; a first
    # handshake that missed never completed, and a fresh one took ~1.8 s.
    QUICK_HANDSHAKE_S = 5.0
    WINDOW_S = 30.0
    # Least gap between the announced look's repeats (as AVControl._WAKE_REFRESH_S).
    LOOK_AGAIN_S = 2.0
    # Looks per announcement, the first included. A missed first handshake
    # took one more; five cut handshakes (5 s each) span the window. After the
    # last, the next SSDP alive or the dark-paced poll looks again.
    LOOKS = 5
    # The poll after the switch read, which does the full read.
    FULL_READ_SOON_S = 0.5

    def __init__(self, coordinator: LocalThingsCoordinator) -> None:
        self._coordinator = coordinator
        # Until then (monotonic), handshakes give up after QUICK_HANDSHAKE_S.
        self._quick_until = 0.0
        # A TV back from off showed on from its awake read; the next cycle
        # does the full read.
        self.full_read_due = False
        # The coordinator's update_interval is FULL_READ_SOON_S, set here.
        self._fast_interval = False

    def expect_on(self) -> None:
        """A TV is coming on (a wake sent, or it announced itself): short
        handshakes for a while, so one that missed it is retried instead of
        waited out."""
        if self._coordinator.is_tv() or self._coordinator.is_monitor():
            self._quick_until = time.monotonic() + self.WINDOW_S

    def handshake_timeout(self) -> float | None:
        """The handshake timeout for a session opened now; None keeps the
        library's own."""
        return self.QUICK_HANDSHAKE_S if time.monotonic() < self._quick_until else None

    async def async_announced_look(self) -> None:
        """Look at a TV that announced itself, and again while it comes on:
        a cut handshake would otherwise wait for the next poll. Paced start to
        start, so a slow failed look repeats at once."""
        coordinator = self._coordinator
        looks = 0
        while True:
            started = time.monotonic()
            # Each look skips the port lookup's backoff (_async_look_now): the
            # TV just announced itself, so it is on the network, and LOOKS
            # bounds the lookups.
            await coordinator._async_look_now()
            looks += 1
            if looks >= self.LOOKS or not self._looking_again():
                return
            await asyncio.sleep(max(0.0, self.LOOK_AGAIN_S - (time.monotonic() - started)))
            if not self._looking_again():
                return

    def _looking_again(self) -> bool:
        """A TV inside the quick-handshake window, silent, with no wake
        follow-up running (which looks again itself); a refused credential
        ends it, since a repeat would be refused too."""
        coordinator = self._coordinator
        return (
            not coordinator._closed
            and bool(coordinator._failed_cycles)
            and not coordinator._standby_cycle
            # Only a later failure replaces last_exception; a reauth reloads the entry.
            and not isinstance(coordinator.last_exception, ConfigEntryAuthFailed)
            and time.monotonic() < self._quick_until
            and not coordinator.av.wake_running()
        )

    def defer_full_read(self) -> None:
        """The poll that found the TV back ends on its switch read."""
        self.full_read_due = True

    def full_read_done(self) -> None:
        self.full_read_due = False

    def pace_polls(self) -> None:
        """Called when the device answered: poll again FULL_READ_SOON_S
        later while the full read is due, then at the summary interval. Only
        an interval set here is undone."""
        coordinator = self._coordinator
        if self.full_read_due:
            coordinator.update_interval = timedelta(seconds=self.FULL_READ_SOON_S)
            self._fast_interval = True
        elif self._fast_interval:
            self._fast_interval = False
            coordinator.update_interval = timedelta(seconds=SUMMARY_INTERVAL_S)
