"""Average power derived from the cumulative energy counter."""

from custom_components.localthings.power_average import IDLE_AFTER_S, AveragePower


def test_two_steps_give_the_average_between_the_appliance_stamps():
    power = AveragePower()
    assert power.update("81261", "1000", now=0.0) is None
    assert power.update("81275", "1046", now=60.0) == 1096


def test_an_unchanged_counter_holds_the_value_then_reads_zero():
    power = AveragePower()
    power.update("100", "1000", now=0.0)
    power.update("110", "1040", now=40.0)
    assert power.update("110", "1040", now=70.0) == 900
    assert power.update("110", "1040", now=40.0 + IDLE_AFTER_S) == 0


def test_the_first_step_after_a_pause_is_only_a_new_starting_point():
    power = AveragePower()
    power.update("100", "1000", now=0.0)
    power.update("110", "1040", now=40.0)
    power.update("110", "1040", now=4000.0)
    assert power.update("111", "4990", now=4030.0) == 0
    assert power.update("121", "5030", now=4060.0) == 900


def test_a_counter_that_goes_back_starts_over():
    power = AveragePower()
    power.update("500", "1000", now=0.0)
    power.update("510", "1040", now=40.0)
    assert power.update("3", "1080", now=80.0) is None
    assert power.update("13", "1120", now=120.0) == 900


def test_missing_and_no_reading_values_are_ignored():
    power = AveragePower()
    power.update("100", "1000", now=0.0)
    power.update("110", "1040", now=40.0)
    for watt_hours, stamp in (("0", "1080"), ("-1", "1080"), (None, "1080"), ("120", None)):
        assert power.update(watt_hours, stamp, now=60.0) == 900
