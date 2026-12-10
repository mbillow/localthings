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


def test_confirmed_korean_table_02_washer_course_names():
    states = _load("en")["entity"]["select"]["washer_cycle_table_02"]["state"]
    assert {
        code: states[code]
        for code in (
            "69",
            "6a",
            "6b",
            "6c",
            "6d",
            "6e",
            "6f",
            "70",
            "71",
            "72",
            "73",
            "74",
            "75",
            "76",
            "77",
            "78",
            "79",
            "88",
        )
    } == {
        "69": "AI Wash",
        "6a": "Wool",
        "6b": "Denim",
        "6c": "Blouses",
        "6d": "Delicates",
        "6e": "Active Wear",
        "6f": "Bedding",
        "70": "Towels",
        "71": "Quick Wash",
        "72": "Shirts",
        "73": "Sanitize",
        "74": "Drum Clean",
        "75": "Outdoor",
        "76": "Baby Care",
        "77": "Cottons",
        "78": "Rinse + Spin",
        "79": "Spin Only",
        "88": "Pet Care",
    }


def test_confirmed_washer_table_02_towels_bedding_are_not_swapped():
    """Issue #343: DA_WM_TP1_21_COMMON's Table_02 had 24/33 transposed --
    selecting 'Towels' in HA ran the washer's Bedding cycle and vice versa.
    24 must agree with the 69/6A-79/88 family's own Bedding/Towels pair
    (6f/70), not with each other.

    Checked in every locale catalog, not just English: the underlying bug
    is a device-code mapping error, not a wording issue, and
    test_every_language_mirrors_the_english_catalog only checks key
    topology -- a locale-specific 24/33 swap (the exact shape of #343)
    would still pass that test."""
    for language in _languages():
        states = _load(language)["entity"]["select"]["washer_cycle_table_02"]["state"]
        assert states["24"] == states["6f"], language
        assert states["33"] == states["70"], language


def test_confirmed_washer_table_02_missing_course_names():
    """Issue #342: 06/08/a0 had no translation and fell back to the raw
    device code in the UI; 74 was already translated by the time this
    landed and is pinned here only as a "didn't regress" anchor.

    06's wording was corrected by issue #376 (originally 'XXL Laundry';
    that device's own '이불' report -- the same text as the confirmed
    Bedding codes 24/6f -- turned out to be the right one)."""
    states = _load("en")["entity"]["select"]["washer_cycle_table_02"]["state"]
    assert {code: states[code] for code in ("06", "08", "74", "a0")} == {
        "06": "Bedding",
        "08": "Rinse+Spin",
        "74": "Drum Clean",
        "a0": "15' Quick Wash",
    }


def test_confirmed_washer_table_02_ww90dg5g34able_course_names():
    """Issue #363: 0A/B0 rendered as raw hex on a WW90DG5G34ABLE
    (DA_WM_TP1_21_COMMON), whose other Table_02 labels the reporter
    confirmed were already correct.

    0A joins 33/54/70 as a Towels code -- checked in every locale, since a
    locale that translated 0A differently from the Towels codes it shares a
    meaning with would still pass the key-topology test, the same gap
    issue #343 fell through.
    """
    for language in _languages():
        states = _load(language)["entity"]["select"]["washer_cycle_table_02"]["state"]
        assert states["0a"] == states["33"], language
        assert states["b0"] != states["34"], language
    english = _load("en")["entity"]["select"]["washer_cycle_table_02"]["state"]
    assert {code: english[code] for code in ("0a", "b0")} == {
        "0a": "Towels",
        "b0": "Mixed Load",
    }


def test_confirmed_washer_table_02_wf21t6500kv_course_names():
    """Issue #376: WF21T6500KV (DA_WM_A51_20_COMMON) reported Korean labels
    for 21 previously-untranslated Table_02 codes.

    Several share their Korean text with an already-confirmed code
    (cross-checked against translations/ko.json, not guessed), so those
    reuse the established label rather than a fresh translation -- checked
    in every locale per issue #363's precedent, since a locale that
    translated the shared text differently would still pass the
    key-topology test alone. That includes '06': its Korean text ('이불')
    matches the confirmed Bedding codes 24/6f exactly, which superseded
    the wrong 'XXL Laundry' wording #342 had originally given it (see
    test_confirmed_washer_table_02_missing_course_names).
    """
    english = _load("en")["entity"]["select"]["washer_cycle_table_02"]["state"]
    assert {
        code: english[code]
        for code in (
            "02",
            "03",
            "05",
            "06",
            "07",
            "09",
            "0b",
            "0c",
            "0d",
            "0e",
            "0f",
            "10",
            "11",
            "12",
            "13",
            "14",
            "15",
            "16",
            "18",
            "19",
            "1a",
        )
    } == {
        "02": "Extra Heavy Duty",
        "03": "Super Eco Wash",
        "05": "Wool/Lingerie",
        "06": "Bedding",
        "07": "Outdoor",
        "09": "Drum Clean",
        "0b": "Boil Wash",
        "0c": "Baby Care",
        "0d": "Spin Only",
        "0e": "Cloudy Day",
        "0f": "Pure Wash",
        "10": "Spin Dry",
        "11": "Summer Bedding",
        "12": "Cottons",
        "13": "Black Cottons",
        "14": "Delicate Underwear",
        "15": "Activewear",
        "16": "Blouses",
        "18": "Soft Bubble",
        "19": "AI Wash",
        "1a": "Shirts",
    }

    # Anchors picked among the code's own duplicate-label siblings by
    # whichever this catalog already has translated consistently -- '2b'
    # over its "AI 맞춤세탁" twin '69', which nl.json alone translates
    # differently ("AI wassen" vs "AI Wash"), an existing inconsistency
    # unrelated to this issue and not one this PR resolves.
    reused_pairs = (
        ("06", "24"),
        ("07", "75"),
        ("09", "3a"),
        ("0c", "2e"),
        ("15", "2f"),
        ("16", "6c"),
        ("19", "2b"),
        ("1a", "32"),
    )
    for language in _languages():
        states = _load(language)["entity"]["select"]["washer_cycle_table_02"]["state"]
        for new_code, anchor_code in reused_pairs:
            assert states[new_code] == states[anchor_code], (language, new_code, anchor_code)


def test_confirmed_dryer_table_03_bedding_code():
    """Issue #587 and a second physical dryer confirm 16 is Bedding."""
    english = _load("en")["entity"]["select"]["dryer_cycle_table_03"]["state"]
    assert english["16"] == "Bedding"
    for language in _languages():
        states = _load(language)["entity"]["select"]["dryer_cycle_table_03"]["state"]
        assert states["16"] == states["05"] == states["1b"], language


def test_confirmed_dryer_table_03_dv19t8745bv_course_names():
    """Issue #376: DV19T8745BV (DA_WM_TP1_21_COMMON) reported Korean labels
    for 18 previously-untranslated Table_03 codes -- none conflict with an
    existing entry. As with the washer table above, codes sharing Korean
    text with an already-confirmed code (including two, '3c'/'3d', whose
    text matches a washer_cycle_table_02 entry rather than one on this
    table) reuse that label instead of a fresh translation, checked in
    every locale.
    """
    english = _load("en")["entity"]["select"]["dryer_cycle_table_03"]["state"]
    assert {
        code: english[code]
        for code in (
            "02",
            "03",
            "05",
            "07",
            "09",
            "0b",
            "0c",
            "0e",
            "0f",
            "11",
            "28",
            "37",
            "38",
            "39",
            "3a",
            "3b",
            "3c",
            "3d",
        )
    } == {
        "02": "AI Dry",
        "03": "Super Speed",
        "05": "Bedding",
        "07": "Delicates",
        "09": "Shirts",
        "0b": "Padding Care",
        "0c": "Outdoor Water-Repellent Care",
        "0e": "Towels",
        "0f": "Wool",
        "11": "Cool air",
        "28": "Interior Hot Air Sanitize",
        "37": "Blouses",
        "38": "Iron dry",
        "39": "Room Dehumidify",
        "3a": "Hygiene Care",
        "3b": "Bedding/Dust Off",
        "3c": "Activewear",
        "3d": "Denim",
    }

    same_table_pairs = (
        ("02", "29"),
        ("03", "17"),
        ("05", "1b"),
        ("07", "19"),
        ("09", "1c"),
        ("0e", "1d"),
        ("0f", "1a"),
        ("11", "24"),
        ("38", "20"),
        ("3a", "21"),
    )
    for language in _languages():
        d_states = _load(language)["entity"]["select"]["dryer_cycle_table_03"]["state"]
        w_states = _load(language)["entity"]["select"]["washer_cycle_table_02"]["state"]
        for new_code, anchor_code in same_table_pairs:
            assert d_states[new_code] == d_states[anchor_code], (language, new_code, anchor_code)
        # Cross-table reuse: same Korean text as a washer_cycle_table_02 code.
        assert d_states["37"] == w_states["6c"], language  # Blouses
        assert d_states["3c"] == w_states["2f"], language  # Activewear
        assert d_states["3d"] == w_states["66"], language  # Denim


