"""A real (not mocked) Home Assistant instance running the integration.

Only the Red Energy API calls are faked. Use these fixtures where a MagicMock
hass would hide a bug. All account data here is made up.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from types import MappingProxyType
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from homeassistant import config_entries, loader
from homeassistant.auth import auth_manager_from_config
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry,
    category_registry,
    device_registry,
    entity,
    entity_registry,
    floor_registry,
    frame,
    issue_registry,
    label_registry,
    translation,
)
from homeassistant.util import dt as dt_util

from custom_components.red_energy import config_flow, coordinator, services
from custom_components.red_energy.api import RedEnergyAPI
from custom_components.red_energy.config_migration import CURRENT_CONFIG_VERSION
from custom_components.red_energy.const import DOMAIN

FAKE_EMAIL = "test@example.com"
FAKE_PASSWORD = "old-password"
ACCOUNT = "1000001"
CONSUMER = "3000003"
CUSTOMER = {
    "id": "5000005",
    "name": "Pat Placeholder",
    "email": FAKE_EMAIL,
    "phone": "0400000000",
    "dateOfBirth": "1900-01-01",
}
PERSONAL_VALUES = (
    "Pat Placeholder", FAKE_EMAIL, "0400000000", "1900-01-01",
    "Example Street", "Testville",
)


def raw_property(account: str = ACCOUNT, utility: str = "E", consumer: str = CONSUMER) -> dict:
    return {
        "accountNumber": account,
        "name": "1 Example Street, Testville",
        "address": {"house": "1", "street": "Example Street", "suburb": "Testville",
                    "state": "NSW", "postcode": "2000"},
        "consumers": [
            {"consumerNumber": consumer, "utility": utility, "status": "ON",
             "meterType": "INTERVAL", "lastBillDate": (dt_util.now().date() - timedelta(days=20)).isoformat()}
        ],
    }


class FakeRedEnergy:
    """Stands in for the Red Energy service behind RedEnergyAPI's methods."""

    def __init__(self) -> None:
        self.password = FAKE_PASSWORD
        self.auth_error: Exception | None = None
        self.properties = [raw_property()]
        self.usage_requests: list[tuple[str, date, date]] = []
        self.authenticated_with: list[str] = []

    def day(self, day: date) -> dict:
        return {
            "usageDate": day.isoformat(),
            "halfHours": [{
                "intervalStart": f"{day.isoformat()}T00:00:00+10:00",
                "primaryConsumptionTariffComponent": "OFFPEAK",
                "consumptionKwh": 1.5,
                "generationKwh": 0.0,
                "consumptionDollar": 0.4,
                "generationDollar": 0.0,
            }],
            "consumptionDollar": 0.4,
            "generationDollar": 0.0,
        }


@pytest.fixture
def red_energy(monkeypatch):
    """Fake the Red Energy API at the RedEnergyAPI method boundary."""
    fake = FakeRedEnergy()

    async def authenticate(api, username, password):
        if fake.auth_error is not None:
            raise fake.auth_error
        if password != fake.password:
            from custom_components.red_energy.api import RedEnergyAuthError
            raise RedEnergyAuthError("Okta authentication failed with HTTP 401")
        fake.authenticated_with.append(password)
        api._access_token = f"token-for-{password}"
        return True

    async def authenticate_with_refresh_token(api, refresh_token):
        api._access_token = "token-from-refresh"
        api._refresh_token = refresh_token
        return True

    async def get_customer_data(api):
        return dict(CUSTOMER)

    async def get_properties(api):
        return fake.properties

    async def get_usage_data(api, consumer_number, from_date, to_date):
        first, last = _as_date(from_date), _as_date(to_date)
        fake.usage_requests.append((consumer_number, first, last))
        # Ascending, like the real API; nothing is published for today yet.
        last = min(last, dt_util.now().date() - timedelta(days=1))
        raw = [fake.day(first + timedelta(days=n)) for n in range((last - first).days + 1)]
        return api._transform_usage_data(raw, consumer_number, from_date, to_date)

    # No network: every Red Energy call below is faked, so the session is unused.
    for module in (coordinator, config_flow, services):
        monkeypatch.setattr(module, "async_get_clientsession", lambda hass: MagicMock())
    monkeypatch.setattr(RedEnergyAPI, "authenticate", authenticate)
    monkeypatch.setattr(RedEnergyAPI, "authenticate_with_refresh_token", authenticate_with_refresh_token)
    monkeypatch.setattr(RedEnergyAPI, "get_customer_data", get_customer_data)
    monkeypatch.setattr(RedEnergyAPI, "get_properties", get_properties)
    monkeypatch.setattr(RedEnergyAPI, "get_usage_data", get_usage_data)
    return fake


def _as_date(value: date) -> date:
    return value.date() if isinstance(value, datetime) else value


@pytest_asyncio.fixture
async def real_hass(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    hass.config.skip_pip = True
    frame.async_setup(hass)
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    translation.async_setup(hass)
    entity.async_setup(hass)
    for registry in (device_registry, entity_registry):
        if hasattr(registry, "async_setup"):
            registry.async_setup(hass)
    for registry in (
        area_registry, floor_registry, label_registry, category_registry,
        issue_registry, device_registry, entity_registry,
    ):
        await registry.async_load(hass)
    hass.auth = await auth_manager_from_config(hass, [], [])
    await hass.async_start()
    yield hass
    for entry in hass.config_entries.async_entries(DOMAIN):
        await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_stop(force=True)


async def add_entry(
    hass: HomeAssistant,
    *,
    data: dict | None = None,
    options: dict | None = None,
    unique_id: str = FAKE_EMAIL,
    expect_loaded: bool = True,
) -> config_entries.ConfigEntry:
    """Add a config entry and let Home Assistant set it up."""
    entry = config_entries.ConfigEntry(
        data=data if data is not None else {
            "username": FAKE_EMAIL,
            "password": FAKE_PASSWORD,
            "auth_method": "password",
            "selected_accounts": [ACCOUNT],
            "services": ["electricity", "gas"],
        },
        discovery_keys=MappingProxyType({}),
        domain=DOMAIN,
        minor_version=1,
        options=options or {},
        source=config_entries.SOURCE_USER,
        subentries_data=None,
        title="Pat Placeholder",
        unique_id=unique_id,
        version=CURRENT_CONFIG_VERSION,
    )
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    assert (entry.state is config_entries.ConfigEntryState.LOADED) == expect_loaded
    return entry
