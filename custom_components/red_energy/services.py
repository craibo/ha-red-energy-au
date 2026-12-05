"""Red Energy integration services."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .coordinator import RedEnergyDataCoordinator
from .export import async_export_usage

_LOGGER = logging.getLogger(__name__)

# Service schemas
SERVICE_REFRESH_DATA_SCHEMA = vol.Schema({})

SERVICE_UPDATE_CREDENTIALS_SCHEMA = vol.Schema({
    vol.Required("username"): cv.string,
    vol.Required("password"): cv.string,
})

SERVICE_EXPORT_DATA_SCHEMA = vol.Schema({
    vol.Optional("format", default="json"): vol.In(["json", "csv"]),
    vol.Optional("days", default=30): vol.All(vol.Coerce(int), vol.Range(min=1, max=365)),
})


async def async_setup_services(hass: HomeAssistant) -> None:
    """Set up services for Red Energy integration."""
    
    async def async_refresh_data(call: ServiceCall) -> None:
        """Service call to manually refresh data for all coordinators."""
        _LOGGER.info("Manual data refresh requested")
        
        refresh_count = 0
        for entry_id, entry_data in hass.data[DOMAIN].items():
            coordinator: RedEnergyDataCoordinator = entry_data.get("coordinator")
            if coordinator:
                try:
                    await coordinator.async_refresh()
                    refresh_count += 1
                    _LOGGER.debug("Refreshed data for coordinator %s", entry_id)
                except Exception as err:
                    _LOGGER.error("Failed to refresh coordinator %s: %s", entry_id, err)
        
        _LOGGER.info("Completed manual refresh for %d coordinators", refresh_count)
    
    async def async_update_credentials(call: ServiceCall) -> None:
        """Service call to update credentials for a specific integration."""
        username = call.data["username"]
        password = call.data["password"]
        
        _LOGGER.info("Credential update requested")
        
        # Find coordinator matching the username
        updated = False
        for entry_id, entry_data in hass.data[DOMAIN].items():
            coordinator: RedEnergyDataCoordinator = entry_data.get("coordinator")
            if coordinator and coordinator.username == username:
                try:
                    success = await coordinator.async_refresh_credentials(
                        username, password
                    )
                    if success:
                        _LOGGER.info("Successfully updated credentials")
                        updated = True
                    else:
                        _LOGGER.error("Failed to validate new credentials")
                except Exception as err:
                    _LOGGER.error("Error updating credentials: %s", err)
                break
        
        if not updated:
            _LOGGER.warning("No matching coordinator found for that username")
    
    async def async_export_data(call: ServiceCall) -> None:
        """Service call to export usage data to a file."""
        export_format = call.data["format"]
        days = call.data["days"]

        _LOGGER.info("Data export requested: format=%s, days=%d", export_format, days)

        path, incomplete = await async_export_usage(hass, export_format, days)
        _LOGGER.info("Export written to %s", path)

        message = (
            f"The last {days} days of Red Energy usage were saved to:\n\n"
            f"`{path}`"
        )
        if incomplete:
            message += (
                "\n\nRed Energy did not return part of the requested period; "
                "see `unavailable_ranges` in a JSON export."
            )
        persistent_notification.async_create(
            hass,
            message,
            title="Red Energy Export Complete",
            notification_id="red_energy_export",
        )

    # Register services
    hass.services.async_register(
        DOMAIN, "refresh_data", async_refresh_data, schema=SERVICE_REFRESH_DATA_SCHEMA
    )
    
    hass.services.async_register(
        DOMAIN, "update_credentials", async_update_credentials, schema=SERVICE_UPDATE_CREDENTIALS_SCHEMA
    )
    
    # Admin only: it writes files into the config directory. Calls without a
    # user (automations) are still allowed.
    async_register_admin_service(
        hass, DOMAIN, "export_data", async_export_data, schema=SERVICE_EXPORT_DATA_SCHEMA
    )
    
    _LOGGER.info("Red Energy services registered successfully")


async def async_unload_services(hass: HomeAssistant) -> None:
    """Unload services when integration is removed."""
    services = ["refresh_data", "update_credentials", "export_data"]
    
    for service in services:
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)
    
    _LOGGER.info("Red Energy services unloaded successfully")