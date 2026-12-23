"""Load, discover, describe and create device fixtures (tests/fixtures/README.md).

Shared by the test suite and scripts/triage_dump.py, so what a dump binds in
triage is what its golden pins. Imports nothing from Home Assistant.
"""

from __future__ import annotations

import datetime
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from custom_components.localthings.registration import by_id, is_included
from custom_components.localthings.registry import by_type
from custom_components.localthings.registry.adapter import _key
from custom_components.localthings.registry.batch import parse_device0_batch
from custom_components.localthings.registry.discovery import BoundEntity
from custom_components.localthings.registry.encode import from_json_safe, json_safe
from custom_components.localthings.registry.entities import PLATFORM_OF
from custom_components.localthings.registry.redact import REDACTED, redact_resources
from custom_components.localthings.registry.registry import CAPABILITIES, PROBE_HREFS
from custom_components.localthings.registry.subdevices import (
    SkippedSubdevice,
    Subdevice,
    _iter_oic_res_hrefs,
    canonical_view,
    discover_partitioned,
    enumerate_subdevices,
)

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
GOLDEN = FIXTURES / "golden"
_SUFFIX = "_device.json"

# Every key a fixture may carry, in the order they are written.
FIXTURE_KEYS = (
    "notes",
    "identity",
    "device0",
    "seeds",
    "probes",
    "bodies",
    "device_bodies",
)
IDENTITY_KEYS = ("manufacturer", "model", "device_types", "resources")


@dataclass(frozen=True)
class Fixture:
    name: str
    raw: dict[str, Any]

    @property
    def device_types(self) -> tuple[str, ...]:
        """The `rt` of the device's own /oic/d; empty when it wasn't captured."""
        return tuple(self.raw.get("identity", {}).get("device_types", ()))

    @property
    def oic_res(self) -> list:
        return self.raw.get("identity", {}).get("resources", {}).get("/oic/res", [])

    @property
    def resources(self) -> dict[str, dict]:
        return parse_device0_batch(self.raw["device0"])

    @property
    def seeds(self) -> dict[str, Any]:
        """What the device answers beyond /device/0, by href. A probe may be
        a binary rep, stored as the marker diagnostics write for one."""
        return {**self.raw.get("seeds", {}), **from_json_safe(self.raw.get("probes", {}))}


def fixture_names() -> list[str]:
    return sorted(path.name.removesuffix(_SUFFIX) for path in FIXTURES.glob(f"*{_SUFFIX}"))


def fixture_path(name: str) -> Path:
    return FIXTURES / f"{name}{_SUFFIX}"


def golden_path(name: str) -> Path:
    return GOLDEN / f"{name}.json"


def load_fixture(name: str) -> Fixture:
    return Fixture(name, json.loads(fixture_path(name).read_text(encoding="utf-8")))


class FakeCoapSession:
    """A Transport that answers reads from a fixture's `seeds`, keyed by href,
    and 4.04 for anything else."""

    # The Transport protocol requires it; observe attempts are gated on it.
    supports_observe = True

    def __init__(self, seeds: dict[str, Any] | None = None):
        self.seeds = seeds or {}

    def read(self, path, timeout=None):
        body = self.seeds.get("/" + "/".join(path))
        return (0x84, None) if body is None else (0x45, body)

    def pace(self):
        pass

    def diagnostics(self):
        return {}


@dataclass(frozen=True)
class Discovery:
    bound: list[BoundEntity]
    materialized: list[Subdevice]
    skipped: list[SkippedSubdevice]
    # `resources` plus every sibling's, under the hrefs they answer on.
    resources: dict[str, dict]
    device_type: str | None
    unbound: list[str]
    advertised: frozenset[str]


def run_discovery(
    resources: dict[str, dict],
    oic_res: list,
    seeds: dict[str, Any],
    device_types: Iterable[str] = (),
) -> Discovery:
    """The coordinator's subdevice-aware discovery, against captured data."""
    candidates, extra = enumerate_subdevices(FakeCoapSession(seeds), resources, oic_res)
    # The coordinator keeps this one apart: it describes the connection.
    extra.pop("/multidevice/vs/0", None)
    # A family's unread hrefs count as present but are never polled.
    family = by_type.resolve(resources, device_types=tuple(device_types))
    unread = family.unread_hrefs & resources.keys() if family is not None else frozenset()
    full = {h: rep for h, rep in {**resources, **extra}.items() if h not in unread}
    unbound: list[str] = []
    bound, device_type, materialized, skipped = discover_partitioned(
        full,
        candidates,
        by_type.resolve,
        CAPABILITIES,
        log=unbound.append,
        oic_device_types=tuple(device_types),
    )
    return Discovery(
        bound=bound,
        materialized=materialized,
        skipped=skipped,
        resources=full,
        device_type=device_type,
        unbound=sorted(set(unbound)),
        advertised=unread | {link.get("href", "") for link in _iter_oic_res_hrefs(oic_res)},
    )


