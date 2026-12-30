"""XorDetector and the repair's verdicts: spotting a freezer reading that follows the fridge
door (#1322) without mistaking the look-alikes for it (#1171, #1091)."""

from __future__ import annotations

import pytest

from custom_components.localthings.freezerdoor import (
    COOLER_HREF,
    FREEZER_HREF,
    SETTLE_S,
    SUSPECT_OPENINGS,
    XorDetector,
    both_open_verdict,
    freezer_open_verdict,
)


def _door(open_: bool) -> dict:
    return {"openState": "Open" if open_ else "Close"}


class Fridge:
    """Feeds a detector the way pushes or polls deliver door states."""

    def __init__(self) -> None:
        self.detector = XorDetector()
        self.now = 1000.0
        self.results: list[bool] = []
        self.poll(False, False)
        self.poll(False, False)

    def push(self, href: str, open_: bool, after: float) -> None:
        self.now += after
        self._observe(href, open_, True)

    def poll(self, cooler: bool, freezer: bool, after: float = 30.0) -> None:
        self.now += after
        self._observe(COOLER_HREF, cooler, False)
        self._observe(FREEZER_HREF, freezer, False)

    def _observe(self, href: str, open_: bool, pushed: bool) -> None:
        result = self.detector.observe(href, _door(open_), pushed, self.now)
        if result is not None:
            self.results.append(result)

    def coupled_opening(self) -> None:
        """#1091's log: cooler then freezer on open, freezer first on close."""
        self.push(COOLER_HREF, True, 60)
        self.push(FREEZER_HREF, True, 1.0)
        self.push(FREEZER_HREF, False, 13)
        self.push(COOLER_HREF, False, 1.0)


def test_five_coupled_openings_raise_the_question_once():
    fridge = Fridge()
    for _ in range(SUSPECT_OPENINGS - 1):
        fridge.coupled_opening()
    assert fridge.results == []
    for _ in range(3):
        fridge.coupled_opening()
    assert fridge.results == [True]


def test_both_doors_moving_together_does_not_undo_the_question():
    """On an encoded fridge the freezer reading then stays put, as it does on
    an ordinary one."""
    fridge = Fridge()
    for _ in range(SUSPECT_OPENINGS):
        fridge.coupled_opening()
    fridge.push(COOLER_HREF, True, 60)
    fridge.push(COOLER_HREF, False, 20)
    fridge.poll(False, False)
    assert fridge.results == [True]


def test_an_encoded_fridge_often_opened_with_both_doors_is_still_asked():
    fridge = Fridge()
    for _ in range(SUSPECT_OPENINGS):
        for _ in range(3):
            fridge.coupled_opening()
        fridge.push(COOLER_HREF, True, 60)
        fridge.push(COOLER_HREF, False, 20)
    assert True in fridge.results
    assert False not in fridge.results


def test_separate_doors_withdraw_the_question_in_the_end():
    fridge = Fridge()
    for _ in range(SUSPECT_OPENINGS):
        fridge.coupled_opening()
    for _ in range(SUSPECT_OPENINGS):
        fridge.push(COOLER_HREF, True, 60)
        fridge.push(COOLER_HREF, False, 20)
    fridge.poll(False, False)
    assert fridge.results == [True, False]


def test_a_freezer_that_never_reports_open_is_not_flagged():
    """#1091's other fridge, whose freezer door always reads Close."""
    fridge = Fridge()
    for _ in range(20):
        fridge.push(COOLER_HREF, True, 60)
        fridge.push(COOLER_HREF, False, 20)
    fridge.poll(False, False)
    assert fridge.results == [False]


def test_the_freezer_door_alone_counts_for_nothing():
    fridge = Fridge()
    for _ in range(10):
        fridge.push(FREEZER_HREF, True, 60)
        fridge.push(FREEZER_HREF, False, 20)
    fridge.poll(False, False)
    assert fridge.results == []
    assert fridge.detector.score == 0


