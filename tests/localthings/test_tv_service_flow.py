"""Setup of a TV whose own SmartThings service is offline (issue #1186)."""

from __future__ import annotations

import inspect
import json
import time
from types import SimpleNamespace
from typing import ClassVar

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.localthings import config_flow
from custom_components.localthings.const import (
    AUTH_PSK,
    CONF_AUTH_CARRIER,
    CONF_DEVICE_KEY,
    CONF_HOST,
    CONF_OCF_DEVICE_ID,
    CONF_PORT,
    CONF_PSK_IDENTITY,
    CONF_PSK_KEY,
    CONF_PSK_PROFILE,
    CONF_READ_MODE,
    DOMAIN,
    PSK_PROFILE_OWNER,
    READ_MODE_PER_HREF,
)
from custom_components.localthings.probing import CredentialHint
from custom_components.localthings.transport import DtlsTransport

from .conftest import MOCK_HOST
from .test_psk_flow import (
    DEVICE_ID,
    KEY,
    OWNER_UUID,
    PORT,
    PskAppliance,
    _choose,
    _hint,
    _refused,
    appliance,  # noqa: F401 -- fixture
)

OTHER_ID = "0d9c8b7a-1f2e-4d3c-9b8a-7f6e5d4c3b2a"
COMMAND = "/calmconnection/command"
STATUS = "/devicelog/connectioninfo"
TV_RESOURCES = {
    "/sec/tv/switch/binary": {"value": True},
    "/sec/tv/deviceinfo": {"x.com.samsung.tv.wifimac": "AA:BB:CC:DD:EE:02"},
}


# Enough unanswered hrefs that a read missing deviceinfo is under half.
SILENT = ("/sec/tv/a", "/sec/tv/b", "/sec/tv/c")


class OfflineTv(PskAppliance):
    """Refuses /sec/tv/* with 4.00 until enableThing has been acted on."""

    commands: ClassVar[list[str]] = ["enableThing", "restartThing"]
    online: ClassVar[bool] = False
    # Status reads the service takes to come up; None for never.
    starts_after: ClassVar[int | None] = 2
    answer: ClassVar[int | None] = 0x44
    sent: ClassVar[list[tuple]] = []
    device_id: ClassVar[str | None] = DEVICE_ID
    # Sessions opened before the service started stop answering.
    drops_session: ClassVar[bool] = False
    connects: ClassVar[int] = 0
    # Full reads that find only the switch answering.
    half_started: ClassVar[int] = 0
    dead = False

    def connect(self):
        super().connect()
        type(self).connects += 1
        self.dead = False

    def read(self, path, timeout=15.0, query=()):
        cls = type(self)
        href = "/" + "/".join(path)
        if self.dead:
            raise TimeoutError("session gone")
        if href == "/oic/d":
            return 0x45, {"di": cls.device_id, "rt": ["oic.wk.d", "oic.d.tv"]}
        if href == "/oic/res":
            return 0x45, [{"href": h} for h in (*TV_RESOURCES, *SILENT, COMMAND, STATUS)]
        if href == COMMAND:
            return 0x45, {"x.com.samsung.calmconnection.supportcommands": cls.commands}
        if href == STATUS:
            if cls.sent and cls.starts_after is not None:
                cls.starts_after -= 1
                cls.online = cls.starts_after <= 0
            status = {"online_status": "online" if cls.online else "offline"}
            return 0x45, {"x.com.samsung.devicelog.connectioninfo": json.dumps(status)}
        if href == "/sec/tv/deviceinfo" and cls.online and cls.half_started:
            cls.half_started -= 1
            raise TimeoutError("still starting")
        if href in TV_RESOURCES:
            return (0x45, TV_RESOURCES[href]) if cls.online else (0x80, None)
        return 0x84, None

    def write(self, path_segs, body, timeout):
        type(self).sent.append((list(path_segs), body))
        self.dead = self.drops_session
        if self.answer is None:
            raise TimeoutError("no answer")
        return self.answer, {"result": "success"}


@pytest.fixture
def tv(appliance, monkeypatch):  # noqa: F811
    for name, value in (
        ("commands", ["enableThing", "restartThing"]),
        ("online", False),
        ("starts_after", 2),
        ("answer", 0x44),
        ("sent", []),
        ("device_id", DEVICE_ID),
        ("drops_session", False),
        ("connects", 0),
        ("half_started", 0),
    ):
        setattr(OfflineTv, name, value)
    monkeypatch.setattr(config_flow, "DtlsTransport", OfflineTv)
    monkeypatch.setattr(config_flow, "TV_SERVICE_POLL_S", 0.0)
    monkeypatch.setattr(config_flow, "TV_SERVICE_WAIT_S", 0.2)
    _hint(monkeypatch, CredentialHint(sct=1, owner_uuid=OWNER_UUID))
    return OfflineTv


def test_the_fake_takes_the_command_as_the_real_transport_does() -> None:
    fake, real = (inspect.signature(cls.write).parameters for cls in (OfflineTv, DtlsTransport))
    assert list(fake) == list(real)


async def _submit_psk(hass: HomeAssistant):
    result = await _choose(hass, await _refused(hass), "psk_owner")
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: KEY}
    )


async def test_nothing_is_sent_before_the_user_agrees(hass: HomeAssistant, tv) -> None:
    result = await _submit_psk(hass)

    assert result["type"] is FlowResultType.MENU
    assert result["step_id"] == "tv_service_offline"
    assert result["menu_options"] == ["tv_service_enable", "tv_service_retry"]
    assert result["description_placeholders"] == {"host": MOCK_HOST}

    result = await _choose(hass, result, "tv_service_retry")
    assert result["step_id"] == "tv_service_offline"
    assert tv.sent == []


