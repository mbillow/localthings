"""The shipped smartthings-local is the one the suite ran against (#1350)."""

import json
import os
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


@pytest.mark.skipif(
    os.environ.get("GITHUB_EVENT_NAME") == "schedule",
    reason="the nightly run upgrades uv.lock past the pin on purpose",
)
def test_smartthings_local_is_pinned_to_the_locked_version():
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    (locked,) = {p["version"] for p in lock["package"] if p["name"] == "smartthings-local"}
    pin = f"smartthings-local=={locked}"

    manifest = json.loads((ROOT / "custom_components/localthings/manifest.json").read_text())
    assert pin in manifest["requirements"]
    assert f'"{pin}"' in (ROOT / "Dockerfile").read_text()
