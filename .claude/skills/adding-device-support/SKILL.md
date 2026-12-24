---
name: adding-device-support
description: Add or extend support for a Samsung appliance in LocalThings from a diagnostics download. Use for device-support issues, "incomplete capability coverage" repairs, unrecognized device types, missing or duplicate subdevices, and any change that maps appliance resources to Home Assistant entities.
---

# Adding device support

An appliance reports resources: `{href: rep}`. A `Capability` binds one href to the entities it produces, and a `DeviceRegistry` lists the capabilities of one appliance type. The job is to get the appliance to the right registry, give every useful reading and control an entity, and ignore the rest on purpose.

Follow `CONTRIBUTING.md` throughout. It covers the setup, checks, comments and commits, and why behavior never depends on a model number.

## Start with the script

```sh
scripts/triage_dump.py show <download.json | fixture name>
```

It prints the type and which routing step chose it, the unbound hrefs with their contents, every entity with its value, unit and options, fixtures of the same board, and what the reporter's own version saw. It runs the coordinator's discovery, so trust it over reading the registry by eye. If the reporter's gaps are already gone on `main`, no code is needed.

The dump is evidence of what the hardware does. Comments and docs in this repo are not: when they disagree with a dump, the dump wins.

Read the reference that fits, and only that one:

| Situation | Read |
|---|---|
| Wrong type or none | `references/routing.md` |
| Several units behind one address; a missing or extra subdevice | `references/subdevices.md` |
| An 8888 appliance (`transport.bodies` in the download), a TV, soundbar or monitor, or a board read one href at a time | `references/transports.md` |
| Any new entity name, option label or instance name | `references/translations.md` |

## Rules

- **Every href ends up bound or ignored.** An unbound href raises a Repair for every owner of that appliance. Ignore only plumbing (network, updates, accounts) and duplicates of state that is already exposed, with a one-line reason. A resource with something useful in it gets an entity. `ignored.IGNORED` applies to all registries, so if any family binds the href, ignore it in the one registry instead.
- **Model strings stop at routing.** No capability, `exists_fn`, `match_fn` or `write_fn` looks at a model number, board token or description. Existing checks are not precedent. Decide from what the device reports.
- **Hrefs in the registry are canonical.** Write `/foo/vs/0`, never `/foo/vs/1` or `/<uuid>/foo/vs/0`, even when that is where the gap was seen. Those match nothing and fail silently.
- **Options come from the device.** Use `options_field` for a list on the same resource, or a callable for one on another resource. A fixed tuple is only for a resource that carries no list, because it rejects values the next board supports.
- **Never publish an unlabeled guess** about a unit, `device_class` or `state_class`. See below.
- **State keys are permanent.** They are part of users' entity IDs. Renaming one, or adding a prefix to the main device's keys, orphans entities.

## Judgment calls

**Reuse first.** Look in `common.py` and `laundry.py`, then at how the nearest family binds the same href. If a resource has the same fields and values, bind the same `Capability`. If two families need the same helper, move it to a shared module.

**`/x/0` or `/x/vs/0`.** Boards often report one state twice, as a standard OCF resource and as a vendor one. If both are populated and equal, bind the OCF one with the vendor one as fallback (`common.POWER_GENERIC` and `POWER_VS_FALLBACK`). If only one is populated, or the vendor one has more fields, bind that one.

**Category.** Leave `entity_category` unset for what people act on or watch. Use `config` for settings and `diagnostic` for read-only troubleshooting state.

**Presence.** By default an entity exists when its `field` is in the rep. Use `exists_fn` when that isn't enough. `entities.py` and `capability.py` document the other hooks (`requires_href`, `dynamic_presence`, `expand_fn`, `write_only_hrefs`); check there before inventing one.

**Writes nobody has confirmed** may ship when the dump supports them: a supported-values list, a reported range, a diff between an idle and a running dump, or the same resource confirmed on a sibling board. Limit the write to what the device lists, say in a comment what the guess rests on, and ask the reporter to try it. The appliance rejects a malformed value, but it will act on a valid one that means something else, so don't guess what a value or unit means.

**Readings nobody can interpret.** A wrong unit or `device_class` is never rejected, and it corrupts long-term statistics. Set one only if the dump states it, or a family member has the same field with the same shape already mapped. Otherwise expose the plain value, as `air_monitor.AIR_QUALITY` does. Leave an opaque blob with no supported values and nothing to compare against for a person: say so in your report.

## Finish

1. Add the dump: `scripts/triage_dump.py add <download.json> <name> --note "..."`. The note says what is notable about the appliance and marks anything constructed rather than captured.
2. Read the new fixture for personal data the scrub can't recognize, such as a name in free text. In notes, comments and tests, write "the reporter", never a name or username.
3. If shared code changed, run `scripts/triage_dump.py golden` and read the diff. Every changed line is a change on someone's appliance, so be able to explain each one.
4. Test the logic you wrote: a value conversion, a write's path and body, a presence rule. The corpus tests already check routing, unbound hrefs, the golden and catalog completeness, so don't repeat those, and don't assert a translation string.
5. Run the checks in `CONTRIBUTING.md`.

Done means the dump routes to the right type, nothing is unbound, every language has its labels and the checks pass. In your report, list any guessed writes, unmapped blobs and questions for the reporter.
