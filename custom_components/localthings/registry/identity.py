"""Read device identity from standard OCF resources (/oic/p, /oic/d, /oic/res)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class DeviceIdentity:
    manufacturer: str
    model: str
    name: str
    serial: str | None
    # /oic/d's `di` and /oic/p's `pi` -- OCF's own device and platform
    # UUIDs. Promoted out of `raw` into named fields because
    # resolve_device_key mints permanent registry keys from them; see its
    # docstring for why `di` leads.
    device_id: str | None = None
    platform_id: str | None = None
    device_types: tuple[str, ...] = ()
    raw: dict[str, dict | list] = field(default_factory=dict)


def is_placeholder_serial(serial: str) -> bool:
    """True for a non-empty serialNum that isn't actually a real identity.

    The ARTIK051_DONGLE_REF firmware family reports the literal string
    'Nothing(SVC)' for every unit -- non-empty, so a plain `if not serial`
    check doesn't catch it, and two such units on the same install silently
    collide, dropping the second one's entities (issue #83).

    Issue #189: the DA_WM_A51_20_COMMON (ARTIK051) laundry family reports a
    flash-unset sentinel instead -- every character the same repeated hex
    digit -- which the 'nothing' check doesn't catch either, aborting the
    second unit's config flow as already configured.

    Lives here rather than duplicated in config_flow.py/coordinator.py: the
    config flow resolves the serial once and persists it for the
    coordinator to seed its registry keys from (issue #236), so two copies
    of this rule could let the two sides disagree and orphan a registry
    entry.
    """
    s = serial.strip()
    if s.lower().startswith("nothing"):
        return True
    upper = s.upper()
    return len(upper) >= 8 and len(set(upper)) == 1 and upper[0] in "0123456789ABCDEF"


OCF_RESOURCE_VERSION_HREF = "/capability/custom.ocfResourceVersion/main/0"


def resolve_firmware(
    identity: DeviceIdentity | None, resources: dict[str, dict] | None = None
) -> str | None:
    """/oic/p's manufacturer firmware version (mnfv), else the build that
    leads a TV's ocfResourceVersion (its /oic/p reports none)."""
    platform = identity.raw.get("/oic/p") if identity else None
    mnfv = platform.get("mnfv") if isinstance(platform, dict) else None
    if isinstance(mnfv, str) and mnfv.strip():
        return mnfv.strip()
    version = ((resources or {}).get(OCF_RESOURCE_VERSION_HREF) or {}).get("ocfResourceVersion")
    if not isinstance(version, str):
        return None
    return version.split(";", 1)[0].strip() or None


def resolve_serial(raw_serial: str | None, host: str) -> str:
    """The device identity to mint registry keys from.

    `raw_serial` is /information/vs/0's x.com.samsung.da.serialNum as the
    device reported it. Boards that report nothing usable fall back to the
    host, which is stable per install and unique across devices on one
    network -- see is_placeholder_serial for the two families that need it.
    """
    return display_serial(raw_serial) or host


def display_serial(raw_serial: str | None) -> str | None:
    """The device-reported serial, or None if it is missing or a placeholder."""
    s = (raw_serial or "").strip()
    return None if not s or is_placeholder_serial(s) else s


def is_usable_device_id(value: str | None) -> bool:
    """True for an OCF `di`/`pi` that actually identifies one unit.

    Rejects OCF's nil UUID, which firmware that never had one assigned
    reports on every unit of the family -- the #189 failure mode on a new
    field, and one `is_placeholder_serial`'s repeated-digit rule misses
    because the dashes make more than one distinct character. Past that the
    same known-junk rules apply: a board flashed with 'Nothing(SVC)' in one
    identity field is not one to trust in another.
    """
    s = (value or "").strip()
    if not s:
        return False
    if not set(s) - {"0", "-"}:
        return False
    return not is_placeholder_serial(s)


def ocf_device_key(identity: DeviceIdentity | None) -> str | None:
    """The OCF-derived half of resolve_device_key's chain, or None when the
    device reported no usable UUID.

    Split out because "no UUID" and "this UUID" are different answers to a
    caller holding an existing key: the coordinator must never demote an
    entry off its UUID just because one poll couldn't read /oic/d.
    Normalized so firmware that changes case between reads doesn't look
    like a different appliance.
    """
    if identity is None:
        return None
    for candidate in (identity.device_id, identity.platform_id):
        if candidate is not None and is_usable_device_id(candidate):
            return candidate.strip().lower()
    return None


def proven_ocf_device_id(identity: DeviceIdentity | None) -> str | None:
    """/oic/d's `di` alone, when the device reported a usable one.

    Deliberately not `ocf_device_key`'s chain: that falls back to /oic/p's
    `pi`, which is platform-scoped and shared by every logical device on one
    board, and then to the serial and the host. Those are fine for minting a
    stable registry key but none of them is the OCF device identity, so
    anything checking *which device answered* needs this narrower answer.
    Normalized the same way, so the two are comparable when they do agree.
    """
    if identity is None:
        return None
    device_id = identity.device_id
    if device_id is None or not is_usable_device_id(device_id):
        return None
    return device_id.strip().lower()


def resolve_device_key(identity: DeviceIdentity | None, raw_serial: str | None, host: str) -> str:
    """The identity to mint this device's permanent registry keys from.

    Tried in order: /oic/d's `di`, /oic/p's `pi`, the serialNum, the host.

    `di` leads because it is what the protocol already uses to address this
    endpoint: if it were wrong or shared, OCF discovery and the DTLS
    association would not work at all. serialNum is a vendor-populated
    string nothing depends on, which is why three firmware families have
    shipped it unusable -- 'Nothing(SVC)' (#83), a flash-unset sentinel
    (#189), and a well-formed serial duplicated across every unit (#381).

    `pi` is only the fallback despite the spec calling it immutable: it is
    *platform*-scoped, so a board hosting several logical OCF devices
    shares one across all of them. `di` is device-scoped, the granularity
    of a config entry. The serial and host stay below both so a board
    answering neither resource lands where it always did.
    """
    return ocf_device_key(identity) or resolve_serial(raw_serial, host)


def resolve_model(model_num: str, identity: DeviceIdentity | None) -> str:
    """The model string to name and register a device under.

    `model_num` is /information/vs/0's modelNum, which many boards report
    as `<model>|<board>` -- only the part before the pipe is recognizable.
    A board reporting no modelNum falls back to /oic/p's mnmo. Shared with
    resolve_serial's motivation: two copies of this split rule could let
    the config flow and the coordinator's post-poll recompute disagree, and
    a device renaming itself after the first poll is the visible symptom.
    """
    if model_num:
        return model_num.split("|", 1)[0]
    return identity.model if identity else ""


def device_display_name(device_type_name: str | None, model: str) -> str:
    """The HA device name for a resolved device type + model. Shared by the
    config flow and the coordinator's post-discovery rebuild, so the name a
    device is first registered under matches what discovery produces later
    -- otherwise every setup would rename the device once the first poll
    landed."""
    device_type = device_type_name.replace("_", " ").title() if device_type_name else "Appliance"
    return f"Samsung {device_type} ({model})" if model else f"Samsung {device_type}"


def _get(transport, path) -> dict:
    try:
        code, body = transport.read(path, timeout=10.0)
        if code == 0x45:
            return body if isinstance(body, dict) else {}
    except Exception:
        pass
    return {}


def _get_links(transport, path) -> list:
    """Like _get, but for /oic/res: a baseline-Interface RETRIEVE on it
    returns an array of Link objects (href/rt/if/di/...), not a single
    Property map."""
    try:
        code, body = transport.read(path, timeout=10.0)
        if code == 0x45:
            return body if isinstance(body, list) else []
    except Exception:
        pass
    return []


def device_types_of(d: dict) -> tuple[str, ...]:
    """/oic/d's `rt` -- the device's own OCF device-type declaration.

    The one standardized "what am I" field in OCF: alongside the generic
    'oic.wk.d' it carries a concrete type like 'oic.d.airconditioner' or a
    SmartThings 'x.com.st.d.*' equivalent. `registry/by_type/resolve()`
    consults this first, via `for_device_by_oic_type`, but only a minority
    of dumps populate it, so the modelNum/description path stays
    load-bearing. Kept whole in diagnostics (see `raw` below) so issue
    reports keep surfacing types the table doesn't know about yet.
    """
    rt = d.get("rt")
    if isinstance(rt, str):
        rt = [rt]
    if not isinstance(rt, (list, tuple)):
        return ()
    return tuple(t for t in rt if isinstance(t, str))


def read_identity(transport, serial: str | None) -> DeviceIdentity:
    p = _get(transport, ["oic", "p"])
    d = _get(transport, ["oic", "d"])
    # /oic/res is OCF's baseline resource-discovery endpoint: a unicast
    # RETRIEVE returns every Resource/Collection href this endpoint hosts,
    # not just /device/0. Relevant for the "Composite Device" model (issue
    # #177: one physical device exposing more than one logical subdevice,
    # each its own Collection). registry.subdevices.enumerate_subdevices
    # reads this to find a board's `/device/<n>` siblings -- that probing
    # used to run right here on every _connect_session/reconnect and moved
    # to that module so it only runs once, at first discovery.
    res = _get_links(transport, ["oic", "res"])
    return DeviceIdentity(
        manufacturer=p.get("mnmn") or "Samsung",
        model=p.get("mnmo") or "",
        name=d.get("n") or "",
        serial=serial,
        device_id=d.get("di") if isinstance(d.get("di"), str) else None,
        platform_id=p.get("pi") if isinstance(p.get("pi"), str) else None,
        device_types=device_types_of(d),
        # Kept whole rather than field-by-field: outside the /device/0 dump
        # diagnostics already captures, and we don't yet know which fields
        # will turn out to identify a device type.
        raw={"/oic/p": p, "/oic/d": d, "/oic/res": res},
    )


def reread_device(transport, known: DeviceIdentity) -> DeviceIdentity:
    """`known` with a fresh /oic/d, the one read that proves which device
    answers; the rest is kept as it was."""
    d = _get(transport, ["oic", "d"])
    return replace(
        known,
        name=d.get("n") or known.name,
        device_id=d.get("di") if isinstance(d.get("di"), str) else None,
        device_types=device_types_of(d) or known.device_types,
        raw={**known.raw, "/oic/d": d},
    )


def reread_platform(transport, known: DeviceIdentity) -> DeviceIdentity:
    """`known` with a fresh /oic/p, or `known` itself when it doesn't answer."""
    p = _get(transport, ["oic", "p"])
    if not p:
        return known
    return replace(
        known,
        manufacturer=p.get("mnmn") or known.manufacturer,
        model=p.get("mnmo") or known.model,
        platform_id=p.get("pi") if isinstance(p.get("pi"), str) else known.platform_id,
        raw={**known.raw, "/oic/p": p},
    )


def reread_links(transport, known: DeviceIdentity) -> DeviceIdentity:
    """`known` with a fresh /oic/res, or `known` itself when it doesn't answer."""
    links = _get_links(transport, ["oic", "res"])
    return replace(known, raw={**known.raw, "/oic/res": links}) if links else known


WIRELESS_INFO_HREF = "/wirelessinfo/vs/0"


def resolve_mac(resources: dict[str, dict]) -> str | None:
    """The appliance's own WiFi MAC, in Home Assistant's connection form.

    /wirelessinfo/vs/0 is otherwise ignored as an entity source
    (registry/capabilities/ignored.py), but its macaddressWiFi is the only
    field of an appliance's own state that a DHCP sighting can be matched
    against: Home Assistant hands discovery an (ip, hostname, mac) triple,
    and neither of the other two identifies a unit -- three of issue #469's
    air conditioners share one hostname. AV boards report theirs in their
    deviceinfo resources instead; a TV's wired MAC comes first only when the
    TV says it's on Ethernet (_tv_is_wired), as the unused interface's MAC
    never shows up in DHCP.

    Roughly half the dumps in tests/fixtures carry the resource at all, so
    None is an ordinary answer here, not a fault.
    """
    tv_macs = ("x.com.samsung.tv.wifimac", "x.com.samsung.tv.ethmac")
    if _tv_is_wired(resources):
        tv_macs = tv_macs[::-1]
    for href, key in (
        (WIRELESS_INFO_HREF, "macaddressWiFi"),
        *(("/sec/tv/deviceinfo", key) for key in tv_macs),
        ("/sec/networkaudio/deviceinfo", "x.com.samsung.networkaudio.wifimac"),
    ):
        if (found := normalized_mac((resources.get(href) or {}).get(key))) is not None:
            return found
    return None


def _tv_is_wired(resources: dict[str, dict]) -> bool:
    """Whether a TV reports Ethernet as its uplink. Not every wired TV names
    it in /WiFiConfResURI (#1202), so /sec/tv/networkinfo is asked too."""
    network = str((resources.get("/WiFiConfResURI") or {}).get("tnn") or "").lower()
    link = str((resources.get("/sec/tv/networkinfo") or {}).get("connectionType") or "").lower()
    return network == "ethernet" or link.startswith("eth")


def normalized_mac(raw) -> str | None:
    """One candidate MAC in HA's colon form, or None if unusable."""
    if not isinstance(raw, str):
        return None
    digits = raw.strip().lower().replace(":", "").replace("-", "").replace(".", "")
    if len(digits) != 12 or set(digits) - set("0123456789abcdef"):
        return None
    # An unflashed radio reports all zeros; every unit of such a family would
    # otherwise bind to one another's address -- the #189 failure mode again.
    if set(digits) == {"0"}:
        return None
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2))
