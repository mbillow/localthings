"""Lost replies and optimistic modes must not invent playback evidence."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.components.media_player import MediaPlayerEntityFeature, MediaPlayerState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.localthings.coordinator import LocalThingsCoordinator
from custom_components.localthings.media_player import LocalThingsMediaPlayer
from custom_components.localthings.registry.capabilities import soundbar, tv
from custom_components.localthings.registry.discovery import BoundEntity
from tests.localthings.test_soundbar import ENTRY_DATA, PROFILE, FakeSoundbarSession


@pytest.fixture
def playback(hass, monkeypatch):
    coordinator = LocalThingsCoordinator(
        hass, MockConfigEntry(domain="localthings", data=ENTRY_DATA)
    )
    profile = PROFILE
    capability = soundbar.MEDIA_PLAYER
    bound = BoundEntity(
        href=profile.playback_href, capability=capability, desc=capability.entities[0]
    )
    player = LocalThingsMediaPlayer(coordinator, bound)
    monkeypatch.setattr(coordinator, "async_request_refresh", AsyncMock())
    coordinator._write_settle_s = 0
    for href, rep in (
        (profile.power_href, {"value": True}),
        (profile.track_href, {"title": "Track"}),
        (profile.playback_href, {"position": 120_000, "modes": ["pause"]}),
    ):
        coordinator._observe.apply(href, rep, source="poll")
    return player, coordinator, profile


async def test_lost_seek_reply_does_not_apply_delta_twice(playback, monkeypatch):
    player, coordinator, _ = playback
    session = FakeSoundbarSession()
    device_position = 120_000
    writes = []

    def write(path, body, timeout=None):
        nonlocal device_position
        device_position += body["position"]
        writes.append(body.copy())
        raise TimeoutError("device applied seek, but response was lost")

    monkeypatch.setattr(session, "write", write)
    coordinator._session = session
    reconnect = Mock()
    monkeypatch.setattr(coordinator, "_connect_session", reconnect)
    evidence = player._position_updated_at, player._last_position_evidence

    with pytest.raises(HomeAssistantError) as err:
        await player.async_media_seek(180)

    assert err.value.translation_key == "command_failed"
    assert writes == [{"modes": ["seek"], "position": 60_000}]
    assert device_position == 180_000
    assert coordinator._session is None
    reconnect.assert_not_called()
    assert player.media_position == 120  # no fabricated confirmation
    assert (player._position_updated_at, player._last_position_evidence) == evidence


@pytest.mark.parametrize(
    "command", ["async_media_play_pause", "async_media_next_track", "async_media_previous_track"]
)
async def test_relative_commands_are_not_repeated_after_a_lost_reply(
    playback, monkeypatch, command
):
    player, coordinator, _ = playback
    session = FakeSoundbarSession()
    write = Mock(side_effect=TimeoutError("reply lost"))
    monkeypatch.setattr(session, "write", write)
    coordinator._session = session
    reconnect = Mock()
    monkeypatch.setattr(coordinator, "_connect_session", reconnect)

    with pytest.raises(HomeAssistantError):
        await getattr(player, command)()

    write.assert_called_once()
    reconnect.assert_not_called()


async def test_absolute_volume_still_retries_after_reconnect(playback, monkeypatch):
    player, coordinator, _ = playback
    session = FakeSoundbarSession()
    write = Mock(side_effect=[TimeoutError("reply lost"), (0x44, None)])
    monkeypatch.setattr(session, "write", write)
    coordinator._session = session

    def reconnect():
        coordinator._session = session

    monkeypatch.setattr(coordinator, "_connect_session", reconnect)
    coordinator._RECONNECT_PAUSE_S = 0
    await player.async_set_volume_level(0.42)
    assert [call.args[1] for call in write.call_args_list] == [{"volume": 42}, {"volume": 42}]


@pytest.mark.parametrize(
    "command", ["async_media_play_pause", "async_media_play", "async_media_pause"]
)
async def test_playback_commands_wait_for_fresh_position_on_a_stopped_feed(
    playback, monkeypatch, command
):
    player, coordinator, profile = playback
    coordinator._observe.apply(profile.playback_href, {"modes": ["stop"]}, source="poll")
    coordinator._observe.apply(
        "/sec/networkaudio/playback",
        {"x.com.samsung.networkaudio.status": "PLAYING"},
        source="poll",
    )
    put = AsyncMock()
    monkeypatch.setattr(coordinator, "_async_put", put)
    assert not player.supported_features & MediaPlayerEntityFeature.SEEK

    await getattr(player, command)()

    assert not player.supported_features & MediaPlayerEntityFeature.SEEK
    assert player.media_position is None
    await player.async_media_seek(180)
    assert put.await_count == 1  # the playback command only

    coordinator._observe.apply(
        profile.playback_href, {"modes": ["play"], "position": 130_000}, source="poll"
    )
    assert player.supported_features & MediaPlayerEntityFeature.SEEK
    assert player.media_position == 130


@pytest.mark.parametrize(
    "command", ["async_media_play_pause", "async_media_play", "async_media_pause"]
)
async def test_playback_commands_preserve_a_usable_position(playback, monkeypatch, command):
    player, coordinator, _ = playback
    monkeypatch.setattr(coordinator, "_async_put", AsyncMock())
    await getattr(player, command)()
    assert player.supported_features & MediaPlayerEntityFeature.SEEK
    assert player.media_position == 120


@pytest.mark.parametrize("mode", ["play", "pause", "stop"])
async def test_seek_rechecks_position_after_waiting_for_a_poll(playback, monkeypatch, mode):
    player, coordinator, profile = playback
    initial_mode = "play" if mode == "stop" else mode
    coordinator._observe.apply(profile.playback_href, {"modes": [initial_mode]}, source="poll")
    now = dt_util.utcnow()
    player._position_updated_at = now
    device_position = 120_000
    session = FakeSoundbarSession()
    writes = []

    def write(path, body, timeout=None):
        nonlocal device_position
        writes.append(body.copy())
        device_position += body["position"]
        return 0x44, None

    monkeypatch.setattr(session, "write", write)
    coordinator._session = session
    entered = asyncio.Event()
    original = coordinator._async_put

    async def put(*args, **kwargs):
        entered.set()
        return await original(*args, **kwargs)

    monkeypatch.setattr(coordinator, "_async_put", put)
    await coordinator._session_lock.acquire()
    with patch(
        "custom_components.localthings.media_player.dt_util.utcnow", return_value=now
    ) as clock:
        task = asyncio.create_task(player.async_media_seek(180))
        try:
            await entered.wait()
            if mode == "play":
                device_position += 20_000
            elif mode == "stop":
                coordinator._observe.apply(
                    profile.playback_href, {"modes": ["stop"]}, source="poll"
                )
            clock.return_value = now + timedelta(seconds=20)
        finally:
            coordinator._session_lock.release()
        await task
    if mode == "stop":
        assert writes == []
        assert player._position_updated_at == now
        assert coordinator.resource(profile.playback_href)["position"] == 120_000
    else:
        assert device_position == 180_000
        assert writes == [{"modes": ["seek"], "position": 40_000 if mode == "play" else 60_000}]
        assert player.media_position == 180
        assert player.media_position_updated_at == now + timedelta(seconds=20)


async def test_seek_is_prepared_after_reconnecting(playback, monkeypatch):
    player, coordinator, profile = playback
    coordinator._observe.apply(profile.playback_href, {"modes": ["play"]}, source="poll")
    now = dt_util.utcnow()
    player._position_updated_at = now
    session = FakeSoundbarSession()
    write = Mock(return_value=(0x44, None))
    monkeypatch.setattr(session, "write", write)
    with patch(
        "custom_components.localthings.media_player.dt_util.utcnow", return_value=now
    ) as clock:

        def reconnect():
            clock.return_value = now + timedelta(seconds=10)
            coordinator._session = session

        monkeypatch.setattr(coordinator, "_connect_session", reconnect)
        await player.async_media_seek(180)
    assert write.call_args.args[1] == {"modes": ["seek"], "position": 50_000}


async def test_an_optimistic_pause_shows_while_the_bar_still_says_playing(playback, monkeypatch):
    player, coordinator, profile = playback
    coordinator._observe.apply(profile.playback_href, {"modes": ["play"]}, source="poll")
    coordinator._observe.apply(
        "/sec/networkaudio/playback",
        {"x.com.samsung.networkaudio.status": "PLAYING"},
        source="poll",
    )
    monkeypatch.setattr(coordinator, "_async_put", AsyncMock(return_value=True))
    assert player.state == MediaPlayerState.PLAYING
    await player.async_media_pause()
    assert player.state == MediaPlayerState.PAUSED


async def test_play_pause_toggles_from_the_state_the_previous_command_left(playback, monkeypatch):
    player, coordinator, profile = playback
    coordinator._observe.apply(profile.playback_href, {"modes": ["play"]}, source="poll")
    monkeypatch.setattr(coordinator, "_async_put", AsyncMock(return_value=True))
    await asyncio.gather(player.async_media_play_pause(), player.async_media_play_pause())
    assert coordinator.resource(profile.playback_href)["modes"] == ["play"]


@pytest.mark.parametrize(("target", "expected_ms"), [(500, 200_000), (-5, 0)])
async def test_a_seek_past_either_end_is_clamped_to_the_track(
    playback, monkeypatch, target, expected_ms
):
    """The bar clamps a seek past either end to 0 or the duration (HW-Q950T),
    so the optimistic position must agree."""
    player, coordinator, profile = playback
    coordinator._observe.apply(profile.track_href, {"duration": 200_000}, source="poll")
    session = FakeSoundbarSession()
    write = Mock(return_value=(0x44, None))
    monkeypatch.setattr(session, "write", write)
    coordinator._session = session
    await player.async_media_seek(target)
    assert write.call_args.args[1] == {"modes": ["seek"], "position": expected_ms - 120_000}
    assert coordinator.resource(profile.playback_href)["position"] == expected_ms


async def test_an_optimistic_stop_shows_while_the_bar_still_says_playing(playback, monkeypatch):
    player, coordinator, profile = playback
    coordinator._write_settle_s = 30
    coordinator._observe.apply(profile.playback_href, {"modes": ["play"]}, source="poll")
    coordinator._observe.apply(
        "/sec/networkaudio/playback",
        {"x.com.samsung.networkaudio.status": "PLAYING"},
        source="poll",
    )
    session = FakeSoundbarSession()
    monkeypatch.setattr(session, "write", Mock(return_value=(0x44, None)))
    coordinator._session = session
    await player.async_media_stop()
    assert player.state == MediaPlayerState.IDLE


async def test_play_pause_while_buffering_caches_a_pause(playback, monkeypatch):
    player, coordinator, profile = playback
    coordinator._observe.apply(profile.playback_href, {"modes": ["buffering"]}, source="poll")
    session = FakeSoundbarSession()
    monkeypatch.setattr(session, "write", Mock(return_value=(0x44, None)))
    coordinator._session = session
    await player.async_media_play_pause()
    assert coordinator.resource(profile.playback_href)["modes"] == ["pause"]


async def test_the_lock_is_released_before_the_confirming_refresh(playback, monkeypatch):
    """A second command must not wait for the first command's poll."""
    player, coordinator, _ = playback
    session = FakeSoundbarSession()
    loop = asyncio.get_running_loop()
    second_sent = asyncio.Event()

    # The write runs on an executor thread, so wait for it rather than for a
    # fixed number of loop iterations.
    def _write(*_args, **_kwargs):
        if write.call_count == 2:
            loop.call_soon_threadsafe(second_sent.set)
        return 0x44, None

    write = Mock(side_effect=_write)
    monkeypatch.setattr(session, "write", write)
    coordinator._session = session
    refreshing, finish = asyncio.Event(), asyncio.Event()

    async def slow_refresh():
        refreshing.set()
        await finish.wait()

    monkeypatch.setattr(coordinator, "async_request_refresh", slow_refresh)
    first = asyncio.create_task(player.async_mute_volume(True))
    await asyncio.wait_for(refreshing.wait(), timeout=5)
    second = asyncio.create_task(player.async_mute_volume(False))
    await asyncio.wait_for(second_sent.wait(), timeout=5)
    assert write.call_count == 2
    finish.set()
    await asyncio.gather(first, second)