def test_confirmed_ww6500_table_00_course_names():
    """A WW6500 owner (DA_WM_A51_20_COMMON) read all fourteen of their
    Table_00 courses out of the SmartThings app, none of which had a label
    before -- 5B-6B, disjoint from the 01/55-78 an earlier Table_00 device
    contributed.

    Twelve reuse an existing string, each pinned to its washer_cycle_table_02
    twin: only 5E, 64 and 66 have one inside Table_00 itself (75, 73, 71).
    Pinned in every locale, not English alone -- a locale that worded one
    differently from the code it shares a meaning with would still pass the
    key-topology test, the gap issue #343 fell through. Only 5C and 61 are
    new wording, and the app calls 5C "Extra rychlý" rather than the "Super
    rychlé" it uses for Table_02's 1D, so the two deliberately do NOT share
    a label.
    """
    shared = {
        "5b": "1b",  # Cotton
        "5d": "03",  # Super Eco Wash
        "5e": "26",  # Delicates
        "5f": "0c",  # Baby Care
        "60": "07",  # Outdoor
        "63": "09",  # Drum Clean
        "64": "78",  # Rinse + Spin
        "65": "22",  # Wool
        "66": "06",  # Bedding
        "67": "25",  # Synthetics
        "68": "35",  # E Cotton
        "6b": "0d",  # Spin Only
    }
    for language in _languages():
        select = _load(language)["entity"]["select"]
        t00 = select["washer_cycle_table_00"]["state"]
        t02 = select["washer_cycle_table_02"]["state"]
        for code, twin in shared.items():
            assert t00[code] == t02[twin], (language, code, twin)
        # Distinct cycle, distinct wording -- not the Table_02 Super Speed.
        assert t00["5c"] != t02["1d"], language

    english = _load("en")["entity"]["select"]["washer_cycle_table_00"]["state"]
    assert {code: english[code] for code in ("5c", "61")} == {
        "5c": "Extra Speed",
        "61": "Dark Garment",
    }
    assert _load("cs")["entity"]["select"]["washer_cycle_table_00"]["state"]["5c"] == (
        "Extra rychlý"
    )


def test_confirmed_wv9900_table_00_course_names():
    """A live WV9900M's owner selected each cycle and checked its HA raw code.

    Use the WV9900M manual's French/Spanish wording where it differs
    from the catalog's generic equivalents.
    """
    manual_overrides = {
        "fr": {
            "91": "Auto-nettoyage",
            "9c": "Grand rendement",
            "9d": "Rinçage+essorage",
            "9e": "Infroissables",
            "9f": "Lavage express",
            "a9": "Stérilisation",
            "aa": "Vêtements blancs",
            "ab": "Éco - froid",
            "b1": "Auto-nettoyage+",
        },
        "es": {
            "9c": "Acción fuerte",
            "9d": "Enjuague+Centrifugado",
            "9e": "Plancha permanente",
            "a2": "Delicada",
            "aa": "Ropa blanca",
        },
    }
    shared = {
        "94": ("washer_cycle_table_02", "70"),  # Towels
        "9c": ("washer_cycle_table_00", "70"),  # Heavy Duty
        "9d": ("washer_cycle_table_00", "73"),  # Rinse + Spin
        "9e": ("washer_cycle_table_00", "77"),  # Perm Press
        "9f": ("washer_cycle_table_00", "78"),  # Quick Wash
        "a2": ("washer_cycle_table_00", "75"),  # Delicates
        "a3": ("washer_cycle_table_00", "74"),  # Active Wear
        "a5": ("washer_cycle_table_00", "71"),  # Bedding
        "a9": ("washer_cycle_table_00", "72"),  # Sanitize
        "aa": ("washer_cycle_table_00", "55"),  # Whites
        "ab": ("washer_cycle_table_02", "52"),  # Eco Cold
        "b1": ("washer_cycle_table_00", "57"),  # Self Clean+
    }
    for language in _languages():
        select = _load(language)["entity"]["select"]
        t00 = select["washer_cycle_table_00"]["state"]
        overrides = manual_overrides.get(language, {})
        for code, (table, anchor) in shared.items():
            expected = overrides.get(code, select[table]["state"][anchor])
            assert t00[code] == expected, (language, code, expected)
        self_clean = (
            overrides.get("91", "Self Clean")
            if language == "en"
            else overrides.get("91", select["washer_cycle_table_02"]["state"]["7e"])
        )
        assert t00["91"] == self_clean, language


