"""Red Energy integration services."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_register_admin_service

from .api import RedEnergyAPI, RedEnergyAPIError, RedEnergyAuthError
from .const import AUTH_METHOD_PASSWORD, CONF_AUTH_METHOD, DOMAIN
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


def _password_entries(hass: HomeAssistant, username: str) -> list[ConfigEntry]:
    """Return the password sign-in entries set up with this username.

    Errors raised here are shown to the caller and can be logged by Home
    Assistant, so they never quote the username.
    """
    wanted = username.strip().lower()
    matching = [
        entry for entry in hass.config_entries.async_entries(DOMAIN)
        if str(entry.data.get(CONF_USERNAME, "")).strip().lower() == wanted
    ]
    entries = [
        entry for entry in matching
        if entry.data.get(CONF_AUTH_METHOD, AUTH_METHOD_PASSWORD) == AUTH_METHOD_PASSWORD
    ]
    if entries:
        return entries
    if matching:
        raise ServiceValidationError(
            "This account uses browser sign-in, which has no password. "
            "Use the Re-authenticate notification instead."
        )
    raise ServiceValidationError("No Red Energy integration is set up with that username")


async def _async_update_password(hass: HomeAssistant, username: str, password: str) -> None:
    """Check a new password with Red Energy and, only if it works, save it.

    Matching entries share one Red Energy login, so the password is checked
    once and then saved to all of them, or to none.
    """
    entries = _password_entries(hass, username)
    coordinators: dict[str, RedEnergyDataCoordinator] = {
        entry.entry_id: hass.data[DOMAIN][entry.entry_id]["coordinator"]
        for entry in entries
        if entry.entry_id in hass.data.get(DOMAIN, {})
    }
    # Prefer a running client: it picks up the new tokens.
    entry = next((item for item in entries if item.entry_id in coordinators), entries[0])
    try:
        if entry.entry_id in coordinators:
            await coordinators[entry.entry_id].async_refresh_credentials(
                entry.data[CONF_USERNAME], password
            )
        else:
            # Setup failed, so there is no running client to check with.
            api = RedEnergyAPI(async_get_clientsession(hass))
            await api.authenticate(entry.data[CONF_USERNAME], password)
    except RedEnergyAuthError as err:
        raise HomeAssistantError(
            "Red Energy rejected the new password. The saved credentials are unchanged."
        ) from err
    except RedEnergyAPIError as err:
        raise HomeAssistantError(
            "Could not reach Red Energy to check the new password. "
            "The saved credentials are unchanged."
        ) from err

    # No awaits until every entry is saved.
    for entry in entries:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PASSWORD: password}
        )
        if entry.entry_id in coordinators:
            coordinators[entry.entry_id].password = password
        _LOGGER.info("Saved new credentials for config entry %s", entry.entry_id)

    for entry in entries:
        if entry.entry_id in coordinators:
            await coordinators[entry.entry_id].async_request_refresh()
        else:
            hass.config_entries.async_schedule_reload(entry.entry_id)


async def async_setup_services(hass: HomeAssistant) -> None:
    """Set up services for Red Energy integration."""
    export_lock = asyncio.Lock()
    
    async def async_refresh_data(call: ServiceCall) -> None:
        """Service call to manually refresh data for all coordinators."""
        _LOGGER.info("Manual data refresh requested")
        if not hass.data.get(DOMAIN):
            raise ServiceValidationError("No Red Energy integration is loaded")

        refresh_count = 0
        for entry_id, entry_data in list(hass.data[DOMAIN].items()):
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
        """Service call to update the password of a password sign-in entry."""
        _LOGGER.info("Credential update requested")
        await _async_update_password(hass, call.data["username"], call.data["password"])

    async def async_export_data(call: ServiceCall) -> None:
        """Service call to export usage data to a file."""
        export_format = call.data["format"]
        days = call.data["days"]

        _LOGGER.info("Data export requested: format=%s, days=%d", export_format, days)

        # One at a time: each can make many API requests. Nothing awaits
        # between the check and taking the lock.
        if export_lock.locked():
            raise ServiceValidationError("A Red Energy export is already running")
        async with export_lock:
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
    
    # Admin only: it changes the saved sign-in.
    async_register_admin_service(
        hass, DOMAIN, "update_credentials", async_update_credentials,
        schema=SERVICE_UPDATE_CREDENTIALS_SCHEMA,
    )
    
    # Admin only: it writes files into the config directory. Calls without a
    # user (automations) are still allowed.
    async_register_admin_service(
        hass, DOMAIN, "export_data", async_export_data, schema=SERVICE_EXPORT_DATA_SCHEMA
    )
    
    _LOGGER.info("Red Energy services registered successfully")
