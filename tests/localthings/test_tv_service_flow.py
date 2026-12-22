"""Setup of a TV whose own SmartThings service is offline (issue #1186)."""

from __future__ import annotations

import inspect
import json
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

COMMAND = "/calmconnection/command"
STATUS = "/devicelog/connectioninfo"
TV_RESOURCES = {
    "/sec/tv/switch/binary": {"value": True},
    "/sec/tv/deviceinfo": {"x.com.samsung.tv.wifimac": "AA:BB:CC:DD:EE:02"},
}


class OfflineTv(PskAppliance):
    """Refuses /sec/tv/* with 4.00 until enableThing has been acted on."""

    commands: ClassVar[list[str]] = ["enableThing", "restartThing"]
    online: ClassVar[bool] = False
    # Status reads the service takes to come up; None for never.
    starts_after: ClassVar[int | None] = 2
    answer: ClassVar[int | None] = 0x44
    sent: ClassVar[list[tuple]] = []

    def read(self, path, timeout=15.0, query=()):
        cls = type(self)
        href = "/" + "/".join(path)
        if href == "/oic/d":
            return 0x45, {"di": DEVICE_ID, "rt": ["oic.wk.d", "oic.d.tv"]}
        if href == "/oic/res":
            return 0x45, [{"href": h} for h in (*TV_RESOURCES, COMMAND, STATUS)]
        if href == COMMAND:
            return 0x45, {"x.com.samsung.calmconnection.supportcommands": cls.commands}
        if href == STATUS:
            if cls.sent and cls.starts_after is not None:
                cls.starts_after -= 1
                cls.online = cls.starts_after <= 0
            status = {"online_status": "online" if cls.online else "offline"}
            return 0x45, {"x.com.samsung.devicelog.connectioninfo": json.dumps(status)}
        if href in TV_RESOURCES:
            return (0x45, TV_RESOURCES[href]) if cls.online else (0x80, None)
        return 0x84, None

    def write(self, path_segs, body, timeout):
        type(self).sent.append((list(path_segs), body))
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


async def test_no_offer_when_the_tv_lists_no_such_command(hass: HomeAssistant, tv) -> None:
    tv.commands = ["restartThing"]

    result = await _submit_psk(hass)

    assert result["step_id"] == "psk_owner"
    assert result["errors"] == {"base": "tv_service_offline"}


async def test_reconfigure_offers_it_too(hass: HomeAssistant, tv) -> None:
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
    assert result["step_id"] == "tv_service_offline"

    result = await _choose(hass, result, "tv_service_enable")

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == MOCK_HOST
