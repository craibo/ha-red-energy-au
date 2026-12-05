"""Red Energy sensor platform."""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_LATITUDE, ATTR_LONGITUDE, UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import (
    CONF_ENABLE_ADVANCED_SENSORS,
    DOMAIN,
    SENSOR_TYPE_ADDRESS,
    SENSOR_TYPE_ARREARS,
    SENSOR_TYPE_BALANCE,
    SENSOR_TYPE_BILLING_FREQUENCY,
    SENSOR_TYPE_BILLING_PERIOD_SERVICE_CHARGE,
    SENSOR_TYPE_CHARGE_CLASS,
    SENSOR_TYPE_CL2_COST,
    SENSOR_TYPE_CL2_ENERGY,
    SENSOR_TYPE_CORRECTED_OFFPEAK_IMPORT,
    SENSOR_TYPE_CORRECTED_PEAK_IMPORT,
    SENSOR_TYPE_CORRECTED_SHOULDER_IMPORT,
    SENSOR_TYPE_CURRENT_PERIOD_EXPORT_CREDIT,
    SENSOR_TYPE_CURRENT_PERIOD_EXPORT_USAGE,
    SENSOR_TYPE_CURRENT_PERIOD_IMPORT_COST,
    SENSOR_TYPE_CURRENT_PERIOD_IMPORT_USAGE,
    SENSOR_TYPE_CURRENT_PERIOD_NET_COST,
    SENSOR_TYPE_CURRENT_PERIOD_DEMAND_CHARGE,
    SENSOR_TYPE_BILLED_USAGE,
    SENSOR_TYPE_BILLED_AVERAGE_DAILY_USAGE,
    SENSOR_TYPE_BILLED_AVERAGE_DAILY_COST,
    SENSOR_TYPE_PREVIOUS_READ,
    SENSOR_TYPE_CURRENT_READ,
    SENSOR_TYPE_DAILY_AVERAGE,
    SENSOR_TYPE_DISTRIBUTOR,
    SENSOR_TYPE_EFFICIENCY,
    SENSOR_TYPE_JURISDICTION,
    SENSOR_TYPE_LAST_BILL_DATE,
    SENSOR_TYPE_METER_TYPE,
    SENSOR_TYPE_MONTHLY_AVERAGE,
    SENSOR_TYPE_NEXT_BILL_DATE,
    SENSOR_TYPE_NMI,
    SENSOR_TYPE_PAYMENT_TYPE,
    SENSOR_TYPE_PEAK_USAGE,
    SENSOR_TYPE_PLAN_NAME,
    SENSOR_TYPE_PRODUCT_NAME,
    SENSOR_TYPE_PROJECTED_CHARGES,
    SENSOR_TYPE_PROJECTED_NET_COST,
    SENSOR_TYPE_RATE_PREFIX,
    SENSOR_TYPE_RECONSTRUCTED_IMPORT_COST,
    SENSOR_TYPE_SOLAR,
    SENSOR_TYPE_STATUS,
    SERVICE_TYPE_ELECTRICITY,
    SERVICE_TYPE_GAS,
)
from .cl2_inference import resolve_rate_roles
from .coordinator import RedEnergyDataCoordinator, service_has_interval_usage

