"""The Red Energy integration."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import UpdateFailed

from .const import (
    AUTH_METHOD_PASSWORD,
    CLIENT_ID,
    CONF_AUTH_METHOD,
    CONF_REFRESH_TOKEN,
    DATA_SELECTED_ACCOUNTS,
    DOMAIN,
    SERVICE_TYPE_ELECTRICITY,
)
from .coordinator import RedEnergyDataCoordinator
from .data_validation import install_log_redaction, register_property_id
from .services import async_setup_services

if TYPE_CHECKING:
    pass

_LOGGER = logging.getLogger(__name__)
install_log_redaction(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BUTTON]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services.

    Here rather than per entry, so that update_credentials is there to fix an
    entry that can't load.
    """
    await async_setup_services(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate config entry to current version."""
    from .config_migration import RedEnergyConfigMigrator
    
    # Stored IDs may be address-derived; register before anything logs them.
    for account_id in entry.data.get(DATA_SELECTED_ACCOUNTS, []):
        register_property_id(account_id)
    
    _LOGGER.info("Migrating Red Energy config entry from version %s", entry.version)
    
    migrator = RedEnergyConfigMigrator(hass)
    migration_success = await migrator.async_migrate_config_entry(entry)
    
    if migration_success:
        _LOGGER.info("Successfully migrated config entry to version %s", entry.version)
    else:
        _LOGGER.error("Failed to migrate config entry")
    
    return migration_success


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Red Energy from a config entry."""
    _LOGGER.debug("Setting up Red Energy integration for entry %s", entry.entry_id)
    
    # Extract configuration
    username = entry.data[CONF_USERNAME]
    # Browser sign-in entries (issue #103) store a refresh token, not a password.
    password = entry.data.get(CONF_PASSWORD, "")
    auth_method = entry.data.get(CONF_AUTH_METHOD, AUTH_METHOD_PASSWORD)
    selected_accounts = entry.data.get(DATA_SELECTED_ACCOUNTS, [])
    services = entry.data.get("services", [SERVICE_TYPE_ELECTRICITY])
    for account_id in selected_accounts:
        register_property_id(account_id)
    
    _LOGGER.debug(
        "Configuration: accounts=%s, services=%s",
        selected_accounts,
        services
    )
    
    # Import Stage 5 components dynamically to avoid circular imports
    from .state_manager import RedEnergyStateManager  
    from .device_manager import RedEnergyDeviceManager
    
    # Initialize Stage 5 components
    state_manager = RedEnergyStateManager(hass)
    await state_manager.async_load_states()
    
    device_manager = RedEnergyDeviceManager(hass, entry)
    
    # Create data coordinator
    coordinator = RedEnergyDataCoordinator(
        hass,
        username,
        password,
        selected_accounts,
        services,
        config_entry=entry,
        auth_method=auth_method,
        refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
    )
    
    # Test initial data fetch
    try:
        await coordinator.async_config_entry_first_refresh()
    except UpdateFailed as err:
        _LOGGER.error("Failed to set up Red Energy integration: %s", err)
        raise ConfigEntryNotReady(f"Failed to connect to Red Energy: {err}") from err
    
    # Set up devices
    devices = await device_manager.async_setup_devices(
        coordinator.data, selected_accounts, services
    )
    
    # Store coordinator and Stage 5 components
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "username": username,
        "selected_accounts": selected_accounts,
        "services": services,
        "state_manager": state_manager,
        "device_manager": device_manager,
        "devices": devices,
    }
    
    # Set up platforms
    _LOGGER.info("Setting up platforms: %s", PLATFORMS)
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _LOGGER.info("Successfully set up platforms: %s", PLATFORMS)
    except Exception as err:
        _LOGGER.error("Failed to set up platforms: %s", err, exc_info=True)
        raise
    
    _LOGGER.info(
        "Red Energy integration setup complete for %s accounts with %s services",
        len(selected_accounts),
        len(services)
    )
    
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.debug("Unloading Red Energy integration for entry %s", entry.entry_id)
    
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    
    if unload_ok:
        # Clean up stored data
        entry_data = hass.data[DOMAIN].pop(entry.entry_id)
        
        # Clean up Stage 5 components
        if "state_manager" in entry_data:
            state_manager = entry_data["state_manager"]
            await state_manager.async_save_states()
        
        if "device_manager" in entry_data:
            device_manager = entry_data["device_manager"]
            await device_manager.async_cleanup_orphaned_entities()
        
        # Stop coordinator. Without this, its scheduled refresh timer keeps
        # running after unload - if it fires (or is already mid-authenticate)
        # while a fresh coordinator is being set up for the same reload, both
        # race authenticate() on the same shared aiohttp session, breaking
        # the Okta redirect ("No redirect location found in authorization
        # response") until the next full Home Assistant restart clears it.
        if "coordinator" in entry_data:
            coordinator = entry_data["coordinator"]
            await coordinator.async_shutdown()


        # Remove domain data if empty
        if not hass.data[DOMAIN]:
            hass.data.pop(DOMAIN)
        
        _LOGGER.debug("Red Energy integration unloaded successfully")
    
    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload config entry."""
    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry)