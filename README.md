<!-- dark mode -->
<img src="custom_components/localthings/brand/dark_logo@2x.png#gh-dark-mode-only" alt="LocalThings Logo"/>
<!-- light mode -->
<img src="custom_components/localthings/brand/logo@2x.png#gh-light-mode-only" alt="LocalThings Logo"/>

<p align="center">
  <img alt="GitHub Repo stars" src="https://img.shields.io/github/stars/mbillow/localthings" />
  <img alt="GitHub watchers" src="https://img.shields.io/github/watchers/mbillow/localthings" />
</p>

<p align="center">
  <img alt="GitHub Release" src="https://img.shields.io/github/v/release/mbillow/localthings" />
  <img alt="hacs validation" src="https://img.shields.io/github/check-runs/mbillow/localthings/main?nameFilter=HACS%20validation&label=hacs%20validation" />
  <img alt="hassfest" src="https://img.shields.io/github/check-runs/mbillow/localthings/main?nameFilter=Hassfest%20validation&label=hassfest" />
  <img alt="tests" src="https://img.shields.io/github/check-runs/mbillow/localthings/main?nameFilter=Pytest&label=tests" />

</p>

<p align="center">
  <img alt="GitHub Downloads (all assets, latest release)" src="https://img.shields.io/github/downloads/mbillow/localthings/latest/total?label=release%20downloads&color=dodgerblue">
  <img alt="GitHub Downloads (all assets, all releases)" src="https://img.shields.io/github/downloads/mbillow/localthings/total?label=total%20downloads&color=dodgerblue">
</p>

# LocalThings

**Control your Samsung appliances from Home Assistant over your home network, with no cloud account.**

LocalThings connects Home Assistant to Samsung washers, dryers, refrigerators, air conditioners, ovens and other appliances that work with the SmartThings app. It talks to each appliance on your local network.

- **Updates are fast.** Appliances that support push send changes as they happen. LocalThings checks the rest every 30 seconds.
- **It works without the internet.** After setup, LocalThings never contacts Samsung's servers.
- **Your data stays home.** LocalThings sends nothing to Samsung. The appliance itself still keeps its own connection to Samsung, and LocalThings doesn't change that.
- **Setup needs an IP address.** For most appliances, you enter the address and LocalThings works out the type and model, then creates matching controls and sensors. Leave the address empty to scan the subnets Home Assistant is on instead, or enter a range such as `192.168.20.0/24` to scan another one. Only private ranges (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16) are scanned. A /24 takes about a minute, a /22 (the most one scan covers) several. It lists what answers. When a device with a Samsung hostname joins your network and answers like an appliance, Home Assistant lists it under Discovered, so you may not need to look the address up.

## Install