if TYPE_CHECKING:
    pass

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Red Energy sensors based on a config entry."""
    _LOGGER.debug("Setting up Red Energy sensors for config entry %s", config_entry.entry_id)
    
    entry_data = hass.data[DOMAIN][config_entry.entry_id]
    coordinator: RedEnergyDataCoordinator = entry_data["coordinator"]
    selected_accounts = entry_data["selected_accounts"]
    services = entry_data["services"]
    
    # Check if advanced sensors are enabled
    advanced_sensors_enabled = config_entry.options.get(CONF_ENABLE_ADVANCED_SENSORS, False)
    
    entities = []
    
    # Create sensors for each selected account and service. An account only
    # ever bills one service (Red Energy splits electricity and gas onto
    # separate accounts), so skip any service the account doesn't actually
    # have rather than creating permanently-unavailable entities for it.
    for account_id in selected_accounts:
        for service_type in services:
            service_metadata = coordinator.get_service_metadata(account_id, service_type)
            if service_metadata is None:
                _LOGGER.debug(
                    "Account %s has no %s service - skipping entity creation",
                    account_id, service_type
                )
                continue

            # Gas and BASIC/manual-read meters have no interval usage - their
            # usage comes per billing period from /usage/billed instead.
            has_interval_usage = service_has_interval_usage(service_metadata)

            # Core sensors (always created)
            service_entities = [
                RedEnergyCostSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyNmiSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyMeterTypeSensor(coordinator, config_entry, account_id, service_type),
                RedEnergySolarSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyProductNameSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyPlanNameSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyDistributorSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyBalanceSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyArrearsSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyLastBillDateSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyNextBillDateSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyBillingFrequencySensor(coordinator, config_entry, account_id, service_type),
                RedEnergyJurisdictionSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyChargeClassSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyStatusSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyAddressSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyPaymentTypeSensor(coordinator, config_entry, account_id, service_type),
                # Daily import/export usage breakdown
                RedEnergyDailyImportUsageSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyDailyExportUsageSensor(coordinator, config_entry, account_id, service_type),
                # Total import/export usage breakdown
                RedEnergyTotalImportUsageSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyTotalExportUsageSensor(coordinator, config_entry, account_id, service_type),
                # Daily cost/credit breakdown
                RedEnergyDailyImportCostSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyDailyExportCreditSensor(coordinator, config_entry, account_id, service_type),
                # Total cost/credit breakdown
                RedEnergyTotalImportCostSensor(coordinator, config_entry, account_id, service_type),
                RedEnergyTotalExportCreditSensor(coordinator, config_entry, account_id, service_type),
            ]

            # One diagnostic sensor per contracted tariff rate (peak/off-peak/
            # supply/demand/etc.) - a dynamic, variable-count set driven by
            # the plan's actual rates rather than a fixed sensor list.
            service_entities.extend(
                RedEnergyRateSensor(coordinator, config_entry, account_id, service_type, rate)
                for rate in coordinator.get_service_rates(account_id, service_type)
            )

            # Advanced sensors (optional)
            if advanced_sensors_enabled:
                service_entities.extend([
                    # Existing advanced sensors
                    RedEnergyDailyAverageSensor(coordinator, config_entry, account_id, service_type),
                    RedEnergyMonthlyAverageSensor(coordinator, config_entry, account_id, service_type),
                    RedEnergyPeakUsageSensor(coordinator, config_entry, account_id, service_type),
                    RedEnergyEfficiencySensor(coordinator, config_entry, account_id, service_type),
                    # NEW: Time period import breakdown (ADVANCED)
                    RedEnergyPeakImportUsageSensor(coordinator, config_entry, account_id, service_type),
                    RedEnergyOffpeakImportUsageSensor(coordinator, config_entry, account_id, service_type),
                    RedEnergyShoulderImportUsageSensor(coordinator, config_entry, account_id, service_type),
                    # NEW: Time period export breakdown (ADVANCED)
                    RedEnergyPeakExportUsageSensor(coordinator, config_entry, account_id, service_type),
                    RedEnergyOffpeakExportUsageSensor(coordinator, config_entry, account_id, service_type),
                    RedEnergyShoulderExportUsageSensor(coordinator, config_entry, account_id, service_type),
                    # NEW: Demand and environmental (ADVANCED)
                    RedEnergyMaxDemandSensor(coordinator, config_entry, account_id, service_type),
                    RedEnergyCarbonEmissionSensor(coordinator, config_entry, account_id, service_type),
                    # NEW: Service/supply charge sensor
                    RedEnergyBillingPeriodServiceChargeSensor(coordinator, config_entry, account_id, service_type),
                    # NEW: Demand charge sensor (Demand-tariff plans only)
                    RedEnergyCurrentPeriodDemandChargeSensor(coordinator, config_entry, account_id, service_type),
                    # NEW: Projected net cost (energy only, issues #75, #77)
                    RedEnergyProjectedNetCostSensor(coordinator, config_entry, account_id, service_type),
                    # NEW: Projected charges (net cost + service charge, issue #77)
                    RedEnergyProjectedChargesSensor(coordinator, config_entry, account_id, service_type),
                ])

            # CL2/TOU derived sensors - only for accounts whose plan
            # unambiguously resolves all four roles: PEAK, OFFPEAK, SHOULDER,
            # and CL2 (see cl2_inference.resolve_rate_roles). This must match
            # the gating condition in coordinator.get_cl2_inference() exactly,
            # otherwise sensors get created that always report unavailable,
            # or get withheld when they'd actually work.
            # Gated on advanced_sensors_enabled like the other advanced
            # sensors above, since this is a niche, account-specific feature.
            if advanced_sensors_enabled and service_type == SERVICE_TYPE_ELECTRICITY:
                role_resolution = resolve_rate_roles(coordinator.get_service_rates(account_id, service_type))
                if not role_resolution["unresolved_roles"]:
                    service_entities.extend([
                        RedEnergyCl2EnergySensor(coordinator, config_entry, account_id, service_type),
                        RedEnergyCorrectedPeakImportSensor(coordinator, config_entry, account_id, service_type),
                        RedEnergyCorrectedShoulderImportSensor(coordinator, config_entry, account_id, service_type),
                        RedEnergyCorrectedOffpeakImportSensor(coordinator, config_entry, account_id, service_type),
                        RedEnergyCl2CostSensor(coordinator, config_entry, account_id, service_type),
                        RedEnergyReconstructedImportCostSensor(coordinator, config_entry, account_id, service_type),
                    ])

            # Interval usage sensors would be permanently Unknown for these
            # meters, so they're replaced by the billed-period sensors. Any
            # left in the registry from older versions are removed by the
            # stale-entity cleanup below.
            if not has_interval_usage:
                service_entities = [
                    entity for entity in service_entities if not entity._requires_usage_data
                ]
                service_entities.extend([
                    RedEnergyBilledUsageSensor(coordinator, config_entry, account_id, service_type),
                    RedEnergyBilledAverageDailyUsageSensor(coordinator, config_entry, account_id, service_type),
                    RedEnergyBilledAverageDailyCostSensor(coordinator, config_entry, account_id, service_type),
                ])
                if service_type == SERVICE_TYPE_GAS:
                    service_entities.extend([
                        RedEnergyPreviousReadSensor(coordinator, config_entry, account_id, service_type),
                        RedEnergyCurrentReadSensor(coordinator, config_entry, account_id, service_type),
                    ])

            # Solar, export, time-of-use breakdown, demand, carbon emission,
            # and efficiency have no equivalent for gas - drop them entirely
            # rather than creating a permanently meaningless entity.
            if service_type != SERVICE_TYPE_ELECTRICITY:
                service_entities = [
                    entity for entity in service_entities if not entity._electricity_only
                ]

            entities.extend(service_entities)
    
    _LOGGER.debug(
        "Created %d sensors for Red Energy integration",
        len(entities),
    )
    
    _LOGGER.debug("About to register %d entities with Home Assistant", len(entities))
    _LOGGER.debug("Entity details: %s", [f"{entity.__class__.__name__}({entity.unique_id})" for entity in entities[:5]])  # Show first 5 entities
    
    try:
        async_add_entities(entities)
        _LOGGER.info("Successfully registered %d entities with Home Assistant", len(entities))

        # Check if entities are actually in the entity registry
        entity_registry = er.async_get(hass)
        red_energy_entities = [entity for entity in entity_registry.entities.values() if entity.platform == DOMAIN]
        # unique_ids, not entity_ids: those are built from the address.
        _LOGGER.debug("Found %d Red Energy entities in entity registry: %s",
                     len(red_energy_entities),
                     [entity.unique_id for entity in red_energy_entities[:10]])  # Show first 10

        # Remove stale entities left over from a previous account/service
        # selection (e.g. a service later removed from an account, or a
        # deselected account). These stay "Unavailable" forever otherwise -
        # HA doesn't auto-purge merely-unavailable entities, and the device
        # itself is untouched so device-based orphan cleanup won't catch them.
        current_unique_ids = {entity.unique_id for entity in entities}
        # Sensors only: the button platform's entities are on this entry too.
        for entity in er.async_entries_for_config_entry(entity_registry, config_entry.entry_id):
            if entity.domain == "sensor" and entity.unique_id not in current_unique_ids:
                _LOGGER.info(
                    "Removing stale entity no longer produced by current configuration: %s",
                    entity.unique_id,
                )
                entity_registry.async_remove(entity.entity_id)
        
    except Exception as err:
        _LOGGER.error("Failed to register entities with Home Assistant: %s", err, exc_info=True)


class RedEnergyBaseSensor(CoordinatorEntity, SensorEntity):
    """Base class for Red Energy sensors."""

    # Whether this sensor needs interval usage data to report a value.
    # BASIC/manual-read meters never have interval usage, so these sensors
    # are disabled by default for such accounts (see async_setup_entry).
    # Metadata-only sensors (NMI, balance, status, etc.) override this to
    # False since they work regardless of meter type.
    _requires_usage_data: bool = True

    # Whether this sensor is only meaningful for electricity: solar, export,
    # time-of-use breakdown, demand, carbon emission, and efficiency have no
    # equivalent for gas, which is one-directional and has no ToU tariff.
    # Not created at all for gas accounts (see async_setup_entry).
    _electricity_only: bool = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
        sensor_type: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        
        self._config_entry = config_entry
        self._property_id = property_id
        self._service_type = service_type
        self._sensor_type = sensor_type

        # No account_id/service prefix here - the device (named "{account_id}
        # - {Service}", see device_manager.py) already conveys both, and HA
        # shows device name + entity name together in the UI.
        self._attr_name = sensor_type.replace('_', ' ').title()
        self._attr_unique_id = f"{DOMAIN}_{config_entry.entry_id}_{property_id}_{service_type}_{sensor_type}"
        
        # Set device info for grouping (device_manager handles full device metadata)
        self._attr_device_info = {
            "identifiers": {(DOMAIN, property_id)},
        }

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        if not self.coordinator.last_update_success:
            _LOGGER.debug("Sensor %s unavailable: coordinator last_update_success=False", self._attr_unique_id)
            return False
        
        if self.coordinator.data is None:
            _LOGGER.debug("Sensor %s unavailable: coordinator data is None", self._attr_unique_id)
            return False
        
        usage_data = self.coordinator.data.get("usage_data", {})
        property_id_str = str(self._property_id)
        
        if property_id_str not in usage_data:
            _LOGGER.debug("Sensor %s unavailable: property_id %s not in usage_data keys: %s", 
                         self._attr_unique_id, property_id_str, list(usage_data.keys()))
            return False
        
        _LOGGER.debug("Sensor %s available: property_id %s found in usage_data", 
                     self._attr_unique_id, property_id_str)
        return True

    def _get_period_description(self) -> str:
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return "30 days"

        period_days = service_data.get("period_days")
        if period_days is None:
            return "30 days"

        return f"{period_days} days (since last bill)"

    def _get_last_bill_reset(self) -> datetime | None:
        """Return the current billing period start as a UTC datetime for last_reset.

        lastBillDate is the last day of the *previous* billing period, not
        the first day of the current one - matches _get_billing_period_start
        in coordinator.py.
        """
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        last_bill = metadata.get("lastBillDate")
        if not last_bill:
            return None
        try:
            billing_period_start = datetime.strptime(last_bill, "%Y-%m-%d") + timedelta(days=1)
            return dt_util.as_utc(billing_period_start)
        except (ValueError, TypeError):
            return None

    def _get_latest_usage_date_reset(self) -> datetime | None:
        """Return the start of the latest usageDate as a UTC datetime for last_reset.

        Daily sensors publish a new independent completed-day total on every
        update, so each one needs its own reset boundary - otherwise HA's sum
        statistics treat successive daily totals as deltas of one continuous
        accumulation instead of separate one-day totals.
        """
        usage_date = self.coordinator.get_latest_usage_date(self._property_id, self._service_type)
        if not usage_date:
            return None
        try:
            return dt_util.as_utc(datetime.strptime(usage_date, "%Y-%m-%d"))
        except (ValueError, TypeError):
            return None


class RedEnergyCostSensor(RedEnergyBaseSensor):
    """Red Energy current billing period net cost sensor (to date, resets each cycle)."""

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the cost sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CURRENT_PERIOD_NET_COST)
        
        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def native_value(self) -> float | None:
        """Return the total cost."""
        return self.coordinator.get_total_cost(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "last_updated": service_data.get("last_updated"),
            "service_type": self._service_type,
            "period": self._get_period_description(),
            "gst_basis": "exclusive",
        }


class RedEnergyDailyAverageSensor(RedEnergyBaseSensor):
    """Red Energy daily average usage sensor."""

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the daily average sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_DAILY_AVERAGE)
        
        # Set appropriate device class and unit
        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        elif service_type == SERVICE_TYPE_GAS:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = "MJ"
            
        self._attr_state_class = None

    @property
    def native_value(self) -> float | None:
        """Return the daily average usage."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        if not usage_data:
            return None
        
        # Calculate average daily usage
        total_usage = sum(entry.get("usage", 0) for entry in usage_data)
        return round(total_usage / len(usage_data), 2) if usage_data else 0

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        return {
            "consumer_number": service_data.get("consumer_number"),
            "calculation_period": f"{len(usage_data)} days",
            "service_type": self._service_type,
        }


