"""Average power derived from the cumulative energy counter."""

from custom_components.localthings.power_average import IDLE_AFTER_S, AveragePower


def _feed(power, watt_hours, first_stamp=1000, step=32):
    return [
        power.update(str(value), str(first_stamp + i * step), now=i * step)
        for i, value in enumerate(watt_hours)
    ]


def test_no_value_until_the_window_is_full():
    values = _feed(AveragePower(), [100, 108, 116, 124, 132, 140])
    assert values == [None, None, None, None, None, 900]


def test_uneven_counter_steps_are_averaged():
    values = _feed(AveragePower(), [100, 100, 100, 124, 124, 140, 140, 148])
    assert values[5:] == [900, 900, 1080]


def test_a_counter_that_stops_reads_zero_after_the_window():
    values = _feed(AveragePower(), [100, 110, 120, 130, 140, 150] + [150] * 5)
    assert values[-1] == 0


def test_a_stamp_that_stops_advancing_reads_zero():
    power = AveragePower()
    _feed(power, [100, 108, 116, 124, 132, 140])
    assert power.update("140", "1160", now=200.0) == 900
    assert power.update("140", "1160", now=160.0 + IDLE_AFTER_S) == 0


def test_a_reset_or_a_gap_starts_over():
    power = AveragePower()
    _feed(power, [100, 108, 116, 124, 132, 140])
    assert power.update("3", "1192", now=192.0) is None
    _feed(power, [100, 108, 116, 124, 132, 140], first_stamp=2000)
    assert power.update("900", "9000", now=7000.0) is None


def test_missing_and_no_reading_values_are_ignored():
    power = AveragePower()
    _feed(power, [100, 108, 116, 124, 132, 140])
    for watt_hours, stamp in (("0", "1192"), ("-1", "1192"), (None, "1192"), ("150", None)):
        assert power.update(watt_hours, stamp, now=192.0) == 900
