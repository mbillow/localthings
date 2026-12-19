"""NE6717A-/AA0 accepts a unit-only item in either direction while idle."""

from copy import deepcopy
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.localthings.const import DOMAIN
from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.registry.capabilities.range import RANGE_SETPOINT
from custom_components.localthings.registry.entities import SelectDesc
from tests.conftest import _load_device

TEMP = "/temperatures/vs/0"
PREFIX = "x.com.samsung.da."
DESC = next(
    d
    for d in RANGE_SETPOINT.entities
    if isinstance(d, SelectDesc) and d.key == "range_temperature_unit"
)


def idle(unit="Fahrenheit"):
    return {
        TEMP: {
            PREFIX + "items": [
                {
                    PREFIX + "id": "0",
                    PREFIX + "desired": "0",
                    PREFIX + "unit": unit,
                    PREFIX + "current": "175" if unit == "Fahrenheit" else "80",
                }
            ]
        },
        "/mode/vs/0": {
            PREFIX + "modes": ["NoOperation"],
            PREFIX + "options": ["DeviceType_NE6717A-/AA0"],
        },
        "/remotectrl/vs/0": {PREFIX + "remoteControlEnabled": "true"},
        "/oven/vs/0": {PREFIX + "state": "Ready"},
        "/operational/state/vs/0": {
            PREFIX + "state": "Ready",
            PREFIX + "remainingTime": "00:00:00",
        },
        "/cooktopmonitoring/vs/0": {
            PREFIX + "cooktopRunningState": "Ready",
            PREFIX + "warmingCenterState": "Off",
            PREFIX + "cooktopMonitoring": "0",
        },
    }


def test_discovery_and_validation():
    resources = idle()
    rep = resources[TEMP]
    assert DESC.exists_fn and DESC.exists_fn(rep, resources)
    assert DESC.validate_fn and DESC.validate_fn("Kelvin", rep, resources)
    for href in DESC.validation_hrefs:
        missing = dict(resources)
        missing.pop(href)
        assert DESC.validate_fn("Celsius", missing.get(TEMP, {}), missing)
    for field in ("cooktopRunningState", "warmingCenterState", "cooktopMonitoring"):
        active = deepcopy(resources)
        active["/cooktopmonitoring/vs/0"][PREFIX + field] = "1"
        assert DESC.validate_fn("Celsius", rep, active)
    rep[PREFIX + "items"][0][PREFIX + "desired"] = "350"
    assert DESC.validate_fn("Celsius", rep, resources)
    resources["/mode/vs/0"][PREFIX + "options"] = ["DeviceType_other"]
    assert not DESC.exists_fn(rep, resources)
    assert not DESC.exists_fn({}, idle())


@pytest.mark.parametrize(
    ("initial", "target"), [("Celsius", "Fahrenheit"), ("Fahrenheit", "Celsius")]
)
@pytest.mark.parametrize("failure", [None, "busy", "timeout", "refused"])
async def test_live_check_and_minimal_write(
    hass, mock_entry, mock_coordinator_observe_session, monkeypatch, initial, target, failure
):
    # Periodic cavity temperature reads share the same session as preflight.
    monkeypatch.setattr(LocalThingsCoordinator, "_run_subpolls", AsyncMock())
    fake = mock_coordinator_observe_session
    resources = _load_device("range")
    resources.update(idle(initial))
    with patch.object(LocalThingsCoordinator, "_poll_once", return_value=resources):
        await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
    units = [s for s in hass.states.async_all("select") if "temperature_unit" in s.entity_id]
    assert len(units) == 1, hass.states.async_entity_ids("select")
    assert units[0].state == initial.lower()
    assert units[0].attributes["options"] == ["celsius", "fahrenheit"]

    async def select():
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": units[0].entity_id, "option": target.lower()},
            blocking=True,
        )

    current = idle(initial)
    if failure == "busy":
        current["/oven/vs/0"][PREFIX + "state"] = "Running"
    coordinator = hass.data[DOMAIN][mock_entry.entry_id]
    at_write = []

    def write(*args, **kwargs):
        at_write.append(deepcopy(coordinator.entity_rep(TEMP)))
        return 0x44, None

    fake.write = Mock(side_effect=write)
    requests = []

    def read(path, **kwargs):
        href = "/" + "/".join(path)
        requests.append(href)
        if href == "/oven/vs/0":
            if failure == "timeout":
                raise TimeoutError
            if failure == "refused":
                return 0x84, None
        return 0x45, current.get(href, {})

    fake.pace = lambda: requests.append("pace")
    fake.read = read
    assert DESC.rep_fn and DESC.rep_fn(resources[TEMP]) == initial
    if failure:
        with pytest.raises(ServiceValidationError) as err:
            await select()
        assert err.value.translation_key == "range_unit_unavailable"
        fake.write.assert_not_called()
        assert not fake.closed
        expected = list(DESC.validation_hrefs)
        if failure in ("timeout", "refused"):
            expected = expected[: expected.index("/oven/vs/0") + 1]
        assert requests == [event for href in expected for event in ("pace", href)]
    else:
        await select()
        fake.write.assert_called_once()
        assert at_write == [idle(initial)[TEMP]]
        assert fake.write.call_args.args[:2] == (
            ["temperatures", "vs", "0"],
            {PREFIX + "items": [{PREFIX + "id": "0", PREFIX + "unit": target}]},
        )