class RedEnergyMonthlyAverageSensor(RedEnergyBaseSensor):
    """Red Energy monthly average usage sensor."""

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the monthly average sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_MONTHLY_AVERAGE)
        
        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        elif service_type == SERVICE_TYPE_GAS:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = "MJ"
            
        self._attr_state_class = None

    @property
    def native_value(self) -> float | None:
        """Return the estimated monthly average usage."""
        total_usage = self.coordinator.get_total_usage(self._property_id, self._service_type)
        if total_usage is None:
            return None
        
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        period_days = service_data.get("period_days", 30)
        
        if period_days == 0:
            return 0
        
        return round(total_usage / period_days * 30.44, 2)


class RedEnergyPeakUsageSensor(RedEnergyBaseSensor):
    """Red Energy highest net grid usage day sensor.

    Despite the "peak_usage" sensor_type/entity_id (kept for unique_id
    backward compatibility), this is not a TOU peak-period or demand-peak
    figure - it's the single day with the highest net (import - export)
    usage across the returned period.
    """

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the peak usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_PEAK_USAGE)
        self._attr_name = "Highest Net Usage Day"

        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        elif service_type == SERVICE_TYPE_GAS:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = "MJ"
            
        self._attr_state_class = None

    @property
    def native_value(self) -> float | None:
        """Return the highest daily net usage (import - export)."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data or "usage_data" not in service_data:
            return None

        usage_data = service_data["usage_data"].get("usage_data", [])
        if not usage_data:
            return None

        # Find the day with the highest net usage
        usage_values = [entry.get("usage", 0) for entry in usage_data]
        return max(usage_values) if usage_values else 0

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data or "usage_data" not in service_data:
            return None

        usage_data = service_data["usage_data"].get("usage_data", [])
        if not usage_data:
            return None

        # Find the day with the highest net usage
        peak_entry = max(usage_data, key=lambda x: x.get("usage", 0))

        return {
            "consumer_number": service_data.get("consumer_number"),
            "description": "Day with the highest net (import - export) grid usage in the period, not a TOU peak-period or demand figure",
            "peak_date": peak_entry.get("date"),
            "peak_cost": peak_entry.get("cost"),
            "service_type": self._service_type,
        }


class RedEnergyEfficiencySensor(RedEnergyBaseSensor):
    """Red Energy efficiency rating sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the efficiency sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_EFFICIENCY)
        
        self._attr_native_unit_of_measurement = "%"
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = "mdi:leaf"

    @property
    def native_value(self) -> float | None:
        """Return the efficiency rating (0-100%)."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        if len(usage_data) < 7:  # Need at least a week of data
            return None
        
        # Calculate efficiency based on usage consistency and trends
        usage_values = [entry.get("usage", 0) for entry in usage_data]
        
        # Calculate coefficient of variation (lower is more efficient/consistent)
        if not usage_values or len(usage_values) < 2:
            return None
        
        mean_usage = sum(usage_values) / len(usage_values)
        if mean_usage == 0:
            return 100  # Perfect efficiency if no usage
        
        variance = sum((x - mean_usage) ** 2 for x in usage_values) / len(usage_values)
        std_dev = variance ** 0.5
        cv = std_dev / mean_usage
        
        # Convert to efficiency score (0-100%, where lower CV = higher efficiency)
        efficiency = max(0, min(100, 100 - (cv * 100)))
        return round(efficiency, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        if not usage_data:
            return None
        
        usage_values = [entry.get("usage", 0) for entry in usage_data]
        mean_usage = sum(usage_values) / len(usage_values) if usage_values else 0
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "mean_daily_usage": round(mean_usage, 2),
            "usage_variation": "Low" if self.native_value and self.native_value > 80 else 
                             "Medium" if self.native_value and self.native_value > 60 else "High",
            "calculation_days": len(usage_data),
            "service_type": self._service_type,
        }


class RedEnergyNmiSensor(RedEnergyBaseSensor):
    """Red Energy NMI sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the NMI sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_NMI)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:identifier"

    @property
    def native_value(self) -> str | None:
        """Return the NMI."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        return metadata.get("nmi")


class RedEnergyMeterTypeSensor(RedEnergyBaseSensor):
    """Red Energy meter type sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the meter type sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_METER_TYPE)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:meter-electric"

    @property
    def native_value(self) -> str | None:
        """Return the meter type."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        return metadata.get("meterType")


class RedEnergySolarSensor(RedEnergyBaseSensor):
    """Red Energy solar capability sensor."""

    _requires_usage_data = False
    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the solar sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_SOLAR)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:solar-power"

    @property
    def native_value(self) -> str | None:
        """Return the solar status."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        has_solar = metadata.get("solar", False)
        return "Yes" if has_solar else "No"


class RedEnergyProductNameSensor(RedEnergyBaseSensor):
    """Red Energy product name sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the product name sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_PRODUCT_NAME)

        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:package-variant"
        self._attr_name = "Product Name"

    @property
    def native_value(self) -> str | None:
        """Return the product name."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None

        return metadata.get("productName")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None

        promotion_desc = metadata.get("promotionDesc")
        if not promotion_desc:
            return None

        return {"promotion_description": promotion_desc}


class RedEnergyDistributorSensor(RedEnergyBaseSensor):
    """Red Energy distributor/lines company sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the distributor sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_DISTRIBUTOR)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:transmission-tower"

    @property
    def native_value(self) -> str | None:
        """Return the distributor name."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None

        return metadata.get("linesCompany")


