"""scripts/triage_dump.py: a diagnostics download in, a scrubbed fixture out."""

import json
import subprocess
import sys

import pytest

from custom_components.localthings.registry.capabilities import cook
from custom_components.localthings.registry.encode import json_safe
from custom_components.localthings.registry.redact import redact_resources
from custom_components.localthings.registry.subdevices import canonical_view
from scripts import device_fixtures as df

_CLI = "scripts/triage_dump.py"


def _download(name: str) -> dict:
    """What diagnostics.py would report for a fixture's appliance."""
    fixture = df.load_fixture(name)
    found = df.discover_fixture(fixture)
    siblings = [*found.materialized, *(s.subdevice for s in found.skipped)]
    main = {
        href: rep
        # Discovery drops the hrefs a TV lists but never answers.
        for href, rep in {**found.resources, **fixture.resources}.items()
        if not any(su.owns(href) for su in siblings)
    }

    def block(su) -> dict:
        return {
            "kind": su.kind,
            "key": su.key,
            "seed_path": "/" + "/".join(su.seed_path) if su.seed_path else None,
            "flat_hrefs": list(su.flat_hrefs),
            "resources": redact_resources(canonical_view(su, found.resources, siblings)),
        }

    raw = fixture.raw
    data = {
        "identity": raw.get("identity"),
        "resources": redact_resources(main),
        "subdevices": [block(su) for su in found.materialized],
        "subdevices_skipped": [block(s.subdevice) for s in found.skipped],
        "multidevice": fixture.seeds.get("/multidevice/vs/0", {}),
        "transport": {k: raw[k] for k in ("bodies", "device_bodies") if k in raw},
    }
    return json.loads(json.dumps(json_safe({"home_assistant": {}, "data": data})))


@pytest.mark.parametrize(
    "name",
    [
        "washer",
        "airconditioner_artik051_dongle_fac_18k",  # indexed siblings, one skipped
        "airconditioner_fac_bora_2in1",  # prefixed, listed by id
        "airconditioner_fac_bora_205_flat",  # prefixed without a Collection
        "washer_dryer_onebody_awm",  # prefixed, seen only in /oic/res
        "cooktop_tp6x_ct_16k_hood_8888",  # 8888 with a second device
        "tv_qn90a",  # read per href
    ],
)
def test_a_download_converts_to_a_fixture_that_discovers_the_same(name):
    raw = df.fixture_from_diagnostics(_download(name), ["n"])
    actual = df.describe(df.discover_fixture(df.Fixture(name, raw)))
    expected = df.describe(df.discover_fixture(df.load_fixture(name)))
    # The two sides number their sibling UUIDs differently.
    assert len(actual["entities"]) == len(expected["entities"])
    assert actual["device_type"] == expected["device_type"]
    assert actual["unbound_hrefs"] == expected["unbound_hrefs"]
    assert [row.get("unit") for row in actual["entities"].values()] == [
        row.get("unit") for row in expected["entities"].values()
    ]
    assert set(raw) <= set(df.FIXTURE_KEYS)
    assert df.residue(raw) == []


def test_the_scrub_removes_identifiers_and_keeps_siblings_apart():
    first, second = (f"6c2dff6d-ee5c-dad1-6a5e-00000000000{n}" for n in "12")
    clean = df.scrub(
        {
            "/oic/d": {"di": first, "n": "Marc's fridge"},
            f"/{first}/mode/vs/0": {"peer": second, "host": "http://192.168.1.20:80/"},
            "/wirelessinfo/vs/0": {"connectedApSsid": "home"},
            "/information/vs/0": {"swVersion": "1.10.3.4"},
        }
    )
    placeholder = "00000000-0000-0000-0000-00000000000"
    assert clean == {
        "/oic/d": {"di": placeholder + "1", "n": "**REDACTED**"},
        f"/{placeholder}1/mode/vs/0": {
            "peer": placeholder + "2",
            "host": "http://192.0.2.1:80/",
        },
        "/wirelessinfo/vs/0": {"connectedApSsid": "**REDACTED**"},
        "/information/vs/0": {"swVersion": "1.10.3.4"},
    }


def test_usage_history_is_emptied():
    download = {"data": {"resources": {"/file/transfer/vs/0": {"blob": "x"}, "/a/vs/0": {"b": 1}}}}
    raw = df.fixture_from_diagnostics(download)
    assert raw["probes"] == {"/file/transfer/vs/0": {}}
    assert raw["device0"] == [{"href": "/a/vs/0", "rep": {"b": 1}}]


