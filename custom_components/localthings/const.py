DOMAIN = "localthings"

PLATFORMS = [
    "sensor",
    "binary_sensor",
    "light",
    "switch",
    "number",
    "select",
    "button",
    "time",
    "climate",
    "fan",
    "water_heater",
    "vacuum",
    "media_player",
    "remote",
    "notify",
]

CONF_HOST = "host"
CONF_PORT = "port"

# Which transport this entry's appliance speaks (issue #168). Absent on
# every entry created before a second one existed, which is why the DTLS
# value is also the default everywhere it is read.
CONF_TRANSPORT = "transport"
TRANSPORT_DTLS = "dtls"
TRANSPORT_LEGACY_HTTP = "legacy_http"
# How a CoAP device is read, decided once at setup (config_flow._read_device).
# Absent: GET its /device/0 Collection. READ_MODE_PER_HREF: it has none, so
# each href /oic/res advertises is read on its own (registry/flat.py).
CONF_READ_MODE = "read_mode"
READ_MODE_PER_HREF = "per_href"
# READ_MODE_MFL_PER_HREF: the board's /device/0 can't arrive under a
# max_fragment_length, so it's read per href like a flat board. Unlike a flat
# board, /oic/res isn't its complete list, so the hrefs come from several
# sources (registry/mfl.py).
READ_MODE_MFL_PER_HREF = "mfl_per_href"

# The DTLS engine a certificate entry's handshake runs on (#504). Absent: the
# pyOpenSSL `CertificateAuth`. DTLS_ENGINE_MFL: `FragmentingCertificateAuth`
# offering max_fragment_length, for boards whose own handshake flight won't
# fit one frame and that leave Wi-Fi when they have to send it.
CONF_DTLS_ENGINE = "dtls_engine"
DTLS_ENGINE_MFL = "mfl1024"
MFL_FRAGMENT_LENGTH = 1024
# The setup and reconfigure checkbox that forces DTLS_ENGINE_MFL.
CONF_USE_MFL = "use_max_fragment_length"
# The hrefs a READ_MODE_MFL_PER_HREF board answered at setup, one source of
# its href list among several (registry/mfl.py).
CONF_MFL_HREFS = "mfl_hrefs"

# Set at setup only when a PSK appliance answered from an ephemeral source port
# after the fixed one (transport.local_source_port) timed out, as the Family
# Hub does (#679). Such an entry skips the fixed port; nothing is guessed at
# runtime, so an appliance that is merely off never latches it.
CONF_EPHEMERAL_SOURCE_PORT = "ephemeral_source_port"

# The legacy 8888 bridge needs one credential the CoAP path does not: a
# device token, which only the appliance can issue (see
# legacy_http_token.py). Stored on the entry beside the leaf.
CONF_DEVICE_TOKEN = "device_token"

# The `description` that appliance reports for itself, e.g. 'TP6X_WASHER',
# which its course table and model settings are still keyed by; diagnostics
# show it so a dump says which family it came from.
CONF_LEGACY_FAMILY = "legacy_family"

CONF_CA_CERT_PEM = "ca_cert_pem"
CONF_CA_KEY_PEM = "ca_key_pem"
CONF_LEAF_CERT_PEM = "leaf_cert_pem"
CONF_LEAF_KEY_PEM = "leaf_key_pem"

# How a session authenticates, and -- for PSK -- what role the credential
# plays (issue #435). These are two axes, not one: the carrier is what the
# DTLS handshake uses, while the profile is what the key *is* on the
# appliance. Both PSK profiles are modelled from the start because their
# import contracts differ: an OwnerPSK identity can be suggested from
# plaintext `devowneruuid` where the firmware serves it, while a pairwise
# peer's identity is not in DOXM at all and can only arrive with its key.
#
# Absent means the legacy client-certificate path -- the only thing any
# entry written before this existed can be -- so no migration is needed.
# An unknown or incomplete combination is rejected rather than guessed.
CONF_AUTH_CARRIER = "auth_carrier"
AUTH_CERTIFICATE = "certificate"
AUTH_PSK = "psk"

