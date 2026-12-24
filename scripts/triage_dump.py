#!/usr/bin/env python3
"""Triage a LocalThings diagnostics download, and turn it into a fixture.

    scripts/triage_dump.py show <download.json | fixture name>
    scripts/triage_dump.py add <download.json> <fixture name> --note "..."
    scripts/triage_dump.py golden [fixture name ...]

Runs on a bare Python 3.13+: no Home Assistant, no dependencies.
"""

from __future__ import annotations

import argparse
import json
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _import_without_home_assistant() -> None:
    """Make the integration's pure modules importable without running its
    __init__.py, which imports Home Assistant."""
    sys.path.insert(0, str(ROOT))
    for name in ("custom_components", "custom_components.localthings"):
        package = types.ModuleType(name)
        package.__path__ = [str(ROOT / name.replace(".", "/"))]
        sys.modules[name] = package


if __name__ == "__main__":
    _import_without_home_assistant()

from scripts import device_fixtures as df  # noqa: E402


def _load(source: str) -> df.Fixture:
    if source in df.fixture_names():
        return df.load_fixture(source)
    path = Path(source)
    if not path.is_file():
        raise SystemExit(f"{source}: neither a file nor a fixture name")
    return df.Fixture(path.stem, _convert(path))


def _convert(path: Path, notes: tuple[str, ...] = ()) -> dict:
    try:
        return df.fixture_from_diagnostics(json.loads(path.read_text(encoding="utf-8")), notes)
    except ValueError as err:  # also a JSONDecodeError
        raise SystemExit(f"{path}: {err}") from err


def _short(value: object, limit: int = 160) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _model(fixture: df.Fixture) -> str:
    info = fixture.resources.get("/information/vs/0", {})
    return info.get("x.com.samsung.da.modelNum") or fixture.raw.get("identity", {}).get("model", "")


def _same_board(fixture: df.Fixture) -> list[str]:
    board = _model(fixture).split("|")[0]
    if not board:
        return []
    return [
        name
        for name in df.fixture_names()
        if name != fixture.name and _model(df.load_fixture(name)).split("|")[0] == board
    ]


def report(fixture: df.Fixture) -> str:
    found = df.discover_fixture(fixture)
    golden = df.describe(found, tolerant=True)
    info = fixture.resources.get("/information/vs/0", {})
    lines = [
        f"model:        {_model(fixture) or '(none reported)'}",
        f"description:  {info.get('x.com.samsung.da.description', '')}",
        f"device types: {', '.join(fixture.device_types) or '(not captured)'}",
        f"routes to:    {golden['device_type'] or 'nothing (common capabilities only)'}"
        f"  [by {df.routing_stage(fixture.resources, fixture.device_types)}]",
        f"same board:   {', '.join(_same_board(fixture)) or 'no fixture yet'}",
    ]
    if found.materialized or found.skipped:
        lines.append(f"subdevices:   {', '.join(f'{s.kind} {s.key}' for s in found.materialized)}")
        lines += [
            f"  skipped, no live entity: {s.subdevice.kind} {s.subdevice.key}"
            for s in found.skipped
        ]
    if fixture.raw.get("bodies"):
        lines.append("transport:    8888 (translated by legacy_http.py)")
        lines.append(f"  unmapped:   {', '.join(df.unmapped_bodies(fixture.raw)) or 'none'}")
    if unprobed := df.unprobed_write_only(fixture, found):
        lines.append(
            f"not known:    whether {', '.join(unprobed)} exists. The coordinator probes it; "
            "controls that need it are left out here."
        )

    lines.append(f"\nunbound hrefs ({len(found.unbound)}):")
    lines += [f"  {href}  {_short(found.resources[href], 400)}" for href in found.unbound]
    if failed := {k: row for k, row in golden["entities"].items() if "error" in row}:
        lines.append(f"\nfailing on this dump ({len(failed)}), which breaks the whole device:")
        lines += [f"  {key}  {row['error']}  <- {row['href']}" for key, row in failed.items()]
    lines.append(f"\nentities ({len(golden['entities'])}):")
    lines += [
        f"  {key}  {_short({k: v for k, v in row.items() if k != 'href'})}  <- {row['href']}"
        for key, row in golden["entities"].items()
    ]
    return "\n".join(lines)


def reported(download: dict) -> str:
    """What the reporter's own version made of the device, against main above."""
    data = download.get("data", download)
    return (
        f"\nreported by LocalThings {data.get('integration_version', '?')}: "
        f"type {data.get('device_type', '?')}, unbound {_short(data.get('unbound_hrefs') or [])}"
    )


def write_golden(name: str) -> bool:
    """Regenerate one golden; True if it changed."""
    path = df.golden_path(name)
    text = df.format_golden(df.describe(df.discover_fixture(df.load_fixture(name))))
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def add(source: str, name: str, notes: list[str], force: bool) -> str:
    target = df.fixture_path(name)
    if target.exists() and not force:
        raise SystemExit(f"{target} exists; pass --force to replace it")
    raw = _convert(Path(source), tuple(notes))
    if problems := df.residue(raw):
        raise SystemExit("not written, still carries: " + "; ".join(problems))
    rows = df.describe(df.discover_fixture(df.Fixture(name, raw)), tolerant=True)["entities"]
    if failed := [f"{key} ({row['error']})" for key, row in rows.items() if "error" in row]:
        raise SystemExit(f"not written, the code fails on this dump: {'; '.join(failed)}")
    target.write_text(df.format_fixture(raw), encoding="utf-8")
    write_golden(name)
    return (
        f"wrote {target}\nwrote {df.golden_path(name)}\n"
        "Read the fixture before committing it: the scrub matches keys and value shapes, "
        "so a name in free text can get through."
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="routing, unbound hrefs and entities")
    show.add_argument("source")
    new = commands.add_parser("add", help="write a scrubbed fixture and its golden")
    new.add_argument("source")
    new.add_argument("name")
    new.add_argument("--note", action="append", required=True, help="why this dump matters")
    new.add_argument("--force", action="store_true")
    golden = commands.add_parser("golden", help="regenerate goldens (all by default)")
    golden.add_argument("names", nargs="*")
    args = parser.parse_args(argv)

    if args.command == "show":
        print(report(_load(args.source)))
        if args.source not in df.fixture_names():
            print(reported(json.loads(Path(args.source).read_text(encoding="utf-8"))))
    elif args.command == "add":
        print(add(args.source, args.name, args.note, args.force))
    else:
        if unknown := set(args.names) - set(df.fixture_names()):
            raise SystemExit(f"no such fixture: {', '.join(sorted(unknown))}")
        names = args.names or df.fixture_names()
        changed = [name for name in names if write_golden(name)]
        print("\n".join(f"updated {name}" for name in changed) or "goldens already match")


if __name__ == "__main__":
    main()