class RedEnergyPaymentTypeSensor(RedEnergyBaseSensor):
    """Red Energy payment type sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the payment type sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_PAYMENT_TYPE)

        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:credit-card-outline"

    @property
    def native_value(self) -> str | None:
        """Return the payment type description."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None

        return metadata.get("paymentTypeDescription")


class RedEnergyPlanNameSensor(RedEnergyBaseSensor):
    """Red Energy plan name sensor (currentPlan.planName)."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the plan name sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_PLAN_NAME)

        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:file-document-outline"

    @property
    def native_value(self) -> str | None:
        """Return the plan name."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None

        return metadata.get("planName")


class RedEnergyRateSensor(RedEnergyBaseSensor):
    """Red Energy tariff rate sensor.

    One instance per entry in the plan's rates list. rateCode alone isn't a
    stable identifier - tiered rates (e.g. gas Anytime Step1..Step5) repeat
    the same rateCode across steps - so rate_code + rate_desc together key
    both the unique_id and the coordinator lookup.
    """

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
        rate: dict[str, Any],
    ) -> None:
        """Initialize the rate sensor."""
        self._rate_code = rate.get("rate_code", "")
        self._rate_desc = rate.get("rate_desc", "")
        slug = slugify(f"{self._rate_code}_{self._rate_desc}")

        super().__init__(
            coordinator, config_entry, property_id, service_type, f"{SENSOR_TYPE_RATE_PREFIX}_{slug}"
        )

        self._attr_name = f"Rate {self._rate_desc}"
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:currency-usd"
        self._attr_state_class = SensorStateClass.MEASUREMENT

        # Home Assistant's monetary device class requires an ISO 4217
        # currency-code-only unit (e.g. "AUD") and cannot represent a rate
        # like "AUD/kWh" - the two are mutually exclusive, so this sensor
        # has no device_class and uses a plain custom unit string instead.
        # The denominator comes from the rate's own "unit" field (kWh, MJ,
        # day, etc. - service_type alone doesn't distinguish an energy
        # rate from a per-day supply/service charge on the same service),
        # used verbatim since it's already the exact string the retailer's
        # own payload uses. The currency is always AUD for this integration.
        rate_unit = rate.get("unit")
        if rate_unit:
            self._attr_native_unit_of_measurement = f"AUD/{rate_unit}"
        else:
            self._attr_native_unit_of_measurement = "AUD"

    def _find_rate(self) -> dict[str, Any] | None:
        rates = self.coordinator.get_service_rates(self._property_id, self._service_type)
        return next(
            (
                r for r in rates
                if r.get("rate_code") == self._rate_code and r.get("rate_desc") == self._rate_desc
            ),
            None,
        )

    @property
    def native_value(self) -> float | None:
        """Return the rate in dollars, including GST."""
        rate = self._find_rate()
        return rate.get("rate_incl_gst_dollars") if rate else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the remaining rate fields as attributes."""
        rate = self._find_rate()
        if not rate:
            return None

        return {key: value for key, value in rate.items() if key != "rate_incl_gst_dollars"}


class RedEnergyBillingPeriodServiceChargeSensor(RedEnergyBaseSensor):
    """Red Energy billing period service/supply charge sensor.

    Represents the accumulated service charge from the start of the
    current billing period through the latest completed usageDate,
    inclusive. Unavailable when the plan has no daily supply-charge
    rate, or when the represented day count cannot be determined.
    """

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the billing period service charge sensor."""
        super().__init__(
            coordinator, config_entry, property_id, service_type, SENSOR_TYPE_BILLING_PERIOD_SERVICE_CHARGE
        )
        # Named "Current Period" for consistency with the other current-cycle
        # sensors (Current Period Import Usage, etc.) - unique_id is left on
        # "billing_period_service_charge" for backward compatibility.
        self._attr_name = "Current Period Service Charge"

        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL
        self._attr_icon = "mdi:currency-usd"

    def _billing_period_start_date(self) -> datetime | None:
        service_metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type) or {}
        return self.coordinator._get_billing_period_start(service_metadata)

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the accumulated billing period service charge, GST-inclusive."""
        return self.coordinator.get_billing_period_service_charge(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the rate basis, day count, and calculation for the billing period service charge."""
        if self.native_value is None:
            return None

        rate = self.coordinator._find_service_charge_rate(self._property_id, self._service_type)
        latest_usage_date = self.coordinator.get_latest_usage_date(self._property_id, self._service_type)
        billing_period_start = self._billing_period_start_date()

        rate_incl_gst = rate.get("rate_incl_gst_dollars") if rate else None
        rate_excl_gst_cents = rate.get("rate_excl_gst_cents") if rate else None
        rate_excl_gst = round(rate_excl_gst_cents / 100, 5) if rate_excl_gst_cents is not None else None

        represented_day_count = None
        if billing_period_start is not None and latest_usage_date:
            end_date = datetime.strptime(latest_usage_date, "%Y-%m-%d").date()
            represented_day_count = (end_date - billing_period_start.date()).days + 1

        return {
            "billing_period_start": billing_period_start.strftime("%Y-%m-%d") if billing_period_start else None,
            "billing_period_end": latest_usage_date,
            "latest_usage_date": latest_usage_date,
            "represented_day_count": represented_day_count,
            "service_rate_incl_gst": rate_incl_gst,
            "service_rate_excl_gst": rate_excl_gst,
            "calculation": f"service_rate_incl_gst × {represented_day_count} days",
        }