async def test_soundbar_volume_completes_on_ack_without_confirming_refresh(playback, monkeypatch):
    player, coordinator, _ = playback
    session = FakeSoundbarSession()
    write = Mock(return_value=(0x44, None))
    monkeypatch.setattr(session, "write", write)
    coordinator._session = session

    await player.async_set_volume_level(0.42)

    assert write.call_args.args[1] == {"volume": 42}
    assert player.volume_level == 0.42
    coordinator.async_request_refresh.assert_not_called()


async def test_soundbar_volume_coalesces_queued_levels_and_holds_newest_slider_value(
    playback, monkeypatch
):
    player, coordinator, _ = playback
    coordinator._observe.apply(soundbar.HREF_AUDIO, {"volume": 10}, source="poll")
    published = []
    player.hass = coordinator.hass
    player.entity_id = "media_player.soundbar"
    monkeypatch.setattr(
        player, "async_write_ha_state", lambda: published.append(player.volume_level)
    )
    session = FakeSoundbarSession()
    writes = []

    def write(path, body, timeout=None):
        writes.append(body.copy())
        return 0x44, None

    monkeypatch.setattr(session, "write", write)
    coordinator._session = session
    first_entered, release_first = asyncio.Event(), asyncio.Event()
    original_put = coordinator._async_put

    async def gated_put(*args, **kwargs):
        if not first_entered.is_set():
            first_entered.set()
            await release_first.wait()
        return await original_put(*args, **kwargs)

    monkeypatch.setattr(coordinator, "_async_put", gated_put)
    first = asyncio.create_task(player.async_set_volume_level(0.2))
    await asyncio.wait_for(first_entered.wait(), timeout=5)
    second = asyncio.create_task(player.async_set_volume_level(0.4))
    await asyncio.sleep(0)
    third = asyncio.create_task(player.async_set_volume_level(0.6))
    await asyncio.sleep(0)

    assert published == [0.2, 0.4, 0.6]
    coordinator._observe.apply(soundbar.HREF_AUDIO, {"volume": 10}, source="poll")
    assert player.volume_level == 0.6

    release_first.set()
    await asyncio.gather(first, second, third)

    assert writes == [{"volume": 20}, {"volume": 60}]
    assert player.volume_level == 0.6
    coordinator.async_request_refresh.assert_not_called()


