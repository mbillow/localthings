# Device fixtures

`<name>_device.json` is one appliance's scrubbed diagnostics download, cut down to what discovery reads. `golden/<name>.json` is what the integration makes of it. `scripts/triage_dump.py add` writes both.

## Fixture keys

| Key | Contents |
|---|---|
| `notes` | List of sentences: the appliance, why the dump matters, and which parts are constructed rather than captured. Required. |
| `identity` | The download's `identity` block: `manufacturer`, `model`, `device_types` (the `rt` of `/oic/d`) and `resources`, where `/oic/res` holds the links that sibling discovery reads. Leave out what wasn't captured. |
| `device0` | The main device's resources as `{href, rep}` entries. Required. |
| `seeds` | Each sibling's own batch, by the href that answers it: `/device/1`, `/<uuid>/device/0`. |
| `probes` | Resources read one at a time, outside any batch, by href. |
| `write_only` | Hrefs that take writes but never answer a read, which the coordinator found by probing. Some controls exist only with them. Empty means it looked and found none; leave the key out if the download predates it. |
| `mode_specs` | An oven's remembered `modeSpec` by href, when the live one was empty or missing. |
| `bodies`, `device_bodies` | An 8888 appliance's responses before translation. `device0` holds the translation. |

Never change a captured value to make a test pass. To test a state the dump doesn't show, copy the resources and edit them in the test.

Fixtures are public. The script removes serials, MACs, Wi-Fi names, e-mail addresses, LAN addresses and usage history, and numbers the UUIDs. It can't recognize a name in free text, so read the file before you commit it.

The `*_8888.json` files without `_device` are raw `bodies` captures for the translation tests. They have no golden.

## Goldens

One line for each entity Home Assistant would register, as `<platform>.<state key>`, with its href and whatever is computed from the dump: value, unit, options, range. Fixed descriptor fields such as `device_class` aren't repeated here. A sibling's entities carry a `subdevice…_` prefix; the main device's never do, because those keys are part of existing users' entity IDs.

`<datetime>` stands for a timestamp, since most are counted from the current time.

After a change that should alter goldens, run `scripts/triage_dump.py golden` and read the diff. When a golden conflicts in a merge, take either side and run the same command.
