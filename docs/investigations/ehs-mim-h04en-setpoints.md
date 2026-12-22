# MIM-H04EN heat pump setpoints: numbers, not strings

The MIM-H04EN Wi-Fi kit's heat pump (SAC_EHS_SPLIT, kit software
DB91-02102A 2026-03-20) reports `x.com.samsung.da.desired` as a number and
only applies a number. A string setpoint, which is what the TP1X boards report
and what LocalThings sent, is answered `2.04 Changed` and then ignored. Home
Assistant showed the new value until the next poll put the old one back. The
hot water and zone setpoints only looked broken because of this; written as
numbers, both apply and the panel follows. In Auto (water law) the zone
reports `minimum`/`maximum` of `-1000` and `displaycondition.button: Disable`,
because the panel then locks the setpoint. The water-law offset the panel
shows in Auto isn't reported, and writing `x.com.samsung.da.offset` to the
zone resource has no effect.

## Probes

All through `localthings.write_resource` with `verify_after: 20`, on
2026-12-01. The panel column is what the wired remote showed.

| Resource | Mode | Payload | Code | changed | held | Panel |
|---|---|---|---|---|---|---|
| `/temperatures/dhw/vs/0` | Eco | `desired: "54.0"` | 2.04 | false | false | 55 |
| `/temperatures/dhw/vs/0` | Eco | `desired: 54.0` | 2.04 | true | true | |
| `/temperatures/indoor/vs/0` | Heat | `desired: 44.0` | 2.04 | true | true | 44 |
| `/temperatures/indoor/vs/0` | Auto | `offset: 0.5` | 2.04 | false | false | +1 (unchanged) |
| `/temperatures/indoor/vs/0` | Auto | `offset: "0.5"` | 2.04 | false | false | +1 (unchanged) |

A normal `water_heater.set_temperature` to 54 returned in under 3 s with no
error, but the unit still read 55.0 afterwards. Every changed value was
restored afterwards.

## What the zone resource reports per mode

| Mode | desired | minimum / maximum | increment | button |
|---|---|---|---|---|
| Auto | 24.0, and 45.0 after a visit to Heat | -1000 / -1000 | 1.0 | Disable |
| Heat | 45.0 | 25 / 65 | 1.0 | Enable |

In Auto, `desired` keeps whatever the unit last held and isn't the water
temperature it is aiming for.

## Open: where the offset lives

The unit reports no `offset` field on any resource. The 01001 TP1X board
reports one on `/temperatures/indoor/vs/0` (`tests/fixtures/ehs_device.json`).
Not yet tried: the kit's OCF `/temperature/desired/0`. The `/ehsfsv/vs/0`
installer settings, which hold the water-law curve, take no local write (next
section).

## `/ehsfsv/vs/0` acknowledges writes and drops them

Another SAC_EHS_SPLIT on the same kit software (issue #1199, LocalThings
0.42.0, 2026-12-21). Every probe was on FSV 2032, which belongs to water law 2
and is unused on that install, trying to move it from 35.0 to 36.0.

| Payload | Code | changed | held |
|---|---|---|---|
| Full `items` list, unchanged | 2.04 | | true |
| `{"items": [{"setting": "07F0010A0100AA028A01680101"}]}` | 2.04 | false | false, still 35.0 after about 1 min |
| Full `items` list with only 2032 changed | 2.04 | false | false |
| `{"items": [{"id": "2032", "value": 36}]}`, the cloud's `setValue` names | 2.04 | false | false |

The response body only echoes the payload, and a partial `items` list left the
other 19 records alone. SmartThings' `samsungce.ehsFsvSettings.setValue` did
change these settings, so the cloud reaches the unit some other way. The FSV
entities stay read-only sensors.

## Mode switch timing

Measured through the climate entity after the fix. A switch to Heat unlocks
the setpoint at once: the integration's refresh after the mode write already
reads 25-65. A switch back to Auto locks the unit's rep within about 20 s,
but the entity only follows on its next poll, about a minute later.
