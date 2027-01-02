# Contributing

The README's [Contributing](README.md#contributing) section says which patches are welcome and what personal data to keep out of a pull request. This file covers setting up a dev environment, running the checks, adding an appliance type, and how to write comments and commits.

## Dev environment

```sh
docker compose up -d --build
docker compose logs -f
```

The `Dockerfile` starts from the official `home-assistant/home-assistant:stable` image and installs `smartthings-local` at build time, so the container doesn't wait on Home Assistant's own pip install at startup. Rebuild with `--build` whenever the pinned `smartthings-local` version changes.

`docker-compose.yml` uses `network_mode: host`, because DTLS runs over UDP and can't reach LAN appliances through Docker's bridge network. It mounts `custom_components/localthings/` read-only into `ha_config/custom_components/`. For verbose protocol logs, set `custom_components.localthings` and `smartthings_local` to `debug` in `ha_config/configuration.yaml`. The integration's "Enable debug logging" toggle raises both.

## Tests and checks

```sh
uv sync
uv run ruff format --check custom_components tests scripts
uv run ruff check custom_components tests scripts
uv run ty check custom_components tests scripts
uv run pytest tests/ -q -n auto
```

[uv](https://docs.astral.sh/uv/getting-started/installation/) reads the `dev` group in `pyproject.toml`, installs the exact versions in `uv.lock` and fetches Python 3.14 if you don't have it.

`-n auto` runs the suite on every core through pytest-xdist, which `pytest-homeassistant` already installs. Leave it off when running a single file: each worker pays a few seconds of Home Assistant import before its first test. Tests mustn't wait on real time; patch the delay or the clock, as `tests/test_sensor_sticky.py` does.

CI runs these four checks on Python 3.14 with the locked versions, and the test suite again on the oldest supported Home Assistant core. The nightly run ignores the lock and takes the newest release of everything, so it fails first when a new release breaks us.

Dependabot opens a pull request when a locked version has an update. To change a dependency yourself, edit `pyproject.toml`, run `uv lock` and commit both files.

`manifest.json` and the `Dockerfile` pin the exact `smartthings-local` version in `uv.lock`, so every install of a release runs the version it was tested with. Change all of them together: `tests/test_manifest.py` fails when they differ.

The suite covers registry composition, discovery, entity descriptors, the coordinator and config flow, and golden-file regression against captured device dumps in `tests/fixtures/`. Every fixture there must route to a type, bind every resource and match its golden.

## Versions

Versions follow Home Assistant's `YYYY.M.RELEASE`. `2027.1.0` is the first release of January 2027, `2027.1.1` the second, and February starts again at `2027.2.0`. The month has no leading zero. The number says when a release came out, not how much changed, so list anything that can break an automation under the upgrade notes. Versions up to 0.45.0 used the older numbering.

To release, set `version` in `manifest.json` and publish a GitHub release tagged with the same version, such as `2027.1.0`. Tags up to `v0.45.0` had a `v` in front; new ones don't. The release workflow attaches the zip that HACS installs.

## Supported Home Assistant versions

LocalThings supports the last 12 months of Home Assistant: a release in 2027.1 needs 2026.1 or newer. `hacs.json` declares the oldest one, and CI runs the whole test suite against it.

Raise the minimum for the first release of each month:

1. Set `homeassistant` in `hacs.json` to the first core of the same month a year earlier, such as `2026.1.0`.
2. Point the `min-core` group in `pyproject.toml` at the `pytest-homeassistant-custom-component` release that pins that core, and run `uv lock`. CI fails if the two disagree.
3. Remove compatibility code the older cores needed. Searching for `hacs.json` in `custom_components/` finds most of it.
4. Say so in the release notes.

To run the suite against that core locally:

```sh
UV_PROJECT_ENVIRONMENT=.venv-min uv sync -p 3.13 --no-default-groups --group min-core
UV_PROJECT_ENVIRONMENT=.venv-min uv run --no-sync pytest tests/ -q -n auto
```

## Repo layout

```
custom_components/localthings/
  manifest.json        Requirements, version and domain
  __init__.py          Config entry setup and unload
  config_flow.py       Setup, reconfigure and reauth steps, certificate minting, identity resolution
  probing.py           Discovery before authentication: which port and which API a host serves
  port_search.py       When a search for a moved or unadvertised endpoint is justified
  transport.py         The Transport interface, with CoAP over DTLS behind it
  legacy_http*.py      The 8888/HTTPS appliance family: translation, transport, TLS, token exchange
  coordinator.py       Polling and push updates, restoring state for an offline appliance, writes
  observe.py           CoAP Observe push updates on top of the coordinator
  powerscale.py        Measures by how much a refrigerator's power reads too high
  refusals.py          Spots an appliance stuck refusing handshakes, and spaces out the attempts
  repairs.py           Fix flows for the repairs a user can act on
  diagnostics.py       The redacted diagnostics download
  services.py          The read_resource and write_resource actions
  services.yaml        Selectors and descriptions for those actions
  const.py             Domain, config keys and probe ports
  entity.py            Base entity that turns registry entries into Home Assistant entities
  sensor.py, binary_sensor.py, light.py, switch.py, number.py, select.py, button.py,
  time.py, fan.py, climate.py, zone_climate.py, water_heater.py, vacuum.py
                       One module per Home Assistant platform
  catalog.py           Reads which keys and states the translation catalog has
  translations/        Config flow text and entity names and states, one file per language.
                       en.json is the source. There is no strings.json, because Home Assistant
                       doesn't read one from a custom integration.
  registry/
    registry.py        Builds the capability registry and checks for href collisions
    capability.py      The Capability dataclass: an href, its entities, and transforms
    entities.py        Entity descriptor dataclasses, one per platform
    discovery.py       Binds an appliance's live resources to capabilities
    adapter.py         Turns bound entities into Home Assistant state
    identity.py        Reads /oic/p and /oic/d: manufacturer, model, OCF device type
    redact.py          Removes account and identity data before diagnostics leave Home Assistant
    capabilities/      Shared and per-family Capability definitions
    by_type/           One DeviceRegistry per appliance type, built from capabilities/
scripts/
  triage_dump.py       Shows what a diagnostics download produces, and turns it into a fixture
  device_fixtures.py   Fixture loading, discovery and goldens, shared with the test suite
tests/                 The test suite, with captured device dumps in fixtures/
pyproject.toml         Test and lint dependencies, and tool settings
uv.lock                Their exact versions
docker-compose.yml, ha_config/
                       The local Home Assistant dev environment
```

## Adding an appliance type

1. Get the appliance's resources. Add it to Home Assistant, even if LocalThings doesn't recognize its type, then use **Download diagnostics** on the device. The download holds a redacted copy of every resource the appliance reported.
2. Reuse the `Capability` objects in `registry/capabilities/` wherever a resource matches one. Most of `common.py` is shared across families, including power, child lock, remote control, alarms, and energy and water meters. Add a capability only for a resource unique to the new type.
3. Create `registry/by_type/<name>.py` with a `DeviceRegistry(name=..., capabilities=_build([...]))`. Use `pattern_capabilities` for a resource whose href varies, such as a fridge's per-compartment resources. `refrigerator.py` shows how.
4. Register the new registry in `_REGISTRY_BY_KEY` in `registry/by_type/__init__.py`, then route appliances to it. `resolve()` tries these in order, and each is a table row rather than new code:
   - a distinctive resource signature in `for_device_by_resources()`, for appliances that report no `/information/vs/0`. Require two independent resources so an unrelated family can't match.
   - the OCF device type from `/oic/d`, in `_OIC_TYPE_TO_KEY`. The diagnostics download shows it under `identity.device_types`. Check this first, because an appliance that names its own type needs no other routing.
   - for an 8888 appliance, which serves no `/oic/d`, the `deviceSubType` its record reports, in `_DEVICE_SUBTYPE_TO_KEY`.
   - the board token from `modelNum`, in `_BOARD_TOKEN_TO_KEY`, for example `'VSKR': 'vacuum_station'`. LocalThings upper-cases the model string and splits it on non-alphanumerics, so one row matches every spelling. `TP1X_DA-AC-RAC-01001` and `TP2X_RAC_20K` both match `RAC`. Name the specific type, never the board family. `DA-AC-` covers air conditioners, dehumidifiers and air purifiers alike, so an `AC` row would catch all three. Washers and dryers share the `DA_WM_` board, so they route on the consumer-model prefix in `description`, in `_CONSUMER_PREFIX_TO_KEY`.
5. Add the dump as a fixture with a golden file. This scrubs it and writes both:

   ```sh
   scripts/triage_dump.py add <download.json> <name> --note "Why this dump matters."
   ```

   Read the fixture before you commit it. [`tests/fixtures/README.md`](tests/fixtures/README.md) describes the format.

`scripts/triage_dump.py show <download.json>` prints where a dump routes, which resources are still unbound and every entity it produces. It needs only Python 3.13 or later, not Home Assistant. If a change alters existing goldens, run `scripts/triage_dump.py golden` and check in the diff that every changed line is one you meant to change.

You don't need to change the config flow. The registry drives type detection and entity wiring. [`.claude/skills/adding-device-support/SKILL.md`](.claude/skills/adding-device-support/SKILL.md) goes deeper on the judgment calls: entity categories, unconfirmed writes, subdevices and 8888 appliances.

## Don't gate behavior on a model number

Never decide what an entity does, or what a write sends, by checking a model number, board name or `description`. This applies to new code and to what a reviewer asks for. Such a check fixes only the appliance someone reported, leaves every sibling with the same firmware broken until its owner files the same issue, and grows into a list nobody can verify.

- **Decide from what the appliance reports:** the resources it has, its fields and flags, its supported values, its declared interfaces, or how it answers a write.
- **If one payload works for every shape, send it everywhere.** A quirk confirmed on one model is a reason to fix the shared code path, not to fence that model off. "Nobody has reported this on other boards" isn't a reason to add a model check. Ask owners of other models to test the shared fix instead.
- **If nothing the appliance reports tells the cases apart, say so in the issue or pull request** and leave the decision to the maintainer. Don't fall back to a model check.

Picking an appliance's registry is the one place model strings belong, through the tables in `registry/by_type/__init__.py` described above. Some capabilities still have model checks from before this rule. They aren't precedent: don't copy, extend or cite them.

## Code comments

This codebase works out undocumented device APIs, so a comment that records why a decision was made is worth more here than in most codebases. Examples are a calibration, a rejected write, or the issue a quirk was confirmed against. Keep the conclusion and cut the investigation. A file with a paragraph under every line is as hard to read as one with no comments.

- **Comment the why, never the what.** If a comment restates the next line, delete it. Code should read clearly enough that comments are needed only for what isn't obvious.
- **One or two sentences.** State the conclusion and the one piece of evidence that makes it credible, such as an issue number, a model name or a single confirming observation. Leave out every dump checked, every failed attempt and every discarded hypothesis. A later reader needs to trust the conclusion and know where to look to redo the work.
- **Point, don't re-derive.** Cite the issue or model once. If a sibling function already documents the reasoning, write "same reasoning as X above" instead of restating it.
- **Keep module and class docstrings short.** A few lines on purpose and any invariant that spans the module is enough.
- **Keep failed-attempt logs out of the code.** If an investigation into an unsolved problem produced negative results worth keeping, such as a reset mechanism nobody could find, put them in an issue or in `docs/`, not in a comment longer than the code below it.
- **When in doubt, cut.** If deleting a comment loses no understanding, delete it. Trim an existing comment before adding a new one.

## Commits

- **The author and committer must be the person accountable for the change.** Never use a tool, bot or AI agent identity, even when an AI coding agent drafted or applied the change. Set both the author and committer to that person's real name and email before committing. This rule is about whose name goes on the change. The identity comes from whoever is responsible for the work in each session, the same as if they had run `git commit` themselves. Don't copy a name from this file. Dependabot's own version bumps are the one exception.
- **No co-author trailers for AI tools or assistants.** Don't add `Co-Authored-By` lines, or any similar attribution, crediting an AI agent, assistant or tool that helped produce the change. The commit belongs entirely to the accountable person.

## For AI coding agents

See `AGENTS.md`.
