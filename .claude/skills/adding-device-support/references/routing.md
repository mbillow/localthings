# Routing an appliance to a registry

An appliance with no type gets only the common capabilities and loses about half its entities, so fix routing first. Everything is in `registry/by_type/__init__.py`. `resolve()` takes the first match:

1. `for_device_by_resources`: a distinctive set of resources. It can overrule misleading metadata, and it types boards that report no `/information/vs/0`. Require two independent shapes, for example `/oven/vs/0` together with a `MicroWave*` mode, so an unrelated family can't match.
2. `for_device_by_oic_type`: the `rt` of `/oic/d`, in `_OIC_TYPE_TO_KEY`. The download has it under `identity.device_types`.
3. `for_device_by_subtype`: an 8888 record's `deviceSubType`, in `_DEVICE_SUBTYPE_TO_KEY`.
4. `for_device_by_model`: board tokens from `modelNum` and then `description` in `_BOARD_TOKEN_TO_KEY`, then the two-letter consumer prefix in `_CONSUMER_PREFIX_TO_KEY`.

The fix is almost always one table row. If the download has a device type, add that row even when a board token already routes the appliance.

- **Device types:** a standard `oic.d.<category>` may be added before a dump shows it. Map a type only to a registry that fits. Leave it out rather than pointing it at the nearest-sounding one.
- **Board tokens** match whole tokens, upper-cased and split on punctuation, so `RAC` covers `_RAC_` and `-RAC-`. Name the specific type. `AC`, `DA`, `KS`, `WM` and `TP1X` are shared across types. A token must never appear in a model string together with a token for another type. Tests check both rules. If one fails, choose a narrower token instead of reordering.
- **Consumer prefixes** are for washers, dryers and dishwashers, which share the `DA_WM_` board. They are split on `_` only, on purpose.
- **`oneUiVersion` is not used.** Every device that reports it is already typed another way.

Only the main device has an `/oic/d`. A sibling is typed from its own `/information/vs/0`, or takes the main device's registry.

## Existing registry or a new one

Use an existing registry when the dump binds there with few gaps. Add one when the resources or their meaning differ: `vacuum_station` shares no hrefs with anything else, and `microwave` split from `oven` over its modes, limits and power level. `CONTRIBUTING.md` has the steps.
