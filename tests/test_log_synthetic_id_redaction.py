"""A property with no ID from the API gets one built from its street address.
That ID is stored and used in unique_ids and device identifiers, so it can't
change - but it must not appear in logs. Nor may entity_ids, which Home
Assistant builds from the address-based device name.

Every value below is fake.
"""
from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

import custom_components.red_energy as integration
from custom_components.red_energy.api import RedEnergyAPIError
from custom_components.red_energy.button import async_setup_entry as async_setup_buttons
from custom_components.red_energy.const import DOMAIN
from custom_components.red_energy.coordinator import RedEnergyDataCoordinator
from custom_components.red_energy.data_validation import validate_properties_data
from custom_components.red_energy.device_manager import RedEnergyDeviceManager
from custom_components.red_energy.sensor import async_setup_entry as async_setup_sensors

SYNTHETIC_ID = "property_1_SENTINEL_STREET_9999"
ENTITY_ID = "sensor.1_sentinel_street_electricity_nmi"
RAW_NO_ID = {
    "address": {"street": "1 SENTINEL STREET", "suburb": "TESTVILLE", "postcode": "9999"},
    "consumers": [{"consumerNumber": "4000004", "utility": "E", "status": "ON", "meterType": "INTERVAL"}],
}


@pytest.fixture
def debug_logs(caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.red_energy")
    return caplog


def assert_no_address(caplog) -> None:
    assert caplog.records, "positive control: something is logged"
    rendered = "\n".join(record.getMessage() for record in caplog.records) + "\n" + caplog.text
    leaked = [line for line in rendered.splitlines() if "sentinel" in line.lower()]
    assert not leaked, f"address reached the log: {leaked[:3]}"


def _coordinator(selected_accounts) -> RedEnergyDataCoordinator:
    with patch("custom_components.red_energy.coordinator.async_get_clientsession"):
        coordinator = RedEnergyDataCoordinator(
            hass=MagicMock(),
            username="test@example.com",
            password="test_pass",
            selected_accounts=selected_accounts,
            services=["electricity"],
        )
    coordinator.api = AsyncMock()
    coordinator.api._access_token = "token"
    coordinator.api.get_customer_data = AsyncMock(return_value={"id": "1000001"})
    coordinator.api.get_properties = AsyncMock(return_value=[RAW_NO_ID])
    return coordinator


def test_stored_synthetic_id_is_unchanged(debug_logs):
    [validated] = validate_properties_data([RAW_NO_ID])

    assert validated["id"] == SYNTHETIC_ID
    assert_no_address(debug_logs)


@pytest.mark.asyncio
async def test_update_with_failing_service_does_not_log_synthetic_id(debug_logs):
    coordinator = _coordinator([SYNTHETIC_ID])
    coordinator.api.get_usage_data = AsyncMock(
        side_effect=RedEnergyAPIError(f"failed for {SYNTHETIC_ID}")  # also in the traceback
    )

    data = await coordinator._async_update_data_once()

    assert list(data["usage_data"]) == [SYNTHETIC_ID]
    assert "synthetic_account_" in debug_logs.text, "accounts stay distinguishable"
    assert "RedEnergyAPIError" in debug_logs.text, "traceback is still logged"
    assert_no_address(debug_logs)


@pytest.mark.asyncio
async def test_no_matching_account_error_omits_synthetic_id(debug_logs):
    coordinator = _coordinator(["1000001"])

    with pytest.raises(UpdateFailed) as exc:
        await coordinator._async_update_data_once()

    assert "SENTINEL" not in str(exc.value), "HA logs this message itself"
    assert_no_address(debug_logs)


@pytest.mark.asyncio
async def test_stored_synthetic_id_is_not_logged_during_setup(debug_logs):
    # A stored ID the API no longer returns: only the config entry knows it.
    stored = "property_2_SENTINEL_AVENUE_9999"
    entry = MagicMock()
    entry.data = {"username": "test@example.com", "selected_accounts": [stored]}
    coordinator = MagicMock()
    coordinator.async_config_entry_first_refresh = AsyncMock(side_effect=UpdateFailed("down"))

    with patch.object(integration, "RedEnergyDataCoordinator", return_value=coordinator), patch(
        "custom_components.red_energy.state_manager.RedEnergyStateManager"
    ) as state_manager, patch("custom_components.red_energy.device_manager.RedEnergyDeviceManager"):
        state_manager.return_value.async_load_states = AsyncMock()
        with pytest.raises(Exception):
            await integration.async_setup_entry(MagicMock(), entry)

    assert_no_address(debug_logs)


@pytest.mark.asyncio
async def test_stored_synthetic_id_is_not_logged_during_migration(debug_logs):
    stored = "property_3_SENTINEL_ROAD_9999"
    entry = MagicMock()
    entry.version = 3
    entry.data = {"selected_accounts": [stored]}

    async def migrate(self, config_entry):
        logging.getLogger("custom_components.red_energy.config_migration").info(
            "Current selected_accounts: %s", config_entry.data["selected_accounts"]
        )
        return True

    with patch(
        "custom_components.red_energy.config_migration.RedEnergyConfigMigrator.async_migrate_config_entry",
        migrate,
    ):
        await integration.async_migrate_entry(MagicMock(), entry)

    assert_no_address(debug_logs)


def _registry_entry(unique_id):
    entry = MagicMock()
    entry.entity_id = ENTITY_ID
    entry.unique_id = unique_id
    entry.platform = DOMAIN
    entry.device_id = "gone"
    return entry


@pytest.mark.asyncio
@pytest.mark.parametrize("setup", [async_setup_sensors, async_setup_buttons], ids=["sensor", "button"])
async def test_platform_setup_does_not_log_entity_ids(debug_logs, setup):
    coordinator = MagicMock()
    coordinator.get_service_metadata = MagicMock(return_value=None)
    config_entry = MagicMock()
    config_entry.entry_id = "entry1"
    config_entry.options = {}
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry1": {
        "coordinator": coordinator,
        "selected_accounts": ["1000001"],
        "services": ["electricity"],
    }}}
    existing = _registry_entry("red_energy_entry1_2000002_electricity_nmi")
    registry = MagicMock()
    registry.entities.values.return_value = [existing]
    module = setup.__module__

    with patch(f"{module}.er.async_get", return_value=registry), patch(
        "custom_components.red_energy.sensor.er.async_entries_for_config_entry",
        return_value=[existing],
    ):
        await setup(hass, config_entry, MagicMock())

    assert_no_address(debug_logs)