def test_confirmed_wd80n645_table_00_course_names():
    """A WD80N645OOW/EU washer-dryer (DA_WM_A51_20_COMMON) owner read six
    more Table_00 courses out of the SmartThings app (issue #736). The three
    drying and Air Wash courses reuse their washer_cycle_table_02 wording.
    """
    shared = {"ca": "37", "50": "38", "51": "39"}
    for language in _languages():
        select = _load(language)["entity"]["select"]
        t00 = select["washer_cycle_table_00"]["state"]
        t02 = select["washer_cycle_table_02"]["state"]
        for code, twin in shared.items():
            assert t00[code] == t02[twin], (language, code, twin)
        assert {"e3", "e7", "c7"} <= set(t00), language

    english = _load("en")["entity"]["select"]["washer_cycle_table_00"]["state"]
    assert {code: english[code] for code in ("e7", "ca", "51", "50", "e3", "c7")} == {
        "e7": "Speed Wash+Dry",
        "ca": "Air Wash",
        "51": "Synthetics Dry",
        "50": "Cotton Dry",
        "e3": "Daily Wash",
        "c7": "Eco Drum Clean",
    }


def test_confirmed_dryer_dry_level_labels():
    """dryer_dry_level's word vocabulary (None/Damp/Less/Normal/More/Very),
    confirmed across the TP1_21 dryer fixtures. The numeric vocabulary
    (None/1/2/3) that DV6800N reports is deliberately NOT translated -- no
    confirmed meaning for the digits exists, and select._display renders an
    uncatalogued value raw rather than guessing a label for it."""
    states = _load("en")["entity"]["select"]["dryer_dry_level"]["state"]
    assert set(states) == {"none", "damp", "less", "normal", "more", "very"}
    assert states["none"] == "Off"
    for digit in ("1", "2", "3"):
        assert digit not in states


def test_confirmed_ww7800m_table_00_d_family_course_names():
    """A WW7800M owner (DA_WM_A51_20_COMMON, the same controller as #409's
    WW6500) read all fourteen of their Table_00 courses off the appliance's
    own option list and panel -- the D-family, disjoint from both slices the
    table already carried, so every option rendered as raw hex (issue #489).

    Thirteen reuse an existing string, pinned here to the twin they reuse so
    a locale can't reword one half of a shared meaning -- the #343 gap the
    #409 test above covers the same way. DB ('Super rapide') takes the
    *washer* Super Speed, not the dryer's identically-coded DB: Korean words
    that one as quick *drying*. Only E4 is new wording.
    """
    shared = {
        "ba": ("washer_cycle_table_02", "28"),  # Drain/Spin
        "d0": ("washer_cycle_table_00", "5b"),  # Cotton
        "d1": ("washer_cycle_table_00", "68"),  # E Cotton
        "d2": ("washer_cycle_table_00", "67"),  # Synthetics
        "d3": ("washer_cycle_table_00", "5e"),  # Delicates
        "d4": ("washer_cycle_table_00", "64"),  # Rinse + Spin
        "d5": ("washer_cycle_table_00", "63"),  # Drum Clean
        "d6": ("washer_cycle_table_00", "66"),  # Bedding
        "d7": ("dryer_cycle_table_00", "d7"),  # Outdoor Care
        "d8": ("washer_cycle_table_00", "65"),  # Wool
        "da": ("washer_cycle_table_00", "5d"),  # Super Eco Wash
        "db": ("washer_cycle_table_02", "1d"),  # Super Speed
        "dc": ("washer_cycle_table_02", "1e"),  # 15' Quick Wash
    }
    for language in _languages():
        select = _load(language)["entity"]["select"]
        t00 = select["washer_cycle_table_00"]["state"]
        for code, (table, twin) in shared.items():
            assert t00[code] == select[table]["state"][twin], (language, code, twin)
        assert t00["e4"], language

    english = _load("en")["entity"]["select"]["washer_cycle_table_00"]["state"]
    assert english["e4"] == "Anti Allergen"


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


def test_confirmed_dishwasher_course_names():
    states = _load("en")["entity"]["select"]["dishwasher_cycle"]["state"]
    assert {
        code: states[code]
        for code in (
            "82",
            "8a",
            "a7",
            "a8",
            "8c",
            "88",
        )
    } == {
        "82": "Auto",
        "8a": "Normal",
        "a7": "Heavy",
        "a8": "Express",
        "8c": "Extra Silence",
        "88": "Self Clean",
    }


