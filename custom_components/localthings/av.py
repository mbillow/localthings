"""TV commands, notifications and Wake-on-LAN orchestration."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING

from homeassistant.core import CALLBACK_TYPE, Event, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    EVENT_DEVICE_REGISTRY_UPDATED,
    EventDeviceRegistryUpdatedData,
)

from . import wol
from .const import (
    CONF_DEVICE_TYPE,
    CONF_HOST,
    CONF_HOST_MAC,
    CONF_MAC,
    CONF_WAKE_MAC,
    DOMAIN,
    WAKE_FAMILIES,
)
from .devices import find_entry_device
from .registration import EntityId, bound_id
from .registry.capabilities import tv as tv_caps
from .registry.capabilities.av import (
    AUDIO_NOTIFICATION_FIELD,
    AUDIO_NOTIFICATION_PATH,
    AUDIO_NOTIFICATION_TYPE,
    HREF_AUDIO_NOTIFICATION,
)
from .registry.discovery import BoundEntity
from .registry.identity import normalized_mac
from .turn_on import TvTurnOn

if TYPE_CHECKING:
    from .coordinator import LocalThingsCoordinator
    from .transport import Transport

# What in a cast URL lets the TV in without logging in: Home Assistant's
# signature, or a camera_dash session token (only its start is kept).
_URL_CREDENTIALS = re.compile(r"(authSig=)[^&#]+|(/camera_dash/[A-Za-z0-9_-]{6})[A-Za-z0-9_-]+")
# Latest-value-wins media commands whose queued writes coalesce behind
# command_lock so bursts only send the final value (#931).
_COALESCED_KINDS = frozenset({"volume", "sound_mode"})
# A wired projector's stored MAC was its Wi-Fi one (#1054), so the packet also
# goes to every interface the board reports.
_BOARD_MAC_FIELDS = ("x.com.samsung.tv.ethmac", "x.com.samsung.tv.wifimac")


def _without_credentials(url: str) -> str:
    """`url` for the log, without what would let someone else fetch it."""
    return _URL_CREDENTIALS.sub(lambda m: (m.group(1) or m.group(2)) + "…", url)


class AVControl:
    """Device-specific behavior using the coordinator's transport and cache."""

    _NOTIFY_REGISTER_SETTLE_S = 3.0
    _WAKE_WINDOW_S = 120.0
    # A turn-on asked again this long after the last packet sends another: a TV
    # still shutting down ignores the packet, then goes to standby.
    _WAKE_AGAIN_S = 5.0
    # Least time between look-ups after a wake; paces only look-ups that fail at once.
    _WAKE_REFRESH_S = 2.0
    # The switch write in network standby; the TV answers it in under 0.5 s.
    _STANDBY_WRITE_TIMEOUT_S = 3.0
    # A failure bound for a key waiting on a turn-on; the TV answered in 4-18 s.
    _KEY_WAKE_WAIT_S = 30.0

    def __init__(self, coordinator: LocalThingsCoordinator) -> None:
        self._coordinator = coordinator
        self.hass = coordinator.hass
        self._log = coordinator._log
        # The session the notification service was registered over: a TV that
        # rebooted has dropped the registration and answers every later notify
        # with 0x44, showing nothing (#1246), so a replaced session registers
        # again first. Holding the object also keeps its id from being reused.
        self._notify_session: Transport | None = None
        self._notify_lock = asyncio.Lock()
        self._notify_seq = 0
        self._wake_lock = asyncio.Lock()
        # Orders a device's media commands, from its media player and its
        # remote alike, so a skip can't land mid-seek and each optimistic
        # body is worked out against the state the previous command left.
        self.command_lock = asyncio.Lock()
        self._latest_command: dict[tuple[EntityId, str], object] = {}
        self._wake_task: asyncio.Task | None = None
        # The MACs _wake_task resends to.
        self._woken_macs: list[str] = []
        # When the last requested packet went out; _wake_task looks for
        # _WAKE_WINDOW_S from then.
        self._woken_at = 0.0
        self.coming_on = TvTurnOn(coordinator)
        self._closed = False
        # The device registry's MAC, looked up once per registry change:
        # _wake_mac runs several times on every state write.
        self._registry_mac: tuple[str | None] | None = None
        self._unsub_registry: CALLBACK_TYPE | None = None
        # Read when a session opened, until a poll on it gets through.
        self._host_mac: str | None = None

    def close(self) -> None:
        self._closed = True
        if self._unsub_registry is not None:
            self._unsub_registry()
            self._unsub_registry = None
        if self._wake_task is not None:
            self._wake_task.cancel()
            self._wake_task = None

    def wake_running(self) -> bool:
        """A Wake-on-LAN follow-up is looking for the display."""
        return self._wake_task is not None and not self._wake_task.done()

    def _wakes_by_packet(self) -> bool:
        # The stored family too: an offline load knows no live one yet.
        return (
            self._coordinator.device_type_name
            or self._coordinator._entry.data.get(CONF_DEVICE_TYPE)
        ) in WAKE_FAMILIES

    def look_up_host_mac(self) -> None:
        """Read the MAC behind the host a session just opened to. Blocking."""
        self._host_mac = wol.neighbor_mac(self._coordinator._entry.data[CONF_HOST])

    @callback
    def store_host_mac(self) -> None:
        """Store what look_up_host_mac read, once a poll proved the device."""
        # Kept while the family is unknown, as in a new entry's first poll.
        if self._host_mac is None or not self._wakes_by_packet():
            return
        mac, self._host_mac = self._host_mac, None
        entry = self._coordinator._entry
        if entry.data.get(CONF_HOST_MAC) == mac:
            return
        self.hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HOST_MAC: mac})

    def _wake_mac(self) -> str | None:
        """The MAC to wake, or None if the device doesn't support turn-on.

        The one the user set, the entry's own, the device registry's (a MAC
        another source put on this device -- the entry only stores one a poll
        reported), else the one behind the entry's host.
        """
        if not self._wakes_by_packet():
            return None
        if mac := self._coordinator._entry.options.get(CONF_WAKE_MAC):
            return mac
        if mac := self._coordinator._entry.data.get(CONF_MAC):
            return mac
        if self._registry_mac is None:
            if self._unsub_registry is None and not self._closed:
                self._unsub_registry = self.hass.bus.async_listen(
                    EVENT_DEVICE_REGISTRY_UPDATED, self._on_registry_updated
                )
            self._registry_mac = (self._lookup_registry_mac(),)
        return self._registry_mac[0] or self._coordinator._entry.data.get(CONF_HOST_MAC)

    def _wake_macs(self) -> list[str]:
        """Only the MAC the user set, or else _wake_mac, the board's own
        Ethernet and Wi-Fi MACs, and the one behind its host (#1248).

        A restart with the TV off leaves no live deviceinfo, so the discovery
        snapshot's stands in: the stored MAC alone can be the unused Wi-Fi one
        of a wired TV (#1202).
        """
        if (mac := self._wake_mac()) is None:
            return []
        entry = self._coordinator._entry
        if entry.options.get(CONF_WAKE_MAC):
            return [mac]
        href = tv_caps.HREF_DEVICE_INFO
        info = (
            self._coordinator.resource(href)
            or self._coordinator.discovery_resources.get(href)
            or {}
        )
        board = (normalized_mac(info.get(field)) for field in _BOARD_MAC_FIELDS)
        host_mac = entry.data.get(CONF_HOST_MAC)
        return list(dict.fromkeys([normalized_mac(mac) or mac, *filter(None, [*board, host_mac])]))

    def _lookup_registry_mac(self) -> str | None:
        device = find_entry_device(
            self.hass, self._coordinator._entry.entry_id, {(DOMAIN, self._coordinator.device_key)}
        )
        if device is None:
            return None
        return next(
            (value for kind, value in device.connections if kind == CONNECTION_NETWORK_MAC),
            None,
        )

    @callback
    def _on_registry_updated(self, _event: Event[EventDeviceRegistryUpdatedData]) -> None:
        self._registry_mac = None

    def wakeable(self) -> bool:
        """True for a supported display with a MAC to wake (async_power_on)."""
        return self._wake_mac() is not None

    def _answering(self) -> bool:
        """True while the last poll got through on a live session."""
        return (
            self._coordinator._session is not None
            and self._coordinator._failed_cycles == 0
            and self._coordinator._consecutive_poll_timeouts == 0
        )

    def unreachable(self) -> bool:
        """An AV board that stopped answering: switched off or gone, so its
        last state isn't carried on as an appliance's is."""
        return self._coordinator._av_flat and self._coordinator._failed_cycles > 0

    def reads_as_off(self) -> bool:
        """Keep a wakeable, unreachable display callable by reporting it as off.

        Only failed cycles or handshakes qualify; a reconnect gap does not.
        Ping cannot tell power state because network standby may still answer.
        """
        if self._wake_mac() is None:
            return False
        return self._coordinator._failed_cycles > 0 or (
            self._coordinator._session is None and self._coordinator._handshake_failed
        )

    async def async_known_off(self) -> bool:
        """Whether a TV is off (coordinator.is_known_off), after a poll in
        flight, which may find it off, is done. False for other families."""
        coordinator = self._coordinator
        if not coordinator.is_tv():
            return False
        if not coordinator.is_known_off():
            await coordinator.async_wait_for_poll()
        return coordinator.is_known_off()

    async def async_check_keys(self) -> None:
        """Raise tv_off for keys to a TV that is off, at once unless a turn-on
        or an announced look is in flight; the keys then wait for it."""
        if not await self.async_known_off():
            return
        pending = {
            task
            for task in (self._wake_task, self._coordinator._announce_task)
            if task is not None and not task.done()
        }
        if pending:
            await asyncio.wait(pending, timeout=self._KEY_WAKE_WAIT_S)
        if self._coordinator.is_known_off():
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="tv_off")

    async def async_media_command(
        self,
        bound_entity: BoundEntity,
        kind: str,
        value=None,
        *,
        optimistic: Callable[[], dict] | None = None,
    ) -> None:
        """One media player (kind, value) command. What replaces the picture
        on a TV releases a camera it was casting (playback.py). The confirming
        refresh runs after the lock, so the next command needn't wait for it."""
        coalesce_key = (bound_id(bound_entity), kind) if kind in _COALESCED_KINDS else None
        token = object()
        if coalesce_key is not None:
            self._latest_command[coalesce_key] = token
            # These come in bursts, like a TV's keys (remote.py).
            self._coordinator.note_key()
        replaces = kind == "source" or (kind, value) in (("power", False), ("playback", "stop"))
        coordinator = self._coordinator
        try:
            async with (
                coordinator.playback.async_change() if replaces else nullcontext(),
                self.command_lock,
            ):
                if coalesce_key is not None and self._latest_command.get(coalesce_key) is not token:
                    return
                sent = await coordinator.async_send_command(
                    bound_entity,
                    (kind, value),
                    optimistic_body=optimistic() if optimistic is not None else None,
                    refresh=False,
                )
        finally:
            if coalesce_key is not None and self._latest_command.get(coalesce_key) is token:
                del self._latest_command[coalesce_key]
        if sent:
            await coordinator.async_request_refresh()

    async def async_turn_on(self, bound_entity: BoundEntity) -> None:
        """Turn on through the media player's descriptor: Wake-on-LAN for a
        TV (MediaPlayerDesc.wake_on_lan), refused when there's no MAC."""
        if not getattr(bound_entity.desc, "wake_on_lan", False):
            await self.async_media_command(bound_entity, "power", True)
        elif self.wakeable():
            await self.async_power_on(bound_entity)
        else:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="media_option_not_supported"
            )

    async def async_turn_off(self, bound_entity: BoundEntity) -> None:
        if not self.reads_as_off():  # else: already off, nothing to reach
            await self.async_media_command(bound_entity, "power", False)

    def _require_href(self, href: str, translation_key: str) -> None:
        """Refuse a command for a resource this device doesn't have."""
        if not self._coordinator.has_href(href):
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key=translation_key,
            )

    async def async_search(self, site: str, query: str) -> None:
        """Search on the TV (tv_caps.search_body): YouTube opens on the results."""
        self._require_href(tv_caps.HREF_SEARCH, "search_unsupported")
        async with self._coordinator.playback.async_change():
            await self._coordinator._async_put(
                ["sec", "tv", "searchonweb"],
                tv_caps.search_body(site, query),
                tv_caps.HREF_SEARCH,
            )

    def can_show_popup(self) -> bool:
        """True when notifications can go out as plain pop-ups (tv_caps.popup_body)."""
        return self._coordinator.has_href(tv_caps.HREF_NATIVE_APP) and self._coordinator.has_href(
            tv_caps.HREF_RENDERER
        )

    async def async_notify(self, title: str | None, message: str) -> None:
        """Show a notification pop-up on the TV (tv_caps.notify_body)."""
        self._require_href(tv_caps.HREF_NATIVE_APP, "notify_unsupported")
        if not message.strip():
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="notify_message_empty",
            )
        if self._coordinator.simple_popups_enabled and self.can_show_popup():
            await self.async_cast(tv_caps.popup_body(title, message))
            return
        async with self._notify_lock:  # one registration per session, however many messages
            session = self._coordinator._session
            if session is None or session is not self._notify_session:
                await self._coordinator._async_put(
                    tv_caps.NATIVE_APP_PATH,
                    tv_caps.notify_register_body(),
                    tv_caps.HREF_NATIVE_APP,
                )
                # Read after the write, which connects when there is no session
                # yet; one replaced during the settle is left behind on purpose.
                registered_on = self._coordinator._session
                # Each write launches the app; give the registration time to land.
                await asyncio.sleep(self._NOTIFY_REGISTER_SETTLE_S)
                self._notify_session = registered_on
        # The app drops an id it has seen: seconds make a restart start past
        # the last one, and +1 keeps two in the same second apart.
        seq = max(int(time.time()), self._notify_seq + 1)
        self._notify_seq = seq
        await self._coordinator._async_put(
            tv_caps.NATIVE_APP_PATH,
            tv_caps.notify_body(seq, title or tv_caps.NOTIFY_DEFAULT_TITLE, message),
            tv_caps.HREF_NATIVE_APP,
        )

    def can_play_audio_notification(self) -> bool:
        """True for a board that takes an audio URL as a notification."""
        return self._coordinator.has_href(
            HREF_AUDIO_NOTIFICATION
        ) and self._coordinator.has_resource_type(HREF_AUDIO_NOTIFICATION, AUDIO_NOTIFICATION_TYPE)

    async def async_play_audio_notification(self, url: str) -> None:
        """Have the board download `url` (audio_notify) and play it.

        The ack only says the write landed: the download and playback
        follow, and a failed download is never reported back.
        """
        if not self.can_play_audio_notification():
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="audio_notification_unsupported",
            )
        # Not resent after a lost reply, which would play the clip twice.
        await self._coordinator._async_put(
            AUDIO_NOTIFICATION_PATH,
            {AUDIO_NOTIFICATION_FIELD: url},
            HREF_AUDIO_NOTIFICATION,
            retry=False,
        )

    async def async_show_menu(self, body: dict) -> None:
        """Open a TV settings page or set a setting (tv_caps.show_menu_body)."""
        self._require_href(tv_caps.HREF_SHOW_MENU, "settings_unsupported")
        await self._coordinator._async_put(tv_caps.SHOW_MENU_PATH, body, tv_caps.HREF_SHOW_MENU)

    def can_launch_gallery(self) -> bool:
        """True when casts can launch Gallery directly (tv_caps.gallery_body)."""
        return self._coordinator.has_href(tv_caps.HREF_NATIVE_APP)

    async def async_launch_gallery(self, kind: str, url: str) -> None:
        """Show an image or play a video in Gallery, skipping the prompt."""
        self._log.debug("Gallery %s: %s", kind, _without_credentials(url))
        await self._coordinator._async_put(
            tv_caps.NATIVE_APP_PATH, tv_caps.gallery_body(kind, url), tv_caps.HREF_NATIVE_APP
        )

    def can_launch_youtube(self) -> bool:
        """True when YouTube casts can start the app directly (tv_caps.youtube_launch_body)."""
        return self._coordinator.has_href(tv_caps.HREF_LAUNCH_APP)

    async def async_launch_youtube(self, video_id: str) -> None:
        """Play a YouTube video in the TV's YouTube app, skipping the prompt."""
        await self._coordinator._async_put(
            tv_caps.LAUNCH_APP_PATH, tv_caps.youtube_launch_body(video_id), tv_caps.HREF_LAUNCH_APP
        )

    async def async_cast(self, body: dict) -> None:
        """Hand an image or video to the TV's renderer (tv_caps)."""
        self._require_href(tv_caps.HREF_RENDERER, "cast_unsupported")
        await self._coordinator._async_put(["content", "renderer"], body, tv_caps.HREF_RENDERER)

    async def async_power_on(self, bound_entity: BoundEntity) -> None:
        """Wake a TV with a known MAC; other devices take an OCF power write.

        A TV in standby has no OCF endpoint (#834), except while it wakes in
        network standby (_async_follow_wake), and one whose switch answers on
        is on already.
        """
        macs = self._wake_macs()
        if not macs:
            await self._coordinator.async_send_command(bound_entity, ("power", True))
            return
        if self._answering() and self._switch_on():
            return
        await self._async_wake_on_lan(macs)

    def _switch_on(self) -> bool:
        return bool(self._coordinator.resource(tv_caps.HREF_SWITCH).get("value"))

    async def _async_wake_on_lan(self, macs: list[str]) -> None:
        async with self._wake_lock:
            if self._closed or self.hass.is_stopping:
                return
            again = False
            if self._wake_task is not None and not self._wake_task.done():
                again = macs == self._woken_macs
                if again and time.monotonic() - self._woken_at < self._WAKE_AGAIN_S:
                    self._log.debug("Wake-on-LAN sent just now; not sending again")
                    return
                if not again:
                    # The user set another address since; the old wake is no use.
                    self._wake_task.cancel()
            targets = await wol.async_targets(self.hass, self._coordinator._entry.data[CONF_HOST])
            if self._closed or self.hass.is_stopping:
                return
            try:
                sent = await self.hass.async_add_executor_job(wol.send_magic_packet, macs, targets)
            except (OSError, ValueError) as err:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="wake_on_lan_failed",
                    translation_placeholders={"error": str(err)},
                ) from err
            if not sent:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="wake_on_lan_no_route",
                    translation_placeholders={"targets": ", ".join(targets)},
                )
            if self._closed or self.hass.is_stopping:
                return
            self._log.info("sent Wake-on-LAN to %s via %s", ", ".join(macs), ", ".join(targets))
            self._woken_at = time.monotonic()
            if again and self._wake_task is not None and not self._wake_task.done():
                # The follow-up already running looks for longer.
                self.coming_on.expect_on()
                return
            # A projector answers in standby on the same session (#1054), so
            # the regular sub-poll sees its switch turn on; nothing to look for.
            monitor = self._coordinator.is_monitor()
            if not (self._coordinator.is_tv() or monitor):
                return
            self._woken_macs = macs
            # The monitor's first poll consults wake_running(), so publish the task first.
            self._wake_task = self.hass.async_create_background_task(
                self._async_follow_wake(macs, targets),
                name="localthings_wake",
                eager_start=not monitor,
            )

    async def _async_send_packet(self, macs: list[str], targets: list[str]) -> None:
        """Send the magic packet again from the follow-up; a failure is logged."""
        try:
            await self.hass.async_add_executor_job(wol.send_magic_packet, macs, targets)
        except (OSError, ValueError) as err:
            self._log.debug("Wake-on-LAN resend failed: %s", err)

    async def _async_switch_on(self) -> bool | None:
        """Switch a TV awake in network standby on over OCF, on the session
        that just read it. Whether the TV accepted it; None without an answer."""
        coordinator = self._coordinator
        path = [seg for seg in tv_caps.HREF_SWITCH.split("/") if seg]

        def _write() -> int:
            sess = coordinator._session
            if sess is None:
                raise RuntimeError("no session")
            code, _ = sess.write(path, {"value": True}, timeout=self._STANDBY_WRITE_TIMEOUT_S)
            return code

        async with coordinator._session_lock:
            try:
                code = await self.hass.async_add_executor_job(_write)
            except Exception as err:  # the loop looks again either way
                self._log.debug("switching the TV on from standby failed: %s", err)
                return None
        accepted = code >> 5 == 2
        self._log.info(
            "TV in network standby: switch-on %s (code %#04x)",
            "accepted" if accepted else "refused",
            code,
        )
        return accepted

    async def _async_follow_wake(self, macs: list[str], targets: list[str]) -> None:
        """Look for the display until it answers, possibly on a new port (#435).
        In network standby the QE85QN95A and Odyssey G8 ignored the packet
        but accepted a switch write on the session that read off."""
        coordinator = self._coordinator
        self.coming_on.expect_on()
        coordinator.cancel_connect()
        async with coordinator._session_lock:
            keep = coordinator._standby_cycle or (coordinator.is_monitor() and self._answering())
            if coordinator._session is not None and not keep:
                await self.hass.async_add_executor_job(coordinator._close_session)
            coordinator._consecutive_poll_timeouts = 0
        written = seen_standby = False
        while (started := time.monotonic()) < self._woken_at + self._WAKE_WINDOW_S:
            coordinator._next_rediscovery_ts = 0.0
            await coordinator.async_refresh()
            if self._answering():
                self._log.info("TV answered after Wake-on-LAN")
                return
            if coordinator._standby_cycle:
                seen_standby = True
                if not written:
                    accepted = await self._async_switch_on()
                    written = accepted is not None
                    if accepted:
                        continue
            elif seen_standby:
                written = seen_standby = False
                self._log.debug("TV went back to standby; sending Wake-on-LAN again")
                await self._async_send_packet(macs, targets)
            await asyncio.sleep(max(0.0, self._WAKE_REFRESH_S - (time.monotonic() - started)))
        self._log.info(
            "TV did not answer within %.0f s of Wake-on-LAN; is Power On with Mobile enabled?",
            self._WAKE_WINDOW_S,
        )