CONF_PSK_PROFILE = "psk_profile"
PSK_PROFILE_OWNER = "owner"
PSK_PROFILE_PEER = "peer"

# The PSK client identity (a 16-byte OCF UUID: the owner's for an OwnerPSK,
# the peer's for a pairwise credential) and its key as lowercase hex.
# Shared by both profiles deliberately -- the storage shape is identical
# and only the provenance differs, so a second profile costs no migration.
CONF_PSK_IDENTITY = "psk_identity"
CONF_PSK_KEY = "psk_key"

# Device identity, resolved once by the config flow's probe and persisted
# on the entry (issue #236) -- what the coordinator mints registry keys
# from at __init__ time, before any poll has happened. Without them,
# anything registering before the first poll (e.g. the connection-mode
# sensor) got keyed on the IP address permanently.
#
# CONF_SERIAL is the resolved serial (registry.identity.resolve_serial's
# output, the host itself for a placeholder-serial board -- issues
# #83/#189), so it matches what _run_discovery computes on the first poll.
CONF_SERIAL = "serial"
# What this entry's devices and entities are keyed on -- normally the OCF
# device UUID (issue #381). CONF_SERIAL stays alongside it as the pre-v4
# key to re-key from, and as what corroborates a later change of UUID.
# Absent until the first live poll, since only the device can report it.
CONF_DEVICE_KEY = "device_key"
# The OCF device UUID this appliance actually proved over an authenticated
# session -- /oic/d's `di` and nothing else. Deliberately separate from
# CONF_DEVICE_KEY: that is a registry key resolved through a fallback chain
# (`di` -> /oic/p's `pi` -> serialNum -> host), so it is not proof of the OCF
# identity and can hold a platform UUID, a serial, or an address. Absent
# until a live authenticated read reports a usable `di`, and never used to
# key devices or entities.
CONF_OCF_DEVICE_ID = "ocf_device_id"
# The appliance's own WiFi MAC (registry.identity.resolve_mac), stored so a
# DHCP sighting can be matched back to this entry and its host followed when
# the lease moves (issue #469). Absent on boards that don't report
# /wirelessinfo/vs/0, and on entries whose last poll predates this key.
CONF_MAC = "mac"
# [host, address]: `address` answered nothing while the appliance answered at
# `host`, so it is another interface of the same appliance (issue #994). A
# sighting there in standby, when neither answers, is refused too (#1247).
CONF_SECOND_INTERFACE = "second_interface"
# The MAC this host's ARP table gave for CONF_HOST while a TV answered there. A
# dual-Wi-Fi TV reports only its other radio's, which doesn't wake it (#1248).
CONF_HOST_MAC = "host_mac"
CONF_MODEL = "model"
CONF_MANUFACTURER = "manufacturer"
CONF_DEVICE_TYPE = "device_type"

# entry.data key: modes this device reported itself in but never advertised
# in the same resource's supportedModes (issue #327). Stored on the entry
# rather than kept in memory so a mode the device only names while it is
# active survives a restart -- see learned.py. Shape:
# {actual_href: [code, ...]}.
CONF_LEARNED_MODES = "learned_modes"

# Options-flow key: whether learned modes are remembered and offered.
# Defaults to on; turning it off stops both halves at once (nothing new is
# learned, nothing already learned is offered) without discarding what was
# already remembered -- the options flow's reset step does that.
CONF_LEARN_MODES = "learn_device_modes"
DEFAULT_LEARN_MODES = True

# entry.data key: cloud "Download" programs discovered on a laundry device
# (issue #342). Same rationale as CONF_LEARNED_MODES -- a program's full
# replay payload is only ever visible while the device happens to be sitting
# on it, so it has to survive a restart -- but a richer shape, because a
# cloud program also needs a user-supplied name and the device's own
# Download course code. See cloudcourse.py, which owns the shape. Shape:
# {"download_course": "87"|null, "slots": {slot: {"blob": ..., "name": ...}}}
CONF_CLOUD_COURSES = "cloud_courses"

# entry.data key: apps a TV has been seen running, so they can be launched
# by name after a restart -- OCF lists no installed apps (see tvapps.py).
# Shape: {app_id: name}.
CONF_KNOWN_APPS = "known_apps"

# Options-flow key: whether downloaded programs are offered as selectable
# cycles and nagged about via the "not set up yet" Repair (issue #364).
# Defaults to on. Unlike CONF_LEARN_MODES this does not also stop passive
# observation -- a device that merely *advertises* download slots without
# the owner ever meaning to use them (SmartThings appears to seed one from
# the cloud automatically, per #364's reporters) is exactly the case this
# exists for, and turning it off is the fix. Guided/manual setup stay
# reachable and still record what they see either way: they are a deliberate
# per-session action, not the passive background behavior this silences, and
# leaving them working means flipping the option back on immediately surfaces
# anything set up in the meantime instead of asking the user to redo it. See
# coordinator.cloud_courses_enabled for exactly what it gates.
CONF_CLOUD_COURSES_ENABLED = "cloud_courses_enabled"
DEFAULT_CLOUD_COURSES_ENABLED = True

# Options-flow key (TVs): cast cameras through LocalThings' own ffmpeg
# pipeline (camera_dash.py, camera_stream.py), which serves the TV from two
# HTTP views. Off by default: it runs ffmpeg and opens a token-authenticated
# endpoint, and without it a camera still casts through Home Assistant's own
# stream, only with more delay (docs/samsung-tv.md#camera-casting).
CONF_CAMERA_CASTING = "camera_casting"
DEFAULT_CAMERA_CASTING = False

# Options-flow key (TVs): send notifications to the renderer as a plain pop-up
# (tv_caps.popup_body). Some 2024-2025 TVs accept the notification service's
# messages and drop them (#1140). Nothing a TV reports says which it does, so
# the owner chooses.
CONF_SIMPLE_POPUPS = "simple_popups"
DEFAULT_SIMPLE_POPUPS = False

# Options-flow key (families with pushed_hrefs, the TV): hold OBSERVE
# relations on those hrefs, so a source switch shows within a second. Off by
# default: the TV keeps one observer per resource, so while the relations are
# held the SmartThings cloud gets no input or content changes from it.
CONF_PUSH_INPUT_CHANGES = "push_input_changes"
DEFAULT_PUSH_INPUT_CHANGES = False

# Families turned on by Wake-on-LAN. The Premiere wakes from its wired MAC
# with Power On with Mobile on (#1054).
WAKE_FAMILIES = frozenset({"tv", "projector", "monitor"})

# Options-flow key (WAKE_FAMILIES): the one MAC the magic packet goes to,
# instead of every MAC LocalThings knows. Absent means automatic.
CONF_WAKE_MAC = "wake_mac"

# The subdevices the user switched off in the options flow, as {key: name};
# the name labels one whose device is gone. A slot can pass the liveness
# gate without being hardware (#670, #681), and only the owner can tell;
# absent means every discovered subdevice is kept.
CONF_DISABLED_SUBDEVICES = "disabled_subdevices"

# Options-flow key (refrigerators): decode the freezer door as fridge XOR
# freezer (freezerdoor.py, #1322). Absent means nobody has answered, so the
# built-in default applies and the repair may ask; False also keeps it quiet.
CONF_FREEZER_DOOR_XOR = "freezer_door_xor"
FREEZER_DOOR_ISSUE = "freezer_door_encoded"

# Options-flow key (families with calibrates_power, the refrigerator): measure
# whether the power reads too high and, once the user agreed, divide it by the
# measured factor (powerscale.py, #1156). Off also keeps the repair quiet.
CONF_POWER_CORRECTION = "power_correction"
DEFAULT_POWER_CORRECTION = True
POWER_ISSUE = "power_too_high"

# Raised while an appliance keeps refusing the handshake (refusals.py, #1358).
STUCK_ISSUE = "likely_stuck"

# Options-flow key (entry.options, not entry.data): lets a user override
# the device-wide remote-control-off write block for a specific device
# (issue #54). Some devices accept certain writes even while reporting
# remote control off (e.g. a washer's default detergent dosing), so the
# blanket-block assumption doesn't hold everywhere. Defaults to False
# (block stays on).
CONF_BYPASS_REMOTE_CONTROL = "bypass_remote_control_lock"

