"""PowerCalibrator: how many times too high a refrigerator's power reads,
measured from its own energy counter (#1156)."""

from __future__ import annotations

import itertools
import json
import random

import pytest

from custom_components.localthings.powerscale import (
    COUNTER_RESET_WH,
    DAY_S,
    ENERGY,
    ENERGY_UNIT,
    LOCK_WH,
    MAX_HOLD_S,
    POWER,
    POWER_UNIT,
    PowerCalibrator,
    corrected,
)

STEP_S = 30
BLOCK_S = 900
DAY_STEPS = int(DAY_S / STEP_S)


def _rep(watts, energy, **extra) -> dict:
    return {
        POWER: str(watts),
        POWER_UNIT: "W",
        ENERGY: str(energy),
        ENERGY_UNIT: "Wh",
        **extra,
    }


class Appliance:
    """A refrigerator drawing a changing load, read every STEP_S seconds.

    With `block` it reports as a Family Hub does: the last block's energy
    times 60 as its watts, and a counter that moves once per block.
    """

    def __init__(self, calibrator: PowerCalibrator | None = None, *, block: bool = True) -> None:
        self.calibrator = calibrator or PowerCalibrator()
        self.block = block
        self.random = random.Random(1)
        self.now = 1000.0
        self.used_wh = 0.0
        self.block_wh = 0.0
        self.load = 80.0
        self.reported = 1200.0
        self.counter = 500_000.0

    def tick(self) -> dict:
        self.now += STEP_S
        self.block_wh += self.load * STEP_S / 3600
        if self.now % BLOCK_S == 100:
            self.counter += round(self.block_wh)
            self.reported = round(self.block_wh * 60)
            self.block_wh = 0.0
            self.load = self.random.uniform(20, 160)
        return _rep(self.reported if self.block else round(self.load), int(self.counter))

    def run(self, steps: int) -> int:
        """Read `steps` times; how many readings completed a window."""
        return sum(self.calibrator.observe(self.tick(), self.now) for _ in range(steps))


def _ratio(calibrator: PowerCalibrator) -> float:
    return calibrator.diagnostics()["measured_ratio"]