class RedEnergyCurrentPeriodDemandChargeSensor(RedEnergyBaseSensor):
    """Red Energy current period demand charge sensor.

    Represents the accumulated demand charge from the start of the
    current billing period through the latest completed usageDate,
    inclusive, for Demand-tariff electricity plans (see
    coordinator._is_demand_plan). Unavailable for non-Demand plans, when
    no seasonal demand rate resolves for today, or when max demand data
    is unavailable. Gas services never have demand charges
    (_electricity_only), matching RedEnergyMaxDemandSensor's gating.
    """

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the current period demand charge sensor."""
        super().__init__(
            coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CURRENT_PERIOD_DEMAND_CHARGE
        )
        self._attr_name = "Current Period Demand Charge"

        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL
        self._attr_icon = "mdi:transmission-tower-import"

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the accumulated billing period demand charge, GST-inclusive."""
        result = self.coordinator.get_billing_period_demand_charge(self._property_id, self._service_type)
        return round(result["demand_charge"], 2) if result is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the max demand, rate basis, and day count for the demand charge."""
        result = self.coordinator.get_billing_period_demand_charge(self._property_id, self._service_type)
        if result is None:
            return None

        return {
            "max_demand_kw": result["max_demand_kw"],
            "demand_rate_incl_gst": result["demand_rate_incl_gst"],
            "demand_rate_desc": result["demand_rate_desc"],
            "represented_day_count": result["represented_day_count"],
        }


class RedEnergyProjectedNetCostSensor(RedEnergyBaseSensor):
    """Red Energy projected net cost sensor (issues #75, #77).

    Red Energy's API has no bill-forecast field - this is a linear
    extrapolation of net cost-to-date across the full billing cycle
    (see coordinator.get_projected_charges), not Red Energy's own figure.
    "Net cost" because it's energy only (import minus export credit) - it
    excludes the daily service/supply charge, so it isn't a full bill
    estimate. See RedEnergyProjectedChargesSensor for that. Distinct from
    RedEnergyCostSensor ("Current Period Net Cost"), which is the actual
    to-date figure, not a forecast - "Projected" is this sensor's
    distinguisher, not "Current Period" (issue #78 already used that for
    the actual-value sensors).
    state_class is TOTAL (the only state class HA allows for the monetary
    device class), with last_reset set to the billing period start so HA
    statistics treat each billing cycle as a fresh total.
    """

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the projected net cost sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_PROJECTED_NET_COST)

        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL
        self._attr_icon = "mdi:cash-clock"

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the projected net energy cost for the current billing cycle."""
        result = self.coordinator.get_projected_charges(self._property_id, self._service_type)
        return round(result["projected_charges"], 2) if result is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the inputs used to derive the projection."""
        result = self.coordinator.get_projected_charges(self._property_id, self._service_type)
        if result is None:
            return None

        return {
            "net_cost_to_date": result["net_cost_to_date"],
            "days_elapsed": result["days_elapsed"],
            "days_in_cycle": result["days_in_cycle"],
            "estimation_method": "linear",
            "gst_basis": "inclusive",
        }


class RedEnergyProjectedChargesSensor(RedEnergyBaseSensor):
    """Red Energy projected charges sensor (issue #77).

    Projected net energy cost (see RedEnergyProjectedNetCostSensor) plus
    the daily service/supply charge projected across the full billing
    cycle, giving a fuller bill estimate. For Demand-tariff plans with a
    resolvable seasonal demand rate, the projected demand charge is added
    as a third term (see coordinator.get_estimated_current_period_charges).
    Unavailable when the plan has no daily service-charge rate, or when the
    underlying net-cost projection itself is unavailable. All components
    are GST-inclusive.
    """

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the projected charges sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_PROJECTED_CHARGES)

        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL
        self._attr_icon = "mdi:receipt-text-clock"

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the estimated total bill charge for the current billing cycle."""
        result = self.coordinator.get_estimated_current_period_charges(self._property_id, self._service_type)
        return round(result["estimated_charges"], 2) if result is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the inputs used to derive the estimate."""
        result = self.coordinator.get_estimated_current_period_charges(self._property_id, self._service_type)
        if result is None:
            return None

        attributes = {
            "estimated_net_cost": round(result["estimated_net_cost"], 2),
            "estimated_service_charge": round(result["estimated_service_charge"], 2),
            "days_in_cycle": result["days_in_cycle"],
            "service_rate_incl_gst": result["service_rate_incl_gst"],
            "estimation_method": "linear",
            "gst_basis": "inclusive",
        }

        if "estimated_demand_charge" in result:
            attributes["estimated_demand_charge"] = round(result["estimated_demand_charge"], 2)
            attributes["demand_rate_incl_gst"] = result["demand_rate_incl_gst"]

        return attributes


class RedEnergyAddressSensor(RedEnergyBaseSensor):
    """Red Energy property address sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the address sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_ADDRESS)

        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:map-marker"

    @property
    def native_value(self) -> str | None:
        """Return the formatted property address."""
        property_data = self.coordinator.get_property_data(self._property_id)
        if not property_data:
            return None

        address = property_data.get("property", {}).get("address", {})
        parts = [
            address.get("street"),
            address.get("city"),
            address.get("state"),
            address.get("postcode"),
        ]
        formatted = ", ".join(p for p in parts[:2] if p)
        state_postcode = " ".join(p for p in parts[2:] if p)
        if formatted and state_postcode:
            return f"{formatted} {state_postcode}"
        return formatted or state_postcode or None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return latitude/longitude so the address can be plotted on a map."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None

        latitude = metadata.get("latitude")
        longitude = metadata.get("longitude")
        if latitude is None or longitude is None:
            return None

        return {ATTR_LATITUDE: latitude, ATTR_LONGITUDE: longitude}


class RedEnergyBalanceSensor(RedEnergyBaseSensor):
    """Red Energy account balance sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the balance sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_BALANCE)
        # unique_id stays on "balance" for backward compatibility.
        self._attr_name = "Account Balance"

        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def native_value(self) -> float | None:
        """Return the account balance."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        return metadata.get("balanceDollar")


class RedEnergyArrearsSensor(RedEnergyBaseSensor):
    """Red Energy arrears sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the arrears sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_ARREARS)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def native_value(self) -> float | None:
        """Return the arrears amount."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        return metadata.get("arrearsDollar")


class RedEnergyLastBillDateSensor(RedEnergyBaseSensor):
    """Red Energy last bill date sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the last bill date sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_LAST_BILL_DATE)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_device_class = SensorDeviceClass.TIMESTAMP
        self._attr_icon = "mdi:calendar-check"

    @property
    def native_value(self) -> datetime | None:
        """Return the last bill date."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        last_bill = metadata.get("lastBillDate")
        if last_bill:
            try:
                naive_dt = datetime.strptime(last_bill, "%Y-%m-%d")
                return dt_util.as_utc(naive_dt)
            except (ValueError, TypeError):
                _LOGGER.warning("Invalid lastBillDate format: %s", last_bill)
                return None
        return None


class RedEnergyNextBillDateSensor(RedEnergyBaseSensor):
    """Red Energy next bill date sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the next bill date sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_NEXT_BILL_DATE)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_device_class = SensorDeviceClass.TIMESTAMP
        self._attr_icon = "mdi:calendar-clock"

    @property
    def native_value(self) -> datetime | None:
        """Return the next bill date."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        next_bill = metadata.get("nextBillDate")
        if next_bill:
            try:
                naive_dt = datetime.strptime(next_bill, "%Y-%m-%d")
                return dt_util.as_utc(naive_dt)
            except (ValueError, TypeError):
                _LOGGER.warning("Invalid nextBillDate format: %s", next_bill)
                return None
        return None


class RedEnergyBillingFrequencySensor(RedEnergyBaseSensor):
    """Red Energy billing frequency sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the billing frequency sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_BILLING_FREQUENCY)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:calendar-refresh"

    @property
    def native_value(self) -> str | None:
        """Return the billing frequency."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        frequency = metadata.get("billingFrequency")
        if frequency:
            return frequency.title()
        return None


class RedEnergyJurisdictionSensor(RedEnergyBaseSensor):
    """Red Energy jurisdiction sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the jurisdiction sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_JURISDICTION)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:map-marker"

    @property
    def native_value(self) -> str | None:
        """Return the jurisdiction."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        return metadata.get("jurisdiction")


class RedEnergyChargeClassSensor(RedEnergyBaseSensor):
    """Red Energy charge class sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the charge class sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CHARGE_CLASS)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:tag"
        self._attr_name = "Charge Class"

    @property
    def native_value(self) -> str | None:
        """Return the charge class."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        charge_class = metadata.get("chargeClass")
        if charge_class == "RES":
            return "Residential"
        elif charge_class == "SME":
            return "Small Business"
        return charge_class


class RedEnergyStatusSensor(RedEnergyBaseSensor):
    """Red Energy consumer status sensor."""

    _requires_usage_data = False

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the status sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_STATUS)
        
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        self._attr_icon = "mdi:power-plug"

    @property
    def native_value(self) -> str | None:
        """Return the consumer status."""
        metadata = self.coordinator.get_service_metadata(self._property_id, self._service_type)
        if not metadata:
            return None
        
        status = metadata.get("status")
        if status:
            if status == "ON":
                return "Active"
            elif status == "OFF":
                return "Inactive"
            return status
        
        is_active = metadata.get("active")
        if is_active is not None:
            return "Active" if is_active else "Inactive"
        
        return None


