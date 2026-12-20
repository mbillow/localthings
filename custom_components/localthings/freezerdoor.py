"""The freezer door on fridges whose /door/freezer/0 reports fridge XOR freezer.

On these models /door/freezer/0 reads Open when exactly one door is open, so
it is Open with only the fridge open and Close with both open; /door/cooler/0
is the fridge door as usual (issue #1091, RL34C652CSA live reads covering all
four combinations). The freezer door is therefore freezer_raw XOR cooler.

A fridge-door change pushes both hrefs about 1 s apart, in opposite order on
open and close, so decoding each push as it lands would flash the freezer open
on every fridge open and close. The decoded state only moves once both hrefs
have held still for SETTLE_S; until then it keeps its last value.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

COOLER_HREF = "/door/cooler/0"
FREEZER_HREF = "/door/freezer/0"
INFO_HREF = "/information/vs/0"

# Synthetic, read-time only, like finish.FIELD: never cached, written to the
# device, or part of a diagnostics dump.
FIELD = "x.localthings.freezer_open"

# The pair lands about 1 s apart (#1091's logs); margin for a slow push.
SETTLE_S = 2.0

# (board token, model code) from modelNum, which is
# "<board>|<model code>|<options>". Per model, not per board: an RB34C605CS9
# (TP1X_REF_21K|00156941) never reports the freezer door at all (#1091).
_XOR_MODELS = frozenset({("TP1X_REF_21K", "70687341")})


def xor_encoded(info: dict | None) -> bool:
    """Whether /information/vs/0 names a model with the XOR encoding."""
    parts = str((info or {}).get("x.com.samsung.da.modelNum", "")).split("|")
    return len(parts) > 1 and (parts[0], parts[1]) in _XOR_MODELS


def _open(rep: dict) -> bool | None:
    v = rep.get("openState")
    return None if v is None else v == "Open"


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
        value = _open(rep)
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