def test_a_family_hub_is_offered_a_factor_near_15_after_a_day():
    fridge = Appliance()
    fridge.run(DAY_STEPS - 10)
    assert not fridge.calibrator.offerable
    fridge.run(BLOCK_S // STEP_S * 3)
    assert fridge.calibrator.offerable
    assert _ratio(fridge.calibrator) == pytest.approx(15, rel=0.03)
    # Nothing is applied until the user agrees.
    assert fridge.calibrator.factor is None


def test_correct_watts_are_never_offered_a_factor():
    fridge = Appliance(block=False)
    fridge.run(DAY_STEPS * 3)
    assert _ratio(fridge.calibrator) == pytest.approx(1, rel=0.05)
    assert not fridge.calibrator.offerable
    assert not fridge.calibrator.accept()
    assert fridge.calibrator.factor is None


def test_the_factor_is_a_ratio_of_totals():
    """One quiet and one busy stretch weigh in by their energy, not equally."""
    calibrator = PowerCalibrator()
    now, energy = 0.0, 1000
    calibrator.observe(_rep(100, energy), now)
    for watts, gained in ((100, 1), (100, 5), (6000, 50)):
        # 5 minutes at `watts`, then the counter steps.
        now, energy = now + 300, energy + gained
        calibrator.observe(_rep(watts, energy), now)
    now += 300
    calibrator.observe(_rep(100, energy + 100), now)
    # 100 W and 6000 W held for 5 minutes each over the windows that count.
    power_wh = (100 + 100 + 6000) * 300 / 3600
    assert _ratio(calibrator) == pytest.approx(power_wh / (5 + 50 + 100), abs=0.001)


def test_a_gap_is_left_out_of_both_sides():
    fridge = Appliance()
    fridge.run(DAY_STEPS)
    before = fridge.calibrator.snapshot()
    for _ in range(int(DAY_S * 2 / STEP_S)):
        fridge.tick()
    # The first step after the gap covers time nobody saw.
    assert fridge.run(BLOCK_S // STEP_S) == 0
    after = fridge.calibrator.snapshot()
    assert after["energy_wh"] == before["energy_wh"]
    assert after["power_wh"] == before["power_wh"]
    assert after["seconds"] == before["seconds"]
    assert fridge.run(BLOCK_S // STEP_S * 4) > 0
    assert _ratio(fridge.calibrator) == pytest.approx(15, rel=0.04)


def test_an_outage_shorter_than_a_hold_also_drops_the_window():
    fridge = Appliance()
    assert fridge.run(BLOCK_S // STEP_S * 2) > 0
    fridge.calibrator.interrupt()
    assert fridge.run(BLOCK_S // STEP_S) == 0


@pytest.mark.parametrize("factor", [1.0, 0.0])
def test_slow_reads_count_until_the_hold_limit(factor):
    """A board read per href is refreshed every two minutes or so."""
    calibrator = PowerCalibrator()
    gap = MAX_HOLD_S + (1 - factor)
    accepted = [calibrator.observe(_rep(900, 1000 + i), i * gap) for i in range(6)]
    assert any(accepted) is bool(factor)


@pytest.mark.parametrize(
    "bad",
    [
        _rep(-500, 500_000),
        _rep("", 500_000),
        _rep("nan", 500_000),
        _rep(65278, 500_000),
        _rep(900, 0),
        _rep(900, -1),
        _rep(900, 500_000, **{POWER_UNIT: "KW"}),
        _rep(900, 500_000, **{ENERGY_UNIT: "kWh"}),
        {},
        {"href": "/energy/consumption/vs/0"},
    ],
)
def test_an_invalid_reading_discards_the_window_and_the_step_after_it(bad):
    fridge = Appliance()
    fridge.run(BLOCK_S // STEP_S * 4)
    before = fridge.calibrator.snapshot()
    fridge.now += 1
    assert not fridge.calibrator.observe(bad, fridge.now)
    fridge.now -= 1
    assert fridge.run(BLOCK_S // STEP_S) == 0
    after = fridge.calibrator.snapshot()
    assert (after["power_wh"], after["energy_wh"]) == (before["power_wh"], before["energy_wh"])


def test_a_rollback_counts_nothing_until_the_old_peak_is_passed():
    fridge = Appliance()
    fridge.run(DAY_STEPS)
    before = fridge.calibrator.snapshot()
    peak = before["peak"]
    fridge.counter -= 100
    while int(fridge.counter) <= peak:
        assert fridge.run(1) == 0
    after = fridge.calibrator.snapshot()
    assert after["energy_wh"] == before["energy_wh"]
    fridge.run(DAY_STEPS)
    assert _ratio(fridge.calibrator) == pytest.approx(15, rel=0.03)


def test_two_rollbacks_a_day_leave_the_factor_alone():
    fridge = Appliance()
    for _ in range(20):
        fridge.run(DAY_STEPS // 2)
        fridge.counter -= fridge.random.randint(5, 100)
    assert _ratio(fridge.calibrator) == pytest.approx(15, rel=0.03)


def test_a_counter_that_started_over_is_followed():
    fridge = Appliance()
    fridge.run(DAY_STEPS)
    before = fridge.calibrator.snapshot()["energy_wh"]
    fridge.counter = 10.0
    fridge.run(DAY_STEPS)
    after = fridge.calibrator.snapshot()
    assert after["peak"] < COUNTER_RESET_WH * 10
    assert after["energy_wh"] > before
    # And back: the jump isn't energy used.
    fridge.counter = 500_000.0
    fridge.run(DAY_STEPS)
    assert _ratio(fridge.calibrator) == pytest.approx(15, rel=0.03)


def test_a_counter_that_stops_and_resumes_is_not_a_high_ratio():
    """#668: hours of correct watts next to a counter standing still."""
    fridge = Appliance(block=False)
    fridge.run(DAY_STEPS)
    for _ in range(3):
        frozen = fridge.counter
        for _ in range(DAY_STEPS):
            rep = fridge.tick()
            fridge.calibrator.observe({**rep, ENERGY: str(int(frozen))}, fridge.now)
        fridge.counter = frozen
        fridge.run(DAY_STEPS // 4)
    assert _ratio(fridge.calibrator) == pytest.approx(1, rel=0.05)


def test_a_stuck_power_reading_is_never_offered():
    """#1241's board always reads 7 W. A higher stuck value could land in range."""
    fridge = Appliance()
    fridge.run(1)
    for _ in range(DAY_STEPS * 2):
        fridge.calibrator.observe({**fridge.tick(), POWER: "1300"}, fridge.now)
    assert 10 < _ratio(fridge.calibrator) < 20
    assert not fridge.calibrator.offerable


def test_a_counter_in_the_wrong_unit_is_never_offered():
    """Correct watts over a counter ten times too slow look like a factor of 10."""
    fridge = Appliance(block=False)
    for _ in range(DAY_STEPS * 6):
        rep = fridge.tick()
        fridge.calibrator.observe({**rep, ENERGY: str(int(fridge.counter / 12))}, fridge.now)
    assert 10 < _ratio(fridge.calibrator) < 20
    assert fridge.calibrator.snapshot()["energy_wh"] >= 1000
    assert not fridge.calibrator.offerable


def test_an_accepted_factor_moves_at_most_daily_and_then_locks():
    fridge = Appliance()
    fridge.run(DAY_STEPS + 200)
    assert fridge.calibrator.accept()
    factors = [fridge.calibrator.factor]
    changed_at = [fridge.now]
    while not fridge.calibrator.diagnostics()["locked"]:
        fridge.run(1)
        if fridge.calibrator.factor != factors[-1]:
            factors.append(fridge.calibrator.factor)
            changed_at.append(fridge.now)
    assert len(factors) > 2
    # Counted in matched time, which trails the clock by the open window.
    assert all(b - a >= DAY_S - BLOCK_S for a, b in itertools.pairwise(changed_at))
    assert fridge.calibrator.snapshot()["energy_wh"] >= LOCK_WH

    locked = fridge.calibrator.snapshot()
    assert fridge.run(DAY_STEPS * 3) == 0
    assert fridge.calibrator.snapshot() == locked


def test_an_unanswered_offer_stops_measuring_and_locks_when_accepted():
    fridge = Appliance()
    fridge.run(DAY_STEPS * 10)
    assert fridge.calibrator.snapshot()["energy_wh"] >= LOCK_WH
    assert fridge.run(DAY_STEPS) == 0
    assert fridge.calibrator.offerable
    assert fridge.calibrator.accept()
    assert fridge.calibrator.diagnostics()["locked"]


def test_a_restart_keeps_the_totals_and_drops_the_open_window():
    fridge = Appliance()
    fridge.run(DAY_STEPS + 200)
    fridge.calibrator.accept()
    stored = json.loads(json.dumps(fridge.calibrator.snapshot()))

    fridge.calibrator = PowerCalibrator(stored)
    assert fridge.calibrator.snapshot() == stored
    assert fridge.run(BLOCK_S // STEP_S) == 0
    assert fridge.run(BLOCK_S // STEP_S * 2) > 0
    assert _ratio(fridge.calibrator) == pytest.approx(15, rel=0.03)


def test_a_restart_during_a_rollback_still_waits_for_the_old_peak():
    fridge = Appliance()
    fridge.run(DAY_STEPS)
    fridge.counter -= 100
    fridge.run(10)
    stored = fridge.calibrator.snapshot()
    fridge.calibrator = PowerCalibrator(stored)
    while int(fridge.counter) <= stored["peak"]:
        assert fridge.run(1) == 0


@pytest.mark.parametrize(
    "stored",
    [
        None,
        [],
        {},
        {"factor": 15.0},
        {**PowerCalibrator().snapshot(), "power_wh": "12"},
        {**PowerCalibrator().snapshot(), "energy_wh": float("nan")},
        {**PowerCalibrator().snapshot(), "factor": 0.0},
    ],
)
def test_malformed_stored_totals_start_over(stored):
    assert PowerCalibrator(stored).snapshot() == PowerCalibrator().snapshot()


def test_reset_forgets_the_factor():
    fridge = Appliance()
    fridge.run(DAY_STEPS + 200)
    fridge.calibrator.accept()
    fridge.calibrator.reset()
    assert fridge.calibrator.snapshot() == PowerCalibrator().snapshot()


def test_corrected_leaves_placeholders_alone():
    assert corrected(_rep(1265, 1), 14.92)[POWER] == 84.8
    assert corrected(_rep(-500, 1), 15)[POWER] == "-500"
    assert corrected({}, 15) == {}
