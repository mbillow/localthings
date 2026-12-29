"""Repairs the user can act on from the notice itself."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from . import freezerdoor
from .const import (
    CONF_FREEZER_DOOR_XOR,
    CONF_POWER_CORRECTION,
    DOMAIN,
    FREEZER_DOOR_ISSUE,
    POWER_ISSUE,
)
from .coordinator import LocalThingsCoordinator

if TYPE_CHECKING:
    # Newer than the oldest supported core (hacs.json).
    from homeassistant.components.repairs import RepairsFlowResult


class _EntryRepairFlow(RepairsFlow):
    """A repair about one config entry, whose id the issue's data carries."""

    def __init__(self, entry_id: str) -> None:
        self._entry_id = entry_id

    def _coordinator(self) -> LocalThingsCoordinator | None:
        return self.hass.data.get(DOMAIN, {}).get(self._entry_id)

    def _placeholders(self) -> dict[str, str]:
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        return {"device_name": entry.title if entry is not None else ""}

    def _save_option(self, key: str, value: bool) -> None:
        """Saving answers the question, so the issue goes with it."""
        entry = self.hass.config_entries.async_get_known_entry(self._entry_id)
        self.hass.config_entries.async_update_entry(entry, options={**entry.options, key: value})
        ir.async_delete_issue(self.hass, DOMAIN, self.issue_id)


class FreezerDoorRepairFlow(_EntryRepairFlow):
    """Decode the freezer door, once a test with the doors open proves the
    encoding (freezerdoor.both_open_verdict)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        return await self.async_step_freezer_open()

    async def async_step_freezer_open(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        if user_input is None:
            return self._ask("freezer_open")
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        verdict = await coordinator.async_test_freezer_door(freezerdoor.freezer_open_verdict)
        if verdict == "freezer_open":
            return await self.async_step_both_open()
        return self._ask("freezer_open", verdict)

    async def async_step_both_open(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        if user_input is None:
            return self._ask("both_open")
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        verdict = await coordinator.async_test_freezer_door(freezerdoor.both_open_verdict)
        if verdict == "encoded":
            self._save_option(CONF_FREEZER_DOOR_XOR, True)
            return self.async_create_entry(data={})
        if verdict == "not_encoded":
            self._save_option(CONF_FREEZER_DOOR_XOR, False)
            return self.async_abort(
                reason="not_encoded", description_placeholders=self._placeholders()
            )
        return self._ask("both_open", verdict)

    def _ask(self, step_id: str, error: str | None = None) -> RepairsFlowResult:
        return self.async_show_form(
            step_id=step_id,
            errors={"base": error} if error else {},
            description_placeholders=self._placeholders(),
        )


class PowerRepairFlow(_EntryRepairFlow):
    """Apply the measured power factor, or stop asking (powerscale.py)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        measured = coordinator.power_correction_diagnostics()
        return self.async_show_menu(
            step_id="init",
            menu_options=["apply", "decline"],
            description_placeholders={
                **self._placeholders(),
                "factor": f"{measured['measured_ratio'] or 0:.1f}",
                "reported": f"{measured['reported_average_w'] or 0:.0f}",
                "counted": f"{measured['counter_average_w'] or 0:.0f}",
            },
        )

    async def async_step_apply(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        coordinator = self._coordinator()
        if coordinator is None:
            return self.async_abort(reason="not_loaded")
        if not await coordinator.async_accept_power_factor():
            return self.async_abort(reason="not_needed")
        return self.async_create_entry(data={})

    async def async_step_decline(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        self._save_option(CONF_POWER_CORRECTION, False)
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    entry_id = str((data or {}).get("entry_id"))
    if issue_id.startswith(FREEZER_DOOR_ISSUE):
        return FreezerDoorRepairFlow(entry_id)
    if issue_id.startswith(POWER_ISSUE):
        return PowerRepairFlow(entry_id)
    return ConfirmRepairFlow()