@pytest.mark.parametrize("answer", [0x44, None])
async def test_agreeing_turns_the_service_on_and_adds_the_tv(
    hass: HomeAssistant, tv, answer
) -> None:
    """A command that goes unanswered may still have worked."""
    tv.answer = answer

    result = await _choose(hass, await _submit_psk(hass), "tv_service_enable")

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_PSK_KEY] == KEY
    assert result["data"][CONF_READ_MODE] == READ_MODE_PER_HREF
    assert tv.sent == [
        (["calmconnection", "command"], {"x.com.samsung.calmconnection.command": "enableThing"})
    ]


async def test_retry_adds_a_tv_whose_service_came_back_by_itself(hass: HomeAssistant, tv) -> None:
    result = await _submit_psk(hass)
    tv.online = True

    result = await _choose(hass, result, "tv_service_retry")

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert tv.sent == []


@pytest.mark.parametrize(("answer", "starts_after"), [(0x80, 2), (0x44, None)])
async def test_a_service_that_stays_off_is_reported(
    hass: HomeAssistant, tv, answer, starts_after
) -> None:
    """Refused, or accepted without effect. The agreement covers one attempt,
    so submitting the form again asks again."""
    tv.answer, tv.starts_after = answer, starts_after

    result = await _choose(hass, await _submit_psk(hass), "tv_service_enable")

    assert result["step_id"] == "psk_owner"
    assert result["errors"] == {"base": "tv_service_not_enabled"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: KEY}
    )
    assert result["step_id"] == "tv_service_offline"
    assert len(tv.sent) == 1


async def test_a_session_lost_to_the_service_starting_is_reopened(hass: HomeAssistant, tv) -> None:
    tv.drops_session = True
    menu = await _submit_psk(hass)
    before = tv.connects

    result = await _choose(hass, menu, "tv_service_enable")

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert tv.connects == before + 2


async def test_a_full_read_that_outlasts_the_wait_gets_a_second_try(
    hass: HomeAssistant, tv, monkeypatch
) -> None:
    clock = [1000.0]
    # A stand-in for the module's `time`, not the shared one: asyncio runs its
    # timeouts on that, and the jump below would expire the flow's own wait.
    monkeypatch.setattr(
        config_flow, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=time.sleep)
    )
    tv.half_started = 1
    real = tv.read

    def slow(self, path, timeout=15.0, query=()):
        try:
            return real(self, path, timeout, query)
        except TimeoutError:
            clock[0] += 60.0
            raise

    monkeypatch.setattr(tv, "read", slow)

    result = await _choose(hass, await _submit_psk(hass), "tv_service_enable")

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_the_agreement_is_for_the_tv_that_was_shown(hass: HomeAssistant, tv) -> None:
    """Another TV at the address by the time the user agrees is asked about anew."""
    menu = await _submit_psk(hass)
    tv.device_id = OTHER_ID

    result = await _choose(hass, menu, "tv_service_enable")

    assert result["step_id"] == "tv_service_offline"
    assert tv.sent == []


async def test_no_offer_for_a_tv_already_added(hass: HomeAssistant, tv) -> None:
    MockConfigEntry(domain=DOMAIN, version=4, unique_id=f"localthings_{DEVICE_ID}").add_to_hass(
        hass
    )

    result = await _submit_psk(hass)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_no_offer_when_the_tv_lists_no_such_command(hass: HomeAssistant, tv) -> None:
    tv.commands = ["restartThing"]

    result = await _submit_psk(hass)

    assert result["step_id"] == "psk_owner"
    assert result["errors"] == {"base": "tv_service_offline"}


async def _reconfigure(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=4,
        unique_id=f"localthings_{DEVICE_ID}",
        data={
            CONF_HOST: "192.0.2.77",
            CONF_PORT: PORT,
            CONF_AUTH_CARRIER: AUTH_PSK,
            CONF_PSK_PROFILE: PSK_PROFILE_OWNER,
            CONF_PSK_IDENTITY: OWNER_UUID,
            CONF_PSK_KEY: KEY,
            CONF_DEVICE_KEY: DEVICE_ID,
            CONF_OCF_DEVICE_ID: DEVICE_ID,
        },
    )
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: MOCK_HOST}
    )
    return entry, result


async def test_reconfigure_never_offers_it_for_another_tv(hass: HomeAssistant, tv) -> None:
    tv.device_id = OTHER_ID

    _entry, result = await _reconfigure(hass)

    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "wrong_device"}
    assert tv.sent == []


async def test_reconfigure_offers_it_too(hass: HomeAssistant, tv) -> None:
    entry, result = await _reconfigure(hass)
    assert result["step_id"] == "tv_service_offline"

    result = await _choose(hass, result, "tv_service_enable")

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == MOCK_HOST


@pytest.mark.parametrize("device_id", [DEVICE_ID, OTHER_ID])
async def test_a_new_key_offers_it_for_the_entrys_own_tv_only(
    hass: HomeAssistant, tv, device_id
) -> None:
    entry, _result = await _reconfigure(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_HOST: MOCK_HOST, CONF_PSK_KEY: "ff" * 16}
    )
    tv.device_id = device_id

    result = await entry.start_reauth_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_PSK_IDENTITY: OWNER_UUID, CONF_PSK_KEY: KEY}
    )

    if device_id == OTHER_ID:
        assert result["errors"] == {"base": "wrong_device"}
        assert entry.data[CONF_PSK_KEY] == "ff" * 16
        return
    assert result["step_id"] == "tv_service_offline"
    result = await _choose(hass, result, "tv_service_enable")
    assert result["reason"] == "psk_replaced"
    assert entry.data[CONF_PSK_KEY] == KEY
