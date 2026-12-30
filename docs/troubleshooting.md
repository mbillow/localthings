# Troubleshooting

Start here when an appliance won't set up, stops responding or shows something wrong. Most problems reported so far have one of the causes below. The issue numbers link to reports with more detail.

- [Check these first](#check-these-first)
- [Setup fails](#setup-fails)
- [Pre-shared keys](#pre-shared-keys)
- [Device tokens](#device-tokens)
- [It worked, then stopped](#it-worked-then-stopped)
- [Entities and values](#entities-and-values)
- [Collecting logs and diagnostics](#collecting-logs-and-diagnostics)

## Check these first

1. **Update LocalThings, then restart Home Assistant.** Many reports describe something a later release already fixed. An update takes effect only after the restart.
2. **Check that SmartThings lists the appliance as OCF.** Sign in at [my.smartthings.com/advanced](https://my.smartthings.com/advanced), select the appliance and read **Type**. LocalThings can't support an appliance whose type is `MQTT`. See [Appliances with no local connection](#appliances-with-no-local-connection).
3. **Check the IP address in your router.** An address that has moved to another device gives the same errors as an appliance that won't answer. Reserve the address in your router so it doesn't change.
4. **Wake the appliance.** Some answer only while they're on. Turn it on or touch its panel, then try again within a minute.
5. **Check the network path.** If Home Assistant runs in Docker, or on another subnet or VLAN from the appliance, read [Network requirements](#network-requirements).

## Setup fails

Find the message that setup showed. The Home Assistant log usually has the code in brackets, for example `Probe of 192.168.1.50 failed [no_dtls_server]`.

| Message | Code | What to do |
| --- | --- | --- |
| "Ports in the local API range are reachable at that address, but nothing there answered a DTLS handshake" | `no_dtls_server` | Check the [SmartThings type](#appliances-with-no-local-connection) first, then the [network](#network-requirements). |
| "No response from that IP address" | `no_response` | Check the IP address, wake the appliance, then check the [network](#network-requirements). |
| "That IP address is reachable, but it actively refused every port" | `ports_closed` | Check that the address belongs to the appliance, then its [SmartThings type](#appliances-with-no-local-connection). |
| "Appliance stopped answering", or "never finished the DTLS handshake" | `handshake_timeout` | See [The handshake times out](#the-handshake-times-out). |
| "This appliance likely uses a pre-shared key", or "Certificate refused" | `cert_rejected` | See [Pre-shared keys](#pre-shared-keys). |
| "The appliance refused the pre-shared key" | `psk_rejected` | See [The key is refused](#the-key-is-refused). |
| "Appliance not found behind this address" | `non_appliance_stack` | Wake the appliance, then check that [multicast](#network-requirements) reaches Home Assistant. |
| "No device token arrived" | `token_not_received` | See [Device tokens](#device-tokens). |
| "Unknown error occurred", with nothing in the log | none | Update LocalThings. In 0.44.0 and earlier, setup could take longer than a reverse proxy or tunnel allows ([#742](https://github.com/mbillow/localthings/issues/742)). If you can't update, open Home Assistant by its local IP address and port. |

### Appliances with no local connection

Some Samsung appliances connect only to Samsung's cloud, over MQTT. They have no local interface, so no setting, certificate or key makes them work with LocalThings, and support isn't planned. They work normally in the SmartThings app and answer a ping, and setup usually ends in `no_dtls_server`.

To check, sign in at [my.smartthings.com/advanced](https://my.smartthings.com/advanced), select the appliance and read **Type**:

- **`MQTT`**: LocalThings can't support it. You don't need to open an issue.
- **`OCF`**: it should have a local interface. Carry on with this guide.

Owners have confirmed `MQTT` on these, among others:

- **Induction cooktops**: NZ64B5045GK, NZ64B5066KK, NZ64B5067YY, NZ85C5047KK
- **Dishwashers**: DW60A8050BB and other models that SmartThings calls DW8500-AM, and DW70H73WCI0 (DW70HM_65)

[#413](https://github.com/mbillow/localthings/issues/413) and [#1031](https://github.com/mbillow/localthings/issues/1031) list alternatives that other owners suggested. LocalThings doesn't maintain or review them.

### Network requirements

The simplest setup has Home Assistant and the appliance on the same subnet. Otherwise, check these:

- **Firewall between VLANs.** Allow UDP from the appliance, on any source port, to Home Assistant, on any port. A rule that allows only return traffic isn't enough, because an appliance can reply from a different port than the one LocalThings contacted ([#574](https://github.com/mbillow/localthings/issues/574)). Also allow UDP from Home Assistant to any port on the appliance, because some appliances pick a random port.
- **Docker.** Use host networking or a macvlan network. Docker's default bridge network drops the multicast replies that some appliances need for discovery ([#520](https://github.com/mbillow/localthings/issues/520), [#535](https://github.com/mbillow/localthings/issues/535)).
- **Older appliances on TCP 8888.** Home Assistant must reach the appliance on TCP 8888, and the appliance must reach Home Assistant on TCP 8889.

A successful ping doesn't rule out any of these. Neither does another appliance that works on the same network, because models use different ports.

### The handshake times out

1. If the appliance drops off Wi-Fi when you try to add it, wait a minute for it to come back.
2. Add it again with **Use max_fragment_length** ticked. This fixed setup for many washers and dryers ([#504](https://github.com/mbillow/localthings/issues/504)) and a robot vacuum ([#982](https://github.com/mbillow/localthings/issues/982)).
3. If it still fails, turn the appliance off at the wall for a minute to clear connections it's still holding, then repeat step 2.
4. If it still fails, the appliance may need a [pre-shared key](#pre-shared-keys). Some stop answering when they're offered a certificate they won't accept.

## Pre-shared keys

Some appliances refuse LocalThings' automatic certificate and accept only a key created when you added them to SmartThings. This is expected on:

- TVs, monitors and soundbars
- Family Hub refrigerators
- Ovens with an LCD screen
- Jet Bot robot vacuums
- Bespoke AI washer-dryer combos
- Heat pumps and air conditioners on a MIM-H04 Wi-Fi kit

LocalThings can't get this key for you, and there's no official way to get it. [Credential acquisition](credential-acquisition.md) describes what other owners have done and the risks. Please don't open an issue to ask for a key.

### The key is refused

- **Use the owner's UUID as the identity**, not the appliance's. Setup fills it in when the appliance reports it. The credential store has it as `rowneruuid`. If the two differ, try the key with the filled-in one first, then with the other.
- **Read the key again if the appliance has been re-added to SmartThings.** Adding it again can change the key and the owner, and only the phone that added it holds the new one. Owner UUIDs that don't match aren't proof of that: in [#1185](https://github.com/mbillow/localthings/issues/1185#issuecomment-7891337842) they still didn't match after the refrigerator was added again, and its new key worked. If the key is refused with both UUIDs, add the appliance to SmartThings again from the phone you're reading, then read the key again.
- **Some 2018 and 2019 TVs refuse a key that looks correct.** On two of them, the key opened only the TV's setup service, which has no controls. One had a separate service for the controls, with no owner, and it refused the key. We don't know of a way to get a key for that service ([#1009](https://github.com/mbillow/localthings/issues/1009)).

## Device tokens

Older appliances on TCP 8888 send a token back to Home Assistant during setup. If none arrives:

1. Check [the steps for your model](legacy-8888-token.md#hardware-confirmed-owner-observations). Some need Smart Control turned off and on again while Home Assistant waits. Others send a token only while their internet access is blocked.
2. Check that the appliance can reach Home Assistant on TCP 8889. In Docker without host networking, publish that port.
3. If setup asks for the `AC14K_M` CA certificate, the appliance refused the automatic one. The README explains [where to find it](../README.md#add-an-appliance).

## It worked, then stopped

Look at the **Last response** sensor on the device page. It shows when the appliance last answered.

- **The IP address changed.** Compare the address in your router with the one in LocalThings. If they differ, select **Reconfigure** on the entry. Don't delete the entry, or you'll lose its history and entity IDs.
- **The appliance's firmware updated.** The usual sign is a repeating `unknown_ca` or `handshake failure` in the log on an appliance that used to work. Firmware 260725 did this to `AILITE_REF_25K` refrigerators, which now need a [pre-shared key](#pre-shared-keys) ([#1013](https://github.com/mbillow/localthings/issues/1013)). Going back to an older LocalThings release doesn't help. Disable the entry while you get the key, because repeated attempts make the refrigerator refuse every connection until its Wi-Fi restarts.
- **Its internet access is blocked.** Some appliances stop answering locally when they can't reach Samsung's servers, and only restoring access brings them back ([#972](https://github.com/mbillow/localthings/issues/972)).
- **The Wi-Fi signal is weak.** Check your router's log for the appliance leaving and rejoining, especially on a mesh network. Moving it to a closer access point or a 2.4 GHz-only network fixed this for some owners ([#1100](https://github.com/mbillow/localthings/issues/1100)).
- **The appliance is holding an old connection.** Turn it off at the wall for a minute.

An occasional handshake warning in the log is normal if the entities keep updating. See [Known device behavior](../README.md#known-device-behavior).

## Entities and values

- **"Remote control is turned off on this device".** Turn on Remote Control or Smart Control at the appliance. Many appliances turn it off again when a cycle ends, the door opens or some time passes. The **Smart Control** sensor shows what the appliance reports.
- **No power sensor on a washer, dryer or dishwasher.** Most report a fixed placeholder (`-500`) instead of a real reading, so LocalThings creates no sensor ([#1068](https://github.com/mbillow/localthings/issues/1068)).
- **No power sensor on an air conditioner.** Some boards count energy but never report their current draw. You can [estimate it from the energy sensor](#estimating-power-from-the-energy-sensor).
- **An air conditioner's power reads unknown while it's off.** Some multi-split kits keep reporting the last reading after you switch a unit off, so LocalThings hides it until the unit is on again ([#1276](https://github.com/mbillow/localthings/issues/1276)).
- **A refrigerator's power reads far too high.** Some models, such as Family Hubs, report about 15 times more power than they use ([#1156](https://github.com/mbillow/localthings/issues/1156)). After at least a day of readings, LocalThings compares the power with the energy counter and raises a repair that offers to correct it. The power history then drops suddenly, because recorded values don't change. To undo it or measure again, open **Configure > Power correction**. The corrected value is an average over about 15 minutes, not the draw at that moment.
- **The energy total doesn't increase.** Some washers and dryers stop counting while they can't reach SmartThings ([#668](https://github.com/mbillow/localthings/issues/668)).
- **Opening the fridge door also marks the freezer door open.** Some refrigerators report the freezer door mixed with the fridge door. After a few openings LocalThings raises a repair with a short test. If the test confirms it, LocalThings works out the state from both doors ([#1322](https://github.com/mbillow/localthings/issues/1322)). Family Hub models do something similar that can't be undone: an open upper door marks every door open ([#1171](https://github.com/mbillow/localthings/issues/1171)).
- **The freezer door always shows closed.** Some fridges report closed even with the freezer wide open ([#440](https://github.com/mbillow/localthings/issues/440)). Open only the freezer door. Under **Configure > Freezer door**, choose **Show Unknown for closed readings** and save with the door still open. LocalThings checks both doors twice. If both readings stay closed, the freezer sensor shows **Unknown**. It still shows **Open** if the fridge reports it. For a reliable door alert on a fridge that never reports open, use a separate contact sensor. To undo the change, choose **Use the freezer reading**.
- **A duplicate or empty device.** Open **Configure > Subdevices** on the entry and untick the one that isn't real.
- **A cycle shows a code instead of a name, or the wrong name.** Open a [device-support issue](https://github.com/mbillow/localthings/issues/new?template=device-support.yml) with a diagnostics download. List each code with the name that the appliance or SmartThings shows.
- **"Downloaded cycles not set up" notice.** See [Downloaded cycles](#downloaded-cycles).
- **"Incomplete capability coverage" notice.** Update LocalThings and restart Home Assistant first. If the notice is still there, open a [device-support issue](https://github.com/mbillow/localthings/issues/new?template=device-support.yml) with a new diagnostics download.

### Estimating power from the energy sensor

LocalThings shows only the power an appliance reports itself. If yours has an energy sensor that rises while it runs but no power sensor, Home Assistant's [Derivative helper](https://www.home-assistant.io/integrations/derivative/) can work out the average power:

1. Go to **Settings > Devices & Services > Helpers** and create a **Derivative sensor** helper.
2. Choose the appliance's energy sensor as the **Input sensor**.
3. Set **Time window** to 3 minutes or more and **Time unit** to hours. Leave **Metric prefix** empty.

The result is in kW, and you can switch it to W in the helper's entity settings. Treat it as an estimate: these counters move in uneven steps, so a shorter window makes the value jump ([#1225](https://github.com/mbillow/localthings/issues/1225)). It also takes about one window to drop to 0 after the appliance stops.

### Downloaded cycles

Some washers and dryers can run extra cycles downloaded in the SmartThings app. The appliance doesn't report their names, so LocalThings can't offer one until it has seen the cycle loaded and you've named it.

- **To use them:** open **Configure > Download cycles** on the entry and choose **Guided setup**. When it asks, open the appliance in the SmartThings app and tap **Download cycles**, not **Cycle**.
- **If you don't use them:** open **Configure > Device settings** and turn off **Offer downloaded cycles**. The notice goes away.

## Collecting logs and diagnostics

Nearly every support request needs one of these. If setup failed, send a debug log. If the appliance is already in Home Assistant, send diagnostics too.

### Debug log

If the appliance is already added, open **Settings > Devices & Services > LocalThings** and turn on **Enable debug logging** from the menu. Reproduce the problem, then turn it off. Home Assistant downloads the log.

If setup failed and LocalThings has no entries yet, that menu doesn't exist. Do this instead:

1. Go to **Developer tools > Actions**, switch to YAML mode and run:

   ```yaml
   action: logger.set_level
   data:
     custom_components.localthings: debug
     smartthings_local: debug
   ```

2. Try to add the appliance once, and wait for the error.
3. Go to **Settings > System > Logs** and download the full log.
4. Restart Home Assistant to turn debug logging off.

Read the log before you post it. It can contain IP addresses, device IDs and messages from other integrations. Never post a pre-shared key, device token, private key or phone backup.

### Diagnostics

Go to **Settings > Devices & Services > LocalThings**, open the device, then select **Download diagnostics** from its menu. LocalThings [removes personal details](../README.md#reporting-a-capability-gap) first. If a value is wrong, download it while the value is wrong, and say what the appliance or SmartThings shows at that moment.

## Still stuck?

Search [open and closed issues](https://github.com/mbillow/localthings/issues?q=is%3Aissue) for your model number and the error code. If nothing matches, open a [support request](https://github.com/mbillow/localthings/issues/new?template=support-request.yml).