class RedEnergyBilledSensor(RedEnergyBaseSensor):
    """Base for sensors reporting the latest billed period of a gas/BASIC meter.

    These meters have no interval usage, so they don't need usage_data -
    only the billed period from /usage/billed.
    """

    _requires_usage_data = False

    def _billed_usage(self) -> dict[str, Any] | None:
        return self.coordinator.get_billed_usage(self._property_id, self._service_type)

    def _billed_usage_value(self, billed: dict[str, Any]) -> float | None:
        """Return the period's usage in this service's native unit."""
        if self._service_type == SERVICE_TYPE_GAS:
            return billed.get("consumption_mj")
        return billed.get("consumption_kwh")

    def _billed_usage_unit(self) -> str:
        if self._service_type == SERVICE_TYPE_GAS:
            return UnitOfEnergy.MEGA_JOULE
        return UnitOfEnergy.KILO_WATT_HOUR

    @staticmethod
    def _billed_daily_average(total: float | None, billed: dict[str, Any]) -> float | None:
        if total is None or not billed.get("days"):
            return None
        return round(total / billed["days"], 2)

    def _billed_period_attributes(self) -> dict[str, Any] | None:
        billed = self._billed_usage()
        if not billed:
            return None
        return {
            "from_date": billed["from_date"],
            "to_date": billed["to_date"],
            "days": billed["days"],
        }


class RedEnergyBilledUsageSensor(RedEnergyBilledSensor):
    """Usage for the latest billed period (MJ for gas, kWh for BASIC electricity)."""

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the billed usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_BILLED_USAGE)

        service_label = "Gas" if service_type == SERVICE_TYPE_GAS else "Electricity"
        self._attr_name = f"Billed {service_label} Usage"
        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_state_class = SensorStateClass.TOTAL
        self._attr_native_unit_of_measurement = self._billed_usage_unit()

    @property
    def last_reset(self) -> datetime | None:
        """Return the billed period start so each new bill starts a new statistics cycle."""
        billed = self._billed_usage()
        if not billed:
            return None
        return dt_util.as_utc(datetime.strptime(billed["from_date"], "%Y-%m-%d"))

    @property
    def native_value(self) -> float | None:
        """Return the latest billed period's usage."""
        billed = self._billed_usage()
        if not billed:
            return None
        return self._billed_usage_value(billed)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the billed period and pricing reliability."""
        attributes = self._billed_period_attributes()
        if attributes is None:
            return None
        billed = self._billed_usage()
        attributes["is_pricing_reliable"] = billed.get("is_pricing_reliable")
        if self._service_type == SERVICE_TYPE_GAS:
            attributes["consumption_kwh"] = billed.get("consumption_kwh")
        return attributes


class RedEnergyBilledAverageDailyUsageSensor(RedEnergyBilledSensor):
    """Average daily usage over the latest billed period."""

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the billed average daily usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_BILLED_AVERAGE_DAILY_USAGE)

        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = f"{self._billed_usage_unit()}/d"

    @property
    def native_value(self) -> float | None:
        """Return the billed period's usage divided by its length in days."""
        billed = self._billed_usage()
        if not billed:
            return None
        return self._billed_daily_average(self._billed_usage_value(billed), billed)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the billed period."""
        return self._billed_period_attributes()


class RedEnergyBilledAverageDailyCostSensor(RedEnergyBilledSensor):
    """Average daily total charges (GST-inclusive) over the latest billed period."""

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the billed average daily cost sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_BILLED_AVERAGE_DAILY_COST)

        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_native_unit_of_measurement = "AUD/d"

    @property
    def native_value(self) -> float | None:
        """Return the billed period's total charges divided by its length in days."""
        billed = self._billed_usage()
        if not billed:
            return None
        return self._billed_daily_average(billed.get("total_charges_dollar"), billed)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the billed period and GST basis."""
        attributes = self._billed_period_attributes()
        if attributes is None:
            return None
        attributes["gst_basis"] = "inclusive"
        return attributes


class RedEnergyMeterReadSensor(RedEnergyBaseSensor):
    """Base for the meter register reads on the latest gas bill.

    The API gives no unit; reads are m3 - consumptionMj divided by the read
    difference is ~39.5 MJ/m3, the heating value of natural gas.
    """

    _requires_usage_data = False
    _read_key: str

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
        sensor_type: str,
    ) -> None:
        """Initialize the meter read sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, sensor_type)

        self._attr_device_class = SensorDeviceClass.GAS
        self._attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS

    def _meter_reading(self) -> dict[str, Any] | None:
        return self.coordinator.get_meter_reading(self._property_id, self._service_type)

    @property
    def native_value(self) -> float | None:
        """Return the meter register read."""
        reading = self._meter_reading()
        if not reading:
            return None
        return reading.get(self._read_key)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the meter and bill period the read belongs to."""
        reading = self._meter_reading()
        if not reading:
            return None
        return {
            "meter_number": reading.get("meter_number"),
            "reading_date": reading.get("reading_date"),
            "read_type": reading.get("read_type"),
            "estimated": reading.get("estimated"),
            "from_date": reading.get("from_date"),
            "to_date": reading.get("to_date"),
        }


class RedEnergyPreviousReadSensor(RedEnergyMeterReadSensor):
    """Meter read at the start of the latest gas bill period."""

    _read_key = "previous_read"

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the previous read sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_PREVIOUS_READ)


class RedEnergyCurrentReadSensor(RedEnergyMeterReadSensor):
    """Meter read at the end of the latest gas bill period."""

    _read_key = "current_read"

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the current read sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CURRENT_READ)

        # A cumulative meter register, so it can be an Energy Dashboard gas source
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING


class RedEnergyDailyImportUsageSensor(RedEnergyBaseSensor):
    """Red Energy daily import usage sensor (grid consumption)."""

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the daily import usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "daily_import_usage")
        
        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_state_class = SensorStateClass.TOTAL
        elif service_type == SERVICE_TYPE_GAS:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = "MJ"
            self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the start of the represented usageDate so HA statistics don't sum across days."""
        return self._get_latest_usage_date_reset()

    @property
    def native_value(self) -> float | None:
        """Return the current daily import usage."""
        return self.coordinator.get_latest_import_usage(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "last_updated": service_data.get("last_updated"),
            "usage_date": self.coordinator.get_latest_usage_date(self._property_id, self._service_type),
            "service_type": self._service_type,
            "description": "Grid import (consumption)"
        }


class RedEnergyDailyExportUsageSensor(RedEnergyBaseSensor):
    """Red Energy daily export usage sensor (solar generation)."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the daily export usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "daily_export_usage")
        
        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_state_class = SensorStateClass.TOTAL
            self._attr_icon = "mdi:solar-power"
        elif service_type == SERVICE_TYPE_GAS:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = "MJ"
            self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the start of the represented usageDate so HA statistics don't sum across days."""
        return self._get_latest_usage_date_reset()

    @property
    def native_value(self) -> float | None:
        """Return the current daily export usage."""
        return self.coordinator.get_latest_export_usage(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "last_updated": service_data.get("last_updated"),
            "usage_date": self.coordinator.get_latest_usage_date(self._property_id, self._service_type),
            "service_type": self._service_type,
            "description": "Solar export (generation)"
        }


class RedEnergyTotalImportUsageSensor(RedEnergyBaseSensor):
    """Red Energy current billing period import usage sensor (to date, resets each cycle)."""

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the current period import usage sensor."""
        super().__init__(
            coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CURRENT_PERIOD_IMPORT_USAGE
        )

        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        elif service_type == SERVICE_TYPE_GAS:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = "MJ"

        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the total import usage."""
        return self.coordinator.get_total_import_usage(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        usage_data = service_data.get("usage_data", {})
        daily_data = usage_data.get("usage_data", [])
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "last_updated": service_data.get("last_updated"),
            "service_type": self._service_type,
            "period": self._get_period_description(),
            "daily_count": len(daily_data),
            "from_date": usage_data.get("from_date"),
            "to_date": usage_data.get("to_date"),
            "description": "Total grid import"
        }