def test_confirmed_course_names_are_localized():
    washer_codes = (
        "69",
        "6a",
        "6b",
        "6c",
        "6d",
        "6e",
        "6f",
        "70",
        "71",
        "72",
        "73",
        "74",
        "75",
        "76",
        "77",
        "78",
        "79",
        "88",
    )
    dishwasher_codes = ("82", "8a", "a7", "a8", "8c", "88")
    expected = {
        "cs": {
            "washer": (
                "AI praní",
                "Vlna",
                "Džíny",
                "Halenky",
                "Jemné prádlo",
                "Sportovní oblečení",
                "Ložní prádlo",
                "Ručníky",
                "Rychlé praní",
                "Košile",
                "Dezinfekce",
                "Čištění bubnu",
                "Outdoor",
                "Dětské potřeby",
                "Bavlna",
                "Máchání + odstřeďování",
                "Pouze odstřeďování",
                "Péče o domácí mazlíčky",
            ),
            "dishwasher": (
                "Automatický",
                "Normální",
                "Intenzivní",
                "Expresní",
                "Extra tichý",
                "Samočištění",
            ),
        },
        "nl": {
            "washer": (
                "AI wassen",
                "Wol",
                "Spijkergoed",
                "Blouses",
                "Fijne was",
                "Sportkleding",
                "Beddengoed",
                "Handdoeken",
                "Snelle was",
                "Overhemden",
                "Hygiëne",
                "Trommel reinigen",
                "Outdoor",
                "Babyverzorging",
                "Katoen",
                "Spoelen + centrifugeren",
                "Alleen centrifugeren",
                "Huisdierverzorging",
            ),
            "dishwasher": (
                "Auto",
                "Normaal",
                "Intensief",
                "Express",
                "Extra stil",
                "Zelfreiniging",
            ),
        },
    }

    for language, translations in expected.items():
        catalog = _load(language)["entity"]["select"]
        washer = catalog["washer_cycle_table_02"]["state"]
        dishwasher = catalog["dishwasher_cycle"]["state"]
        assert tuple(washer[code] for code in washer_codes) == translations["washer"]
        assert tuple(dishwasher[code] for code in dishwasher_codes) == (translations["dishwasher"])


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


@pytest.mark.parametrize("lang", _languages())
def test_the_dw8700b_dishwasher_table_differs_only_where_its_owner_said(lang):
    """Home Assistant can't layer one catalog table on another, so the
    DW8700B's (#718) is a full copy; this keeps it in step with the shared
    table everywhere but its own two courses."""
    select = _load(lang)["entity"]["select"]
    shared, variant = select["dishwasher_cycle"], select["dishwasher_cycle_dw8700b"]
    own = {"8a", "01"}

    assert variant["name"] == shared["name"]
    assert {k: v for k, v in variant["state"].items() if k not in own} == {
        k: v for k, v in shared["state"].items() if k not in own
    }
    assert own <= variant["state"].keys()


def test_confirmed_awm_us_m64_table_02_course_names():
    """Issue #784: an AWM-US-M64-25-WD80 washer-dryer reports Table_02 but
    uses seven high-range codes the table lacked; the reporter confirmed
    each by selecting it on the panel. Four reuse an existing label, pinned
    to their twin in every locale (the #343 gap)."""
    shared = {
        "a1": ("washer_cycle_table_02", "01"),  # Normal
        "59": ("washer_cycle_table_00", "77"),  # Perm Press
        "a8": ("dryer_cycle_table_00", "a4"),  # Time Dry
        "aa": ("dryer_cycle_table_00", "a0"),  # Air Fluff
    }
    for language in _languages():
        select = _load(language)["entity"]["select"]
        t02 = select["washer_cycle_table_02"]["state"]
        for code, (table, twin) in shared.items():
            assert t02[code] == select[table]["state"][twin], (language, code)

    english = _load("en")["entity"]["select"]["washer_cycle_table_02"]["state"]
    assert {code: english[code] for code in ("a1", "a7", "a9", "ad", "59", "a8", "aa")} == {
        "a1": "Normal",
        "a7": "Product Care",
        "a9": "Tide Pod Cold",
        "ad": "AI OptiWash+Dry",
        "59": "Perm Press",
        "a8": "Time Dry",
        "aa": "Air Fluff",
    }
