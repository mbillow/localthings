# Several units behind one address

A 2-in-1 air conditioner or a washer-dryer can expose siblings over one connection. `registry/subdevices.py` finds them, translates their hrefs to canonical ones and decides which are real. Nothing in `capabilities/` or `by_type/` knows about subdevices.

Siblings come in two forms:
- **Indexed:** `/mode/vs/1`, read from `/device/1` and listed in `/oic/res`.
- **Prefixed:** `/<uuid>/mode/vs/0`. The UUID comes from `subdeviceIdList` on `/subdevices/vs/0`, or from an `x.com.samsung.da.multidevice` link in `/oic/res`. If `/<uuid>/device/0` doesn't answer, each href is read alone and listed in `flat_hrefs`.

In a download, `resources` is the main device only. Siblings are under `subdevices`, with canonical hrefs.

## A subdevice is missing

Check in this order:

1. `subdevice_probes`: was it looked for? A missing seed was never tried. `false` means it was tried and nothing answered.
2. `subdevices_skipped`: was it found and rejected? A sibling needs at least one non-diagnostic, non-meter entity with a value. Its `resources` show what was judged. If power, mode and temperature are all `{}`, it is an unused slot and the skip is right, even with an energy counter. If they hold values, the gate is wrong: fix it and add the dump as a fixture.
3. `subdevices`: it was found, but some hrefs may not have answered. Compare `flat_hrefs` with the main device's.
4. `multidevice.numofsubdevice`: the board's own count, on the few boards that report one. A hint, not proof.

If neither form appears and the owner is sure there are two units, it is a mechanism we haven't seen. Ask for more data; don't guess.

Don't loosen the gate to "any entity with a value". Empty slots report diagnostics and meters too.

## There is one too many

Look at `subdevices`. If the extra one is there with only empty reps, the gate let an unused slot through. If it isn't there, the device is left over from an older version: ask the owner to delete it in Home Assistant. Don't add automatic removal, since a real sibling can miss a read and its owner would lose names, areas and automations.