# Options-flow key: the ceiling, in minutes, on finish_time's deadband,
# which otherwise scales with the time left (sensor.py's _apply_hysteresis,
# #772). Devices revise their estimate by a minute or two through a cycle
# (#239). 0 disables the gate.
CONF_FINISH_TIME_HYSTERESIS_MINUTES = "finish_time_hysteresis_minutes"
DEFAULT_FINISH_TIME_HYSTERESIS_MINUTES = 3

# The DTLS/CoAP local API binds somewhere in this ephemeral range,
# depending on firmware (newer builds answer on 49154/49155, older ones as
# low as 49153) -- swept for a live UDP port before the expensive DTLS
# handshake.
PROBE_PORT_RANGE = list(range(49152, 49161))

# Ports we've historically seen complete a DTLS handshake; tried first when
# more than one port in the range looks live.
PREFERRED_PROBE_PORTS = [49154, 49155]

# Per-port timeout for the cheap UDP liveness sweep. Closed ports return an
# ICMP port-unreachable almost immediately; a live-but-silent port is only
# detected by this timeout elapsing, so keep it short. Only reached as the
# fallback for when the ClientHello probe below confirms nothing.
LIVENESS_PROBE_TIMEOUT_S = 1.5

# Per-port budget for the DTLS ClientHello probe (smartthings-local >=
# 0.1.2), the primary port-detection gate. A real server answers with a
# HelloVerifyRequest in ~1 RTT; the budget only bounds how long a silent
# port takes to give up. 3s covers two retransmits on a slow LAN.
CLIENTHELLO_PROBE_TIMEOUT_S = 3.0
CLIENTHELLO_PROBE_RETRIES = 2

# Deadline for the blockwise /device/0 GET during the config-flow probe.
# The slowest device observed returns a full dump in ~8s.
PROBE_GET_TIMEOUT_S = 10.0

# Plaintext CoAP ports to ask, in order, for the device's own secure-port
# advertisement. 5683 is IoTivity classic's multicast plaintext socket, bound
# to INADDR_ANY, so a unicast datagram lands on it on every board in this
# family (issue #482). The device's unicast socket is kernel-assigned and
# moves, so the advertisement is the only thing that names it -- and the only
# thing that reaches a port outside PROBE_PORT_RANGE. 49153 is asked only
# when 5683 advertised nothing, as one extra datagram for a board that does
# not answer the standard port -- asking both at once corrupts the device's
# per-peer transfer state (see _discover_advertised_ports).
PLAINTEXT_DISCOVERY_PORTS = [5683, 49153]

# Budget for the advertisement lookup, and for the two identity reads behind
# it. Retries are load-bearing and the budget barely is: at retries=1 a lost
# datagram cost one run in five on the dishwasher, while retries=2 answered
# 5/5 at every budget from 1.5s to 3.0s. A hit lands in ~0.1-0.6s; the budget
# only bounds how long a silent host takes to give up.
PLAINTEXT_DISCOVERY_TIMEOUT_S = 2.5
PLAINTEXT_READ_TIMEOUT_S = 1.5
PLAINTEXT_DISCOVERY_RETRIES = 2

# The gate in front of a port search (port_search.py, #977). After a power
# cycle the network answers before the OCF stack runs; IoTivity binds UDP 5683
# when the stack starts (HW-Q990B, HW-Q800C), so a reconnect search waits for
# that, or SEARCH_BOOT_FALLBACK_S on a board that never binds it. The HW-Q990B
# refuses TCP on 5683 with a RST while on, which is what setup checks for.
SEARCH_STACK_PORT = 5683
SEARCH_BOOT_FALLBACK_S = 300.0
SEARCH_GATE_ATTEMPTS = 2
# A failed search waits 300 s, doubling per further failure; after 5 in a row
# the entry isn't searched again until it is set up anew or Home Assistant
# restarts.
SEARCH_RETRY_INTERVAL_S = 300.0
SEARCH_MAX_FAILURES = 5

