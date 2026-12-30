"""Freezer door readings and the tests that distinguish them.

On some fridges /door/freezer/0 reads Open when exactly one door is open.
XOR with /door/cooler/0 recovers the freezer state (#1091). Other fridges
report Close in all four positions (#440). Only the owner can confirm that
the freezer was open during a pair of closed readings.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from enum import StrEnum

COOLER_HREF = "/door/cooler/0"
FREEZER_HREF = "/door/freezer/0"
INFO_HREF = "/information/vs/0"

# Synthetic, read-time only, like finish.FIELD: never cached, written to the
# device, or part of a diagnostics dump.
FIELD = "x.localthings.freezer_open"

# The two pushes land about 1 s apart (#1091). Decoding the first one
# immediately would flash the freezer open on each fridge-door change.
SETTLE_S = 2.0

# XorDetector's score at which the owner is asked, and below zero the one that
# withdraws the question (#1322).
SUSPECT_OPENINGS = 5

# One live read of the doors: the cooler rep, then the freezer rep.
DoorReps = tuple[dict, dict]

# (board token, model code) from modelNum, which is
# "<board>|<model code>|<options>". Per model, not per board: an RB34C605CS9
# (TP1X_REF_21K|00156941) never reports the freezer door at all (#1091). Closed
# to new entries: XorDetector and CONF_FREEZER_DOOR_XOR cover other models.
_XOR_MODELS = frozenset({("TP1X_REF_21K", "70687341")})


class Mode(StrEnum):
    DIRECT = "direct"
    XOR = "xor"
    UNREPORTED = "unreported"


def xor_encoded(info: dict | None) -> bool:
    """Whether /information/vs/0 names a model with the XOR encoding."""
    parts = str((info or {}).get("x.com.samsung.da.modelNum", "")).split("|")
    return len(parts) > 1 and (parts[0], parts[1]) in _XOR_MODELS


def _held_state(first: DoorReps, second: DoorReps) -> tuple[bool, bool] | str:
    """The doors (cooler, freezer) if both reads agree, or why to try again."""
    states = [(open_state(cooler), open_state(freezer)) for cooler, freezer in (first, second)]
    cooler, freezer = states[1]
    if None in states[0] or cooler is None or freezer is None:
        return "cannot_read"
    return (cooler, freezer) if states[0] == states[1] else "unsettled"


def freezer_open_verdict(first: DoorReps, second: DoorReps) -> str:
    """What two reads SETTLE_S apart say with only the freezer door open:
    "freezer_open", or why to try again.

    Asked before both_open_verdict, because a lone open fridge door on an
    encoded fridge reads the same as a Family Hub with both open."""
    held = _held_state(first, second)
    if isinstance(held, str):
        return held
    cooler, freezer = held
    if cooler:
        return "fridge_open"
    return "freezer_open" if freezer else "freezer_closed"


def both_open_verdict(first: DoorReps, second: DoorReps) -> str:
    """What two reads SETTLE_S apart say with both doors open: "encoded",
    "not_encoded", or why to try again.

    Only this tells the encoding from a Family Hub, whose open upper door
    forces every door resource to Open (#1171)."""
    held = _held_state(first, second)
    if isinstance(held, str):
        return held
    cooler, freezer = held
    if not cooler:
        return "fridge_closed"
    return "not_encoded" if freezer else "encoded"


def open_state(rep: dict) -> bool | None:
    """Some fridges report Closed instead of Close. The ARTIK dongles
    prefix the field (#77, #83)."""
    v = rep.get("openState")
    if v is None:
        v = rep.get("x.com.samsung.da.openState")
    return v == "Open" if v in ("Open", "Close", "Closed") else None


class FreezerDoor:
    """The decoded freezer door, from the raw door reps as they're applied.

    `now` is a monotonic time in seconds; callers read it from `clock`, which
    tests replace. Thread-safe: reps arrive on the DTLS reader and executor
    threads.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.Lock()
        self._raw: dict[str, bool] = {}
        self._changed_at = float("-inf")
        self._decoded: bool | None = None

    def observe(self, href: str, rep: dict, now: float) -> bool:
        """Record a door rep; True if it changed a raw door state, which
        starts a new settle window."""
        if href not in (COOLER_HREF, FREEZER_HREF):
            return False
        value = open_state(rep)
        if value is None:
            return False
        with self._lock:
            prior = self._raw.get(href)
            if prior == value:
                return False
            # Fix what the window shows before this change opens a new one.
            self._settle(now)
            self._raw[href] = value
            # The first reading of each door is the state on startup, not a
            # change in flight: decode it straight away.
            if prior is not None:
                self._changed_at = now
            return True

    def value(self, now: float) -> bool | None:
        """The freezer door's open state, or None until both doors are known."""
        with self._lock:
            self._settle(now)
            return self._decoded

    def _settle(self, now: float) -> None:
        cooler = self._raw.get(COOLER_HREF)
        freezer = self._raw.get(FREEZER_HREF)
        if cooler is None or freezer is None:
            return
        if self._decoded is None or now - self._changed_at >= SETTLE_S:
            self._decoded = cooler != freezer


class XorDetector:
    """Notices a freezer reading that follows every fridge-door change.

    Compares door states that held still, so the order and spacing of the two
    pushes don't matter. A polled state must also be read twice: a single
    sample can fall between the two resources changing. This only raises the
    question, because a Family Hub couples its doors the same way (both_open_verdict).

    It keeps a score, because no single change is proof: an encoded freezer
    reading stays put when both doors move together.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._raw: dict[str, bool] = {}
        self._changed_at = float("-inf")
        self._unconfirmed: set[str] = set()
        self._held: tuple[bool, bool] | None = None
        self.score = 0

    def observe(self, href: str, rep: dict, pushed: bool, now: float) -> bool | None:
        """True when coupled openings raise the score to SUSPECT_OPENINGS, False
        when separate fridge-door changes lower it to the negative, else None."""
        if href not in (COOLER_HREF, FREEZER_HREF) or (value := open_state(rep)) is None:
            return None
        with self._lock:
            unchanged = self._raw.get(href) == value
            quiet = now - self._changed_at >= SETTLE_S
            if unchanged and quiet:
                self._unconfirmed.discard(href)
            result = self._hold() if quiet and not self._unconfirmed else None
            if not unchanged:
                self._raw[href] = value
                self._changed_at = now
                self._unconfirmed = set() if pushed else {COOLER_HREF, FREEZER_HREF}
            return result

    def _hold(self) -> bool | None:
        if len(self._raw) < 2:
            return None
        before, held = self._held, (self._raw[COOLER_HREF], self._raw[FREEZER_HREF])
        self._held = held
        if before is None or before[0] == held[0]:
            return None
        if before[1] == held[1]:
            return self._scored(-1)
        # Counted only from both closed: with the freezer already open, a
        # normal fridge looks the same if it closes as the fridge opens.
        if before != (False, False):
            return None
        return self._scored(1)

    def _scored(self, change: int) -> bool | None:
        score = max(-SUSPECT_OPENINGS, min(SUSPECT_OPENINGS, self.score + change))
        moved, self.score = score != self.score, score
        return score > 0 if moved and abs(score) == SUSPECT_OPENINGS else None