async def test_failed_final_volume_write_clears_pending_state_and_exposes_device_updates(
    playback, monkeypatch
):
    player, coordinator, _ = playback
    coordinator._observe.apply(soundbar.HREF_AUDIO, {"volume": 15}, source="poll")
    session = FakeSoundbarSession()
    writes = []

    def write(path, body, timeout=None):
        writes.append(body.copy())
        if body["volume"] == 60:
            raise TimeoutError("volume write failed")
        return 0x44, None

    monkeypatch.setattr(session, "write", write)
    coordinator._session = session

    def reconnect():
        coordinator._session = session

    monkeypatch.setattr(coordinator, "_connect_session", reconnect)
    coordinator._RECONNECT_PAUSE_S = 0
    first_entered, release_first = asyncio.Event(), asyncio.Event()
    second_entered, release_second = asyncio.Event(), asyncio.Event()
    original_put = coordinator._async_put

    async def gated_put(*args, **kwargs):
        if not first_entered.is_set():
            first_entered.set()
            await release_first.wait()
        elif not second_entered.is_set():
            second_entered.set()
            await release_second.wait()
        return await original_put(*args, **kwargs)

    monkeypatch.setattr(coordinator, "_async_put", gated_put)
    first = asyncio.create_task(player.async_set_volume_level(0.2))
    await asyncio.wait_for(first_entered.wait(), timeout=5)
    second = asyncio.create_task(player.async_set_volume_level(0.6))
    await asyncio.sleep(0)
    assert player.volume_level == 0.6

    release_first.set()
    await first
    await asyncio.wait_for(second_entered.wait(), timeout=5)
    assert player.volume_level == 0.6

    release_second.set()
    with pytest.raises(HomeAssistantError):
        await second

    assert player._pending_volume is None
    assert player.volume_level == 0.2
    assert writes == [{"volume": 20}, {"volume": 60}, {"volume": 60}]

    coordinator._observe.apply(soundbar.HREF_AUDIO, {"volume": 33}, source="poll")
    assert player.volume_level == 0.33


