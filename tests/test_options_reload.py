"""Changing options takes effect without a manual reload."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.red_energy import sensor
from custom_components.red_energy.const import DOMAIN

from tests.real_hass import ACCOUNT, add_entry, raw_property

pytestmark = pytest.mark.asyncio

OPTIONS = {
    "accounts": [ACCOUNT],
    "scan_interval": "30min",
    "enable_advanced_sensors": False,
    "import_statistics": False,
}


def _advanced(hass, entry):
    """The daily average sensor's registry entry, if registered."""
    registry = er.async_get(hass)
    unique_id = f"{DOMAIN}_{entry.entry_id}_{ACCOUNT}_electricity_daily_average"
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
    return registry.async_get(entity_id) if entity_id else None


async def _submit(hass, entry, **changes):
    form = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {**OPTIONS, **changes}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()


def _count_reloads(hass):
    return patch.object(
        hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload
    )


async def test_advanced_sensors_toggle_applies_without_manual_reload(real_hass, red_energy):
    entry = await add_entry(real_hass, options=dict(OPTIONS))
    assert _advanced(real_hass, entry) is None

    await _submit(real_hass, entry, enable_advanced_sensors=True)
    enabled = _advanced(real_hass, entry)
    assert enabled is not None
    assert real_hass.states.get(enabled.entity_id).state != "unavailable"
    er.async_get(real_hass).async_update_entity(enabled.entity_id, name="My average")

    # Turning them off removes them rather than leaving them unavailable...
    await _submit(real_hass, entry, enable_advanced_sensors=False)
    assert _advanced(real_hass, entry) is None
    assert real_hass.states.get(enabled.entity_id) is None

    # ...and Home Assistant restores the customisations if they come back.
    await _submit(real_hass, entry, enable_advanced_sensors=True)
    restored = _advanced(real_hass, entry)
    assert (restored.entity_id, restored.name) == (enabled.entity_id, "My average")


async def test_unchanged_options_do_not_reload(real_hass, red_energy):
    entry = await add_entry(real_hass, options=dict(OPTIONS))

    with _count_reloads(real_hass) as reload:
        await _submit(real_hass, entry)

    reload.assert_not_called()


async def test_changed_options_reload_once_even_with_an_account_change(real_hass, red_energy):
    red_energy.properties = [raw_property(), raw_property("2000002", consumer="4000004")]
    entry = await add_entry(real_hass, options=dict(OPTIONS))

    with _count_reloads(real_hass) as reload:
        await _submit(
            real_hass, entry, accounts=[ACCOUNT, "2000002"], enable_advanced_sensors=True
        )

    reload.assert_called_once_with(entry.entry_id)
    coordinator = real_hass.data[DOMAIN][entry.entry_id]["coordinator"]
    assert set(coordinator.data["usage_data"]) == {ACCOUNT, "2000002"}
    assert _advanced(real_hass, entry) is not None


async def test_account_change_reloads_when_stored_options_are_unchanged(real_hass, red_energy):
    """The saved options can already list accounts the entry data doesn't."""
    red_energy.properties = [raw_property(), raw_property("2000002", consumer="4000004")]
    both = [ACCOUNT, "2000002"]
    entry = await add_entry(real_hass, options={**OPTIONS, "accounts": both})

    with _count_reloads(real_hass) as reload:
        await _submit(real_hass, entry, accounts=both)

    reload.assert_called_once_with(entry.entry_id)
    assert entry.data["selected_accounts"] == both


async def test_data_only_update_does_not_reload(real_hass, red_energy):
    """The coordinator saves rotated refresh tokens to the entry data."""
    entry = await add_entry(real_hass, data={
        "username": "test@example.com", "auth_method": "browser",
        "refresh_token": "token-1", "selected_accounts": [ACCOUNT],
        "services": ["electricity"],
    }, options=dict(OPTIONS))
    coordinator = real_hass.data[DOMAIN][entry.entry_id]["coordinator"]

    with _count_reloads(real_hass) as reload:
        coordinator._async_persist_refresh_token("token-2")
        await real_hass.async_block_till_done()

    assert entry.data["refresh_token"] == "token-2"
    reload.assert_not_called()
    assert not entry.update_listeners


async def test_buttons_keep_their_customisations_across_a_reload(real_hass, red_energy):
    """Reloading, now automatic, must not lose a button's customisations."""
    entry = await add_entry(real_hass, options=dict(OPTIONS))
    registry = er.async_get(real_hass)
    unique_id = f"{entry.entry_id}_{ACCOUNT}_refresh_metadata"
    entity_id = registry.async_get_entity_id("button", DOMAIN, unique_id)
    registry.async_update_entity(entity_id, new_entity_id="button.my_refresh")

    await _submit(real_hass, entry, enable_advanced_sensors=True)

    assert registry.async_get_entity_id("button", DOMAIN, unique_id) == "button.my_refresh"
    assert real_hass.states.get("button.my_refresh") is not None


async def test_sensor_cleanup_leaves_other_platforms_alone(real_hass, red_energy):
    """Platforms set up in no fixed order, so the button may already exist."""
    entry = await add_entry(real_hass, options=dict(OPTIONS))
    registry = er.async_get(real_hass)
    unique_id = f"{entry.entry_id}_{ACCOUNT}_refresh_metadata"
    assert registry.async_get_entity_id("button", DOMAIN, unique_id)

    await sensor.async_setup_entry(real_hass, entry, lambda entities: None)

    assert registry.async_get_entity_id("button", DOMAIN, unique_id)
