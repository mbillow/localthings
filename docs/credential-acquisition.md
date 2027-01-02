# Credential acquisition

> [!WARNING]
> **This page is a record of testing, not a supported process.** No accepted
> way to get a credential for an appliance that refuses LocalThings' automatic
> certificate is available today. Each route below is one or a few owners'
> report of what worked on their own hardware, and none has been reviewed or
> endorsed by the LocalThings project.
>
> - **Removing, re-registering or resetting an appliance carries risk.** Several
>   routes need the appliance removed from SmartThings and added again.
>   Registration can fail or loop, the appliance can be unusable from
>   SmartThings until it succeeds, and Routines, Scenes and history tied to it
>   can be lost. Home Assistant's SmartThings integration may lose the old
>   device and entities, so dashboards and automations that reference them may
>   need updating. None of the routes below tested a restore.
> - **External tools are not part of LocalThings.** The scripts, patched apps
>   and repositories linked here belong to their authors. LocalThings doesn't
>   review, maintain or vouch for them and can't guarantee their safety. A
>   patched or instrumented SmartThings app runs with your Samsung account
>   signed in. Read anything you run, and prefer a spare phone and account.
> - **Rooting a phone, patching an app or decrypting its storage** may break
>   the device's security model, its warranty or Samsung's service terms. Nothing
>   here establishes that any route is permitted where you live.
>
> Proceed only with appliances and accounts you own, and at your own risk.

## Scope