async def test_cancelled_queued_volume_call_clears_pending_state_and_exposes_device_updates(
    playback, monkeypatch
):
    player, coordinator, _ = playback
    coordinator._observe.apply(soundbar.HREF_AUDIO, {"volume": 15}, source="poll")
    session = FakeSoundbarSession()
    writes = []

    def write(path, body, timeout=None):
        writes.append(body.copy())
        return 0x44, None

    monkeypatch.setattr(session, "write", write)
    coordinator._session = session
    first_entered, release_first = asyncio.Event(), asyncio.Event()
    original_put = coordinator._async_put

    async def gated_put(*args, **kwargs):
        if not first_entered.is_set():
            first_entered.set()
            await release_first.wait()
        return await original_put(*args, **kwargs)

    monkeypatch.setattr(coordinator, "_async_put", gated_put)
    first = asyncio.create_task(player.async_set_volume_level(0.2))
    await asyncio.wait_for(first_entered.wait(), timeout=5)
    second = asyncio.create_task(player.async_set_volume_level(0.5))
    await asyncio.sleep(0)
    assert player.volume_level == 0.5

    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second

    assert player._pending_volume is None
    assert player.volume_level == 0.15

    release_first.set()
    await first
    assert writes == [{"volume": 20}]
    assert player.volume_level == 0.2

    coordinator._observe.apply(soundbar.HREF_AUDIO, {"volume": 44}, source="poll")
    assert player.volume_level == 0.44