@pytest.mark.asyncio
async def test_orphan_cleanup_does_not_log_entity_ids(debug_logs):
    manager = RedEnergyDeviceManager.__new__(RedEnergyDeviceManager)
    manager.config_entry = MagicMock()
    manager._entity_registry = MagicMock()
    manager._device_registry = MagicMock()

    with patch(
        "custom_components.red_energy.device_manager.er.async_entries_for_config_entry",
        return_value=[_registry_entry("red_energy_entry1_2000002_electricity_nmi")],
    ), patch(
        "custom_components.red_energy.device_manager.dr.async_entries_for_config_entry",
        return_value=[],
    ):
        assert await manager.async_cleanup_orphaned_entities() == 1

    assert_no_address(debug_logs)


@pytest.mark.asyncio
async def test_sensor_rename_migration_does_not_log_entity_ids(debug_logs):
    from custom_components.red_energy.config_migration import RedEnergyConfigMigrator

    with patch(
        "homeassistant.helpers.entity_registry.async_get", return_value=MagicMock()
    ), patch(
        "homeassistant.helpers.entity_registry.async_entries_for_config_entry",
        return_value=[_registry_entry("red_energy_entry1_2000002_electricity_total_cost")],
    ):
        await RedEnergyConfigMigrator(MagicMock())._migrate_v9_to_v10(MagicMock())

    assert "unique_id" in debug_logs.text, "positive control: the rename is logged"
    assert_no_address(debug_logs)


def test_every_module_logger_redacts_synthetic_ids():
    from custom_components.red_energy.data_validation import SYNTHETIC_ID_FILTER

    package = Path(integration.__file__).parent
    for path in package.glob("*.py"):
        if "getLogger(__name__)" not in path.read_text():
            continue
        name = integration.__name__ if path.stem == "__init__" else f"{integration.__name__}.{path.stem}"
        assert SYNTHETIC_ID_FILTER in logging.getLogger(name).filters, name
