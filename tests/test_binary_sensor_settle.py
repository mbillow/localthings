"""Unit tests for LocalThingsBinarySensor's settle window (issue #1160)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from custom_components.localthings import binary_sensor as binary_sensor_module
from custom_components.localthings.binary_sensor import LocalThingsBinarySensor
from custom_components.localthings.const import FINISH_SETTLE_S
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.capabilities.operational import OPERATIONAL_STATE
from custom_components.localthings.registry.discovery import BoundEntity

_HREF = "/operational/state/vs/0"
_RUNNING = BoundEntity(
    href=_HREF,
    capability=OPERATIONAL_STATE,
    desc=next(e for e in OPERATIONAL_STATE.entities if e.key == "cycle_active"),
)


class _Washer:
    """The Running entity over one rep, with a clock advanced by hand."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.device_key = "TEST-SERIAL"
        self.config_entry = SimpleNamespace(options={})
        self.rep: dict = {}
        self.entity = LocalThingsBinarySensor(cast(LocalThingsCoordinator, self), _RUNNING)

    def resource(self, href: str) -> dict:
        return self.rep

    @property
    def data(self) -> dict:
        return flatten([_RUNNING], {_HREF: self.rep})

    def read(self, state: str, progress: str, after: float = 0.0):
        self.now += after
        self.rep = {"x.com.samsung.da.state": state, "x.com.samsung.da.progress": progress}
        return self.entity.is_on


@pytest.fixture
def washer(monkeypatch) -> _Washer:
    fake = _Washer()
    monkeypatch.setattr(binary_sensor_module, "time", SimpleNamespace(monotonic=lambda: fake.now))
    return fake


def test_the_last_stage_reported_again_right_after_finish_stays_off(washer):
    """A WF45R6300 read Spin, Finish, Spin, Finish about 3.3 s apart."""
    seen = [washer.read("Run", p, after=3.3) for p in ("Spin", "Finish", "Spin", "Finish")]
    assert seen == [True, False, False, False]


def test_a_new_cycle_after_the_window_reads_on_at_once(washer):
    washer.read("Run", "Spin")
    washer.read("Run", "Finish")
    assert washer.read("Ready", "None", after=5) is False
    assert washer.read("Run", "Wash", after=FINISH_SETTLE_S) is True


def test_a_cycle_started_inside_the_window_reads_on_once_it_ends(washer):
    washer.read("Run", "Finish")
    assert washer.read("Run", "Wash", after=FINISH_SETTLE_S - 1) is False
    assert washer.read("Run", "Wash", after=1) is True


def test_a_stuck_finish_does_not_delay_the_next_cycle(washer):
    """Some firmware leaves `progress` at Finish long after the cycle."""
    for _ in range(5):
        assert washer.read("Run", "Finish", after=30) is False
    assert washer.read("Run", "Wash", after=3) is True


def test_a_flapping_finish_does_not_extend_the_window(washer):
    washer.read("Run", "Finish")
    washer.read("Run", "Spin", after=30)
    washer.read("Run", "Finish", after=3)
    assert washer.read("Run", "Wash", after=FINISH_SETTLE_S - 33) is True


def test_each_cycle_gets_its_own_window(washer):
    for _ in range(2):
        assert washer.read("Run", "Spin", after=3600) is True
        assert washer.read("Run", "Finish", after=3) is False
        assert washer.read("Run", "Spin", after=3) is False


def test_running_is_unaffected_without_a_finish(washer):
    assert washer.read("Run", "Rinse") is True
    assert washer.read("Pause", "Rinse", after=3) is False
    assert washer.read("Run", "Rinse", after=3) is True
