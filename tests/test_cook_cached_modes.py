"""Issue #1062: an LCD_R18 board that lost its modes after a Wi-Fi restart."""

from custom_components.localthings.registry.capabilities import cook
from tests.conftest import _load_device


def _spell(resources):
    mode = {
        **resources["/mode/vs/0"],
        "x.com.samsung.da.supportedModes": ["HOMECARE_WIZARD_V2"],
        "x.com.samsung.da.modeSpec": "[]",
    }
    return {**resources, "/mode/vs/0": mode}


def _remembered():
    resources = _load_device("microwave_mw7300b")
    spec = resources["/mode/vs/0"]["x.com.samsung.da.modeSpec"]
    return resources, cook.with_cached_specs(_spell(resources), {"/mode/vs/0": spec})


def test_the_remembered_spec_restores_the_modes():
    resources, remembered = _remembered()
    assert cook.using_cached_modes(remembered)
    assert set(cook.startable_modes(remembered)) == set(cook.startable_modes(resources))
    assert cook.startable_modes(remembered)


def test_a_board_listing_its_own_modes_is_not_on_cached_modes():
    resources = _load_device("microwave_mw7300b")
    spec = resources["/mode/vs/0"]["x.com.samsung.da.modeSpec"]
    mode = {**resources["/mode/vs/0"], "x.com.samsung.da.modeSpec": "[]"}
    filled = cook.with_cached_specs({**resources, "/mode/vs/0": mode}, {"/mode/vs/0": spec})
    assert not cook.using_cached_modes(filled)
    assert (
        filled["/mode/vs/0"]["x.com.samsung.da.supportedModes"]
        == (resources["/mode/vs/0"]["x.com.samsung.da.supportedModes"])
    )


def test_a_staged_start_powers_on_and_sends_no_run():
    plan = cook.CookPlan(mode="Convection", temperature=160, unit="C", duration=60)
    staged = plan.batch(stage_only=True)
    hrefs = [element["href"] for element in staged]
    assert hrefs[:2] == ["/devices/0", "/power/vs/0"]
    assert staged[1]["rep"] == {"x.com.samsung.da.power": "On"}
    operation = next(e["rep"] for e in staged if e["href"] == cook.OPERATION_HREF)
    assert operation == {"x.com.samsung.da.operationTime": "00:01:00"}


def test_a_normal_start_is_unchanged():
    plan = cook.CookPlan(mode="Convection", temperature=160, unit="C", duration=60)
    body = plan.batch()
    assert "/power/vs/0" not in [e["href"] for e in body]
    operation = next(e["rep"] for e in body if e["href"] == cook.OPERATION_HREF)
    assert operation["x.com.samsung.da.state"] == "Run"


def test_a_staged_lower_cavity_start_writes_no_power():
    plan = cook.CookPlan(mode="LowerConvection", temperature=160, unit="C", duration=60)
    staged = plan.batch(lambda href: href.replace("/vs/0", "/vs/1"), stage_only=True)
    assert not any("power" in element["href"] for element in staged)
    operation = next(e["rep"] for e in staged if e["href"] == "/operational/state/vs/1")
    assert "x.com.samsung.da.state" not in operation