LocalThings imports a credential that already exists. It doesn't run an
ownership transfer (OTM), derive keys or write the appliance's `/oic/sec/*`
security resources ([scope](https://github.com/mbillow/localthings/issues/435#issuecomment-5556562678)).
Where a credential comes from is outside the integration. This page collects
what owners have reported so far. To add a new route or a result, open a pull
request that updates it.

## Importing a credential

Add the appliance by IP as usual. If it refuses the automatic certificate, setup
reads the credential type (`sct`) from the appliance's unencrypted
`/oic/sec/doxm` and picks the next step from it:

- **`sct: 1`** (PSK bit set, certificate bit clear): the appliance needs a
  pre-shared key, so setup offers only the owner and peer PSK imports.
- **`sct: 8`** (certificate bit set, PSK bit clear): the appliance takes a
  certificate, and one that refuses the self-signed leaf usually wants a leaf
  chained to Samsung's AC14K_M CA. Setup lists that CA first and both PSK imports
  below it, because one such dishwasher takes its OwnerPSK (#1389).
- **Anything else**, or no answer: setup offers both PSK imports and the
  AC14K_M CA.

- **Owner** is an OwnerPSK. Its identity is the OCF owner UUID, which setup
  fills in from `devowneruuid` when the appliance reports one.
- **Peer** is a pairwise credential installed alongside Samsung's ownership.
  Its identity can't be read from the appliance, so enter it with the key.

The identity is a UUID and the key is 32 or 64 hex characters. Setup adds the
appliance only after the key completes a handshake and the appliance reports its
`/oic/d` `di` over that session. That `di` is recorded, and later connections
must match it. If the automatic certificate probe times out, setup offers a
retry ahead of the same credentials (#822).

The secure port can change when the appliance restarts. When a handshake on
the stored port fails, LocalThings asks the appliance which port it now
advertises and reconnects there, looking again every minute while it stays
unreachable.

## Where the credential lives

Every route so far reads an OwnerPSK that the SmartThings app already stored;
none creates one.

- **Only the phone that onboarded the appliance locally holds it.** An
  appliance added from another phone, or a cloud-only one, has no OwnerPSK on
  this phone. That is why some routes remove the appliance and add it again
  from the phone being read, with the risks in the warning above.
- **A new iPhone can inherit it.** One `WD53DBA900HZA1` washer-dryer was set up
  on an older iPhone, and the new one, restored from iCloud, still had a working
  key. [Another owner](https://github.com/mbillow/localthings/issues/435#issuecomment-7830260077)
  of the same model found no key on their newer iPhone. So check the new
  phone's backup before adding an appliance again.
- **The identity is the owner UUID, not the appliance's.** Setup fills it in
  from the appliance's `devowneruuid`. The store's `rowneruuid` is usually the
  same UUID, but a key can work when it isn't. For a `WD53DBA900HZA1`
  washer-dryer and an
  [`RF65DG9H0EB1EF` refrigerator](https://github.com/mbillow/localthings/issues/1185#issuecomment-7891337842)
  the filled-in one worked, and one owner added a
  [`MIM-H04N` kit](https://github.com/mbillow/localthings/issues/435#issuecomment-7814277068)
  with `rowneruuid` instead. So a mismatch doesn't show that a key is out of
  date. The appliance's own UUID is `subjectuuid`, and it equals the OCF `di`
  and, for these devices, the SmartThings cloud `deviceId`. Use it to pick the
  right record, never as the identity.
- **The store differs by platform.** On Android (SmartThings 1.8.52.23) the PSK
  was in an encrypted, account-specific `<UUID>.datenc` IoTivity store; the
  plaintext SVR stores inspected held certificates only. On iOS it was in
  `Library/Security/oic_svr_db_client.dat` inside the app's data.
- **One phone holds a record for every appliance it paired**, not only the one
  you're after. Select exactly one record and never publish the store.
- **One owner's report.** On a Bespoke `WD90F53AVSUS` washer with the built-in hub, `oic_svr_db_client.dat` held no `credtype 1` record for the washer — in encrypted and unencrypted backups, and after removing and re-adding the washer and re-enabling the hub. Another owner of the same model has recovered a key from an unencrypted backup, so this is one store's result, not a property of the model. (#1223)

## Reported routes

Ordered from least to most invasive. "Re-registration" means removing the
appliance from SmartThings and adding it again.

| Route | Phone | Root | Re-registration | Reported on | Tooling |
| --- | --- | --- | --- | --- | --- |
| [Local iPhone backup](#local-iphone-backup) | iPhone | No | No | `WD11BB944DGBGU` washer, ViewFinity S9 monitor, The Frame 2021 TV, `RS80F64KEFEO` refrigerator, `WD53DBA900HZA1` washer-dryer | Steps on this page |
| [Local iPhone backup, re-onboarded](#local-iphone-backup-re-onboarded) | iPhone | No | Yes | `GQ65Q7F2AUXZG`, `QA77S95FAWXXY`, `QA65Q80TAWXXY`, `UE55BU8070UXZT` TVs, `HW-Q990F`, `HW-Q930F`, `HW-S801B` soundbars | Steps on this page |
| [Patched Android app (Morphe)](#patched-android-app-morphe) | Android | No | Sometimes | `HW-Q950A`, `HW-Q990C`, `HW-Q850A` soundbars, `S95B` TV, Family Hubs, an EU LCD oven | [smortthings](https://github.com/neoKushan/smortthings), external |
| [Rooted Android: native credential list](#rooted-android-native-credential-list) | Android | Yes | Not reported | `AF18DX936WFN` air conditioner | Described in [#435](https://github.com/mbillow/localthings/issues/435#issuecomment-6159673363) |
| [Rooted Android: oven scripts](#rooted-android-oven-scripts) | Android 17 | Yes | See its procedure | A Samsung LCD oven | [Owner's scripts](https://github.com/KRZ303/locathings-oven-psk-retrieval), external |
| [Rooted Android with Frida](#rooted-android-with-frida) | Galaxy S10 | Yes | Yes | `AWM-KR-M64-24-WD86` washer/dryer | Private helpers, not published |
| [Android emulator + UDP relay](#android-emulator--udp-relay) | None (emulator) | Emulator only | Yes | `RS80F66KBFEO` refrigerator (FW `20260725`), `NV7B6665IAA/U2` oven, `NQ5B6753CAA/U2` combi microwave | Local scripts (not published) |
| [Android emulator + virtual BLE bridge](#android-emulator--virtual-ble-bridge) | None (emulator) | Emulator only | Yes | `HW-QS90H` soundbar | Local scripts (not published) |

### Local iPhone backup

An existing OwnerPSK for one `WD11BB944DGBGU` washer was read from a finished,
unencrypted Finder backup of the iPhone that originally paired it. The washer
was not removed, reset or re-registered. Owners have since added a ViewFinity
S9 monitor (#891) and The Frame 2021 TV (#868) the same way. An
`RS80F64KEFEO` refrigerator that began refusing the certificate after a
2026-07 firmware update came back with its key (#1075).

An encrypted backup works too, and is the safer choice: #1075's owner read
the same file from one with
[iphone-backup-decrypt](https://github.com/jsharkey13/iphone_backup_decrypt).
On macOS the terminal reading the backup needs Full Disk Access. On Windows
the same library reads the backup without extra permissions; Apple Devices
or iTunes puts the backup folder under
`%APPDATA%\Apple Computer\MobileSync\Backup\<device-hash>` or
`%USERPROFILE%\Apple\MobileSync\Backup\<device-hash>`. On Linux, copy the
backup folder to the machine and point the library at it; no extra permission
is needed. Alternatively, create the encrypted backup directly over USB with
[libimobiledevice](https://libimobiledevice.org/). This worked on Linux with
an iPhone 16 Pro. On a Debian-based distribution install `libimobiledevice-utils`
and `usbmuxd`, unlock the phone and accept the trust prompt. In a private
working directory, run:

```sh
umask 077
mkdir -m 700 backup
idevicepair pair
idevicepair validate
# Only if backup encryption is not already enabled:
idevicebackup2 -i encryption on
idevicebackup2 -i backup --full "$PWD/backup"
```

Keep the backup password private. Point `iphone-backup-decrypt` at the
per-device directory containing `Manifest.db` and extract the SmartThings
files as described below. After re-onboarding, an incremental backup with
`idevicebackup2 -i backup "$PWD/backup"` was sufficient. Compatibility with
other iOS and libimobiledevice versions has not been tested in this report.

An unencrypted backup is readable by anyone with access to the computer, and
it holds far more than the SmartThings key. Make one only for this, keep it
private, and delete it once the key is imported. Turning **Encrypt local
backup** off applies to every later backup too, so turn it back on
afterwards.

1. In the backup's `Manifest.db`, query `Files` for
   `domain = 'AppDomain-com.samsung.oneconnect4ios'` and
   `relativePath = 'Library/Security/oic_svr_db_client.dat'`. Require exactly
   one match. Its `fileID` names the file at
   `<backup>/<first two fileID characters>/<fileID>`. Finder's *Files* export
   on macOS doesn't include this private app store.
2. Decode the file as CBOR. The `cred` section may itself be CBOR-encoded
   bytes; inspect its `creds` array. Select exactly one PSK record whose
   `subjectuuid` matches the appliance's OCF device UUID, which
   [my.smartthings.com/advanced](https://my.smartthings.com/advanced) shows as
   its **Device ID**. Decode its `privatedata.data` according to its `encoding`
   (raw bytes or base64).
3. Convert the 16- or 32-byte key to 32 or 64 hex characters and import it as
   **Owner**. Keep the identity that setup fills in. If it's empty, or the key
   is refused, use `cred.rowneruuid`. Then [verify it](#verifying-a-credential).

On the washer the key completed a handshake and an authenticated
`GET /oic/sec/acl` returned `2.05 Content`, with no security write. That shows
local access for one appliance, not that every control works or that every
SmartThings version stores credentials this way.

### Local iPhone backup, re-onboarded

A device can show up as owned but still have no key to recover. The
backup holds a second SmartThings file next to the one above,
`Library/Security/PDM.db`. Its `T_DEVICE_LIST` and `otm` tables list
every device the phone owns locally, each by its OCF `di`. One
`GQ65Q7F2AUXZG` TV was in both, marked owned and dated to when it was
first paired, yet `oic_svr_db_client.dat` held no `cred` for it at all;
the only pre-shared key in the store belonged to a washer paired later.
So it is worth checking `PDM.db` against the `cred` entries before
hunting for a key: a device that is owned there but absent from the
creds has no key to extract, unlike one that was simply never paired
locally. Why this TV's key was gone, we could not tell.

Re-pairing brought this TV's key back. Removing it in SmartThings and
adding it again from the same iPhone wrote a new key under the same `di`
as before. A fresh encrypted backup then carried that key, and it imported
as **Owner** on the first try. It doesn't always work: one `WD90F53AVSUS`
washer still had no key after being re-added (#1223). This is
re-registration, so the risks above apply.

Three more devices worked the same way from one iPhone (iOS 27.3, SmartThings
1.7.53.39): a `HW-Q990F` soundbar, and `QA77S95FAWXXY` and `QA65Q80TAWXXY` TVs.
Encrypted backups made before they were re-added held no key for any of them.
The `QA65Q80TAWXXY` had been set up from a different iPhone on the same
SmartThings account, yet it already reported the `devowneruuid` that its new
key uses. So a matching owner doesn't show that this phone's backup has the key.

`HW-Q930F` and `HW-S801B` soundbars that another phone had set up also gave their
keys to an iPhone (iOS 27.3.1, same SmartThings version) after being removed and
added again from it (#1331).

A `UE55BU8070UXZT` TV also worked after re-onboarding from an iPhone 16 Pro.
The initial encrypted backup contained ten certificate credentials and no
PSKs. A second backup after the TV came back online in SmartThings was
unchanged. Removing and adding the TV again, then making an incremental
encrypted backup directly on Linux, added one PSK record. LocalThings
2027.1.0 accepted it as **Owner** and created 12 entities. No jailbreak or
TV factory reset was needed. Individual controls and operation without
Internet access have not all been tested.

### Patched Android app (Morphe)

[smortthings](https://github.com/neoKushan/smortthings) is a Morphe patch for
the SmartThings Android app (`com.samsung.android.oneconnect`), pinned to
version `1.8.52.23`. It is maintained by its author, not by LocalThings. It uses
the app's own `CryptoManager` to decrypt the `<UUID>.datenc` store and shows the
OwnerPSK and its identity on the device's **Edit** screen. It reports that it
sends nothing off the phone and makes no `/oic/sec/*` write; LocalThings hasn't
audited that.

1. Install Morphe Manager, add the smortthings repository as a patch source,
   and apply the patch to SmartThings `1.8.52.23`. On a Samsung phone also:
   - Enable Morphe's advanced settings, which reveal the opt-in patches below
     (both off by default).
   - Add **Allow install on Samsung phones** — Samsung system apps otherwise
     make the install fail with `INSTALL_FAILED_DUPLICATE_PERMISSION`.
   - Add **Use web login on Samsung phones** — the on-device Samsung Account
     otherwise rejects the re-signed app at login.
2. Open the device's **Edit** screen. If it shows no key, the appliance wasn't
   onboarded locally from this phone. The author's workaround is removing the
   appliance and adding it again from the same phone, in a new Location if
   registration loops; that is re-registration, with its risks.
3. Import the **Owner PSK** as **Owner**, with the displayed **Identity** (the
   owner UUID). Then [verify it](#verifying-a-credential).

The author verified it on one `HW-Q950A` soundbar. Reports in #435 add
`HW-Q990C` and `HW-Q850A` soundbars, an `S95B` TV and a Family Hub. Cloud-only
devices show no key.

An EU LCD oven (`OV_QMD_EU_22K`, `LCD_A311D`) and a Family Hub
(`26K_REF_LCD_FHUB11.0`) both worked as **Owner** on LocalThings 0.41.0 after
re-registering from the patched app.

### Rooted Android: native credential list

An owner read an `AF18DX936WFN` air conditioner's PSK
(`R18_BIXBY_FAC_TIME_23K`, MAIN and RAC subdevices) from SmartThings' native
credential list on rooted Android 13. A later look on SmartThings 1.8.52.23
found the same key in the `<UUID>.datenc` store. Imported as **Owner**, it
worked on LocalThings 0.33.0. The
[report in #435](https://github.com/mbillow/localthings/issues/435#issuecomment-6159673363)
has the details.

### Rooted Android: oven scripts

An owner read a Samsung LCD oven's existing OwnerPSK from SmartThings on rooted
Android 17. Their [scripts and procedure](https://github.com/KRZ303/locathings-oven-psk-retrieval)
record the tested versions, backups, results and limits; they are maintained by
that owner, not by LocalThings. Import the identity unchanged. One containing a
zero byte needs `smartthings-local` 0.1.23 or newer, which LocalThings requires.

### Rooted Android with Frida

The most invasive route reported, and the only one that needs re-registration
every time. On one `AWM-KR-M64-24-WD86` washer/dryer, an owner:

1. Exported the washer's SmartThings record, Rules and Scenes as a baseline,
   noting its cloud `deviceId` and OCF `di`. The export is a comparison point,
   not a tested restore.
2. Removed the washer from SmartThings on a rooted Galaxy S10 and added it
   again from the same app and account, with no factory reset.
3. Read and decrypted the app's stored IoTivity credential with local helpers
   built on Frida 17.17.0, selected the one record matching the washer, and kept
   the key in macOS Keychain, never in a plaintext file.
4. Verified it with a fresh PSK session.

The helpers are private research tools; no download is offered. The
[test notes](https://github.com/mbillow/localthings/issues/435#issuecomment-5519459434)
and [resource inspection](https://github.com/mbillow/localthings/issues/435#issuecomment-5504979053)
have the details.

| Check | Result | Limit |
| --- | --- | --- |
| Local authentication | Authenticated `GET /oic/d` returned `2.05 Content` with the expected `di`. | Covers this appliance's credential, not every control. |
| Protected read | `/device/0?if=oic.if.b` returned a batch of 38 resources. | Read evidence only; no writes were tested. |
| SmartThings | The washer stayed usable, with unchanged `deviceId` and `di`. | One unit; not proof that every re-registration keeps identity. |
| Rules | 13 Rules kept their IDs and definitions. | None referenced the washer, so washer routines weren't tested. |
| Scenes | 14 Scenes kept their IDs and metadata. | The exports hold no actions, so Scene contents and execution weren't tested. |

### Android emulator + UDP relay

On a host computer with a `google_apis` Android 15 ARM64 emulator image (not
`google_apis_playstore`, so `su 0` is available), SmartThings `1.8.55.6` can
re-onboard Wi-Fi Soft AP appliances without rooting a physical phone. This is
re-registration, so the risks at the top of this page apply.

Tested on an `RS80F66KBFEO` refrigerator (`AILITE_REF_25K`, FW
`A-RFWW-AIL-25-COMMON_20260725`, `TizenLite 5.0`), an `NV7B6665IAA/U2` oven
(`LCD_R18_OV_QMD_EU_22K`), and an `NQ5B6753CAA/U2` combi microwave
(`LCD_R18_SCO_QMD_EU_22K`):

1. **Dual networking on the host:** keep emulator internet up over Ethernet or
   USB tethering while the host's Wi-Fi interface joins the appliance's Soft AP
   (`192.168.47.1` on the fridge, `192.168.43.1` on `LCD_R18`). Launch
   `netsimd` with `--host-dns=1.1.1.1` so DNS keeps working after leaving the
   home SSID.
2. **UDP relay:** run a local relay on the host forwarding CoAP/DTLS discovery
   and setup traffic between the emulator and the appliance (on the Soft AP
   while pairing, then on the home LAN for verification).
3. **Setup-SSID alias (newer fridges):** SmartThings' setup-SSID parser
   accepted `E50...` where the fridge advertised `O50...`; starting `netsimd`
   with an `E50...` alias while host Wi-Fi joined the real `O50...` AP let
   onboarding complete.
4. **Extract and verify:** decrypt the `<UUID>.datenc` IoTivity store via
   Frida (`17.21.0`) against the app's `CryptoManager` (verify decryption
   *before* resetting an appliance), stop the app (`am force-stop`) so it
   releases the DTLS slot, and verify `/oic/d` `di` and `/oic/res` return
   `2.05` (`49154` on the fridge, `5684` on `LCD_R18`).

Notes:
- SmartThings `1.8.51.30` worked for `LCD_R18` but failed cloud provisioning
  on the fridge (`13-002` / `4.01`); `1.8.55.6` succeeded.
- Turn off Bluetooth and close SmartThings on any physical phone signed into
  the same account so it does not auto-claim the reset appliance.
- Both `LCD_R18` units and the fridge had keys/identities with a zero byte,
  requiring `smartthings-local >= 0.1.23`.

### Android emulator + virtual BLE bridge

Devices such as the `HW-QS90H` soundbar expose no Soft AP and onboard solely
over BLE GATT (`0x0075` manufacturer beacon). The same Android 15 emulator
above can pair them without a physical rooted phone or dual internet, because
host Wi-Fi stays on the home network throughout:

1. Mirror the soundbar's GATT services between the host Bluetooth stack (e.g.,
   macOS CoreBluetooth) and `android-netsim` (e.g., Google `bumble` over gRPC)
   using `OwnAddressType.RANDOM` at the soundbar's BLE address.
2. Filter advertisements strictly for the active onboarding beacon
   (`750042048301` in the `0x0075` frame) and ignore interleaved idle frames
   (`8320`).
3. Pair via **Add device → Scan nearby** in SmartThings `1.8.55.6`, extract
   the OwnerPSK from `<UUID>.datenc` as above, and validate against the bar's
   live DTLS port from `/oic/res` (the port changes on power cycles).

## Verifying a credential

Before relying on an imported credential:

- Confirm that an authenticated `/oic/d` read returns the `di` of the appliance
  you meant, and the expected device type. LocalThings' setup does this and
  refuses a mismatch; do the same in any external tool before using a key.
  The PSK identity authenticates the session; the `di` identifies the appliance.
- Read before you write. Every report above verified reads; few tested controls.
- Never publish a key, an identity, a backup, a credential store or the UUIDs
  in them, including in a diagnostics download or an issue.

## References

- [#435: plan, findings and reports](https://github.com/mbillow/localthings/issues/435)
- [Maintainer's scope and documentation request](https://github.com/mbillow/localthings/issues/435#issuecomment-5556562678)
- [WD86 test notes](https://github.com/mbillow/localthings/issues/435#issuecomment-5519459434) and [authenticated resource inspection](https://github.com/mbillow/localthings/issues/435#issuecomment-5504979053)
- [AF18DX936WFN hardware report](https://github.com/mbillow/localthings/issues/435#issuecomment-6159673363)
- External, not maintained by LocalThings: [smortthings](https://github.com/neoKushan/smortthings), [LCD oven PSK retrieval](https://github.com/KRZ303/locathings-oven-psk-retrieval)
