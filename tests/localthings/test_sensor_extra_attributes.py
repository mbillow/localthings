"""Sensor platform: publish the extra state attributes descriptors prepare."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.localthings.const import CONF_MODEL, DOMAIN
from tests.conftest import _load_device
from tests.localthings.test_soundbar import (
    _IDENTITY,
    ENTRY_DATA,
    FakeSoundbarSession,
    _freeze_polls,
    _mock_entry,
)
from tests.localthings.test_tv_media_player_tu7172 import _entry, _setup_tv


def _sensor_state(hass: HomeAssistant, entry_id: str, key: str):
    registry = er.async_get(hass)
    row = next(
        row
        for row in er.async_entries_for_config_entry(registry, entry_id)
        if row.domain == "sensor" and row.unique_id.endswith(f"_{key}")
    )
    state = hass.states.get(row.entity_id)
    assert state is not None
    return state


def _push(coordinator, href: str, rep: dict) -> None:
    coordinator._observe.apply(href, rep, source="poll")
    coordinator._publish_data()


async def _setup_kq77(hass: HomeAssistant):
    resources = _load_device("tv_kq77sc95a")
    session = FakeSoundbarSession()
    session.resources = resources
    identity = replace(
        _IDENTITY,
        model="KQ77SC95A",
        device_types=("oic.wk.d", "oic.d.tv"),
        raw={"/oic/res": [{"href": href} for href in resources]},
    )
    entry = _mock_entry(hass)
    hass.config_entries.async_update_entry(entry, data={**ENTRY_DATA, CONF_MODEL: "KQ77SC95A"})
    with (
        patch(
            "custom_components.localthings.coordinator.create_transport",
            return_value=session,
        ),
        patch(
            "custom_components.localthings.coordinator.read_identity",
            return_value=identity,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, session, hass.data[DOMAIN][entry.entry_id]


async def test_tv_sensor_extra_attributes_are_published(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    await _setup_tv(hass, entry)

    channel = _sensor_state(hass, entry.entry_id, "channel")
    assert channel.state == "News 24 HD"
    assert channel.attributes["channel_number"] == "4"
    assert channel.attributes["channel_name"] == "News 24 HD"

    now_showing = _sensor_state(hass, entry.entry_id, "now_showing")
    assert now_showing.state == "Evening News"
    assert now_showing.attributes["input"] == "TV"
    assert now_showing.attributes["subtitle"] == "News 24 HD"
    assert now_showing.attributes["channel_number"] == "4"
    assert now_showing.attributes["start_time"] == "2026-01-01 19:00"
    assert now_showing.attributes["end_time"] == "2026-01-01 19:50"
    assert "thumbnail_path" not in now_showing.attributes


async def test_tv_sensor_extra_attributes_follow_poll_updates(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    await _setup_tv(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    _freeze_polls(coordinator)
    await hass.async_block_till_done()

    _push(
        coordinator,
        "/sec/tv/channel",
        {"x.com.samsung.tv.channelNumber": "5", "x.com.samsung.tv.channelName": "TVN"},
    )
    await hass.async_block_till_done()
    channel = _sensor_state(hass, entry.entry_id, "channel")
    assert channel.state == "TVN"
    assert channel.attributes["channel_number"] == "5"
    assert channel.attributes["channel_name"] == "TVN"

    _push(
        coordinator,
        "/sec/tv/contentinfo",
        {
            "x.com.samsung.tv.input": "HDMI1",
            "x.com.samsung.tv.inputname": "HDMI 2",
            "x.com.samsung.tv.title": "Console",
            "x.com.samsung.tv.subtitle": "",
            "x.com.samsung.tv.number": "",
            "x.com.samsung.tv.starttime": "",
            "x.com.samsung.tv.endtime": "",
            "x.com.samsung.tv.thumbnailpath": "https://example.invalid/thumb.jpg",
        },
    )
    await hass.async_block_till_done()
    now_showing = _sensor_state(hass, entry.entry_id, "now_showing")
    assert now_showing.state == "Console"
    assert now_showing.attributes["input"] == "HDMI 2"
    assert now_showing.attributes["subtitle"] == ""
    assert now_showing.attributes["channel_number"] == ""
    assert now_showing.attributes["start_time"] == ""
    assert now_showing.attributes["end_time"] == ""
    assert now_showing.attributes["thumbnail_path"] == "https://example.invalid/thumb.jpg"


async def test_sensor_without_extra_attributes_keeps_none(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    await _setup_tv(hass, entry)

    connection_state = _sensor_state(hass, entry.entry_id, "network_connection")
    assert connection_state.state not in ("unknown", "unavailable")
    assert "channel_number" not in connection_state.attributes
    connection = next(
        entity
        for entity in hass.data["sensor"].entities
        if entity.unique_id.endswith("_network_connection")
    )
    assert connection.extra_state_attributes is None


async def test_sound_output_extra_attributes_are_published_and_update(
    hass: HomeAssistant,
) -> None:
    entry, _session, coordinator = await _setup_kq77(hass)
    _freeze_polls(coordinator)
    await hass.async_block_till_done()
    sound = _sensor_state(hass, entry.entry_id, "sound_output")
    assert sound.state == "Arc Ultra(HDMI-eARC)"
    assert sound.attributes["output_id"] == "RCV-1"
    assert sound.attributes["output_type"] == "HDMI"
    assert sound.attributes["outputs"] == [
        "TV 스피커",
        "Arc Ultra(HDMI-eARC)",
        "리시버 듣기(옵티컬)",
    ]

    _push(coordinator, "/sec/tv/mediaOutput", {"curMediaOutput": "internal"})
    await hass.async_block_till_done()
    sound = _sensor_state(hass, entry.entry_id, "sound_output")
    assert sound.state == "TV 스피커"
    assert sound.attributes["output_id"] == "internal"
    assert sound.attributes["output_type"] == "DEFAULT"
    assert sound.attributes["outputs"] == [
        "TV 스피커",
        "Arc Ultra(HDMI-eARC)",
        "리시버 듣기(옵티컬)",
    ]