class RedEnergyTotalExportUsageSensor(RedEnergyBaseSensor):
    """Red Energy current billing period export usage sensor (to date, resets each cycle)."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the current period export usage sensor."""
        super().__init__(
            coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CURRENT_PERIOD_EXPORT_USAGE
        )

        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_icon = "mdi:solar-power"
        elif service_type == SERVICE_TYPE_GAS:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = "MJ"

        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the total export usage."""
        return self.coordinator.get_total_export_usage(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        usage_data = service_data.get("usage_data", {})
        daily_data = usage_data.get("usage_data", [])
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "last_updated": service_data.get("last_updated"),
            "service_type": self._service_type,
            "period": self._get_period_description(),
            "daily_count": len(daily_data),
            "from_date": usage_data.get("from_date"),
            "to_date": usage_data.get("to_date"),
            "description": "Total solar export"
        }


class RedEnergyTotalImportCostSensor(RedEnergyBaseSensor):
    """Red Energy current billing period import cost sensor (to date, resets each cycle)."""

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the current period import cost sensor."""
        super().__init__(
            coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CURRENT_PERIOD_IMPORT_COST
        )

        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the total import cost."""
        return self.coordinator.get_total_import_cost(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "last_updated": service_data.get("last_updated"),
            "service_type": self._service_type,
            "period": self._get_period_description(),
            "gst_basis": "exclusive",
            "description": "Total cost of grid import"
        }


class RedEnergyTotalExportCreditSensor(RedEnergyBaseSensor):
    """Red Energy current billing period export credit sensor (to date, resets each cycle)."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the current period export credit sensor."""
        super().__init__(
            coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CURRENT_PERIOD_EXPORT_CREDIT
        )

        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL
        self._attr_icon = "mdi:solar-power"

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the total export credit."""
        return self.coordinator.get_total_export_credit(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "last_updated": service_data.get("last_updated"),
            "service_type": self._service_type,
            "period": self._get_period_description(),
            "description": "Total credit from solar export"
        }


class RedEnergyDailyImportCostSensor(RedEnergyBaseSensor):
    """Red Energy daily import cost sensor."""

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the daily import cost sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "daily_import_cost")
        
        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the start of the represented usageDate so HA statistics don't sum across days."""
        return self._get_latest_usage_date_reset()

    @property
    def native_value(self) -> float | None:
        """Return the current daily import cost."""
        return self.coordinator.get_latest_import_cost(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "last_updated": service_data.get("last_updated"),
            "usage_date": self.coordinator.get_latest_usage_date(self._property_id, self._service_type),
            "service_type": self._service_type,
            "gst_basis": "exclusive",
            "description": "Cost of grid import for latest day"
        }


class RedEnergyDailyExportCreditSensor(RedEnergyBaseSensor):
    """Red Energy daily export credit sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the daily export credit sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "daily_export_credit")
        
        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL
        self._attr_icon = "mdi:solar-power"

    @property
    def last_reset(self) -> datetime | None:
        """Return the start of the represented usageDate so HA statistics don't sum across days."""
        return self._get_latest_usage_date_reset()

    @property
    def native_value(self) -> float | None:
        """Return the current daily export credit."""
        return self.coordinator.get_latest_export_credit(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "last_updated": service_data.get("last_updated"),
            "usage_date": self.coordinator.get_latest_usage_date(self._property_id, self._service_type),
            "service_type": self._service_type,
            "description": "Credit from solar export for latest day"
        }


class RedEnergyPeakImportUsageSensor(RedEnergyBaseSensor):
    """Red Energy peak import usage sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the peak import usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "peak_import_usage")
        
        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_state_class = SensorStateClass.TOTAL

    @property
    def native_value(self) -> float | None:
        """Return the peak import usage."""
        return self.coordinator.get_period_import_usage(self._property_id, self._service_type, "peak")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        total_import = self.coordinator.get_total_import_usage(self._property_id, self._service_type)
        percentage = (self.native_value / total_import * 100) if total_import and self.native_value else 0
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "time_period": "PEAK",
            "percentage_of_total": round(percentage, 1),
            "period": self._get_period_description()
        }


class RedEnergyOffpeakImportUsageSensor(RedEnergyBaseSensor):
    """Red Energy offpeak import usage sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the offpeak import usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "offpeak_import_usage")
        
        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_state_class = SensorStateClass.TOTAL

    @property
    def native_value(self) -> float | None:
        """Return the offpeak import usage."""
        return self.coordinator.get_period_import_usage(self._property_id, self._service_type, "offpeak")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        total_import = self.coordinator.get_total_import_usage(self._property_id, self._service_type)
        percentage = (self.native_value / total_import * 100) if total_import and self.native_value else 0
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "time_period": "OFFPEAK",
            "percentage_of_total": round(percentage, 1),
            "period": self._get_period_description()
        }


class RedEnergyShoulderImportUsageSensor(RedEnergyBaseSensor):
    """Red Energy shoulder import usage sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the shoulder import usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "shoulder_import_usage")
        
        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_state_class = SensorStateClass.TOTAL

    @property
    def native_value(self) -> float | None:
        """Return the shoulder import usage."""
        return self.coordinator.get_period_import_usage(self._property_id, self._service_type, "shoulder")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        total_import = self.coordinator.get_total_import_usage(self._property_id, self._service_type)
        percentage = (self.native_value / total_import * 100) if total_import and self.native_value else 0
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "time_period": "SHOULDER",
            "percentage_of_total": round(percentage, 1),
            "period": self._get_period_description()
        }


class RedEnergyPeakExportUsageSensor(RedEnergyBaseSensor):
    """Red Energy peak export usage sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the peak export usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "peak_export_usage")
        
        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_state_class = SensorStateClass.TOTAL
            self._attr_icon = "mdi:solar-power"

    @property
    def native_value(self) -> float | None:
        """Return the peak export usage."""
        return self.coordinator.get_period_export_usage(self._property_id, self._service_type, "peak")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        total_export = self.coordinator.get_total_export_usage(self._property_id, self._service_type)
        percentage = (self.native_value / total_export * 100) if total_export and self.native_value else 0
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "time_period": "PEAK",
            "percentage_of_total": round(percentage, 1),
            "period": self._get_period_description(),
            "description": "Solar export during peak tariff"
        }


class RedEnergyOffpeakExportUsageSensor(RedEnergyBaseSensor):
    """Red Energy offpeak export usage sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the offpeak export usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "offpeak_export_usage")
        
        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_state_class = SensorStateClass.TOTAL
            self._attr_icon = "mdi:solar-power"

    @property
    def native_value(self) -> float | None:
        """Return the offpeak export usage."""
        return self.coordinator.get_period_export_usage(self._property_id, self._service_type, "offpeak")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        total_export = self.coordinator.get_total_export_usage(self._property_id, self._service_type)
        percentage = (self.native_value / total_export * 100) if total_export and self.native_value else 0
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "time_period": "OFFPEAK",
            "percentage_of_total": round(percentage, 1),
            "period": self._get_period_description(),
            "description": "Solar export during offpeak tariff"
        }


class RedEnergyShoulderExportUsageSensor(RedEnergyBaseSensor):
    """Red Energy shoulder export usage sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the shoulder export usage sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "shoulder_export_usage")
        
        if service_type == SERVICE_TYPE_ELECTRICITY:
            self._attr_device_class = SensorDeviceClass.ENERGY
            self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
            self._attr_state_class = SensorStateClass.TOTAL
            self._attr_icon = "mdi:solar-power"

    @property
    def native_value(self) -> float | None:
        """Return the shoulder export usage."""
        return self.coordinator.get_period_export_usage(self._property_id, self._service_type, "shoulder")

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        service_data = self.coordinator.get_service_usage(self._property_id, self._service_type)
        if not service_data:
            return None
        
        total_export = self.coordinator.get_total_export_usage(self._property_id, self._service_type)
        percentage = (self.native_value / total_export * 100) if total_export and self.native_value else 0
        
        return {
            "consumer_number": service_data.get("consumer_number"),
            "time_period": "SHOULDER",
            "percentage_of_total": round(percentage, 1),
            "period": self._get_period_description(),
            "description": "Solar export during shoulder tariff"
        }


