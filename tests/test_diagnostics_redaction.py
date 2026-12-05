"""Diagnostics downloads get attached to public GitHub issues, so they must
not carry the customer's name, email, phone, address, account or consumer
numbers, or tokens - in values, dict keys or error text.

Every value below is fake.
"""
from __future__ import annotations

from datetime import datetime, timedelta
import json
from unittest.mock import MagicMock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.red_energy.api import RedEnergyAPIError
from custom_components.red_energy.const import DOMAIN
from custom_components.red_energy.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)

FAKE_NAME = "Sentinel Q Personname"
FAKE_EMAIL = "sentinel.person@sentinel-domain.example"
FAKE_PHONE = "0499 000 999"
FAKE_ADDRESS = "1 Sentinel Street, Testville"
ACCOUNT_ID = "3000003.2000002"
SYNTHETIC_ID = "property_1_Sentinel_Street_9999"
CONSUMER_NUMBER = "4000004"
ACCESS_TOKEN = "access-SECRET-1"

PERSONAL_VALUES = (
    FAKE_NAME,
    FAKE_EMAIL,
    "sentinel.person",
    "sentinel-domain",
    FAKE_PHONE,
    FAKE_PHONE[:3],
    "Sentinel",
    "3000003",
    "2000002",
    CONSUMER_NUMBER,
    ACCESS_TOKEN,
)

ENTRY_ID = "entry_abc"


def _property(property_id: str) -> dict:
    return {
        "id": property_id,
        "name": FAKE_ADDRESS,
        "services": [{"type": "electricity", "consumer_number": CONSUMER_NUMBER, "active": True}],
    }


def _usage(property_id: str) -> dict:
    return {
        "property": _property(property_id),
        "services": {
            "electricity": {
                "consumer_number": CONSUMER_NUMBER,
                "usage_data": {
                    "consumer_number": CONSUMER_NUMBER,
                    "total_usage": 12.5,
                    "total_cost": 3.5,
                    "usage_data": [{"date": "2026-01-01", "usage": 12.5, "cost": 3.5}],
                },
                "last_updated": "2026-01-02T00:00:00",
            }
        },
    }


def _setup(last_exception: Exception | None = None):
    coordinator = MagicMock()
    coordinator.last_update_success = last_exception is None
    coordinator.last_exception = last_exception
    coordinator.update_interval = timedelta(minutes=30)
    coordinator.api._access_token = ACCESS_TOKEN
    coordinator.api._token_expires = datetime(2026, 1, 1)
    usage = {pid: _usage(pid) for pid in (ACCOUNT_ID, SYNTHETIC_ID)}
    coordinator.data = {
        "customer": {"id": "1000001", "name": FAKE_NAME, "email": FAKE_EMAIL, "phone": FAKE_PHONE},
        "properties": [_property(ACCOUNT_ID), _property(SYNTHETIC_ID)],
        "usage_data": usage,
        "last_update": "2026-01-02T00:00:00",
    }
    coordinator.get_property_data = usage.get

    entry = MagicMock()
    entry.entry_id = ENTRY_ID
    entry.title = f"{FAKE_NAME} (2 properties)"
    entry.unique_id = FAKE_EMAIL
    entry.version = 11
    hass = MagicMock()
    hass.data = {DOMAIN: {ENTRY_ID: {
        "coordinator": coordinator,
        "selected_accounts": [ACCOUNT_ID, SYNTHETIC_ID],
        "services": ["electricity"],
    }}}
    return hass, entry


def _device(property_id: str):
    device = MagicMock()
    device.identifiers = {(DOMAIN, property_id)}
    return device


def assert_redacted(result: dict) -> None:
    rendered = json.dumps(result)
    leaked = [value for value in PERSONAL_VALUES if value in rendered]
    assert not leaked, f"personal data in diagnostics: {leaked}"


def _failed_update() -> UpdateFailed:
    cause = RedEnergyAPIError(f"rejected for consumer {CONSUMER_NUMBER} {FAKE_EMAIL}")
    error = UpdateFailed(f"API error: {cause}; selected {ACCOUNT_ID}, {SYNTHETIC_ID}")
    error.__cause__ = cause
    return error


@pytest.mark.asyncio
async def test_config_entry_diagnostics_carry_no_personal_data():
    hass, entry = _setup()

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert_redacted(result)


@pytest.mark.asyncio
async def test_config_entry_diagnostics_keep_accounts_correlatable():
    hass, entry = _setup()

    result = await async_get_config_entry_diagnostics(hass, entry)

    aliases = result["integration_info"]["selected_accounts"]
    assert len(set(aliases)) == 2
    assert [prop["id"] for prop in result["properties"]] == aliases
    assert list(result["usage_summary"]) == aliases
    assert result["usage_summary"][aliases[0]]["electricity"]["total_usage"] == 12.5


@pytest.mark.asyncio
async def test_diagnostics_report_error_type_not_error_text():
    hass, entry = _setup(last_exception=_failed_update())

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["coordinator_info"]["last_exception"] == "UpdateFailed <- RedEnergyAPIError"
    assert_redacted(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("property_id", [ACCOUNT_ID, SYNTHETIC_ID])
async def test_device_diagnostics_carry_no_personal_data(property_id):
    hass, entry = _setup()

    result = await async_get_device_diagnostics(hass, entry, _device(property_id))

    assert result["services_data"]["electricity"]["total_usage"] == 12.5
    assert_redacted(result)


@pytest.mark.asyncio
async def test_device_diagnostics_missing_property_error_omits_id():
    hass, entry = _setup()

    result = await async_get_device_diagnostics(hass, entry, _device("property_9_Sentinel_Road"))

    assert "error" in result
    assert_redacted(result)