async def test_mute_sound_mode_and_tv_commands_keep_confirming_refresh(playback, monkeypatch):
    player, coordinator, _ = playback
    coordinator._observe.apply(
        soundbar.HREF_SOUNDMODE,
        {"x.com.samsung.networkaudio.supportedSoundmode": ["standard", "music"]},
        source="poll",
    )
    tv_bound = BoundEntity(
        href=tv.HREF_SWITCH, capability=tv.MEDIA_PLAYER, desc=tv.MEDIA_PLAYER.entities[0]
    )
    tv_player = LocalThingsMediaPlayer(coordinator, tv_bound)
    coordinator._observe.apply(
        tv.HREF_AUDIO, {"if": ["oic.if.a"], "volume": 10, "mute": False}, source="poll"
    )
    session = FakeSoundbarSession()
    monkeypatch.setattr(session, "write", Mock(return_value=(0x44, None)))
    coordinator._session = session

    await player.async_mute_volume(True)
    assert coordinator.async_request_refresh.await_count == 1
    await player.async_select_sound_mode("music")
    assert coordinator.async_request_refresh.await_count == 2
    await tv_player.async_set_volume_level(0.35)
    assert coordinator.async_request_refresh.await_count == 3
    assert tv_player.volume_level == 0.35


async def test_a_seek_that_was_not_sent_leaves_the_position_alone(playback, monkeypatch):
    player, coordinator, _ = playback
    stamp, evidence = player._position_updated_at, player._last_position_evidence
    monkeypatch.setattr(coordinator, "async_send_command", AsyncMock(return_value=False))
    await player.async_media_seek(150)
    assert (player._position_updated_at, player._last_position_evidence) == (stamp, evidence)