def test_a_freezer_closed_as_the_fridge_opens_is_not_an_opening():
    fridge = Fridge()
    for _ in range(10):
        fridge.push(FREEZER_HREF, True, 60)
        fridge.push(FREEZER_HREF, False, 20)
        fridge.push(COOLER_HREF, True, 0.5)
        fridge.push(COOLER_HREF, False, 0.5)
    assert True not in fridge.results


def test_a_flicker_shorter_than_the_settle_time_is_ignored():
    fridge = Fridge()
    fridge.push(COOLER_HREF, True, 60)
    fridge.push(COOLER_HREF, False, SETTLE_S / 2)
    fridge.poll(False, False)
    assert fridge.results == []


def test_polling_counts_openings_it_reads_twice():
    fridge = Fridge()
    for _ in range(SUSPECT_OPENINGS):
        fridge.poll(True, True)
        fridge.poll(True, True)
        fridge.poll(False, False)
        fridge.poll(False, False)
    assert fridge.results == [True]


def test_polling_between_the_two_door_changes_settles_nothing():
    """A sample that caught one door before the other is read only once."""
    fridge = Fridge()
    for _ in range(SUSPECT_OPENINGS):
        fridge.poll(True, False, after=6)
        fridge.poll(True, True, after=6)
        fridge.poll(True, True, after=6)
        fridge.poll(False, False, after=6)
        fridge.poll(False, False, after=6)
    assert fridge.results == [True]


def test_polling_an_ordinary_fridge_never_asks():
    fridge = Fridge()
    for _ in range(10):
        fridge.poll(True, True)
        fridge.poll(True, True)
        fridge.poll(True, False)
        fridge.poll(True, False)
        fridge.poll(False, False)
        fridge.poll(False, False)
    assert True not in fridge.results


def test_other_resources_and_empty_reps_are_ignored():
    detector = XorDetector()
    assert detector.observe("/door/cvroom/0", _door(True), True, 0.0) is None
    assert detector.observe(COOLER_HREF, {}, True, 0.0) is None


OPEN, CLOSED = _door(True), _door(False)


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        ((OPEN, CLOSED), (OPEN, CLOSED), "encoded"),
        ((OPEN, OPEN), (OPEN, OPEN), "not_encoded"),
        ((CLOSED, OPEN), (CLOSED, OPEN), "fridge_closed"),
        ((CLOSED, CLOSED), (CLOSED, CLOSED), "fridge_closed"),
        # The second of the pair still to come, on opening and on closing.
        ((OPEN, CLOSED), (OPEN, OPEN), "unsettled"),
        ((OPEN, CLOSED), (CLOSED, CLOSED), "unsettled"),
        (({}, CLOSED), (OPEN, CLOSED), "cannot_read"),
        ((OPEN, CLOSED), (OPEN, {}), "cannot_read"),
    ],
)
def test_the_both_open_test(first, second, expected):
    assert both_open_verdict(first, second) == expected


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        # The encoding and a Family Hub alike.
        ((CLOSED, OPEN), (CLOSED, OPEN), "freezer_open"),
        # Only the fridge door open: an encoded fridge, then an ordinary one.
        ((OPEN, OPEN), (OPEN, OPEN), "fridge_open"),
        ((OPEN, CLOSED), (OPEN, CLOSED), "fridge_open"),
        ((CLOSED, CLOSED), (CLOSED, CLOSED), "freezer_closed"),
        ((CLOSED, {"openState": "Closed"}), (CLOSED, CLOSED), "freezer_closed"),
        ((CLOSED, CLOSED), (CLOSED, OPEN), "unsettled"),
        ((CLOSED, {"openState": "Unknown"}), (CLOSED, {"openState": "Unknown"}), "cannot_read"),
        ((CLOSED, {}), (CLOSED, OPEN), "cannot_read"),
        ((CLOSED, OPEN), ({}, OPEN), "cannot_read"),
    ],
)
def test_the_freezer_open_test(first, second, expected):
    assert freezer_open_verdict(first, second) == expected
