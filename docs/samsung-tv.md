# Samsung TV

A Samsung TV reporting `oic.d.tv` uses the Tizen capability profile shared
with Smart Monitors and The Premiere projectors (`x.com.st.d.projector`), plus
its own entities:

- **Media player** on the shared AV platform: power-off, volume, mute, input
  and sound mode, each offered only while the TV reports it writable. Channel,
  programme and position come from the broadcast schedule on live TV; title and
  artwork from the content info and thumbnail otherwise. `play_media` tunes a
  channel, launches an app, or casts an image, video, HLS stream or YouTube link.
- **Turn-on** by Wake-on-LAN, offered once the entry knows the TV's MAC. The OCF
  endpoint is gone in standby, except during the TV's short wakes from network
  standby, when the power switch is written instead (see below). Wi-Fi wake
  needs the TV's "Power On with Mobile" setting. The packet goes to the
  entry's MAC and to the Ethernet and Wi-Fi MACs the TV reports, because a
  wired set can be stored under its Wi-Fi MAC. It also goes to the MAC behind
  the TV's IP address, which Home Assistant reads from its ARP table when it
  connects on the same subnet: a TV with two Wi-Fi radios can report only the
  one that doesn't wake it ([#1248](https://github.com/mbillow/localthings/issues/1248)).
  If the TV still doesn't wake, set the MAC yourself under **Configure >
  Wake-on-LAN address**; the packet then goes to that one only. A projector turns on the same
  way; The Premiere woke from its wired MAC with Power On with Mobile on.
- **Smart Monitors** offer turn-on when LocalThings knows a MAC address.
  Enable **Power On with Mobile** for Wi-Fi wake. If you already use a
  Wake-on-LAN script, you can enter its MAC under **Configure > Wake-on-LAN
  address**. A wakeable monitor that stops answering shows `off` instead of
  `unavailable`. After sending the packet, LocalThings checks the power switch
  without waiting for the next regular poll. The Odyssey OLED G8 also has a
  standby mode where it still answers but ignores the packet. If a fresh
  read shows a writable switch set to off, LocalThings switches it on over OCF.
- **Remote** (`remote.send_command` with `KEY_*` names or aliases; while the TV
  is off (in standby, unreachable, or two polls failed) a key fails at once with
  "The TV is off", unless a turn-on is under way, which it waits for, up to 30
  s. A `KEY_POWER` or `KEY_POWERON` sent first while the TV is off turns it on
  as `remote.turn_on` does, and the keys after it wait for that. OK is
  `KEY_OK`: `KEY_ENTER` and the `ok` and `enter` aliases go out as `KEY_OK`,
  because a QN50LS03A and a QN65LS03B (The Frame 2021 and 2022) ignore
  `KEY_ENTER` and select with `KEY_OK`), **notify** (an
  on-screen pop-up; if your TV accepts messages but never shows them, as some
  2024 and 2025 models do, turn on **Configure > Notification pop-ups**), an
  **Open app** select and a **screen off** button.
- The `search`, `open_settings`, `set_sleep_timer` and `forget_known_apps`
  actions.
- A **picture mode** select.
- A read-only **sound output** sensor (TV speaker, HDMI eARC, optical), with
  the output list as attributes. The TV acknowledges output writes but doesn't
  switch, so it is not a select ([sound output](investigations/tv-sound-output.md)).
- Optional **instant input changes**, off by default (below).
- Optional low-latency **camera casting**, off by default (below).

Source and sound-mode names come from the TV; duplicate input names are
disambiguated by their wire IDs. Options update as the device changes them.

## Setup

An existing OCF credential for the TV is required. Most owners cannot acquire
one yet; LocalThings does not recover it automatically. A SmartThings cloud
access token or TV remote token is not an OCF credential.