# The search: GET /oic/res to each port, keeping only a reply that echoes our
# token. 49152-49160 go first and slowly, because a refrigerator that answered
# there every time asked slowly mostly went quiet at 200-400/s (#977). The
# kernel's ephemeral range follows at 400/s, which found the HW-Q990B's,
# HW-Q800C's and HW-Q930D's plaintext socket in one pass; if that finds
# nothing, once more at 150/s, which found the Family Hub's (#1336).
SEARCH_USUAL_PORTS = PROBE_PORT_RANGE
SEARCH_USUAL_RATE = 10.0
SEARCH_USUAL_PASSES = 3
SEARCH_RANGE = range(32768, 61000)
SEARCH_RATES = (400.0, 150.0)
SEARCH_REPLY_GRACE_S = 2.0

# Options key: how a reconnect searches for a moved port. "slow" skips the
# 400/s pass, for an appliance that misses requests at that speed; "off"
# sends nothing, for a network that flags the search as a port scan. Setup
# always searches automatically, since there is no entry yet.
CONF_PORT_SEARCH = "port_search"
PORT_SEARCH_AUTO = "auto"
PORT_SEARCH_SLOW = "slow"
PORT_SEARCH_OFF = "off"
DEFAULT_PORT_SEARCH = PORT_SEARCH_AUTO

# IoTivity classic's multicast secure socket, bound to INADDR_ANY, so a
# ClientHello to it draws a first flight on any board in this family (issue
# #482). It does serve a full session -- measured byte-identical to the
# unicast port on two boards, 2026-09-21 -- but the advertised unicast port
# is still the device's own answer about itself and stays canonical; 5684
# is dialled last as a fallback rescue for a board whose unicast port falls
# outside PROBE_PORT_RANGE.
MULTICAST_SECURE_PORT = 5684

# The legacy HTTPS bridge (issue #168). A board that serves it has no CoAP
# server at all, so one TCP connect discriminates the two lineages.
LEGACY_HTTP_PORT = 8888
LEGACY_HTTP_PROBE_TIMEOUT_S = 2.0

# Base for the local (client-side) DTLS source port, distinct from the
# destination probe ports above -- see coordinator._local_source_port for
# why a fixed per-device source port matters. Above Linux's default
# ip_local_port_range (32768-60999): the previous 49700 sat inside it, so
# an unrelated process could hold the port and the bind failed EADDRINUSE
# on a host-networked install (issue #486). Requires smartthings-local >= 0.1.1.
DTLS_LOCAL_PORT_BASE = 61000

SUMMARY_INTERVAL_S = 30.0

DEVICE_SUPPORT_ISSUE_URL = (
    "https://github.com/mbillow/localthings/issues/new?template=device-support.yml"
)

# Where setup points anyone who needs a pre-shared key: what owners have tried
# so far, its risks, and how to check a key before importing it.
CREDENTIAL_GUIDE_URL = (
    "https://github.com/mbillow/localthings/blob/main/docs/credential-acquisition.md"
)
ISSUES_URL = "https://github.com/mbillow/localthings/issues"
TROUBLESHOOTING_URL = "https://github.com/mbillow/localthings/blob/main/docs/troubleshooting.md"
SMARTTHINGS_ADVANCED_URL = "https://my.smartthings.com/advanced"

# Service names (services.py), shared with config_flow.py so the
# options-flow debug panel calls the exact same service a user could call
# from an automation (issue #300) -- one code path performs a raw write.
SERVICE_WRITE_RESOURCE = "write_resource"
SERVICE_READ_RESOURCE = "read_resource"
SERVICE_OBSERVE_RESOURCE = "observe_resource"
SERVICE_START_COOKING = "start_cooking"
SERVICE_FORGET_KNOWN_APPS = "forget_known_apps"
SERVICE_SEARCH = "search"
SERVICE_OPEN_SETTINGS = "open_settings"
SERVICE_SET_SLEEP_TIMER = "set_sleep_timer"

# How long after a cycle reports Finish a running stage is taken for the old
# cycle reported again, not a new one (#1160).
FINISH_SETTLE_S = 60.0
