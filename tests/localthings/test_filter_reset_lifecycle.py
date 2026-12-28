"""A filter's reset button follows filterResetable in place."""

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry as er

from custom_components.localthings.const import DOMAIN
from tests.conftest import _load_device

from .test_offline_setup import _reachable

HREF = "/filter/airdustfilter/vs/0"
RESETABLE = "x.com.samsung.da.filterResetable"


def _button(hass, entry) -> bool | None:
    """Whether the reset button is available; None when not registered."""
    for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        if row.domain == "button" and row.unique_id.endswith("filter_reset"):
            state = hass.states.get(row.entity_id)
            return state is not None and state.state != STATE_UNAVAILABLE
    return None


async def test_the_reset_button_follows_the_live_reading(hass, mock_entry):
    """The AIM-H04N answers false while its filter has no use to reset."""
    resources = _load_device("airconditioner_aim_h04n_system_ac")
    assert resources[HREF][RESETABLE] == "false"
    with _reachable(resources):
        assert await hass.config_entries.async_setup(mock_entry.entry_id)
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][mock_entry.entry_id]
        seen = [_button(hass, mock_entry)]
        for value in ("true", "false", "true"):
            coordinator._observe.apply(HREF, {RESETABLE: value}, source="observe")
            coordinator._publish_data()
            await hass.async_block_till_done()
            seen.append(_button(hass, mock_entry))
    assert seen == [None, True, False, True]