def discover_fixture(fixture: Fixture) -> Discovery:
    seeds = fixture.seeds
    probed = {href: seeds[href] for href in PROBE_HREFS if href in seeds}
    return run_discovery(
        {**fixture.resources, **probed}, fixture.oic_res, seeds, fixture.device_types
    )


def routing_stage(resources: dict[str, dict], device_types: Iterable[str] = ()) -> str:
    """Which step of by_type.resolve() typed the device, for a reader."""
    info = resources.get("/information/vs/0", {})
    model = info.get("x.com.samsung.da.modelNum", "")
    description = info.get("x.com.samsung.da.description", "")
    stages = {
        "resource signature": by_type.for_device_by_resources(resources),
        "/oic/d device type": by_type.for_device_by_oic_type(tuple(device_types)),
        "8888 deviceSubType": by_type.for_device_by_subtype(
            info.get("x.com.samsung.da.deviceSubType", "")
        ),
        "model string": by_type.for_device_by_model(model, description),
    }
    return next((stage for stage, registry in stages.items() if registry is not None), "none")


class _Presence:
    """The part of the coordinator that is_included asks about presence."""

    def __init__(self, found: Discovery):
        self._hrefs = found.advertised | found.resources.keys()

    def has_href(self, href: str) -> bool:
        return href in self._hrefs


def _plain(value: Any) -> Any:
    # A countdown is published as now + remaining, so a timestamp can't be pinned.
    if isinstance(value, datetime.datetime):
        return "<datetime>"
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    return json_safe(value)


def _describe(bound: BoundEntity, rep: dict, view: dict[str, dict]) -> dict[str, Any]:
    """What the registry computes from the dump for one entity. Static
    descriptor fields such as device_class are left out: the code already
    states them once, for every device."""
    desc: Any = bound.desc
    out: dict[str, Any] = {"href": bound.href}
    if desc.rep_fn is not None:
        out["value"] = _plain(desc.rep_fn(rep))
    elif desc.field:
        out["value"] = _plain(desc.value_fn(rep.get(desc.field)))

    platform = PLATFORM_OF[type(desc)]
    if callable(desc.translation_key):
        out["translation_key"] = desc.translation_key(view)
    if platform in ("sensor", "number"):
        if getattr(desc, "resource_unit_fn", None) is not None:
            unit = desc.resource_unit_fn(view)
        else:
            unit = desc.unit_fn(rep) if desc.unit_fn is not None else desc.unit
        if unit is not None:
            out["unit"] = unit
    if platform in ("sensor", "select") and desc.options:
        options = desc.options(view) if callable(desc.options) else desc.options
        out["options"] = _plain(list(options or ()))
    if platform == "select" and desc.options_field and not callable(desc.options):
        out["options"] = _plain(list(rep.get(desc.options_field) or ()))
    if platform == "number":
        live = rep.get(desc.range_field) if desc.range_field else None
        low, high = live if isinstance(live, list) and len(live) == 2 else (None, None)
        bounds = desc.bounds_fn(rep, view) if desc.bounds_fn is not None else None
        out["range"] = _plain(
            list(bounds)
            if bounds is not None
            else [
                desc.native_min_fn(rep)
                if desc.native_min_fn
                else desc.native_min
                if low is None
                else low,
                desc.native_max_fn(rep)
                if desc.native_max_fn
                else desc.native_max
                if high is None
                else high,
                desc.step_fn(rep) if desc.step_fn else desc.step,
            ]
        )
    return out


def describe(found: Discovery) -> dict[str, Any]:
    """The golden for a discovery: its type, its unbound hrefs, and every
    entity Home Assistant would register, as `<platform>.<state key>`."""
    views: dict[Subdevice, dict] = {}

    def view(subdevice: Subdevice) -> dict[str, dict]:
        if subdevice not in views:
            views[subdevice] = canonical_view(subdevice, found.resources, found.materialized)
        return views[subdevice]

    presence: Any = _Presence(found)

    def included(bound: BoundEntity) -> bool:
        return is_included(bound, presence, evidence=found.resources, evidence_view=view)

    chosen = by_id(found.bound, included)
    entities = {
        f"{PLATFORM_OF[type(b.desc)]}.{_key(b)}": _describe(
            b, found.resources.get(b.href) or {}, view(b.subdevice)
        )
        for b in chosen.values()
        if included(b)
    }
    return {
        "device_type": found.device_type,
        "unbound_hrefs": found.unbound,
        "entities": dict(sorted(entities.items())),
    }


def format_golden(golden: dict[str, Any]) -> str:
    """One entity per line, so a diff reads as a list of changed entities."""

    def dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)

    rows = ",\n".join(f"    {dump(key)}: {dump(row)}" for key, row in golden["entities"].items())
    return (
        "{\n"
        f'  "device_type": {dump(golden["device_type"])},\n'
        f'  "unbound_hrefs": {dump(golden["unbound_hrefs"])},\n'
        f'  "entities": {{\n{rows}\n  }}\n'
        "}\n"
    )