1. Turn the TV on and make it reachable from Home Assistant on the LAN.
2. Add LocalThings and enter its address.
3. Import its owner/peer PSK using [the credential import flow](credential-acquisition.md#importing-a-credential).
4. Let setup authenticate the device and read its resources. Never delete its
   SmartThings registration to repair LocalThings; that can reset its networking.

If setup says the TV's SmartThings service is offline, the credential worked but
the TV's own SmartThings client isn't running. That client serves every
`/sec/tv/*` resource, so without it a TV showing a picture answers those reads
with 4.00 (QE43Q60C) or not at all (Smart Monitor M5)
([#1186](https://github.com/mbillow/localthings/issues/1186)). Setup finds this
in `online_status` of `/devicelog/connectioninfo` and, if the TV lists the
command, offers to send `enableThing` to `/calmconnection/command`. Both of those
boards were online 15 s later. It is only sent if you choose it: it also
reconnects the TV to Samsung's cloud, and the TV lists no command to undo it.

Picture-mode labels and writable IDs come from the TV, not a model-specific
list. A temporarily absent list can appear later without re-adding the device.
A CoAP success carrying `controlResponse.result=false` is still a refusal.
This picture select does not opt into confirmation-on-refusal: that hardware
finding concerned sound mode, not picture mode.

## Off, standby and turning on

- A TV that is off shows `off` on its media player and remote (`unavailable`
  when no MAC is known to wake it); its other entities are unavailable.
  Switching it off logs no error.
- In standby the TV wakes for a moment every few minutes and answers with its
  power switch off (measured on a QE85QN95A: 15 to 18 s every 5 minutes).
  That answer reads as off, so those wakes don't bring its other entities
  back with stale values. Any TV whose switch answers off is shown off; Art
  Mode is below, and Ambient Mode has not been measured.
- A `KEY_POWER` or `KEY_POWEROFF` sent first to a TV that is on turns it off
  as `remote.turn_off` does, and the keys after it are not sent. As a key,
  `KEY_POWER` only toggles: a QN50LS03A (The Frame 2021), tapped or held 3 s,
  and a QN65LS03B (The Frame 2022), tapped, stayed on. The QN65LS03B went to
  Art Mode, where it reads on, with "Art Mode" as the media title.
- A lone `KEY_POWER` to a TV that shows off turns it on, as `remote.toggle`
  does, even before two failed polls make it known off. On a QN50LS03A turned
  off 20 s earlier, it used to time out and leave the TV off; at 90 s it
  turned it on.
- After a Wake-on-LAN turn-on, LocalThings cancels a connection attempt still
  waiting on the TV that was off and looks for the TV again. The measured TV
  was on the network 1 to 2 s after the packet.
- For 30 s after a wake or a TV's announcement, a connection attempt gives up
  after 5 s and is tried again, every 2 s at most, until the TV answers; after
  an announcement, five attempts at most. On a QE85QN95A a first attempt made
  while the TV was coming up sometimes got no answer until its 12 s timeout (5
  of 14 turn-ons), while attempts that worked took up to 3.5 s.
- A TV that answers again after being off shows on as soon as its power switch
  reads on; its other settings are read right after, in the next poll. On a
  QE85QN95A that full read took 2 to 3 s. After Home Assistant started with
  the TV off, the first full read takes longer, so volume and the other
  controls follow later (about 45 s after turn-on on a QN55Q65C). A TV whose
  device ID can't be confirmed is read in full before it shows on.
- A TV awake in network standby ignores the magic packet (measured twice on a
  QE85QN95A) but turns on when its power switch is written. A turn-on that
  finds the TV there writes the switch, once per standby wake; if the TV drops
  back to standby first, the packet is sent again.
- A TV turned on with its own remote or an app announces itself over SSDP.
  With Home Assistant's SSDP integration loaded (part of the default
  configuration), that announcement makes LocalThings look at once; without
  it, the next poll finds the TV, within about 30 s.
- Once Home Assistant's SSDP integration has reported the TV (a device it
  already knew counts), a TV that is off is polled less often: every 30 s at
  first, doubling to every 2 minutes. Its next power-on announcement finds it
  at once. A TV that answers but refuses the connection is still polled every
  30 s. Other devices keep the 30 s poll.
- Discovery doesn't read three resources the QE85QN95A lists but doesn't
  answer while on (`/sec/tv/remotecontrol`, `/sec/tv/launchnativeapp`,
  `/autoreconnect/ap`), each of which would cost a read timeout.
- Adding a TV whose power switch answers off (a standby wake) fails with "The
  TV is in standby"; turn it on and try again.

## Instant input changes

A source switch shows at the next poll by default. With the TV's **Instant input
changes** option on (**Settings > Devices & services > LocalThings > the TV >
Configure > Instant input changes**), each connection subscribes to the TV's
input and content info once it has had a successful poll, and the TV pushes a
source switch within about a second (measured on a QE85QN95A at 0.4-1.2 s, a
switch made with the TV's own remote included). Mute and picture mode push
nothing and show at the next poll; polling goes on unchanged. While the two
subscriptions are held, the diagnostic Connection mode sensor reads "Partial
push"; a closed connection deregisters them. Smart Monitors and projectors don't
offer the option: push is measured on a TV only.

It's off by default because the TV keeps one subscriber per resource, and the
newest replaces the older. While the option is on, the SmartThings cloud loses
its own subscription to the two resources, and the SmartThings app stops
showing input changes on the TV (measured: switches made with the TV's remote
never reached the cloud while the option's subscriptions were held). Turning
the option off deregisters them at once, but the cloud subscribes again only
when the TV reconnects to it: turn the TV off and on again.

The cloud can also subscribe again when the TV reconnects to it (after a TV
restart it did), which takes the resources back from LocalThings. A read that
finds the selected input changed without a push makes the next poll subscribe to
both resources again, at most once every 5 minutes. Other changes the TV makes
without a push, such as renaming an input when an HDMI device's own name
appears, don't count.

## Camera casting

`media_player.play_media` with a `media-source://camera/...` id casts a camera
to the TV. How it gets there depends on the TV's **Camera casting** option
(**Settings > Devices & services > LocalThings > the TV > Configure > Camera
casting**):

| | Off (default) | On |
| --- | --- | --- |
| Stream | Home Assistant's own camera HLS | LocalThings runs ffmpeg and serves live MPEG-DASH |
| Delay behind live | about 20 s | about 4.5 s |
| On the TV | the renderer's prompt, accepted with the TV's remote | Gallery opens directly, no prompt |
| Added to Home Assistant | nothing | two HTTP endpoints and an ffmpeg process per camera being cast |

Turn it on if you cast cameras to the TV, a doorbell for instance, and the
delay matters. Nothing else on the TV uses it, and links, files and YouTube
cast the same way either way. Measurements are in
[casting latency](investigations/tv-casting-latency.md).

It needs:

- ffmpeg, which Home Assistant OS and the container image already have;
- a camera with Home Assistant's stream feature (RTSP and the like). An
  MJPEG-only camera is shown as a snapshot either way;
- a Home Assistant URL the TV can reach over plain LAN access
  (**Settings > System > Network**). An `https` URL needs a certificate the TV
  trusts.

It's off by default because of what it adds to Home Assistant. The endpoints
are `/api/localthings/camera_dash/<token>/...` and
`/api/localthings/camera_stream/<camera>`. The TV can't log in, so the DASH
endpoint takes no Home Assistant login: a random 32-character token in the
path is the credential, and it stops working 30 s after the TV stops fetching
from it. The MPEG-TS endpoint, the fallback when the cast asks for the TV's
prompt (`extra: {ask: true}`) or DASH can't start, takes a signed URL like
Home Assistant's own media. Both endpoints answer only while at least one TV has the option on.
Home Assistant can't remove a route once it's added, so after you turn the
option off the endpoints stay registered but refuse every request. Turning it
off also ends any camera this TV is casting.

## Scope and evidence

The fixture is the full 49-resource cached diagnostics snapshot from a
QE50QN90AATXXU on 2026-11-12, with account, network, identity and content values
redacted for publication. Its `device0` list is only the fixture loader's wrapper
for flat per-href resources; the TV does not serve a `/device/0` Collection.
Resources absent from the cache or timed out are not fabricated. The capture's
Game HDR current mode is not advertised as writable, so it is not a new option.

A second fixture is the full 66-resource diagnostics download from a
KQ77SC95AFXKR (2023, Korea) on 2026-12-08, TV on with an HDMI eARC soundbar,
redacted the same way. On that TV the sound-mode list follows the input (a game
mode on a console input), the Ambient Mode button enters Ambient Mode even on
an OLED and `KEY_EXIT` leaves it, and `KEY_CHUP`/`KEY_CHDOWN` change channel on
an HDMI set-top box over CEC (`KEY_PAUSE`/`KEY_PLAY` did nothing on that box).

WSS remote tokens and external-speaker mute routing are not included. With
external audio, the TV can report stale audio state: target the speaker entity
directly rather than infer an external speaker toggle from the TV.
[Local-extension investigation notes](investigations/qn90a-local-controls.md)
record the QN90A hardware findings; [casting latency](investigations/tv-casting-latency.md)
records the renderer and Gallery measurements from a UE50TU7172.

For 6 s after a key, a TV's sub-polls (the hot and warm reads between polls)
hold off, and one under way stops before its next resource, so the keys of a
swipe or a volume burst don't each wait behind a read; the poll every 30 s
still runs. A volume step went from 0.12-0.74 s to 0.12-0.24 s on a QN50LS03A
and from 0.63-1.87 s to 0.51-1.16 s on a QN65LS03B, which itself takes about
0.55 s to answer a key.

TV writes settle for six seconds, as on the soundbar. Native mode writes returning an explicit refusal are accepted as an already-current
no-op only after the coordinator confirms the exact value with a fresh device GET.
