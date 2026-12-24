# Appliances that don't answer /device/0

`read_mode` and `transport` in the download say which kind this is. The registry side is the same for all of them.

## 8888 (`transport.transport` is `legacy_http`)

Appliances from about 2018 to 2022 with a small REST API. `legacy_http.py` translates its bodies to canonical hrefs, and `legacy_http_transport.py` does the reading and writing.

- Fields translate mechanically: `power` becomes `x.com.samsung.da.power`. Differences are rows in the `Resource` tables: `fan_out` for a field that belongs on another href, `rename` for one with another name. A type or family that differs gets an override row, not a new table.
- `transport.unmapped_resources` lists what no row translates. Those never show up as unbound hrefs, so check it separately.
- These appliances serve no `/oic/d`. They are typed by `deviceSubType`.
- Many settings only take effect together with a start (`start_only`), and some families need the settings before `Operation`. The device answers 204 either way, so success proves nothing: only a read-back or the owner can confirm a write.
- A field the bridge never reports, such as a course table id, is declared per family next to the other tables.

`docs/legacy-8888-token.md` covers connecting.

## TVs, soundbars, monitors, projectors, some Family Hubs (`read_mode` is `per_href`)

`registry/flat.py` reads each href listed in `/oic/res`.

- Each polled href costs a request, so set `poll_tier` deliberately. Wrap coverage-only capabilities in `unpolled()`.
- An advertised href that never answers belongs in the registry's `unread_hrefs`, or every full read waits for its timeout. Entities that write to it use `requires_href`.
- In standby most hrefs still answer with stale or empty values. `awake_href` names the switch that tells.
- A dump taken in standby is missing entities. Ask for one with the device on.
- `docs/samsung-tv.md` and `docs/soundbar-q990h.md` record which writes were confirmed.

## Boards that can't send large replies (`read_mode` is `mfl_per_href`)

`registry/mfl.py` builds the list of hrefs from several sources. `fragment_length` in the download shows which were available. An href no source named isn't in the dump and isn't reported as a gap, so "nothing unbound" doesn't mean complete.