def format_fixture(raw: dict[str, Any]) -> str:
    ordered = {key: raw[key] for key in FIXTURE_KEYS if raw.get(key) or key == "device0"}
    return json.dumps(ordered, indent=2, ensure_ascii=False) + "\n"


# --- creating a fixture from a diagnostics download ---------------------------

_UUID_RE = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE)
_LAN_IP_RE = re.compile(
    r"(?<![\d.])(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\d.])"
)
_ID_LIST_FIELD = "x.com.samsung.da.subdeviceIdList"


def scrub(data: Any) -> Any:
    """`data` with the integration's redaction applied again, each UUID
    replaced by a numbered placeholder (the same one everywhere, since a
    sibling's hrefs are keyed by its UUID) and LAN addresses by a
    documentation one. Names in free text still need a person to look."""
    text = json.dumps(redact_resources(data), ensure_ascii=False)
    seen: dict[str, str] = {}

    def placeholder(match: re.Match[str]) -> str:
        key = match.group(0).lower()
        return seen.setdefault(key, f"00000000-0000-0000-0000-{len(seen) + 1:012d}")

    return json.loads(_LAN_IP_RE.sub("192.0.2.1", _UUID_RE.sub(placeholder, text)))


def _batch(resources: dict[str, dict]) -> list[dict]:
    return [{"href": href, "rep": rep} for href, rep in resources.items()]


def _without_usage_blob(resources: dict[str, dict]) -> dict[str, dict]:
    """/file/transfer/vs/0 carries the household's usage history."""
    return {
        href: {} if href.endswith("/file/transfer/vs/0") else rep for href, rep in resources.items()
    }


def fixture_from_diagnostics(download: dict[str, Any], notes: Iterable[str] = ()) -> dict[str, Any]:
    """A diagnostics download, scrubbed and in the fixture format."""
    data = download.get("data", download)
    if not isinstance(data.get("resources"), dict):
        raise ValueError("not a LocalThings diagnostics download: no data.resources")

    # redact.py blanks the id list by its key name, and discovery needs it to
    # find the siblings, so put back the ids the subdevice blocks report.
    siblings = [*(data.get("subdevices") or []), *(data.get("subdevices_skipped") or [])]
    prefixed = [su["key"] for su in siblings if su["kind"] == "prefixed"]
    transport = data.get("transport") or {}
    identity = data.get("identity") or {}
    clean = scrub(
        {
            "identity": {key: identity[key] for key in IDENTITY_KEYS if identity.get(key)},
            "resources": _without_usage_blob(data["resources"]),
            "siblings": [
                {**su, "resources": _without_usage_blob(su.get("resources") or {})}
                for su in siblings
            ],
            "prefixed": prefixed,
            "multidevice": data.get("multidevice") or {},
            "bodies": transport.get("bodies") or {},
            "device_bodies": transport.get("device_bodies") or {},
        }
    )

    resources = clean["resources"]
    if clean["prefixed"] and _ID_LIST_FIELD in resources.get("/subdevices/vs/0", {}):
        resources["/subdevices/vs/0"][_ID_LIST_FIELD] = clean["prefixed"]

    seeds: dict[str, list] = {}
    probes: dict[str, dict] = {}
    if clean["multidevice"]:
        probes["/multidevice/vs/0"] = clean["multidevice"]
    for su in clean["siblings"]:
        subdevice = Subdevice(kind=su["kind"], key=su["key"], seed_path=())
        reps = {subdevice.to_actual(href): rep for href, rep in su["resources"].items()}
        if su.get("seed_path"):
            seeds[su["seed_path"]] = _batch(reps)
        else:
            probes.update(reps)

    # Read outside the /device/0 batch, though the download lists them together.
    probed = {href for href in PROBE_HREFS if href in resources}
    probes.update({href: resources[href] for href in sorted(probed)})

    raw = {
        "notes": list(notes),
        "identity": clean["identity"],
        "device0": _batch({h: rep for h, rep in resources.items() if h not in probed}),
        "seeds": seeds,
        "probes": probes,
        "bodies": clean["bodies"],
        "device_bodies": clean["device_bodies"],
    }
    return {key: value for key, value in raw.items() if value or key == "device0"}


def residue(raw: dict[str, Any]) -> list[str]:
    """Personal data the scrub should have removed, for the corpus test."""
    text = json.dumps(raw, ensure_ascii=False)
    found = [f"LAN address {ip}" for ip in _LAN_IP_RE.findall(text)]
    for source in (*raw.get("seeds", {}).values(), raw["device0"]):
        for rep in parse_device0_batch(source).values():
            ssid = rep.get("connectedApSsid")
            if ssid not in (None, "", REDACTED):
                found.append(f"SSID {ssid!r}")
    return found