def test_something_else_is_refused():
    with pytest.raises(ValueError, match="not a LocalThings diagnostics download"):
        df.fixture_from_diagnostics({"data": {"entries": []}})


def _rep(download: dict, href: str) -> dict:
    return download["data"]["resources"][href]


def test_a_remembered_mode_spec_types_the_device():
    """#744: the live list names no mode, and only the remembered spec says microwave."""
    download = _download("microwave_nq7000b")
    mode = _rep(download, "/mode/vs/0")
    spec = mode.pop(cook.MODE_SPEC, None) or json.dumps(
        [{"mode": m} for m in mode["x.com.samsung.da.supportedModes"]]
    )
    mode["x.com.samsung.da.supportedModes"] = ["HOMECARE_WIZARD_V2"]
    without = df.Fixture("x", df.fixture_from_diagnostics(download))
    download["data"]["remembered_mode_specs"] = {"/mode/vs/0": {"in_use": True, "spec": spec}}
    remembered = df.Fixture("x", df.fixture_from_diagnostics(download))

    assert df.discover_fixture(without).device_type == "oven"
    assert df.discover_fixture(remembered).device_type == "microwave"


def test_8888_bodies_are_translated_with_the_current_tables():
    """A row added since the reporter's version shows up, on the main device and its sibling."""
    download = _download("cooktop_tp6x_ct_16k_hood_8888")
    del download["data"]["resources"]["/kidslock/vs/0"]
    del download["data"]["subdevices"][0]["resources"]["/mode/vs/0"]
    fixture = df.Fixture("x", df.fixture_from_diagnostics(download))

    assert "/kidslock/vs/0" in fixture.resources
    assert "/mode/vs/1" in df.discover_fixture(fixture).resources


def test_the_write_only_probe_result_is_kept():
    download = _download("microwave_me80h2160raa")
    unknown = df.Fixture("x", df.fixture_from_diagnostics(download))
    assert df.unprobed_write_only(unknown, df.discover_fixture(unknown)) == ["/hood/control/vs/0"]

    for hrefs, entity in (
        (["/hood/control/vs/0"], "fan.hood_fan"),
        ([], "binary_sensor.front_vent_open"),
    ):
        download["data"]["write_only_hrefs"] = hrefs
        fixture = df.Fixture("x", df.fixture_from_diagnostics(download))
        found = df.discover_fixture(fixture)
        assert df.unprobed_write_only(fixture, found) == []
        assert entity in df.describe(found)["entities"]


def test_one_unreadable_value_does_not_hide_the_rest(tmp_path):
    download = _download("dishwasher")
    _rep(download, "/settings/sound/volume/vs/0")["level"] = "N/A"
    path = tmp_path / "download.json"
    path.write_text(json.dumps(download))

    result = _run("show", str(path))
    assert result.returncode == 0, result.stderr
    assert "routes to:    dishwasher" in result.stdout
    assert "failing on this dump (1)" in result.stdout

    assert "the code fails on this dump" in _run("add", str(path), "x", "--note", "n").stderr
    assert not df.fixture_path("x").exists()


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    # A None entry in sys.modules makes any import of Home Assistant fail.
    code = (
        "import runpy, sys; sys.modules['homeassistant'] = None; "
        f"sys.argv = {[_CLI, *args]!r}; runpy.run_path({_CLI!r}, run_name='__main__')"
    )
    return subprocess.run(
        [sys.executable, "-c", code], cwd=df.FIXTURES.parent.parent, capture_output=True, text=True
    )


def test_show_runs_without_home_assistant(tmp_path):
    path = tmp_path / "download.json"
    path.write_text(json.dumps(_download("airconditioner_cac")))
    result = _run("show", str(path))
    assert result.returncode == 0, result.stderr
    assert "routes to:    airconditioner  [by model string]" in result.stdout
    assert "unbound hrefs (2):" in result.stdout
    assert "/smartsensingcooling/vs/0" in result.stdout


def test_an_existing_fixture_is_not_overwritten(tmp_path):
    path = tmp_path / "download.json"
    path.write_text(json.dumps(_download("washer")))
    before = df.fixture_path("washer").read_text()
    result = _run("add", str(path), "washer", "--note", "n")
    assert result.returncode != 0
    assert "--force" in result.stderr
    assert df.fixture_path("washer").read_text() == before
