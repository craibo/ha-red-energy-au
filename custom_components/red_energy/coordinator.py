"""DataUpdateCoordinator for Red Energy."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, date
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import RedEnergyAPI, RedEnergyAPIError, RedEnergyAuthError
from .cl2_inference import infer_cl2_interval, resolve_rate_roles
from .data_validation import (
    DataValidationError,
    describe_shape,
    redact,
    validate_billed_usage,
    validate_customer_data,
    validate_meter_reading,
    validate_properties_data,
    validate_usage_data,
)
from .error_recovery import RedEnergyErrorRecoverySystem, ErrorType
from .performance import PerformanceMonitor, DataProcessor
from . import statistics as red_statistics
from .const import (
    AUTH_METHOD_BROWSER,
    AUTH_METHOD_PASSWORD,
    BILLED_USAGE_LOOKBACK_DAYS,
    CONF_IMPORT_STATISTICS,
    CONF_REFRESH_TOKEN,
    CONF_SCAN_INTERVAL,
    DEFAULT_IMPORT_STATISTICS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    GST_MULTIPLIER,
    SCAN_INTERVAL_OPTIONS,
    SERVICE_TYPE_GAS,
    STATISTICS_BACKFILL_DAYS,
    UPDATE_RETRY_ATTEMPTS,
    UPDATE_RETRY_DELAY_SECONDS,
)

import aiohttp

_LOGGER = logging.getLogger(__name__)


def resolve_scan_interval_key(value: Any) -> str:
    """Return the SCAN_INTERVAL_OPTIONS key for a stored polling interval.

    The options flow stores the key ("1hour"); the number of seconds is also
    accepted. Anything else, including intervals no longer offered, gets the
    default.
    """
    default_key = None
    for key, seconds in SCAN_INTERVAL_OPTIONS.items():
        if value == key or (value == seconds and not isinstance(value, bool)):
            return key
        if seconds == DEFAULT_SCAN_INTERVAL:
            default_key = key
    if value is not None:
        _LOGGER.warning("Unsupported polling interval %r, using %s", value, default_key)
    return default_key


def service_has_interval_usage(service: dict[str, Any]) -> bool:
    """Return whether a service has half-hourly interval usage.

    Gas and BASIC/manual-read meters don't - /usage/interval 400s for them,
    and their usage is only available per billing period via /usage/billed.
    """
    return service.get("type") != SERVICE_TYPE_GAS and service.get("meterType") != "BASIC"


class RedEnergyDataCoordinator(DataUpdateCoordinator):
    """Class to manage fetching Red Energy data."""

    def __init__(
        self,
        hass: HomeAssistant,
        username: str,
        password: str,
        selected_accounts: list[str],
        services: list[str],
        config_entry: ConfigEntry | None = None,
        auth_method: str = AUTH_METHOD_PASSWORD,
        refresh_token: str | None = None,
    ) -> None:
        """Initialize the coordinator."""
        self.username = username
        self.password = password
        self.auth_method = auth_method
        self._stored_refresh_token = refresh_token
        self.selected_accounts = selected_accounts

        # Initialize Stage 5 enhancements
        self._error_recovery = RedEnergyErrorRecoverySystem(hass)
        self._performance_monitor = PerformanceMonitor(hass)
        self._data_processor = DataProcessor(self._performance_monitor)
        self.update_failures = 0
        self.services = services

        # Initialize API client
        session = async_get_clientsession(hass)
        # Use real Red Energy API
        self.api = RedEnergyAPI(session)
        # Browser sign-in entries have no password: the refresh token is
        # their only credential, and Okta rotates it on every refresh, so
        # every new one must be written back to the config entry.
        if auth_method == AUTH_METHOD_BROWSER:
            self.api.set_refresh_token_listener(self._async_persist_refresh_token)

        self._customer_data: dict[str, Any] | None = None
        self._properties: list[dict[str, Any]] = []

        options = config_entry.options if config_entry is not None else {}
        scan_interval_key = resolve_scan_interval_key(options.get(CONF_SCAN_INTERVAL))

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=SCAN_INTERVAL_OPTIONS[scan_interval_key]),
        )

    def _get_billing_period_start(self, service: dict[str, Any], end_date: datetime | None = None) -> datetime:
        """Resolve the current billing period's start date.

        lastBillDate is the final day of the *previous* billing period, so
        the new period's usage starts the following day - otherwise that
        day's usage/cost is double-counted across both periods. Falls back
        to a 30-day window when lastBillDate is missing, invalid, in the
        future, or implausibly old (>90 days).

        end_date defaults to now, but callers that already have their own
        "now" snapshot (e.g. _get_usage_period_dates) should pass it in -
        otherwise a second, independently-sampled datetime.now() here can
        land fractionally later than the caller's, making the two disagree
        by a few microseconds on where exactly 30 days back falls.
        """
        if end_date is None:
            end_date = datetime.now()
        start_date = None

        last_bill_date = service.get("lastBillDate")
        if last_bill_date:
            try:
                start_date = datetime.strptime(last_bill_date, "%Y-%m-%d") + timedelta(days=1)

                if start_date > end_date:
                    _LOGGER.warning("lastBillDate %s is in the future, falling back to 30-day period", last_bill_date)
                    start_date = None
                elif (end_date - start_date).days > 90:
                    _LOGGER.warning("lastBillDate %s is >90 days old (%d days), this may be a long billing period",
                                  last_bill_date, (end_date - start_date).days)
                else:
                    _LOGGER.info("Using billing period: %s to %s (%d days)",
                               start_date.strftime('%Y-%m-%d'),
                               end_date.strftime('%Y-%m-%d'),
                               (end_date - start_date).days)

            except (ValueError, TypeError) as err:
                _LOGGER.warning("Invalid lastBillDate format '%s': %s, falling back to 30-day period", last_bill_date, err)
                start_date = None

        if start_date is None:
            start_date = end_date - timedelta(days=30)
            _LOGGER.info("Using 30-day fallback period: %s to %s",
                       start_date.strftime('%Y-%m-%d'),
                       end_date.strftime('%Y-%m-%d'))

        return start_date

    def _get_usage_period_dates(self, service: dict[str, Any]) -> tuple[datetime, datetime]:
        """Resolve the usage query window, capped at the current cycle's exclusive end.

        end_date defaults to now, but while lastBillDate/nextBillDate still
        describe a completed cycle (Red Energy typically takes a few days to
        roll billing metadata forward after the cycle actually ends - issue
        #81), the window must not extend into the next cycle just because
        time has passed and new usageDate entries exist. nextBillDate is the
        exclusive start of the next cycle, so the cap is nextBillDate minus
        one day. A missing/invalid nextBillDate leaves end_date uncapped -
        there's no sane fallback boundary, matching _get_billing_period_start's
        handling of a missing lastBillDate.
        """
        end_date = datetime.now()
        start_date = self._get_billing_period_start(service, end_date=end_date)

        next_bill_date_str = service.get("nextBillDate")
        if next_bill_date_str:
            try:
                next_bill_date = datetime.strptime(next_bill_date_str, "%Y-%m-%d")
                cycle_end_cap = next_bill_date - timedelta(days=1)
                if cycle_end_cap < end_date:
                    end_date = cycle_end_cap
            except (ValueError, TypeError) as err:
                _LOGGER.warning("Invalid nextBillDate format '%s': %s, not capping usage window", next_bill_date_str, err)

        if end_date < start_date:
            end_date = start_date

        return start_date, end_date

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from Red Energy API, retrying transient network errors.

        HA's DataUpdateCoordinator has no backoff of its own - a failed poll
        just waits the full update_interval (30 min) before trying again. A
        DNS blip or connection reset is often gone within seconds, so retry
        those a few times within this same cycle first. Deliberately not
        retried here: auth failures/API errors (surfaced as RedEnergyAPIError
        via _async_update_data_once, not raised as aiohttp/timeout errors)
        and a closed aiohttp session (RuntimeError, e.g. HA shutting down
        mid-poll) - neither would succeed on an immediate retry.
        """
        for attempt in range(1, UPDATE_RETRY_ATTEMPTS + 1):
            try:
                return await self._async_update_data_once()
            except (aiohttp.ClientError, TimeoutError) as err:
                if attempt >= UPDATE_RETRY_ATTEMPTS:
                    raise
                _LOGGER.warning(
                    "Transient error fetching red_energy data (attempt %d/%d): %s - retrying in %ds",
                    attempt, UPDATE_RETRY_ATTEMPTS, err, UPDATE_RETRY_DELAY_SECONDS,
                )
                await asyncio.sleep(UPDATE_RETRY_DELAY_SECONDS)

        # Unreachable: the loop above always returns or raises.
        raise UpdateFailed("Exhausted update retries")

    async def _async_ensure_authenticated(self) -> None:
        """Log in if there's no access token yet (startup, or after reset)."""
        if self.api._access_token:
            return
        if self.auth_method == AUTH_METHOD_BROWSER:
            _LOGGER.info("Authenticating with Red Energy API using saved browser sign-in")
            await self.api.authenticate_with_refresh_token(
                self.api.refresh_token or self._stored_refresh_token
            )
        else:
            _LOGGER.info("Authenticating with Red Energy API")
            await self.api.authenticate(self.username, self.password)

    @callback
    def _async_persist_refresh_token(self, refresh_token: str) -> None:
        """Save a rotated refresh token so it survives a Home Assistant restart."""
        self._stored_refresh_token = refresh_token
        entry = self.config_entry
        if entry is None or entry.data.get(CONF_REFRESH_TOKEN) == refresh_token:
            return
        self.hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_REFRESH_TOKEN: refresh_token}
        )

    async def _async_update_data_once(self) -> dict[str, Any]:
        """Fetch data from Red Energy API (single attempt, no retry)."""
        try:
            await self._async_ensure_authenticated()
            
            # Refresh metadata (customer/properties) on every poll. It carries
            # lastBillDate/nextBillDate/balance, so caching it would leave a
            # newly issued bill (and the usage window derived from its dates)
            # stale until the next refresh.
            await self._async_refresh_metadata()
            
            # Log selected accounts configuration
            _LOGGER.debug("=" * 80)
            _LOGGER.debug("COORDINATOR CONFIGURATION:")
            _LOGGER.debug("Selected accounts: %s (type: %s)", self.selected_accounts, type(self.selected_accounts))
            _LOGGER.debug("Configured services: %s", self.services)
            _LOGGER.debug("Total properties available: %d", len(self._properties))
            property_ids = [str(p.get("id")) for p in self._properties]
            _LOGGER.debug("Available property IDs: %s (types: %s)", property_ids, [type(pid) for pid in property_ids])
            _LOGGER.debug("Selected accounts types: %s", [type(sa) for sa in self.selected_accounts])
            _LOGGER.debug("Property ID types: %s", [type(p.get("id")) for p in self._properties])
            _LOGGER.debug("=" * 80)
            
            # Fetch usage data for selected accounts and services
            usage_data = {}
            
            matched_properties = 0
            skipped_properties = 0
            
            for property_data in self._properties:
                property_id = property_data.get("id")
                
                _LOGGER.debug("Processing property: ID='%s' (type: %s)", property_id, type(property_id))
                
                # Convert to string for comparison since selected_accounts are strings
                property_id_str = str(property_id)
                if property_id_str not in self.selected_accounts:
                    _LOGGER.info(
                        "Property %s not in selected_accounts %s - SKIPPING",
                        property_id, self.selected_accounts
                    )
                    skipped_properties += 1
                    continue
                
                matched_properties += 1
                _LOGGER.debug("Property %s MATCHED - fetching usage data", property_id_str)
                
                property_services = property_data.get("services", [])
                _LOGGER.debug("  Property has %d services: %s", 
                            len(property_services),
                            [s.get("type") for s in property_services])
                property_usage = {}
                
                for service in property_services:
                    service_type = service.get("type")
                    consumer_number = service.get("consumer_number")
                    is_active = service.get("active", True)
                    
                    _LOGGER.debug("  Processing service: type=%s, consumer_number=%s, active=%s", 
                                service_type, consumer_number, is_active)
                    
                    if not consumer_number:
                        _LOGGER.warning("    Service %s has no consumer_number - SKIPPING", service_type)
                        continue
                    
                    if service_type not in self.services:
                        _LOGGER.debug("    Service %s not in configured services %s - SKIPPING", 
                                    service_type, self.services)
                        continue
                    
                    if not is_active:
                        _LOGGER.debug("    Service %s is inactive - SKIPPING", service_type)
                        continue
                    
                    _LOGGER.debug("    Service %s MATCHED - fetching usage", service_type)
                    
                    try:
                        if not service_has_interval_usage(service):
                            billed_entry = await self._fetch_billed_service_usage(service)
                            if billed_entry:
                                property_usage[service_type] = billed_entry
                            continue

                        start_date, end_date = self._get_usage_period_dates(service)
                        
                        _LOGGER.debug("    Calling API get_usage_data: consumer=%s, from=%s, to=%s",
                                    consumer_number, start_date.strftime('%Y-%m-%d'), end_date.strftime('%Y-%m-%d'))
                        
                        raw_usage = await self.api.get_usage_data(
                            consumer_number, start_date, end_date
                        )
                        
                        _LOGGER.debug("    Usage result: %s", describe_shape(raw_usage))
                        
                        # Check if API returned an error response
                        if isinstance(raw_usage, dict) and raw_usage.get("error"):
                            error_message = raw_usage.get("error_message", "Unknown error")
                            # BASIC/manual-read gas meters don't have half-hourly
                            # interval usage - the API returns this as an error
                            # for every request, which is expected, not a failure.
                            is_no_interval_usage = "does not have interval usages" in error_message
                            log_method = _LOGGER.info if is_no_interval_usage else _LOGGER.warning
                            log_method(
                                "API returned error for %s service (consumer %s): %s - %s. "
                                "Skipping this service but continuing with others.",
                                service_type,
                                consumer_number,
                                error_message,
                                raw_usage.get("error_details", "No details")
                            )
                            # Skip this service but continue with others
                            continue
                        
                        # Validate usage data
                        validated_usage = validate_usage_data(raw_usage)
                        
                        period_days = (end_date - start_date).days
                        
                        property_usage[service_type] = {
                            "consumer_number": consumer_number,
                            "usage_data": validated_usage,
                            "last_updated": end_date.isoformat(),
                            "start_date": start_date.isoformat(),
                            "end_date": end_date.isoformat(),
                            "period_days": period_days,
                        }
                        
                        _LOGGER.info(
                            "    Successfully fetched %s usage for property %s: %s total usage, %s total cost",
                            service_type,
                            property_id,
                            validated_usage.get("total_usage", 0),
                            validated_usage.get("total_cost", 0)
                        )
                        
                    except (RedEnergyAPIError, DataValidationError) as err:
                        _LOGGER.error(
                            "    Failed to fetch/validate %s usage for property %s: %s",
                            service_type,
                            property_id,
                            err,
                            exc_info=True
                        )
                        # Don't fail the entire update for one service error
                        continue
                
                # Always record the property, even if no service returned usage
                # data (e.g. a BASIC/manual-read gas meter, which never has
                # interval usage). Its metadata (NMI, balance, bill dates, etc.)
                # is still valid, so the device and metadata-only sensors must
                # still be created - only usage-dependent sensors go unavailable.
                usage_data[property_id_str] = {
                    "property": property_data,
                    "services": property_usage,
                }
                if property_usage:
                    _LOGGER.info("Successfully collected usage data for property %s with %d services",
                                property_id_str, len(property_usage))
                else:
                    _LOGGER.info(
                        "No usage data collected for property %s - metadata-only sensors will still be created",
                        property_id_str,
                    )
            
            _LOGGER.debug("=" * 80)
            _LOGGER.debug("DATA COLLECTION SUMMARY:")
            _LOGGER.debug("Total properties processed: %d", len(self._properties))
            _LOGGER.debug("Properties matched: %d", matched_properties)
            _LOGGER.debug("Properties skipped: %d", skipped_properties)
            _LOGGER.debug("Properties with usage data: %d", len(usage_data))
            _LOGGER.debug("=" * 80)
            
            if not usage_data:
                available_ids = [str(p.get('id')) for p in self._properties]
                # Redacted here: Home Assistant logs the UpdateFailed itself.
                error_msg = redact(
                    f"No usage data retrieved for any configured services. "
                    f"Processed {len(self._properties)} properties, "
                    f"matched {matched_properties}, skipped {skipped_properties}. "
                    f"Selected accounts: {self.selected_accounts}, "
                    f"Available property IDs: {available_ids}"
                )
                _LOGGER.error(error_msg)
                _LOGGER.error("DEBUG: selected_accounts types: %s", [type(sa) for sa in self.selected_accounts])
                _LOGGER.error("DEBUG: property ID types: %s", [type(p.get('id')) for p in self._properties])
                _LOGGER.error("DEBUG: string comparison test: %s", [str(sa) in available_ids for sa in self.selected_accounts])
                raise UpdateFailed(error_msg)
            
            await self._async_import_statistics(usage_data)

            return {
                "customer": self._customer_data,
                "properties": self._properties,
                "usage_data": usage_data,
                "last_update": datetime.now().isoformat(),
            }
            
        except RedEnergyAuthError as err:
            _LOGGER.error("Authentication failed during update: %s", err)
            if self.auth_method == AUTH_METHOD_BROWSER:
                # The saved sign-in is dead and there's no password to retry
                # with - HA starts the reauth flow (browser sign-in again).
                raise ConfigEntryAuthFailed(
                    "Red Energy sign-in has expired - please sign in again"
                ) from err
            raise UpdateFailed(f"Authentication failed: {err}") from err
        except RedEnergyAPIError as err:
            _LOGGER.error("API error during update: %s", err)
            raise UpdateFailed(f"API error: {err}") from err
        except (aiohttp.ClientError, TimeoutError):
            # Let the caller (_async_update_data) see the original transient
            # error and decide whether to retry, rather than wrapping it in
            # UpdateFailed here.
            raise
        except Exception as err:
            _LOGGER.exception("Unexpected error during update")
            raise UpdateFailed(f"Unexpected error: {err}") from err
    
    def _statistics_import_enabled(self) -> bool:
        """Return whether backdated statistics should be imported (issue #64)."""
        if "recorder" not in self.hass.config.components:
            return False
        entry = self.config_entry
        if entry is None:
            return DEFAULT_IMPORT_STATISTICS
        return bool(entry.options.get(CONF_IMPORT_STATISTICS, DEFAULT_IMPORT_STATISTICS))

    async def _async_import_statistics(self, usage_data: dict[str, Any]) -> None:
        """Import half-hourly interval usage as backdated hourly statistics.

        Runs after every successful poll. A failure here is logged and never
        fails the update - the sensors don't depend on it.
        """
        try:
            if not self._statistics_import_enabled():
                return
        except AttributeError:
            # hass without a config (unit tests) - nothing to import into.
            return

        for property_entry in usage_data.values():
            for service_type, service_usage in property_entry.get("services", {}).items():
                if "usage_data" not in service_usage or not service_usage.get("consumer_number"):
                    continue
                try:
                    await self._async_import_service_statistics(service_usage)
                except Exception:  # statistics must never break polling
                    _LOGGER.exception(
                        "Failed to import %s statistics for consumer %s",
                        service_type,
                        service_usage.get("consumer_number"),
                    )

    async def _async_import_service_statistics(self, service_usage: dict[str, Any]) -> None:
        """Import statistics for one interval-metered service."""
        consumer_number = str(service_usage["consumer_number"])
        entries = list(service_usage["usage_data"].get("usage_data", []))
        today = red_statistics.nem_today()

        last_statistics = await red_statistics.async_get_last_statistics(self.hass, consumer_number)
        needed_from = red_statistics.fetch_start_date(last_statistics, today, STATISTICS_BACKFILL_DAYS)

        # The billing-period fetch usually covers what's needed. Only the
        # first import (backfill) or catching up after a new bill/outage
        # needs an extra request for the days before it.
        period_start = datetime.fromisoformat(service_usage["start_date"]).date()
        # A day absent only because this fetch failed must not be skipped
        # as one Red Energy never published - wait for the next poll instead.
        skip_missing = True
        if needed_from < period_start:
            extra = await self.api.get_usage_data(
                consumer_number,
                datetime.combine(needed_from, datetime.min.time()),
                datetime.combine(period_start - timedelta(days=1), datetime.min.time()),
            )
            if isinstance(extra, dict) and not extra.get("error"):
                entries = validate_usage_data(extra).get("usage_data", []) + entries
            else:
                skip_missing = False
                _LOGGER.debug("No earlier usage available for statistics backfill of consumer %s", consumer_number)

        imported = await red_statistics.async_import_statistics(
            self.hass, consumer_number, entries, last_statistics, today, skip_missing
        )
        if imported:
            _LOGGER.debug("Imported hourly statistics for consumer %s: %s", consumer_number, imported)

    async def _async_refresh_metadata(self) -> None:
        """Refresh customer and properties metadata."""
        _LOGGER.info("Refreshing Red Energy metadata (customer and properties)")
        raw_customer_data = await self.api.get_customer_data()
        # Shapes only: these responses hold the customer's name, birth date,
        # email, phone and address (see describe_shape).
        _LOGGER.debug("Customer response: %s", describe_shape(raw_customer_data))
        self._customer_data = validate_customer_data(raw_customer_data)
        _LOGGER.info("Validated customer data")

        raw_properties = await self.api.get_properties()
        _LOGGER.debug("Properties response: %s", describe_shape(raw_properties))
        self._properties = validate_properties_data(raw_properties)
        _LOGGER.info("Validated %d properties", len(self._properties))
        for prop in self._properties:
            _LOGGER.debug("  - Property ID: %s, Services: %s",
                        prop.get("id"),
                        [s.get("type") for s in prop.get("services", [])])

    async def async_refresh_metadata_and_usage(self) -> None:
        """Manually trigger a full data refresh (metadata is re-fetched on every poll)."""
        await self.async_request_refresh()
    
    async def _bulk_update_data(self) -> dict[str, Any]:
        """Handle bulk data updates for multiple accounts efficiently."""
        try:
            # Ensure authentication
            await self._async_ensure_authenticated()
            
            # Get base data if needed
            if not self._customer_data:
                raw_customer_data = await self.api.get_customer_data()
                self._customer_data = validate_customer_data(raw_customer_data)
                
                raw_properties = await self.api.get_properties()
                self._properties = validate_properties_data(raw_properties)
            
            # Fetch actual usage data concurrently
            usage_tasks = []
            for property_data in self._properties:
                property_id = property_data.get("id")
                if property_id not in self.selected_accounts:
                    continue
                
                task = asyncio.create_task(
                    self._fetch_property_usage(property_data),
                    name=f"fetch_usage_{property_id}"
                )
                usage_tasks.append((property_id, task))
            
            # Wait for all tasks with error handling
            final_usage_data = {}
            for property_id, task in usage_tasks:
                try:
                    property_usage = await task
                    if property_usage:
                        final_usage_data[property_id] = property_usage
                except Exception as err:
                    _LOGGER.error("Failed to fetch usage for property %s: %s", property_id, err)
                    continue
            
            if not final_usage_data:
                raise UpdateFailed("No usage data retrieved for any configured services")
            
            return {
                "customer": self._customer_data,
                "properties": self._properties,
                "usage_data": final_usage_data,
                "last_update": datetime.now().isoformat(),
            }
            
        except Exception as err:
            await self._error_recovery.async_handle_error(
                err, ErrorType.COORDINATOR_UPDATE, {"coordinator": self}
            )
            raise
    
    async def _fetch_billed_service_usage(self, service: dict[str, Any]) -> dict[str, Any] | None:
        """Fetch the latest billed period for a gas/BASIC service.

        Returns the coordinator service entry, or None if no bill has been
        issued yet. Raises RedEnergyAPIError/DataValidationError on failure.
        """
        consumer_number = service.get("consumer_number")
        end_date = datetime.now()
        start_date = end_date - timedelta(days=BILLED_USAGE_LOOKBACK_DAYS)

        raw_billed = await self.api.get_billed_usage(consumer_number, start_date, end_date)
        billed_usage = validate_billed_usage(raw_billed)
        if billed_usage is None:
            _LOGGER.info("No billed usage periods yet for consumer %s", consumer_number)
            return None

        entry = {
            "consumer_number": consumer_number,
            "billed_usage": billed_usage,
            "last_updated": end_date.isoformat(),
        }
        if service.get("type") == SERVICE_TYPE_GAS:
            entry["meter_reading"] = await self._fetch_meter_reading(consumer_number)
        return entry

    async def _fetch_meter_reading(self, consumer_number: str) -> dict[str, Any] | None:
        """Fetch the meter register read from the consumer's latest bill.

        Best-effort: a /bills failure only loses the reads, so it's logged
        and None is returned rather than failing the billed usage.
        """
        try:
            bills = await self.api.get_bills()
            return validate_meter_reading(bills, consumer_number)
        except Exception as err:  # noqa: BLE001 - optional reads must never fail the update
            _LOGGER.warning("Failed to fetch meter reads for consumer %s: %s", consumer_number, err)
            return None

    async def _fetch_property_usage(self, property_data: dict[str, Any]) -> dict[str, Any] | None:
        """Fetch usage data for a single property."""
        property_id = property_data.get("id")
        property_services = property_data.get("services", [])
        property_usage = {}
        
        for service in property_services:
            service_type = service.get("type")
            consumer_number = service.get("consumer_number")
            
            if not consumer_number or service_type not in self.services:
                continue
            
            if not service.get("active", True):
                continue
            
            try:
                if not service_has_interval_usage(service):
                    billed_entry = await self._fetch_billed_service_usage(service)
                    if billed_entry:
                        property_usage[service_type] = billed_entry
                    continue

                start_date, end_date = self._get_usage_period_dates(service)
                
                raw_usage = await self.api.get_usage_data(
                    consumer_number, start_date, end_date
                )
                
                # Check if API returned an error response
                if isinstance(raw_usage, dict) and raw_usage.get("error"):
                    error_message = raw_usage.get("error_message", "Unknown error")
                    # BASIC/manual-read gas meters don't have half-hourly
                    # interval usage - the API returns this as an error for
                    # every request, which is expected, not a failure.
                    is_no_interval_usage = "does not have interval usages" in error_message
                    log_method = _LOGGER.info if is_no_interval_usage else _LOGGER.warning
                    log_method(
                        "API returned error for %s service (consumer %s): %s - %s. "
                        "Skipping this service but continuing with others.",
                        service_type,
                        consumer_number,
                        error_message,
                        raw_usage.get("error_details", "No details")
                    )
                    # Skip this service but continue with others
                    continue
                
                validated_usage = validate_usage_data(raw_usage)
                
                period_days = (end_date - start_date).days
                
                property_usage[service_type] = {
                    "consumer_number": consumer_number,
                    "usage_data": validated_usage,
                    "last_updated": end_date.isoformat(),
                    "start_date": start_date.isoformat(),
                    "end_date": end_date.isoformat(),
                    "period_days": period_days,
                }
                
            except Exception as err:
                await self._error_recovery.async_handle_error(
                    err, ErrorType.API_DATA_INVALID, 
                    {"property_id": property_id, "service_type": service_type}
                )
                continue
        
        if property_usage:
            return {
                "property": property_data,
                "services": property_usage,
            }
        
        return None
    
    async def _fetch_usage_data_optimized(self) -> dict[str, Any]:
        """Fetch usage data with performance optimizations."""
        usage_data = {}
        
        # Use data processor for optimized calculations
        for property_data in self._properties:
            property_id = property_data.get("id")
            if property_id not in self.selected_accounts:
                continue
            
            property_usage = await self._fetch_property_usage(property_data)
            if property_usage:
                usage_data[property_id] = property_usage
        
        return usage_data
    
    def get_performance_metrics(self) -> dict[str, Any]:
        """Get performance metrics for the coordinator."""
        return self._performance_monitor.get_performance_stats()
    
    def get_error_statistics(self) -> dict[str, Any]:
        """Get error recovery statistics."""
        return self._error_recovery.get_error_statistics()

    async def async_refresh_credentials(
        self, username: str, password: str
    ) -> bool:
        """Refresh credentials and test authentication."""
        try:
            # Update credentials
            self.username = username
            self.password = password
            
            # Clear cached auth token to force re-authentication
            self.api._access_token = None
            self.api._refresh_token = None
            self.api._token_expires = None
            
            # Test new credentials
            success = await self.api.authenticate(username, password)
            if success:
                # Clear cached data to force refresh
                self._customer_data = None
                self._properties = []
                
                # Trigger data refresh
                await self.async_refresh()
                
            return success
            
        except Exception as err:
            _LOGGER.error("Failed to refresh credentials: %s", err)
            return False

    async def async_update_account_selection(
        self, selected_accounts: list[str], services: list[str]
    ) -> None:
        """Update account and service selection."""
        self.selected_accounts = selected_accounts
        self.services = services
        
        # Trigger data refresh with new selection
        await self.async_refresh()

    def get_property_data(self, property_id: str) -> dict[str, Any] | None:
        """Get cached property data by ID."""
        if not self.data or "usage_data" not in self.data:
            return None
        
        return self.data["usage_data"].get(str(property_id))

    def get_service_usage(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Get usage data for a specific property and service."""
        property_data = self.get_property_data(property_id)
        if not property_data:
            return None
        
        return property_data.get("services", {}).get(service_type)

    def get_billed_usage(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Get the latest billed period for a gas/BASIC property and service."""
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data:
            return None

        return service_data.get("billed_usage")

    def get_meter_reading(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Get the latest bill's meter register read for a gas property and service."""
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data:
            return None

        return service_data.get("meter_reading")

    def get_latest_usage(self, property_id: str, service_type: str) -> float | None:
        """Get the most recent usage value for a property and service."""
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        if not usage_data:
            return None
        
        # Return the latest day's usage
        return usage_data[-1].get("usage", 0.0)

    def get_total_cost(self, property_id: str, service_type: str) -> float | None:
        """Get the total (GST-exclusive, net of export credit) cost for a property and service.

        Delegates to get_net_total_cost, which sums import_cost/export_credit
        directly, rather than reading the pre-aggregated usage_data["total_cost"]
        field - both are ex-GST on the import side, but computing it here
        keeps this and get_net_total_cost as a single source of truth rather
        than two aggregations that could drift apart.
        """
        return self.get_net_total_cost(property_id, service_type)

    def get_total_usage(self, property_id: str, service_type: str) -> float | None:
        """Get the total usage for a property and service."""
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        return service_data["usage_data"].get("total_usage", 0.0)

    def get_service_metadata(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Get service metadata (NMI, meter type, solar, etc.) for a property and service."""
        property_data = self.get_property_data(property_id)
        if not property_data:
            return None
        
        property_info = property_data.get("property", {})
        services = property_info.get("services", [])
        
        service_metadata = next(
            (s for s in services if s.get("type") == service_type),
            None
        )
        
        return service_metadata

    def get_service_rates(self, property_id: str, service_type: str) -> list[dict[str, Any]]:
        """Get the validated tariff rates list for a property and service."""
        metadata = self.get_service_metadata(property_id, service_type)
        if not metadata:
            return []

        return metadata.get("rates", [])

    def _find_service_charge_rate(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Find the daily service/supply charge rate for a property and service.

        Identified by a bare "day" unit (case-insensitive) - real payloads
        use rate type "F" for both this charge (unit "Day") and demand
        charges (unit "KW/day"), so type alone can't distinguish them and
        isn't used here; unit is compared case-insensitively since the API
        has been observed to send both "day" and "Day". If more than one
        rate matches, the first in list order is used.
        """
        rates = self.get_service_rates(property_id, service_type)
        return next(
            (r for r in rates if isinstance(r.get("unit"), str) and r["unit"].lower() == "day"),
            None,
        )

    def _is_demand_plan(self, property_id: str, service_type: str) -> bool:
        """Return whether the service's plan is a Demand-tariff plan.

        Detected via planName containing "demand" case-insensitively - Red
        Energy's own site draws this exact distinction ("Demand Tariffs"
        vs. "Residential Time of Use tariff"). A missing/None planName
        returns False, never True - unknown must never be treated as
        "yes, bill a demand charge."
        """
        metadata = self.get_service_metadata(property_id, service_type) or {}
        plan_name = metadata.get("planName")
        if not isinstance(plan_name, str):
            return False
        return "demand" in plan_name.lower()

    # Season windows for demand-rate selection, hardcoded per Red Energy's
    # published seasonal demand tariff structure (not derivable from any
    # API field - the API returns all seasonal rates simultaneously with
    # no "current season" indicator).
    #   Summer: 1 Nov - 31 Mar (wraps the year boundary)
    #   Non-Summer: 1 Jun - 31 Aug
    #   Temperate: 1 Apr - 31 May, and 1 Sep - 31 Oct
    _DEMAND_SEASON_LABELS: dict[str, frozenset[str]] = {
        "SUMMER": frozenset({"demand summer"}),
        "NON_SUMMER": frozenset({"demand non summer"}),
        "TEMPERATE": frozenset({"demand temperate peak", "demand temperate"}),
    }

    @staticmethod
    def _demand_season_for_date(on_date: date) -> str:
        """Return which seasonal demand season label applies to on_date."""
        month = on_date.month
        if month in (11, 12, 1, 2, 3):
            return "SUMMER"
        if month in (6, 7, 8):
            return "NON_SUMMER"
        # Remaining months: 4, 5, 9, 10 are all TEMPERATE in full
        return "TEMPERATE"

    def _get_demand_rate(
        self, property_id: str, service_type: str, on_date: date | None = None
    ) -> dict[str, Any] | None:
        """Find the seasonal demand-charge rate applicable on on_date.

        Matches by normalized rate_desc against the season's label set
        (see _DEMAND_SEASON_LABELS), mirroring cl2_inference.resolve_rate_roles's
        matching style. Returns None - never guesses - when zero or more
        than one rate matches the resolved season's label set.
        """
        if on_date is None:
            on_date = datetime.now().date()

        season = self._demand_season_for_date(on_date)
        labels = self._DEMAND_SEASON_LABELS[season]

        rates = self.get_service_rates(property_id, service_type)
        matches = []
        for rate in rates:
            rate_desc = rate.get("rate_desc")
            if not isinstance(rate_desc, str):
                continue
            normalized = " ".join(rate_desc.strip().lower().split())
            if normalized in labels:
                matches.append(rate)

        if len(matches) == 1:
            return matches[0]
        return None

    def get_billing_period_service_charge(self, property_id: str, service_type: str) -> float | None:
        """Get the accumulated service charge from the billing period start
        through the latest completed usageDate, inclusive.

        Uses the latest completed usageDate as the period end - not
        datetime.now() - so a day with no confirmed usage data yet is
        never counted as a represented day.
        """
        rate = self._find_service_charge_rate(property_id, service_type)
        if rate is None:
            return None

        latest_usage_date_str = self.get_latest_usage_date(property_id, service_type)
        if not latest_usage_date_str:
            return None

        try:
            billing_period_end = datetime.strptime(latest_usage_date_str, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None

        service_metadata = self.get_service_metadata(property_id, service_type) or {}
        billing_period_start = self._get_billing_period_start(service_metadata).date()

        if billing_period_end < billing_period_start:
            return None

        represented_day_count = (billing_period_end - billing_period_start).days + 1
        return rate["rate_incl_gst_dollars"] * represented_day_count

    def get_billing_period_demand_charge(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Get the accumulated demand charge from the billing period start
        through the latest completed usageDate, inclusive.

        Returns None when the plan isn't a Demand plan (see
        _is_demand_plan), when there's no resolvable seasonal demand rate
        for today (see _get_demand_rate), or when max demand data is
        unavailable for the period. The demand charge is
        max_demand_kw * demand_rate_incl_gst, accrued per represented day
        - mirroring get_billing_period_service_charge's day-count
        convention (latest completed usageDate as period end, not
        datetime.now(), so an unconfirmed day is never counted).
        """
        if not self._is_demand_plan(property_id, service_type):
            return None

        demand_rate = self._get_demand_rate(property_id, service_type)
        if demand_rate is None:
            return None

        max_demand_data = self.get_max_demand_data(property_id, service_type)
        if max_demand_data is None:
            return None
        max_demand_kw = max_demand_data["max_demand_kw"]

        latest_usage_date_str = self.get_latest_usage_date(property_id, service_type)
        if not latest_usage_date_str:
            return None

        try:
            billing_period_end = datetime.strptime(latest_usage_date_str, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None

        service_metadata = self.get_service_metadata(property_id, service_type) or {}
        billing_period_start = self._get_billing_period_start(service_metadata).date()

        if billing_period_end < billing_period_start:
            return None

        represented_day_count = (billing_period_end - billing_period_start).days + 1
        demand_rate_incl_gst = demand_rate["rate_incl_gst_dollars"]

        return {
            "demand_charge": max_demand_kw * demand_rate_incl_gst * represented_day_count,
            "max_demand_kw": max_demand_kw,
            "demand_rate_incl_gst": demand_rate_incl_gst,
            "demand_rate_desc": demand_rate["rate_desc"],
            "represented_day_count": represented_day_count,
        }

    def get_projected_charges(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Estimate the current billing cycle's total charge, GST-inclusive.

        Red Energy's API has no "projected charges" field (see issue #75) -
        this linearly extrapolates GST-inclusive net cost-to-date across the
        full billing cycle:

            net_cost_to_date / days_elapsed * days_in_cycle

        net_cost_to_date is (import_cost * GST_MULTIPLIER) - export_credit,
        computed here rather than via get_total_cost/get_net_total_cost -
        those are GST-exclusive (feed Current Period Import Cost/Net Cost,
        which disclose their ex-GST basis via a "gst_basis" attribute) -
        uplifting their already-net result would incorrectly inflate the
        export_credit component too, since it has no GST component itself.

        days_elapsed uses the latest completed usageDate as the period end
        (not datetime.now()) so a day with no confirmed usage yet is never
        counted, matching get_billing_period_service_charge. days_in_cycle
        requires nextBillDate - unlike billing_period_start, which falls
        back to a 30-day window, there's no sane fallback for the cycle's
        end date, so a missing/invalid/non-later nextBillDate returns None.

        Returns a dict with "projected_charges", "net_cost_to_date",
        "days_elapsed", and "days_in_cycle" so sensor attributes can be
        sourced from the same calculation rather than re-deriving it.
        """
        import_cost_ex_gst = self.get_total_import_cost(property_id, service_type)
        export_credit = self.get_total_export_credit(property_id, service_type)
        if import_cost_ex_gst is None or export_credit is None:
            return None
        net_cost_to_date = (import_cost_ex_gst * GST_MULTIPLIER) - export_credit

        latest_usage_date_str = self.get_latest_usage_date(property_id, service_type)
        if not latest_usage_date_str:
            return None

        try:
            billing_period_end = datetime.strptime(latest_usage_date_str, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None

        service_metadata = self.get_service_metadata(property_id, service_type) or {}
        billing_period_start = self._get_billing_period_start(service_metadata).date()

        if billing_period_end < billing_period_start:
            return None

        days_elapsed = (billing_period_end - billing_period_start).days + 1

        next_bill_date_str = service_metadata.get("nextBillDate")
        if not next_bill_date_str:
            return None

        try:
            next_bill_date = datetime.strptime(next_bill_date_str, "%Y-%m-%d").date()
        except (ValueError, TypeError):
            return None

        # nextBillDate is an exclusive boundary - the first day of the *next*
        # cycle, not a chargeable day of this one - symmetric with lastBillDate
        # being excluded via the +1 day in billing_period_start above. Using
        # billing_period_start (not lastBillDate) as the cycle_days anchor
        # keeps both boundaries treated the same way (issue #70 follow-up).
        days_in_cycle = (next_bill_date - billing_period_start).days
        if days_in_cycle <= 0:
            return None

        return {
            "projected_charges": net_cost_to_date / days_elapsed * days_in_cycle,
            "net_cost_to_date": net_cost_to_date,
            "days_elapsed": days_elapsed,
            "days_in_cycle": days_in_cycle,
        }

    def get_estimated_current_period_charges(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Estimate the full billing cycle's total charge, energy + service charge (issue #77).

        get_projected_charges alone is energy-only (net usage cost), not a
        full bill estimate - it excludes the daily service/supply charge.
        This adds that charge, projected across the same days_in_cycle:

            estimated_charges = projected_net_cost + (service_charge_rate * days_in_cycle)

        For Demand-tariff plans (see _is_demand_plan), a third term is
        added - the projected demand charge, using the account's current
        max observed demand extrapolated across the full billing cycle
        at the seasonally-resolved demand rate (see _get_demand_rate):

            + (max_demand_kw * demand_rate_incl_gst * days_in_cycle)

        This mirrors Red Energy's own bill structure (see
        redenergy.com.au/energy-billing/demand-tariffs.html): usage +
        supply charges + a demand charge based on highest 30-minute demand
        in the billing period. Extrapolating today's max observed demand
        across the remaining cycle is an approximation - actual demand
        could still increase before the cycle ends - but it's the same
        linear-extrapolation approach already used for the energy-cost
        projection, and is far closer to Red Energy's own figure than
        omitting the term entirely (previously a ~$35 undercount on a
        live account).

        All terms are GST-inclusive (get_projected_charges computes its
        own GST-inclusive net_cost_to_date; rate_incl_gst_dollars already
        is), so no further GST adjustment is needed here.

        Returns None when there's no daily service-charge rate (some plans
        don't have one) or when the underlying net-cost projection itself
        is unavailable. The demand-charge term is additive and optional -
        its absence (non-Demand plan, or no resolvable demand rate/max
        demand data) never causes this method to return None; the result
        simply omits "estimated_demand_charge"/"demand_rate_incl_gst".
        """
        rate = self._find_service_charge_rate(property_id, service_type)
        if rate is None:
            return None

        projection = self.get_projected_charges(property_id, service_type)
        if projection is None:
            return None

        estimated_service_charge = rate["rate_incl_gst_dollars"] * projection["days_in_cycle"]

        result = {
            "estimated_charges": projection["projected_charges"] + estimated_service_charge,
            "estimated_net_cost": projection["projected_charges"],
            "estimated_service_charge": estimated_service_charge,
            "days_in_cycle": projection["days_in_cycle"],
            "service_rate_incl_gst": rate["rate_incl_gst_dollars"],
        }

        if self._is_demand_plan(property_id, service_type):
            demand_rate = self._get_demand_rate(property_id, service_type)
            max_demand_data = self.get_max_demand_data(property_id, service_type)
            if demand_rate is not None and max_demand_data is not None:
                estimated_demand_charge = (
                    max_demand_data["max_demand_kw"]
                    * demand_rate["rate_incl_gst_dollars"]
                    * projection["days_in_cycle"]
                )
                result["estimated_charges"] += estimated_demand_charge
                result["estimated_demand_charge"] = estimated_demand_charge
                result["demand_rate_incl_gst"] = demand_rate["rate_incl_gst_dollars"]

        return result

    def get_cl2_inference(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Aggregate CL2/TOU inference across a service's usage period.

        Returns None when there's no usage data, or when the account's plan
        rates don't unambiguously resolve all four roles - PEAK, OFFPEAK,
        SHOULDER, and CL2 (resolve_rate_roles() left one or more roles in
        "unresolved_roles") - most accounts have no controlled load, so
        this is the normal case for them, not an error.

        Uses the account's *current* plan rates for every interval in the
        period, including days earlier in the billing cycle - there is no
        historical rate-change data available anywhere in the API, so a
        mid-period rate change will skew inference for days before it. This
        is a known, documented limitation, not something this method can
        detect or correct for.
        """
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None

        daily_entries = service_data["usage_data"].get("usage_data", [])
        if not daily_entries:
            return None

        rates = self.get_service_rates(property_id, service_type)
        role_resolution = resolve_rate_roles(rates)
        if role_resolution["unresolved_roles"]:
            return None

        rates_incl_gst = role_resolution["rates_incl_gst"]
        cl2_rate_incl_gst = role_resolution["cl2_rate_incl_gst"]

        cl2_energy_kwh = 0.0
        corrected_peak_kwh = 0.0
        corrected_shoulder_kwh = 0.0
        corrected_offpeak_kwh = 0.0
        cl2_cost = 0.0
        reconstructed_import_cost = 0.0
        api_import_cost = 0.0
        accepted_interval_count = 0
        rejected_interval_count = 0
        rejection_reasons: dict[str, int] = {}

        for daily_entry in daily_entries:
            intervals = daily_entry.get("intervals", [])
            if not isinstance(intervals, list):
                continue

            for interval in intervals:
                result = infer_cl2_interval(interval, rates_incl_gst, cl2_rate_incl_gst)

                if not result["accepted"]:
                    rejected_interval_count += 1
                    reason = result["reason"] or "unknown"
                    rejection_reasons[reason] = rejection_reasons.get(reason, 0) + 1
                    continue

                accepted_interval_count += 1
                cl2_energy_kwh += result["cl2_kwh"]
                cl2_cost += result["cl2_kwh"] * cl2_rate_incl_gst
                reconstructed_import_cost += result["reconstructed_cost"]
                api_import_cost += result["api_cost"]

                tariff_component = interval.get("tariff_component")
                if tariff_component == "PEAK":
                    corrected_peak_kwh += result["tou_kwh"]
                elif tariff_component == "SHOULDER":
                    corrected_shoulder_kwh += result["tou_kwh"]
                elif tariff_component == "OFFPEAK":
                    corrected_offpeak_kwh += result["tou_kwh"]

        return {
            "cl2_energy_kwh": round(cl2_energy_kwh, 3),
            "corrected_peak_kwh": round(corrected_peak_kwh, 3),
            "corrected_shoulder_kwh": round(corrected_shoulder_kwh, 3),
            "corrected_offpeak_kwh": round(corrected_offpeak_kwh, 3),
            "cl2_cost": round(cl2_cost, 2),
            "reconstructed_import_cost": round(reconstructed_import_cost, 2),
            "api_import_cost": round(api_import_cost, 2),
            "reconciliation_difference": round(reconstructed_import_cost - api_import_cost, 2),
            "accepted_interval_count": accepted_interval_count,
            "rejected_interval_count": rejected_interval_count,
            "rejection_reasons": rejection_reasons,
            "rates_used": {**rates_incl_gst, "CL2": cl2_rate_incl_gst},
            "rates_source": "current plan rates (no historical rate data available)",
        }

    def _get_latest_usage_entry(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Return the usage_data entry with the latest usageDate.

        Selects by max date rather than assuming the API returns entries
        in order, so results stay correct if the API ever returns them
        out of order.
        """
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None

        usage_data = service_data["usage_data"].get("usage_data", [])
        if not usage_data:
            return None

        dated_entries = [entry for entry in usage_data if entry.get("date")]
        if not dated_entries:
            return usage_data[-1]

        return max(dated_entries, key=lambda entry: entry["date"])

    def get_latest_usage_date(self, property_id: str, service_type: str) -> str | None:
        """Get the usageDate of the most recent daily usage entry."""
        entry = self._get_latest_usage_entry(property_id, service_type)
        return entry.get("date") if entry else None

    def get_latest_import_usage(self, property_id: str, service_type: str) -> float | None:
        """Get the most recent daily import usage."""
        entry = self._get_latest_usage_entry(property_id, service_type)
        return entry.get("import_usage", 0.0) if entry else None

    def get_latest_export_usage(self, property_id: str, service_type: str) -> float | None:
        """Get the most recent daily export usage."""
        entry = self._get_latest_usage_entry(property_id, service_type)
        return entry.get("export_usage", 0.0) if entry else None

    def get_total_import_usage(self, property_id: str, service_type: str) -> float | None:
        """Get total import usage over period."""
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        return sum(entry.get("import_usage", 0) for entry in usage_data)

    def get_total_export_usage(self, property_id: str, service_type: str) -> float | None:
        """Get total export usage over period."""
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        return sum(entry.get("export_usage", 0) for entry in usage_data)

    def get_period_import_usage(self, property_id: str, service_type: str, period: str) -> float | None:
        """Get total import usage for specific time period (PEAK/OFFPEAK/SHOULDER)."""
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        field_name = f"{period.lower()}_import_usage"
        return sum(entry.get(field_name, 0) for entry in usage_data)

    def get_period_export_usage(self, property_id: str, service_type: str, period: str) -> float | None:
        """Get total export usage for specific time period (PEAK/OFFPEAK/SHOULDER)."""
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        field_name = f"{period.lower()}_export_usage"
        return sum(entry.get(field_name, 0) for entry in usage_data)

    def get_total_import_cost(self, property_id: str, service_type: str) -> float | None:
        """Get total import cost over period, GST-exclusive.

        entry["import_cost"] is sourced from consumptionDollar, which Red
        Energy's API returns ex-GST (see api.py's _normalize_usage_entry
        docstring) and is returned here as-is. Feeds Current Period Import
        Cost / Current Period Net Cost, which are ex-GST and disclose this
        via a "gst_basis" attribute. get_projected_charges applies its own
        GST uplift for the forward-looking Projected Net Cost/Charges
        sensors, which are GST-inclusive.
        """
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None

        usage_data = service_data["usage_data"].get("usage_data", [])
        return sum(entry.get("import_cost", 0) for entry in usage_data)

    def get_total_export_credit(self, property_id: str, service_type: str) -> float | None:
        """Get total export credit over period.

        Not GST-uplifted: generationDollar (FIT/solar export credit) is not
        a GST-bearing supply, so entry["export_credit"] has no GST component
        to add or strip.
        """
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None

        usage_data = service_data["usage_data"].get("usage_data", [])
        return sum(entry.get("export_credit", 0) for entry in usage_data)

    def get_net_total_cost(self, property_id: str, service_type: str) -> float | None:
        """Get net total cost (GST-exclusive import - export credit) over period."""
        import_cost = self.get_total_import_cost(property_id, service_type)
        export_credit = self.get_total_export_credit(property_id, service_type)

        if import_cost is None or export_credit is None:
            return None

        return import_cost - export_credit

    def get_max_demand_data(self, property_id: str, service_type: str) -> dict[str, Any] | None:
        """Get maximum demand data (kW and timestamp)."""
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        if not usage_data:
            return None
        
        max_demand_kw = None
        max_demand_time = None
        max_demand_date = None

        for entry in usage_data:
            demand = entry.get("max_demand_kw")
            if demand is None:
                continue
            if max_demand_kw is None or demand > max_demand_kw:
                max_demand_kw = demand
                max_demand_time = entry.get("max_demand_time")
                max_demand_date = entry.get("date")

        if max_demand_kw is None:
            return None

        return {
            "max_demand_kw": max_demand_kw,
            "max_demand_time": max_demand_time,
            "max_demand_date": max_demand_date
        }

    def get_total_carbon_emission(self, property_id: str, service_type: str) -> float | None:
        """Get total carbon emissions over period."""
        service_data = self.get_service_usage(property_id, service_type)
        if not service_data or "usage_data" not in service_data:
            return None
        
        usage_data = service_data["usage_data"].get("usage_data", [])
        return sum(entry.get("carbon_emission_tonne", 0) for entry in usage_data)

    def get_latest_import_cost(self, property_id: str, service_type: str) -> float | None:
        """Get the most recent daily import cost, GST-exclusive (see get_total_import_cost)."""
        entry = self._get_latest_usage_entry(property_id, service_type)
        return entry.get("import_cost", 0.0) if entry else None

    def get_latest_export_credit(self, property_id: str, service_type: str) -> float | None:
        """Get the most recent daily export credit."""
        entry = self._get_latest_usage_entry(property_id, service_type)
        return entry.get("export_credit", 0.0) if entry else None