class RedEnergyMaxDemandSensor(RedEnergyBaseSensor):
    """Red Energy maximum demand sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the maximum demand sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "max_demand")
        
        from homeassistant.const import UnitOfPower
        
        self._attr_device_class = SensorDeviceClass.POWER
        self._attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
        self._attr_state_class = SensorStateClass.MEASUREMENT
        self._attr_icon = "mdi:lightning-bolt"

    @property
    def native_value(self) -> float | None:
        """Return the maximum demand."""
        data = self.coordinator.get_max_demand_data(self._property_id, self._service_type)
        return data.get("max_demand_kw") if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        data = self.coordinator.get_max_demand_data(self._property_id, self._service_type)
        if not data:
            return None
        
        return {
            "max_demand_time": data.get("max_demand_time"),
            "max_demand_date": data.get("max_demand_date"),
            "period": self._get_period_description()
        }


class RedEnergyCarbonEmissionSensor(RedEnergyBaseSensor):
    """Red Energy carbon emission sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the carbon emission sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, "carbon_emission_tonne")
        
        self._attr_native_unit_of_measurement = "t CO₂"
        self._attr_state_class = SensorStateClass.TOTAL
        self._attr_icon = "mdi:molecule-co2"

    @property
    def native_value(self) -> float | None:
        """Return the total carbon emissions."""
        return self.coordinator.get_total_carbon_emission(self._property_id, self._service_type)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes."""
        total_import = self.coordinator.get_total_import_usage(self._property_id, self._service_type)
        emission = self.native_value
        
        emission_factor = (emission / total_import * 1000) if total_import and emission else 0
        
        return {
            "emission_factor_kg_per_kwh": round(emission_factor, 3),
            "period": self._get_period_description(),
            "description": "Total carbon emissions from grid consumption"
        }


class RedEnergyCl2EnergySensor(RedEnergyBaseSensor):
    """Red Energy inferred CL2 (Controlled Load 2) energy sensor.

    Only created for accounts whose plan has an unambiguous CL2 rate (see
    coordinator.get_cl2_inference() and cl2_inference.resolve_rate_roles()).
    Inference uses the account's current plan rates for the whole period -
    see rates_source in extra_state_attributes for that caveat.
    """

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the CL2 energy sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CL2_ENERGY)

        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        self._attr_icon = "mdi:water-boiler"
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the inferred CL2 energy for the period."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        return data.get("cl2_energy_kwh") if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return diagnostic attributes describing inference quality."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        if not data:
            return None

        return {
            "accepted_interval_count": data.get("accepted_interval_count"),
            "rejected_interval_count": data.get("rejected_interval_count"),
            "rejection_reasons": data.get("rejection_reasons"),
            "rates_used": data.get("rates_used"),
            "rates_source": data.get("rates_source"),
            "description": "Inferred controlled-load energy, algebraically separated from blended TOU+CL2 interval data",
        }


class RedEnergyCorrectedPeakImportSensor(RedEnergyBaseSensor):
    """Red Energy corrected Peak import sensor (CL2 energy excluded)."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the corrected Peak import sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CORRECTED_PEAK_IMPORT)

        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return corrected Peak import energy with CL2 removed."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        return data.get("corrected_peak_kwh") if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return diagnostic attributes describing inference quality."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        if not data:
            return None

        return {
            "accepted_interval_count": data.get("accepted_interval_count"),
            "rejected_interval_count": data.get("rejected_interval_count"),
            "rates_source": data.get("rates_source"),
            "description": "Peak-period grid import with inferred CL2 energy excluded",
        }


class RedEnergyCorrectedShoulderImportSensor(RedEnergyBaseSensor):
    """Red Energy corrected Shoulder import sensor (CL2 energy excluded)."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the corrected Shoulder import sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CORRECTED_SHOULDER_IMPORT)

        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return corrected Shoulder import energy with CL2 removed."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        return data.get("corrected_shoulder_kwh") if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return diagnostic attributes describing inference quality."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        if not data:
            return None

        return {
            "accepted_interval_count": data.get("accepted_interval_count"),
            "rejected_interval_count": data.get("rejected_interval_count"),
            "rates_source": data.get("rates_source"),
            "description": "Shoulder-period grid import with inferred CL2 energy excluded",
        }


class RedEnergyCorrectedOffpeakImportSensor(RedEnergyBaseSensor):
    """Red Energy corrected Off-peak import sensor (CL2 energy excluded)."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the corrected Off-peak import sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CORRECTED_OFFPEAK_IMPORT)

        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return corrected Off-peak import energy with CL2 removed."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        return data.get("corrected_offpeak_kwh") if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return diagnostic attributes describing inference quality."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        if not data:
            return None

        return {
            "accepted_interval_count": data.get("accepted_interval_count"),
            "rejected_interval_count": data.get("rejected_interval_count"),
            "rates_source": data.get("rates_source"),
            "description": "Off-peak-period grid import with inferred CL2 energy excluded",
        }


class RedEnergyCl2CostSensor(RedEnergyBaseSensor):
    """Red Energy inferred CL2 cost sensor."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the CL2 cost sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_CL2_COST)

        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_icon = "mdi:water-boiler"
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the inferred CL2 cost for the period."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        return data.get("cl2_cost") if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return diagnostic attributes describing inference quality."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        if not data:
            return None

        return {
            "gst_inclusive": True,
            "rates_used": data.get("rates_used"),
            "rates_source": data.get("rates_source"),
            "description": "Inferred cost of controlled-load energy within the blended interval cost",
        }


class RedEnergyReconstructedImportCostSensor(RedEnergyBaseSensor):
    """Red Energy reconstructed import cost sensor (TOU + CL2 portions summed from inference)."""

    _electricity_only = True

    def __init__(
        self,
        coordinator: RedEnergyDataCoordinator,
        config_entry: ConfigEntry,
        property_id: str,
        service_type: str,
    ) -> None:
        """Initialize the reconstructed import cost sensor."""
        super().__init__(coordinator, config_entry, property_id, service_type, SENSOR_TYPE_RECONSTRUCTED_IMPORT_COST)

        self._attr_device_class = SensorDeviceClass.MONETARY
        self._attr_native_unit_of_measurement = "AUD"
        self._attr_state_class = SensorStateClass.TOTAL

    @property
    def last_reset(self) -> datetime | None:
        """Return the billing period start date so HA statistics reset correctly."""
        return self._get_last_bill_reset()

    @property
    def native_value(self) -> float | None:
        """Return the reconstructed import cost for the period."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        return data.get("reconstructed_import_cost") if data else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return diagnostic attributes describing reconciliation against the API's own cost."""
        data = self.coordinator.get_cl2_inference(self._property_id, self._service_type)
        if not data:
            return None

        return {
            "gst_inclusive": True,
            "api_import_cost": data.get("api_import_cost"),
            "reconciliation_difference": data.get("reconciliation_difference"),
            "accepted_interval_count": data.get("accepted_interval_count"),
            "rejected_interval_count": data.get("rejected_interval_count"),
            "rates_source": data.get("rates_source"),
            "description": "Import cost reconstructed from inferred TOU and CL2 components, for comparison against the API's own daily cost",
        }