In [Marketplace]([https://hacs.xyz/](https://www.home-assistant.io/integrations/marketplace/)), search for **LocalThings**, and select **Download**.

Or, click the link below to go there directly:

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=mbillow&repository=localthings&category=integration)

## Add an appliance

1. Go to **Settings > Devices & Services > Add Integration > LocalThings**.
2. Enter the appliance's IP address. For most appliances, that's the whole setup.
3. LocalThings connects, reads the appliance's type and model, and adds one Home Assistant device for it.

When you add your first appliance, LocalThings contacts Samsung's servers once to read a public identifier. It uses no account or login. Later appliances reuse that identifier, so adding them needs only an IP address and no internet access.

A few appliances need one more step:

- **Some appliances refuse the automatic certificate.** Setup reads which credential the appliance reports it takes. One that takes a pre-shared key gets a form to import one, which LocalThings can't obtain for you. [Credential acquisition](docs/credential-acquisition.md) records what owners have tried; none of it is a supported process yet, and some routes mean re-registering the appliance. One that takes certificates is asked for the public `AC14K_M` CA certificate, which the `smartthings-local` project's [`setup_cert.py --fallback`](https://github.com/QuiteYellow/SmartThings-Local/blob/main/setup_cert.py) shows how to get. An appliance that doesn't say gets both options.
- **Older appliances on TCP 8888 ask for a device token.** See [Older appliances on TCP 8888](#older-appliances-on-tcp-8888).

You can rename devices. LocalThings identifies each appliance by its OCF device ID, not by its name or serial number.

## What it supports
- Air conditioners (including multi-unit systems)
- Air dresser
- Air monitors
- Air purifiers
- Cooktops (gas, electric and induction)
- Dehumidifiers
- Dishwashers
- EHS heat pumps
- Microwaves
- Ovens
- Projectors
- Ranges (and hoods)
- Refrigerators
- Robot vacuums and Vacuum clean stations
- Smart Displays / Monitors
- Soundbars
- Televisions
- Washers, Dryers, and Combo-Laundry units
- Water purifier

What you see depends on what each appliance reports. Typical controls and sensors include power, program or mode selection, start, pause and stop, temperatures and setpoints, time remaining and finish time, door and child-lock state, energy use, filter status and alarms.

Most Samsung appliances from about 2022 onward work, and so do some earlier washers, air conditioners and wall ovens that use an older local interface. See [Older appliances on TCP 8888](#older-appliances-on-tcp-8888). Setup detects which interface an appliance has, and tells you if it finds none.

If an appliance sets up but LocalThings doesn't recognize it, or a control is missing, Home Assistant shows a notice asking for a diagnostics download. That download is usually all the maintainers need to add support. See [Reporting a capability gap](#reporting-a-capability-gap).

## Built on open standards

LocalThings uses the standards the appliances implement:

- **OCF, the [Open Connectivity Foundation](https://openconnectivity.org/) specification.** Samsung's connected appliances are OCF devices. LocalThings discovers each appliance's resources through `/oic/res` and reads its device type, such as `oic.d.washer`, from `/oic/d`. Where an appliance offers both a standard OCF resource and a Samsung extension for the same state, LocalThings uses the standard one.
- **CoAP over DTLS.** LocalThings sends Constrained Application Protocol requests, defined in [RFC 7252](https://www.rfc-editor.org/rfc/rfc7252), over an encrypted DTLS session with an X.509 client certificate. It uses CoAP Observe, [RFC 7641](https://www.rfc-editor.org/rfc/rfc7641), for push updates, and block-wise transfer, [RFC 7959](https://www.rfc-editor.org/rfc/rfc7959), for large responses. The [`smartthings-local`](https://github.com/QuiteYellow/SmartThings-Local) library implements the protocol layer.
- **Home Assistant's own patterns.** Setup, reconfigure and reauthentication run in the UI config flow. A data-update coordinator combines push and polling. DHCP discovery follows an appliance to a new IP address. Repairs notices report gaps. LocalThings redacts diagnostics downloads and translates entity names into twenty languages.
- **Declarative appliance maps.** Each appliance type is a table that maps the resources an appliance reports to Home Assistant entities. Tests check the tables against 90+ captures from real appliances, so a new model usually needs a table entry and no protocol code.

## Per-device settings

Each appliance has a **Configure** option in **Settings > Devices & Services**, with these settings under **Device settings**:

- **"Allow writes even when remote control is reported off".** By default, LocalThings refuses a command while the appliance reports remote control off, and shows an error, because the appliance would ignore the command without saying so. Some appliances accept certain commands anyway. Turn this on only after you confirm yours does.
- **"Estimated finish -- minimum change (minutes)".** LocalThings holds a washer's, dryer's or dishwasher's finish time until the appliance's estimate changes by at least this many minutes. This keeps one-minute jitter out of your history. The default is 3. Set 0 to report every change.
- **"Remember modes the device reports but doesn't advertise".** Some appliances run in a mode they never list as available. With this setting on, which is the default, LocalThings remembers such a mode and keeps offering it. **Forget remembered modes** in the same menu clears the list.
- **"Search for the device when its port moves".** After a power cycle some appliances, such as Samsung soundbars, come back on new ports, and LocalThings searches the appliance's ports for the new one. **Automatic**, the default, searches at 400 requests a second and then once more at 150 if that finds nothing; it can take up to about 4.5 minutes. **Slow only** goes straight to 150, for an appliance that misses requests at the faster speed. **Off** never searches, for a network whose firewall reports the search as a port scan.

A refrigerator with a fridge and a freezer door also gets **Freezer door** in the same menu, for models that mark the freezer door open whenever the fridge door is. LocalThings suggests it when it notices this ([troubleshooting](docs/troubleshooting.md#entities-and-values)).

A refrigerator with a power reading gets **Power correction** in the same menu. Some models report about 15 times more power than they use. LocalThings measures the factor against the energy counter, which takes at least a day, and asks before it corrects anything. Here you can turn that off or measure again.

An appliance that exposes more than one device, such as each indoor unit of a multi-split system or each cavity of a dual oven, also gets **Subdevices** in the same menu. Some appliances report an extra slot that isn't real hardware, which shows up as a duplicate or empty device. Untick it there: LocalThings removes that device and stops reading it. Tick it again to bring it back.

## Known device behavior

**Brief disconnects are normal.** Samsung appliances drop their connection for a moment now and then. LocalThings reconnects, and entities keep their last value meanwhile. If reconnects happen several times a minute, check the appliance's Wi-Fi signal. Also check that nothing else on your network holds a connection to it, because an appliance accepts one connection at a time.

**An appliance that refuses every connection is probably stuck.** If an appliance answers but refuses each connection for ten minutes or more, LocalThings opens a repair, marks its entities unavailable and tries less often, waiting up to about ten minutes between attempts. Switch the appliance off at the wall for 30 seconds, then back on. The repair closes once LocalThings connects, or once the appliance stops refusing, for example because you left it switched off. To make it try at once, reload the entry.

**Keep appliances registered in SmartThings.** If you remove an appliance from SmartThings, it resets its network settings the next time it reaches Samsung's servers. It then drops off Wi-Fi until you set it up in the app again. This happens even if you block its internet access most of the time.

**Some appliances drop off Wi-Fi during setup.** Some washers, dryers, fridges and heat pumps leave Wi-Fi for several seconds whenever setup tries to connect, and setup ends with a handshake timeout. These appliances need max_fragment_length, which keeps each DTLS message small enough to fit in one Wi-Fi frame. When a plain handshake times out, setup waits for the appliance to come back and tries once more with max_fragment_length. Only if that works does the entry keep using it. To use it from the start, tick **Use max_fragment_length** when adding the appliance or in **Reconfigure**. Unticking it in **Reconfigure** goes back to a plain handshake. Under max_fragment_length, some appliances can't send their full resource list in one reply. LocalThings then reads each resource on its own, and the entry's diagnostics show where its list of resources came from.

**Some washers and dryers stop counting energy without SmartThings.** On the DA_WM_TP2_20_COMMON board (for example the WW80T654ALX and DV80T6220LX), the energy total stops increasing while the appliance can't reach SmartThings, and resumes once it reconnects. LocalThings can only show what the appliance records, so if your energy sensor stays at one value while cycles run, check that the appliance can reach Samsung's servers.

**Some washers look after a finished load.** These are the **Extra care** settings in SmartThings:

- **Extra care** is the master setting. **Custom** applies the three settings below. **Location care** lets SmartThings choose depending on whether someone is home, so allow it to use your phone's location in the app first. **Off** applies none of them, but the washer remembers the reminder and tumbling settings.
- **Laundry-out reminder** repeats an alert every 30, 60 or 90 minutes, for up to 24 hours after a cycle.
- **Keep laundry tumbling** turns the drum now and then so the load doesn't crease. It belongs to the reminder.
- **Stay connected** lets you control the washer remotely for 24 hours after a cycle, and the door doesn't open meanwhile. As in SmartThings, turning it on turns the reminder off, and picking a reminder interval turns it off.

A control is unavailable while it has no effect: the last three unless **Extra care** is on **Custom**, and **Keep laundry tumbling** also while the reminder is off.

Some washers, such as the WD11DB8B85GBU4, have **Stay connected** without **Extra care** or **Keep laundry tumbling**. There it only sets itself, and changing it from Home Assistant hasn't been tested.

To keep the laundry tumbling automatically after each cycle, open the washer's device page in Home Assistant and, under **Configuration**:

1. Set **Extra care** to **Custom**.
2. Set **Laundry-out reminder** to 30, 60 or 90 minutes. If **Stay connected** was on, this turns it off.
3. Turn on **Keep laundry tumbling**.

The washer keeps these settings from one cycle to the next.

Tested on a WW10FG5U34AE washing machine (DA_WM_TP1_21_COMMON board): LocalThings shows what is set in SmartThings, and SmartThings follows changes made in Home Assistant. Other washers that report the same settings get these controls too, but haven't been tested.

### Restarting while an appliance is powered off

If Home Assistant restarts while an appliance is off, LocalThings loads the appliance's device and entities from the last successful setup. They show `unavailable` until the appliance answers, then recover without any action from you. This works for any appliance LocalThings has reached at least once. A new appliance must be reachable to set it up.

If the appliance was already reported powered off when Home Assistant stopped, its entities instead keep that last state, showing it off, until it answers. Some washers stop answering on the local network a few minutes after they power themselves off, and stay silent until they are switched on at the machine or from the SmartThings app. Only the state saved when Home Assistant last stopped cleanly is used, and it is discarded as soon as the appliance answers again.

This means a powered-off appliance does not show `unavailable` after a restart until it is next switched on. That includes one that is genuinely unreachable, for example because its IP address changed or its Wi-Fi is down: it shows off, just as an appliance that drops off the network while running keeps showing its last state. The exception is an appliance that still answers on the network while refusing to open a secure session: it isn't off, so after a few failed checks its entities show `unavailable` rather than a state LocalThings can no longer confirm.

### When an appliance's IP address changes

About half of Samsung's appliances report their Wi-Fi MAC address. For those, Home Assistant's DHCP discovery spots the new address and LocalThings updates the entry. For other appliances, select **Reconfigure** on the entry and enter the new address. LocalThings checks that the appliance at that address is the right one, and keeps its entities, history and automations. Deleting and re-adding the appliance would lose all three.

### Older appliances on TCP 8888

Some appliances from about 2018 to 2022 have a different local interface, HTTPS on TCP port 8888. So far this covers WW6500 and WW9000HE washers, TP6X air conditioners, a Samsung FlexDry dryer, an NV51K777OS Flex Duo wall oven, an NV9900J Dual Cook Steam oven, an NQ70M6650DS microwave/oven combo, NZ36K7570R and NZ30K7570RS cooktops, an RF28K9380SR refrigerator, a DW60M9970SS dishwasher, and a POWERbot SR20K9350WK robot vacuum. Setup detects the interface from the IP address and then asks for a **device token**. Leave the field empty and submit to request a token. Make sure the appliance can reach Home Assistant on port 8889. While Home Assistant waits, switch on Remote Control, Smart Control or Smart Connect, whichever your model has, as its manual describes.

See [Device token setup for TCP 8888 appliances](docs/legacy-8888-token.md) for model-specific steps reported by owners. If the appliance later rejects its token, Home Assistant asks for a new one.

On these appliances, a chosen cycle, temperature, rinse count or spin speed takes effect only when the cycle starts. The selects hold your choice, and the **Start** button sends it. If you turn the dial on the appliance, the dial's setting replaces the held choice.

This interface speaks only TLS 1.0 and presents a certificate LocalThings can't verify, so LocalThings accepts both on this one connection. No other part of LocalThings relaxes TLS.

### Starting an oven, range or microwave

An oven only starts when the mode, temperature and cook time arrive together. While it's idle, the mode select, setpoint and cook time hold your choice, starting from the mode's own defaults, and the **Start cooking** button sends them. The `localthings.start_cooking` action does the same in one call, with any value you leave out taken from the mode's defaults. Once a cook is running, changes to the setpoint and cook time go straight to the oven.

Each appliance reports which of its modes a remote may start, and the temperature and time limits for each. LocalThings follows that list, and only offers the modes the oven can run right now. The button appears only on an appliance that reports at least one mode it can start, and a start outside those limits is refused with the allowed range. On a range with two ovens, each oven has its own Start cooking button and starts separately. Some modes can't be started remotely by design: on every microwave seen so far, none of the microwave-power modes can be. Remote Control has to be on at the appliance, and it switches off after a power cut.

### Multi-unit air conditioners

Some installations run several indoor units from one outdoor unit, all at one IP address. LocalThings finds the extra units after its first connection. Each unit gets its own Home Assistant device and climate card, linked to the main unit. LocalThings skips the unused slots some systems report. If a unit you expect is missing, attach a diagnostics download to an issue.

## Troubleshooting

If an appliance won't set up, stops responding or shows something wrong, start with the [troubleshooting guide](docs/troubleshooting.md). It lists each setup error with its likely causes, and explains how to collect a debug log. If it doesn't solve the problem, open a [support request](https://github.com/mbillow/localthings/issues/new?template=support-request.yml).

## Reporting a capability gap

If LocalThings doesn't recognize an appliance, or the appliance reports something LocalThings doesn't handle yet, a notice appears under **Settings > System > Repairs**. It points you to **Download diagnostics** on the device. LocalThings removes personal and network details from that download before you save it. It removes the account email, tokens, MAC addresses, serial numbers, a TV's own certificate, the Wi-Fi network name and password, the device's name, the name of a paired phone and the device's on/off history. It keeps the appliance's OCF device ID (`di` in `/oic/d` and `/oic/res`, `pi` in `/oic/p`, and `identity.ocf_device_id`), because LocalThings names every entity after it and the maintainers need it to match a report to the entities. On at least some appliances it is also the appliance's SmartThings device ID. The ID alone gives no access to the appliance or to your SmartThings account. You can attach the file to a [device-support issue](https://github.com/mbillow/localthings/issues/new?template=device-support.yml), and that is the fastest way to get an appliance supported.

A diagnostics download can't show whether a command sticks or what order commands need. The `localthings.read_resource` and `localthings.write_resource` actions answer those questions by reading and writing an appliance's resources without going through its entities. See [Reading and writing resources directly](docs/resource-actions.md).

## Contributing

We welcome patches, especially:

- Support for appliance types LocalThings doesn't cover yet, or for models that don't fully work. Start from a diagnostics download. [CONTRIBUTING.md](CONTRIBUTING.md) covers adding a type.
- Reports that confirm or rule out more models of a supported type.
- Protocol-level fixes. These belong upstream in [`smartthings-local`](https://github.com/QuiteYellow/SmartThings-Local). Fixes to entities, setup, the coordinator or the registry belong here.

Please don't include real device UUIDs, MAC addresses, serial numbers, IP addresses or private keys in a pull request. [CONTRIBUTING.md](CONTRIBUTING.md) covers the dev environment, the checks to run, the repo layout, and the rules for comments and commits.
