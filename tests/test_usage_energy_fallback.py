"""The usage file as a *fallback* source of cumulative energy (issue #301).

Only useful where the appliance does not report the number directly. Where
both exist the file is pure duplication -- measured on a dishwasher, whose
single record matched `cumulativePower` and `cumulativeDate` exactly -- and
two `total_increasing` energy sensors for one physical meter is the
double-count trap issue #329 warns about.

So the two sources share the key `energy_kwh` and their `exists_fn` are
exact complements, the same shape as common's POWER_GENERIC/POWER_VS_FALLBACK
pair: an appliance gets one energy entity from whichever source can supply
it, and its entity_id does not depend on which.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from custom_components.localthings.registry import usagedb
from custom_components.localthings.registry.adapter import flatten
from custom_components.localthings.registry.capabilities import common
from custom_components.localthings.registry.discovery import discover
from custom_components.localthings.registry.encode import from_json_safe
from custom_components.localthings.registry.registry import CAPABILITIES

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ENERGY = common.HREF_ENERGY_CONSUMPTION
TRANSFER = "/file/transfer/vs/0"


def _blob(name: str = "refrigerator_tp1x_ref_21k") -> bytes:
    data = json.loads((FIXTURES / "usage_blobs.json").read_text())[name]
    return from_json_safe(data["blob"])


def _transfer_rep(blob: bytes | None = None) -> dict:
    return {
        usagedb.ITEMS_FIELD: [
            {
                "x.com.samsung.name": "/mnt/usage.db",
                usagedb.BLOB_FIELD: _blob() if blob is None else blob,
            }
        ]
    }


def _state(resources: dict) -> dict:
    return flatten(discover(resources, CAPABILITIES), resources)


def test_the_file_supplies_energy_when_the_meter_reports_none():
    """#285's washer: `cumulativePower` vanished from the rep entirely while
    the appliance kept recording to the file."""
    state = _state(
        {
            ENERGY: {"x.com.samsung.da.instantaneousPower": "-500"},
            TRANSFER: _transfer_rep(),
        }
    )
    assert state["energy_kwh"] == 1141.0


def test_the_file_supplies_energy_when_there_is_no_meter_resource_at_all():
    assert _state({TRANSFER: _transfer_rep()})["energy_kwh"] == 1141.0


def test_the_meter_wins_when_it_reports_cumulative_power():
    """The fallback must not shadow the live meter, which updates every poll
    where the file is a once-a-day rollup."""
    state = _state(
        {
            ENERGY: {"x.com.samsung.da.cumulativePower": "1141141"},
            TRANSFER: _transfer_rep(),
        }
    )
    # wh_to_kwh keeps every Wh; the file's own resolution is 0.1 kWh.
    assert state["energy_kwh"] == 1141.141


def test_a_zero_meter_reading_still_wins():
    """A permanent, correct `0` -- the ARTIK051_KRAC_18K of issue #302, whose
    hardware genuinely has no meter. The field being *present* is what
    decides, not its value, so this stays the meter's entity and the file
    does not quietly substitute a different number for it. The 0 itself reads
    as unknown (issue #488, see common.lifetime_wh_to_kwh)."""
    state = _state(
        {
            ENERGY: {"x.com.samsung.da.cumulativePower": "0"},
            TRANSFER: _transfer_rep(),
        }
    )
    assert "energy_kwh" in state
    assert state["energy_kwh"] is None


def test_a_not_yet_fetched_meter_stub_wins():
    """A stub rep means "not fetched yet", and ENERGY_METER includes its own
    entity on that basis. Treating it as absent here would put two entities
    on one key, and flatten() would silently pick one."""
    state = _state({ENERGY: {"href": ENERGY}, TRANSFER: _transfer_rep()})
    assert state.get("energy_kwh") is None


@pytest.mark.parametrize(
    "resources",
    [
        {ENERGY: {"x.com.samsung.da.cumulativePower": "1141141"}, TRANSFER: _transfer_rep()},
        {ENERGY: {"x.com.samsung.da.instantaneousPower": "-500"}, TRANSFER: _transfer_rep()},
        {TRANSFER: _transfer_rep()},
        {ENERGY: {"x.com.samsung.da.cumulativePower": "1141141"}},
    ],
    ids=["meter-and-file", "file-only", "no-meter-resource", "meter-only"],
)
def test_exactly_one_source_ever_binds_energy_kwh(resources):
    """The invariant the shared key depends on. Two BoundEntity on one key
    would collapse in flatten() rather than error, so a gating mistake would
    be silent."""
    bound = discover(resources, CAPABILITIES)
    energy = [b for b in bound if b.desc.key == "energy_kwh"]
    # Both sources must gate themselves; an unguarded one would be the bug.
    assert all(b.desc.exists_fn is not None for b in energy)
    included = [
        b
        for b in energy
        if b.desc.exists_fn is not None and b.desc.exists_fn(resources.get(b.href) or {}, resources)
    ]
    assert len(included) <= 1


def test_no_entity_when_the_blob_cannot_be_decoded():
    """An unreadable payload must produce nothing, not a permanently-unknown
    entity. This is the ARTIK051_KRAC_18K byte shape, whose value field is
    runtime hours rather than energy."""
    krac = struct.pack("<QI", 1_690_156_800, 14545)
    state = _state({ENERGY: {}, TRANSFER: _transfer_rep(krac)})
    assert "energy_kwh" not in state


def test_no_entity_when_the_file_is_absent():
    assert "energy_kwh" not in _state({ENERGY: {}})


# ---------------------------------------------------------------------------
# Runtime hours (#329). Not a fallback -- no other resource on these boards
# reports it, so there is nothing to defer to.
# ---------------------------------------------------------------------------


def _prac_like(last_tenths_of_hours: int = 62700, days: int = 12) -> bytes:
    """A PRAC-shaped file, hand-built: no capture of that board exists here.
    <ts><energy in Wh><runtime in tenths of an hour>, runtime moving in half
    hours as both AC reports describe."""
    step = 5 * (last_tenths_of_hours // (5 * days) or 1)
    start = last_tenths_of_hours - step * (days - 1)
    return b"".join(
        struct.pack("<III", 1_780_000_000 + i * 86400, 4_888_612 + i * 1200, start + i * step)
        for i in range(days)
    )


def test_runtime_is_published_alongside_no_meter_of_its_own():
    state = _state(
        {
            ENERGY: {"x.com.samsung.da.cumulativePower": "5118585"},
            TRANSFER: _transfer_rep(_prac_like()),
        }
    )
    assert state["usage_runtime_hours"] == 6270.0
    # The meter still owns energy here, as it should.
    assert state["energy_kwh"] == 5118.585


def test_no_runtime_entity_on_a_board_whose_third_field_is_a_month_label():
    """The fridge. Publishing its month number as "8 hours" is exactly the
    mistake the classifier exists to prevent."""
    state = _state({ENERGY: {}, TRANSFER: _transfer_rep()})
    assert "usage_runtime_hours" not in state


def test_no_runtime_entity_when_there_is_no_usable_file():
    assert "usage_runtime_hours" not in _state({ENERGY: {}})


def test_a_runtime_board_publishes_no_energy_fallback():
    """The scale guard, at entity level: #329's board stores energy in Wh
    where every other measured family stores tenths of a kWh, and nothing in
    the bytes says which. Its own meter works, so it loses nothing."""
    state = _state({ENERGY: {}, TRANSFER: _transfer_rep(_prac_like())})
    assert state["usage_runtime_hours"] == 6270.0
    assert "energy_kwh" not in state


# ---------------------------------------------------------------------------
# Air conditioners (#741): the energy field is plain Wh on every AC measured.
# ---------------------------------------------------------------------------


def _ac_state(resources: dict) -> dict:
    from custom_components.localthings.registry.by_type.airconditioner import REGISTRY

    return flatten(discover(resources, REGISTRY.capabilities), resources)


def _cac_like(last_wh: int = 694954, days: int = 12) -> bytes:
    """#741's A-CAWW-TP2-20-COMMON, hand-built from the reported newest record
    `(ts, 694954, 0)`: plain Wh beside a third field that is zero throughout."""
    return b"".join(
        struct.pack("<III", 1_780_000_000 + i * 86400, last_wh - (days - 1 - i) * 900, 0)
        for i in range(days)
    )


def test_an_ac_with_an_all_zero_third_field_reads_plain_wh():
    """The washer-shaped third field would otherwise read 69,495.4 kWh where
    SmartThings shows 694.957."""
    state = _ac_state({TRANSFER: _transfer_rep(_cac_like())})
    assert state["energy_kwh"] == pytest.approx(694.954)
    # The shared capability still reads that shape as a washer's.
    assert _state({ENERGY: {}, TRANSFER: _transfer_rep(_cac_like())})["energy_kwh"] == (
        pytest.approx(69495.4)
    )


def test_an_ac_runtime_board_still_publishes_no_energy_fallback():
    """#488's TP2X_RAC_20K capture. On a multi-split the energy beside a
    runtime counter is the shared outdoor unit's (#329), so a per-head
    sensor would count it once per head."""
    data = json.loads((FIXTURES / "usage_blobs.json").read_text())["airconditioner_tp2x_rac_20k"]
    state = _ac_state({TRANSFER: _transfer_rep(from_json_safe(data["blob"]))})
    assert "energy_kwh" not in state
    assert state["usage_runtime_hours"] == data["runtime_hours"]


def test_an_ac_meter_still_wins_over_the_file():
    state = _ac_state(
        {
            ENERGY: {"x.com.samsung.da.cumulativePower": "694957"},
            TRANSFER: _transfer_rep(_cac_like()),
        }
    )
    assert state["energy_kwh"] == 694.957
