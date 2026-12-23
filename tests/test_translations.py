"""Translation catalog architecture tests.

Home Assistant loads a custom integration's ``translations/<lang>.json``
directly -- there is no ``strings.json`` step and no ``[%key:...%]``
resolution, both of which belong to Core's build tooling. So
``translations/en.json`` is the source of truth here, and these tests hold
the two invariants that follow from that: every translation key the Python
side names has to exist in it, and every other language has to mirror its
shape.
"""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from string import Formatter

import pytest
import yaml
from homeassistant.helpers.translation import async_get_translations, recursive_flatten

from custom_components.localthings.registry.capability import Capability
from custom_components.localthings.registry.entities import PLATFORM_OF

INTEGRATION = Path(__file__).parents[1] / "custom_components" / "localthings"
TRANSLATIONS = INTEGRATION / "translations"


def _load(language: str) -> dict:
    return json.loads((TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8"))


def _languages() -> list[str]:
    return sorted(path.stem for path in TRANSLATIONS.glob("*.json"))


def _topology(value):
    if isinstance(value, dict):
        return {key: _topology(child) for key, child in value.items()}
    if isinstance(value, list):
        return [_topology(child) for child in value]
    return None


def _placeholders(value: str) -> set[str]:
    return {
        field_name for _, field_name, _, _ in Formatter().parse(value) if field_name is not None
    }


def _walk_strings(value, path=()):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _walk_strings(child, (*path, key))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk_strings(child, (*path, str(index)))
    elif isinstance(value, str):
        yield path, value


def _all_capabilities():
    capabilities_dir = INTEGRATION / "registry" / "capabilities"
    seen: set[int] = set()
    for module_path in capabilities_dir.glob("*.py"):
        if module_path.stem == "__init__":
            continue
        module = importlib.import_module(
            f"custom_components.localthings.registry.capabilities.{module_path.stem}"
        )

        def visit(value):
            if isinstance(value, Capability):
                if id(value) in seen:
                    return
                seen.add(id(value))
                yield value
            elif isinstance(value, (tuple, list, set)):
                for child in value:
                    yield from visit(child)

        for value in vars(module).values():
            yield from visit(value)


def _all_descriptions():
    for capability in _all_capabilities():
        yield from capability.entities


def test_every_language_mirrors_the_english_catalog():
    """English is the complete catalog; the rest must match it key for key.

    A missing key silently falls back to English at runtime, so checking the
    shape is the only way to notice a half-finished translation.
    """
    english = _load("en")
    english_strings = dict(_walk_strings(english))
    for language in _languages():
        if language == "en":
            continue
        translated = _load(language)
        assert _topology(english) == _topology(translated), language

        translated_strings = dict(_walk_strings(translated))
        for path, value in english_strings.items():
            # Placeholders are substituted by name, so a translation that
            # drops or invents one renders a literal '{...}' in the UI.
            assert _placeholders(value) == _placeholders(translated_strings[path]), (language, path)


def test_action_catalog_matches_service_descriptions():
    """Every action and field description in services.yaml is translatable."""
    services = yaml.safe_load((INTEGRATION / "services.yaml").read_text(encoding="utf-8"))

    def descriptions(metadata):
        return {key: metadata[key] for key in ("name", "description") if key in metadata}

    expected = {}
    for service, metadata in services.items():
        expected[service] = descriptions(metadata)
        expected[service]["fields"] = {
            field: descriptions(value) for field, value in metadata.get("fields", {}).items()
        }
    assert _load("en")["services"] == expected


async def test_brazilian_portuguese_loads_in_home_assistant(hass, enable_custom_integrations):
    """HA must load the regional locale, including action and field descriptions."""
    for category, strings in _load("pt-BR").items():
        actual = await async_get_translations(hass, "pt-BR", category, {"localthings"})
        expected = recursive_flatten(f"component.localthings.{category}.", strings)
        assert actual == expected, category


def test_no_catalog_carries_unresolved_core_references():
    """``[%key:...%]`` never resolves for a custom integration.

    Core's build tooling expands these; nothing does for us, so a reference
    left in a catalog would reach the UI verbatim.
    """
    for language in _languages():
        unresolved = [
            (path, value) for path, value in _walk_strings(_load(language)) if "[%key:" in value
        ]
        assert unresolved == [], language


def test_reported_washer_standard_courses_all_have_table_02_labels():
    """Every non-personal code in the reported washer's live course list
    must resolve through the Table_02 catalog instead of appearing as raw
    text. F1/F3 deliberately come from device-provided personal names.
    """
    states = _load("en")["entity"]["select"]["washer_cycle_table_02"]["state"]
    reported = {
        "69",
        "6f",
        "73",
        "75",
        "78",
        "01",
        "71",
        "96",
        "88",
        "70",
        "6d",
        "6a",
        "76",
        "72",
        "6c",
        "6e",
        "6b",
        "77",
        "74",
        "79",
    }

    assert reported <= states.keys()


# The hood fan is its device's primary feature: fan.py sets _attr_name = None
# so it presents as the device itself, and never reads a catalog name. Same
# for the legacy cooktop's paired hood fan (issue #676), the primary feature
# of its hood subdevice.
#
# The EHS DHW water_heater is deliberately NOT in here: it is one loop of a
# two-loop device rather than the device itself, so it carries a catalog
# name like everything else (entity.water_heater.dhw, via the descriptor's
# translation_key). That is independent of its *states* -- those are all
# HA's own standard water_heater states (STATE_ECO/HEAT_PUMP/HIGH_DEMAND/
# PERFORMANCE/OFF), which Home Assistant translates itself via the
# entity_component fallback, so no per-state entry is needed either way.
UNNAMED_DESCRIPTORS = {
    ("fan", "fan"),
    ("fan", "paired_hood_fan"),
    # Named after the device, like the fan; HA core translates its states.
    ("media_player", "media_player"),
}


def test_every_descriptor_has_an_entity_catalog_entry():
    """A descriptor's name comes from the catalog or nowhere.

    ``translation_key`` defaults to ``desc.key`` (entity.py), and there is no
    Python-side name to fall back on, so a descriptor with no catalog entry
    is an entity with no name.
    """
    entity_strings = _load("en")["entity"]
    missing = []
    for desc in _all_descriptions():
        platform = PLATFORM_OF[type(desc)]
        if (platform, desc.key) in UNNAMED_DESCRIPTORS:
            continue
        translation_key = desc.translation_key
        if callable(translation_key):
            # Runtime table resolvers pick their key out of the catalog
            # itself (see laundry.cycle_select), so there's nothing static
            # to check here; the generic 'cycle' fallback is asserted below.
            continue
        if translation_key is None:
            translation_key = desc.key
        if translation_key not in entity_strings.get(platform, {}):
            missing.append((platform, desc.key, translation_key))
    assert missing == []

    # cycle_select falls back to 'cycle' for any course table without its
    # own entry, and resolves to '<family>_cycle_<table>' where there is one.
    select_strings = entity_strings["select"]
    for key in ("cycle", "washer_cycle_table_02", "dryer_cycle_table_03"):
        assert key in select_strings


@pytest.mark.parametrize("language", _languages())
def test_entities_of_one_capability_have_distinct_names(language):
    """Two entities a capability creates side by side can't share a name.

    Home Assistant would show both under the same label and suffix the second
    entity_id with '_2' (energy_kwh and power_energy_kwh were both 'Energia'
    in Italian on a TP1X_REF_21K fridge).
    """
    entity_strings = _load(language)["entity"]
    clashes = []
    for capability in _all_capabilities():
        names: dict[tuple[str, str], set[str]] = {}
        for desc in capability.entities:
            translation_key = desc.translation_key
            if callable(translation_key):
                continue
            platform = PLATFORM_OF[type(desc)]
            translation_key = translation_key or desc.key
            name = entity_strings.get(platform, {}).get(translation_key, {}).get("name")
            if name is None or _placeholders(name):
                continue
            names.setdefault((platform, name), set()).add(translation_key)
        clashes.extend(
            (capability.href, platform, name, sorted(keys))
            for (platform, name), keys in names.items()
            if len(keys) > 1
        )
    assert clashes == []


def test_all_entity_state_translation_keys_are_lowercase():
    entity_strings = _load("en")["entity"]
    for platform in entity_strings.values():
        for translation in platform.values():
            for state_key in translation.get("state", {}):
                assert state_key == state_key.lower()


def test_every_ac_convenient_mode_code_has_a_preset_label():
    """issue #91 review feedback #3: AC preset resolution is fully dynamic
    (climate._preset_to_ha), so every fixture's /mode/convenient/vs/0
    supportedModes code surfaces as a preset -- an unlabelled one falls back
    to its raw device code in the UI. Cheap guard against repeating that gap:
    every non-'Off' code across every AC fixture must either resolve to one
    of HA's own auto-localized standard presets or have an explicit label in
    en.json.
    """
    from homeassistant.components.climate.const import (
        PRESET_ACTIVITY,
        PRESET_AWAY,
        PRESET_BOOST,
        PRESET_COMFORT,
        PRESET_ECO,
        PRESET_HOME,
        PRESET_SLEEP,
    )

    standard = {
        PRESET_ACTIVITY,
        PRESET_AWAY,
        PRESET_BOOST,
        PRESET_COMFORT,
        PRESET_ECO,
        PRESET_HOME,
        PRESET_SLEEP,
    }
    preset_labels = set(
        _load("en")["entity"]["climate"]["airconditioner"]["state_attributes"]["preset_mode"][
            "state"
        ]
    )
    fixtures_dir = Path(__file__).parent / "fixtures"
    missing = []
    for path in sorted(fixtures_dir.glob("airconditioner*_device.json")):
        dump = json.loads(path.read_text())
        conv = next(
            (
                item
                for item in dump.get("device0", [])
                if item.get("href") == "/mode/convenient/vs/0"
            ),
            None,
        )
        if not conv:
            continue
        for code in conv["rep"].get("x.com.samsung.da.supportedModes", []):
            if code == "Off":
                continue
            label = code.lower()
            if label in standard or label in preset_labels:
                continue
            missing.append((path.name, code))
    assert missing == []


def test_every_kimchi_zone_supportmode_code_has_a_state_label():
    """Same guard as the AC preset one above, for KIMCHI_ZONE's
    kimchi_zone_mode select (fridge.py, issue #26): the write path resolved
    from options_field is fully dynamic too, so an unlabelled supportMode
    code across any /status/kimchi/<slot>/vs/0 resource would silently
    render as its raw device token instead of the translated state.
    """
    state_labels = set(_load("en")["entity"]["select"]["kimchi_zone_mode"]["state"])
    fixtures_dir = Path(__file__).parent / "fixtures"
    missing = []
    for path in sorted(fixtures_dir.glob("*_device.json")):
        dump = json.loads(path.read_text())
        for item in dump.get("device0", []):
            href = item.get("href", "")
            if not (href.startswith("/status/kimchi/") and href.endswith("/vs/0")):
                continue
            missing.extend(
                (path.name, href, code)
                for code in item["rep"].get("x.com.samsung.da.supportMode", [])
                if code.lower() not in state_labels
            )
    assert missing == []


def test_every_fixture_instance_name_has_a_catalog_entry():
    """Every {instance_name} a captured device produces is translatable
    (issue #533). A new compartment or ice-maker name fails here until it is
    added to ``selector.instance_name.options``; the mirror test above then
    requires it in every language.
    """
    from custom_components.localthings.entity import _instance_display_name
    from custom_components.localthings.registry.adapter import _key
    from custom_components.localthings.registry.batch import parse_device0_batch
    from custom_components.localthings.registry.by_type import resolve
    from custom_components.localthings.registry.discovery import discover

    table = _load("en")["selector"]["instance_name"]["options"]
    missing = {}
    for fixture in sorted((Path(__file__).parent / "fixtures").glob("*_device.json")):
        resources = parse_device0_batch(json.loads(fixture.read_text())["device0"])
        registry = resolve(resources)
        if registry is None:
            continue
        for bound in discover(resources, registry.capabilities, registry.pattern_capabilities):
            if not bound.desc.use_instance_name:
                continue
            name = _instance_display_name(bound, _key(bound))
            if name.lower().replace(" ", "_") not in table:
                missing[name] = fixture.name
    assert missing == {}


def test_instance_name_templates_lead_with_the_placeholder():
    """Instance names are written as capitalized noun phrases with no
    article or case ending, which only reads right at the start of a name
    (issue #533)."""
    keys = {
        (PLATFORM_OF[type(desc)], desc.translation_key or desc.key)
        for desc in _all_descriptions()
        if desc.use_instance_name
    }
    assert keys
    for language in _languages():
        entity = _load(language)["entity"]
        for platform, key in keys:
            name = entity[platform][key]["name"]
            assert name.startswith("{instance_name}"), (language, platform, key, name)


@pytest.mark.parametrize("language", _languages())
def test_no_catalog_carries_a_literal_url(language):
    """hassfest rejects one; links go through placeholders."""
    urls = [path for path, value in _walk_strings(_load(language)) if "://" in value]
    assert urls == []
