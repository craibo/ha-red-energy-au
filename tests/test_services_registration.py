"""Services exist whether or not a config entry has loaded."""
from __future__ import annotations

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized

from custom_components.red_energy.const import DOMAIN

from tests.real_hass import FAKE_EMAIL, add_entry

pytestmark = pytest.mark.asyncio

SERVICES = ("refresh_data", "update_credentials", "export_data")
NEW_CREDENTIALS = {"username": FAKE_EMAIL, "password": "new-password-123"}


async def _call(hass, service, data=None, context=None):
    await hass.services.async_call(DOMAIN, service, data or {}, blocking=True, context=context)
    await hass.async_block_till_done()


async def _entry_with_changed_password(hass, red_energy):
    """The only entry, failing setup because the saved password is out of date."""
    red_energy.password = NEW_CREDENTIALS["password"]
    return await add_entry(hass, expect_loaded=False)


async def test_only_entry_failing_setup_can_be_fixed(real_hass, red_energy):
    entry = await _entry_with_changed_password(real_hass, red_energy)
    assert all(real_hass.services.has_service(DOMAIN, name) for name in SERVICES)

    await _call(real_hass, "update_credentials", NEW_CREDENTIALS)

    assert entry.data["password"] == NEW_CREDENTIALS["password"]
    assert entry.state is ConfigEntryState.LOADED


async def test_calls_with_no_loaded_entry_fail_clearly(real_hass, red_energy):
    await _entry_with_changed_password(real_hass, red_energy)

    with pytest.raises(ServiceValidationError, match="loaded"):
        await _call(real_hass, "refresh_data")
    with pytest.raises(HomeAssistantError, match="no Red Energy data"):
        await _call(real_hass, "export_data")


async def test_admin_is_still_required_with_no_loaded_entry(real_hass, red_energy):
    await _entry_with_changed_password(real_hass, red_energy)
    await real_hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    user = await real_hass.auth.async_create_user("Guest", group_ids=[GROUP_ID_USER])

    for service, data in (("update_credentials", NEW_CREDENTIALS), ("export_data", {})):
        with pytest.raises(Unauthorized):
            await _call(real_hass, service, data, context=Context(user_id=user.id))


async def test_services_survive_unload_and_removal(real_hass, red_energy):
    entry = await add_entry(real_hass)
    assert await real_hass.config_entries.async_unload(entry.entry_id)

    assert all(real_hass.services.has_service(DOMAIN, name) for name in SERVICES)
    with pytest.raises(ServiceValidationError):
        await _call(real_hass, "refresh_data")

    await real_hass.config_entries.async_remove(entry.entry_id)

    with pytest.raises(ServiceValidationError):
        await _call(real_hass, "update_credentials", NEW_CREDENTIALS)
