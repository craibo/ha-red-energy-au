"""Data validation utilities for Red Energy integration."""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Users paste DEBUG logs into public GitHub issues, and Red Energy's responses
# carry the customer's name, birth date, email, phone, loyalty number and
# address. Log a payload's shape (types, lengths, key names) instead: it is
# enough to debug a changed response and carries none of that.
_MAX_KEYS = 40


def _keys(value: dict[Any, Any]) -> str:
    keys = [str(key) for key in value]
    shown = ", ".join(keys[:_MAX_KEYS])
    if len(keys) > _MAX_KEYS:
        shown += f", ... (+{len(keys) - _MAX_KEYS})"
    return f"dict(keys: {shown})"


def describe_shape(value: Any) -> str:
    """Return a value-free description: type, length and key names."""
    if isinstance(value, dict):
        return _keys(value)
    if isinstance(value, list):
        if not value:
            return "list[0]"
        first = value[0]
        inner = _keys(first) if isinstance(first, dict) else type(first).__name__
        return f"list[{len(value)}] of {inner}"
    return type(value).__name__


# The other thing logs must not carry: when the API returns no property number,
# the property ID is built from the street address (validate_single_property).
# That ID is stored and is part of unique_ids and device identifiers, so it
# can't change. It is also logged in many places - alone, in ID lists, inside
# unique_ids, in exception text and tracebacks - so it is replaced as each
# record is logged rather than at every call site.
SYNTHETIC_ID_PREFIX = "property_"

# Modules that log. A logger's filters don't apply to its children, so each
# needs the filter itself (a test checks this list is complete).
_LOGGING_MODULES = (
    "api",
    "button",
    "config_flow",
    "config_migration",
    "coordinator",
    "data_validation",
    "device_manager",
    "diagnostics",
    "error_recovery",
    "performance",
    "sensor",
    "services",
    "state_manager",
    "statistics",
)

# synthetic ID -> what to log instead (numbered so accounts stay distinct)
_aliases: dict[str, str] = {}


def register_property_id(property_id: object) -> None:
    """Hide this property ID from future log records, if it is a synthetic one."""
    text = str(property_id)
    if text.startswith(SYNTHETIC_ID_PREFIX) and text not in _aliases:
        _aliases[text] = f"synthetic_account_{len(_aliases) + 1}"


def redact(text: str) -> str:
    """Replace every registered synthetic ID in text with its alias."""
    if not _aliases:
        return text
    # Longest first, in one pass, so one ID that starts another can't split it.
    pattern = "|".join(re.escape(known) for known in sorted(_aliases, key=len, reverse=True))
    return re.sub(pattern, lambda match: _aliases[match.group()], text)


class _SyntheticIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not _aliases:
            return True
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - let logging report the bad call
            return True
        redacted = redact(message)
        if record.exc_info:
            traceback = logging.Formatter().formatException(record.exc_info)
            if redact(traceback) != traceback:
                # Handlers format exc_info themselves, so swap it for clean text.
                redacted = f"{redacted}\n{redact(traceback)}"
                record.exc_info = record.exc_text = None
        if redacted != message:
            record.msg, record.args = redacted, None
        return True


SYNTHETIC_ID_FILTER = _SyntheticIdFilter()


def install_log_redaction(package: str) -> None:
    """Attach the filter to the integration's loggers."""
    for name in (package, *(f"{package}.{module}" for module in _LOGGING_MODULES)):
        logging.getLogger(name).addFilter(SYNTHETIC_ID_FILTER)


class DataValidationError(Exception):
    """Exception raised when data validation fails."""


def build_property_display_name(property_id: str, validated_property: dict[str, Any], service_label: str) -> str:
    """Build the "{address} - {service} ({accountNumber})" display name used
    for devices and account picker labels. Falls back to the property ID when
    the address or account number aren't available (e.g. synthetic IDs)."""
    address = validated_property.get("extra_short_form") or str(property_id)
    account_number = validated_property.get("account_number")

    name_parts = [address, service_label]
    display_name = " - ".join(part for part in name_parts if part)
    if account_number:
        display_name = f"{display_name} ({account_number})"
    return display_name


def validate_customer_data(data: dict[str, Any]) -> dict[str, Any]:
    """Validate customer data from Red Energy API."""
    if not isinstance(data, dict):
        raise DataValidationError("Customer data must be a dictionary")
    
    _LOGGER.debug("Validating customer data with keys: %s", list(data.keys()))
    
    customer_id = data.get("id") or data.get("customerId") or data.get("customer_id")
    if not customer_id:
        email = data.get("email") or data.get("emailAddress") or "unknown@redenergy.com.au"
        customer_id = f"customer_{email.split('@')[0]}"
        _LOGGER.info("No customer ID found in API response, generated a synthetic ID")
    
    customer_name = data.get("name") or data.get("customerName") or data.get("displayName") or "Red Energy Customer"
    customer_email = data.get("email") or data.get("emailAddress") or "unknown@redenergy.com.au"
    
    validated_data = {
        "id": str(customer_id),
        "name": str(customer_name).strip(),
        "email": str(customer_email).strip().lower(),
    }
    
    phone = data.get("phone") or data.get("phoneNumber") or data.get("mobile")
    if phone:
        validated_data["phone"] = str(phone).strip()
    
    _LOGGER.debug("Validated customer data")
    return validated_data


def validate_properties_data(data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate properties data from Red Energy API."""
    if not isinstance(data, list):
        raise DataValidationError("Properties data must be a list")
    
    if not data:
        raise DataValidationError("No properties found in response")
    
        _LOGGER.debug("Validating %d properties from API", len(data))
    validated_properties = []
    
    for i, property_data in enumerate(data):
        try:
            _LOGGER.debug("Validating property %d: %s", i, describe_shape(property_data))
            validated_property = validate_single_property(property_data)
            validated_properties.append(validated_property)
            _LOGGER.debug("  Property %d validated successfully: ID=%s", i, validated_property.get("id"))
        except DataValidationError as err:
            _LOGGER.error("  ✗ Property %d validation failed: %s", i, err)
            _LOGGER.error("     Property data shape: %s", describe_shape(property_data))
            # Skip invalid properties rather than failing completely
            continue
    
    if not validated_properties:
        _LOGGER.error("No valid properties after validation! Response shape: %s", describe_shape(data))
        raise DataValidationError("No valid properties after validation")
    
    _LOGGER.debug("Successfully validated %d of %d properties", len(validated_properties), len(data))
    return validated_properties


def validate_single_property(data: dict[str, Any]) -> dict[str, Any]:
    """Validate a single property."""
    if not isinstance(data, dict):
        raise DataValidationError("Property data must be a dictionary")
    
    _LOGGER.debug("Validating property with keys: %s", list(data.keys()))

    # accountNumber is not always unique per property - Red Energy can group
    # multiple physical properties under one billing account, in which case
    # they all share the same accountNumber. propertyPhysicalNumber is unique
    # per property, so prefer propertyNumber (or a composed equivalent) to
    # avoid collapsing distinct properties into a single id downstream.
    property_physical_number = data.get("propertyPhysicalNumber")
    account_number = data.get("accountNumber")
    property_id = (
        data.get("id")
        or data.get("propertyId")
        or data.get("property_id")
        or data.get("propertyNumber")
        or (f"{property_physical_number}.{account_number}" if property_physical_number and account_number else None)
        or account_number
    )

    if not property_id:
        address = data.get("address", {})
        if isinstance(address, dict):
            address_parts = [
                str(address.get("street", "")),
                str(address.get("city", "")),
                str(address.get("postcode", ""))
            ]
            address_key = "_".join([p for p in address_parts if p]).replace(" ", "_")[:50]
            if address_key:
                property_id = f"property_{address_key}"
            else:
                property_id = f"property_{hash(str(data)) % 100000}"
        else:
            property_id = f"property_{hash(str(data)) % 100000}"
        
        register_property_id(property_id)
        _LOGGER.info("No property ID found in API response, generated a synthetic ID")
    
    # Get property name - try various fields
    property_name = data.get("name") or data.get("propertyName")

    address_data = data.get("address", {})
    display_addresses = (
        address_data.get("displayAddresses", {}) if isinstance(address_data, dict) else {}
    )
    if not isinstance(display_addresses, dict):
        display_addresses = {}

    # extraShortForm (e.g. "100 Main Street") is the preferred short label for
    # device/entity display names - shorter than shortForm, which usually
    # includes the suburb too.
    extra_short_form = display_addresses.get("extraShortForm")

    # If no name, try to build from address
    if not property_name:
        property_name = display_addresses.get("shortForm") or extra_short_form

        # Fall back to building from address parts
        if not property_name and isinstance(address_data, dict):
            house = (address_data.get("house") or "").strip()
            street = (address_data.get("street") or "").strip()
            suburb = (address_data.get("suburb") or "").strip()
            if house and street and suburb:
                property_name = f"{house} {street}, {suburb}"
            elif street and suburb:
                property_name = f"{street}, {suburb}"

    # Final fallback
    if not property_name:
        property_name = f"Property {property_id}"

    if not extra_short_form:
        extra_short_form = property_name
    
    # API can return either "services" or "consumers"
    services_data = data.get("services") or data.get("consumers", [])
    _LOGGER.debug("Property %s has %d services/consumers", property_id, len(services_data) if isinstance(services_data, list) else 0)
    
    validated_property = {
        "id": str(property_id),
        "name": str(property_name),
        "address": validate_address(data.get("address", {})),
        "services": validate_services(services_data),
        "property_physical_number": str(property_physical_number) if property_physical_number else None,
        "account_number": str(account_number) if account_number else None,
        "extra_short_form": str(extra_short_form),
    }
    
    _LOGGER.debug("Validated property %s with %d services",
                validated_property["id"], len(validated_property["services"]))
    return validated_property


def validate_address(data: dict[str, Any]) -> dict[str, Any]:
    """Validate address data."""
    if not isinstance(data, dict):
        data = {}
    
    house = (data.get("house") or "").strip()
    street = (data.get("street") or "").strip()
    
    if house and street:
        full_street = f"{house} {street}"
    elif street:
        full_street = street
    elif house:
        full_street = house
    else:
        full_street = ""
    
    city = (data.get("city") or "").strip()
    if not city:
        city = (data.get("suburb") or "").strip()
    
    return {
        "street": full_street,
        "city": city,
        "state": (data.get("state") or "").strip(),
        "postcode": (data.get("postcode") or "").strip(),
    }


def validate_services(data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Validate services data."""
    if not isinstance(data, list):
        return []
    
    validated_services = []
    
    for service in data:
        try:
            validated_service = validate_single_service(service)
            validated_services.append(validated_service)
        except DataValidationError as err:
            _LOGGER.warning("Service validation failed: %s", err)
            continue
    
    return validated_services


def validate_single_service(data: dict[str, Any]) -> dict[str, Any]:
    """Validate a single service."""
    if not isinstance(data, dict):
        raise DataValidationError("Service data must be a dictionary")
    
    # Handle both formats: "type" or "utility"
    service_type = data.get("type", "").lower()
    
    # API returns "utility" with values "E" or "G"
    if not service_type:
        utility = data.get("utility", "").upper()
        if utility == "E":
            service_type = "electricity"
        elif utility == "G":
            service_type = "gas"
        else:
            raise DataValidationError(f"Invalid utility type: {utility}")
    
    if service_type not in ["electricity", "gas"]:
        raise DataValidationError(f"Invalid service type: {service_type}")
    
    # Handle both "consumer_number" and "consumerNumber"
    consumer_number = data.get("consumer_number") or data.get("consumerNumber")
    if not consumer_number:
        raise DataValidationError("Service missing consumer_number/consumerNumber")
    
    # Handle both "active" (boolean) and "status" (ON/OFF)
    is_active = data.get("active", True)
    if not isinstance(is_active, bool):
        status = data.get("status", "").upper()
        is_active = status == "ON"
    
    _LOGGER.debug("Validated service: type=%s, consumer=%s, active=%s", 
                 service_type, consumer_number, is_active)
    
    validated_service = {
        "type": service_type,
        "consumer_number": str(consumer_number),
        "active": is_active,
    }
    
    # Preserve additional metadata fields from the API response
    metadata_fields = [
        "nmi",
        "nmiWithChecksum",
        "meterType",
        "solar",
        "productName",
        "linesCompany",
        "balanceDollar",
        "arrearsDollar",
        "lastBillDate",
        "nextBillDate",
        "billingFrequency",
        "chargeClass",
        "jurisdiction",
        "status",
        "latitude",
        "longitude",
        "entryDate",
        "finalDate",
    ]
    
    for field in metadata_fields:
        if field in data:
            validated_service[field] = data[field]

    # Nested fields not covered by the flat allowlist above
    payment_type_detail = data.get("paymentTypeDetail")
    if isinstance(payment_type_detail, dict) and payment_type_detail.get("paymentTypeDescription"):
        validated_service["paymentTypeDescription"] = payment_type_detail["paymentTypeDescription"]

    current_plan = data.get("currentPlan")
    if isinstance(current_plan, dict) and current_plan.get("promotionDesc"):
        validated_service["promotionDesc"] = current_plan["promotionDesc"]
    if isinstance(current_plan, dict) and current_plan.get("planName"):
        validated_service["planName"] = current_plan["planName"]

    validated_service["rates"] = validate_rates(
        current_plan.get("rates") if isinstance(current_plan, dict) else None
    )

    return validated_service


def _as_positive_if_numeric(value: Any) -> Any:
    """Return abs(value) if value is numeric, otherwise return it unchanged."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return abs(value)
    return value


def validate_rates(data: Any) -> list[dict[str, Any]]:
    """Validate a currentPlan.rates list.

    rateCode is not unique per service - tiered/step rates (e.g. gas Anytime
    Step1..Step5) repeat the same rateCode and are only distinguished by
    rateDesc, so both fields are required and preserved as-is.

    Red Energy represents the Solar (feed-in) rate as a negative cents value
    since it's a credit rather than a charge. Every other consumer of a rate
    value in this integration (e.g. export_credit in api.py) treats a solar
    credit as positive, and Home Assistant's Energy Dashboard "Return to
    grid" compensation field expects a positive rate too - so the Solar
    rate's monetary fields are normalized to positive here, matching that
    convention. See https://github.com/craibo/ha-red-energy-au/issues/93.
    """
    if not isinstance(data, list):
        return []

    validated_rates = []

    for rate in data:
        if not isinstance(rate, dict):
            continue

        rate_code = rate.get("rateCode")
        rate_desc = rate.get("rateDesc")
        if not rate_code or not rate_desc:
            _LOGGER.warning("Skipping rate entry missing rateCode/rateDesc: %s", rate)
            continue

        try:
            rate_incl_gst_cents = float(rate.get("rateInclGstCents", 0))
        except (ValueError, TypeError) as err:
            _LOGGER.warning("Skipping rate %s with invalid rateInclGstCents: %s", rate_code, err)
            continue

        is_solar_rate = str(rate_desc).strip().lower() == "solar"
        rate_incl_gst_dollars = round(rate_incl_gst_cents / 100, 5)
        rate_excl_gst_cents = rate.get("rateExclGstCents")
        discounted_rate_excl_gst_in_cents = rate.get("discountedRateExclGstInCents")
        discounted_rate_incl_gst_in_cents = rate.get("discountedRateInclGstInCents")

        if is_solar_rate:
            rate_incl_gst_dollars = abs(rate_incl_gst_dollars)
            rate_excl_gst_cents = _as_positive_if_numeric(rate_excl_gst_cents)
            discounted_rate_excl_gst_in_cents = _as_positive_if_numeric(discounted_rate_excl_gst_in_cents)
            discounted_rate_incl_gst_in_cents = _as_positive_if_numeric(discounted_rate_incl_gst_in_cents)

        validated_rates.append({
            "rate_code": str(rate_code),
            "rate_desc": str(rate_desc),
            "rate_incl_gst_dollars": rate_incl_gst_dollars,
            "type": rate.get("type"),
            "rate_excl_gst_cents": rate_excl_gst_cents,
            "discounted_rate_excl_gst_in_cents": discounted_rate_excl_gst_in_cents,
            "discounted_rate_incl_gst_in_cents": discounted_rate_incl_gst_in_cents,
            "unit": rate.get("unit"),
            "unit_step_desc": rate.get("unitStepDesc"),
        })

    return validated_rates


def validate_usage_data(data: dict[str, Any]) -> dict[str, Any]:
    """Validate usage data from Red Energy API."""
    if not isinstance(data, dict):
        raise DataValidationError("Usage data must be a dictionary")
    
    # Check if this is an error response from the API
    if data.get("error"):
        _LOGGER.warning(
            "Skipping validation for error response: %s - %s",
            data.get("error_message", "Unknown error"),
            data.get("error_details", "No details")
        )
        # Return the error response as-is for the coordinator to handle
        return data
    
    # Required fields
    required_fields = ["consumer_number", "usage_data"]
    for field in required_fields:
        if field not in data:
            raise DataValidationError(f"Usage data missing required field: {field}")
    
    usage_entries = data["usage_data"]
    if not isinstance(usage_entries, list):
        raise DataValidationError("usage_data must be a list")
    
    validated_entries = []
    total_usage = 0.0
    total_cost = 0.0
    
    for entry in usage_entries:
        try:
            validated_entry = validate_usage_entry(entry)
            validated_entries.append(validated_entry)
            total_usage += validated_entry["usage"]
            total_cost += validated_entry["cost"]
        except DataValidationError as err:
            _LOGGER.warning("Usage entry validation failed: %s", err)
            continue
    
    return {
        "consumer_number": str(data["consumer_number"]),
        "from_date": data.get("from_date", ""),
        "to_date": data.get("to_date", ""),
        "usage_data": validated_entries,
        "total_usage": round(total_usage, 2),
        "total_cost": round(total_cost, 2),
    }


def validate_usage_entry(data: dict[str, Any]) -> dict[str, Any]:
    """Validate a single usage data entry with breakdown data."""
    if not isinstance(data, dict):
        raise DataValidationError("Usage entry must be a dictionary")
    
    # Validate date
    date_str = data.get("date")
    if not date_str:
        raise DataValidationError("Usage entry missing date")
    
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
    except ValueError as err:
        raise DataValidationError(f"Invalid date format: {date_str}") from err
    
    # Define numeric fields to validate
    numeric_fields = [
        "usage", "cost",
        "import_usage", "export_usage",
        "import_cost", "export_credit", "net_cost",
        "peak_import_usage", "offpeak_import_usage", "shoulder_import_usage",
        "peak_export_usage", "offpeak_export_usage", "shoulder_export_usage",
        "max_demand_kw", "carbon_emission_tonne"
    ]
    
    validated_data = {
        "date": date_str,
        "unit": data.get("unit", "kWh"),
    }

    # Carry through per-interval pricing data, defaulting to an empty list
    # if the input is missing or malformed (not a list)
    intervals = data.get("intervals")
    validated_data["intervals"] = intervals if isinstance(intervals, list) else []

    # Validate all numeric fields
    for field in numeric_fields:
        if field in data and data[field] is not None:
            try:
                value = float(data[field])
                # Handle negative values appropriately based on field type
                if value < 0:
                    if field == "usage":
                        # Net usage can be negative for solar properties (export > import)
                        _LOGGER.debug(
                            "Negative net usage on %s: %.3f kWh (solar export exceeded grid import)",
                            date_str, value
                        )
                    elif field not in ["cost", "net_cost"]:
                        # Other fields (import/export usage) should not be negative
                        _LOGGER.warning(
                            "Negative value for %s on %s: %.3f",
                            field, date_str, value
                        )
                validated_data[field] = value
            except (ValueError, TypeError) as err:
                raise DataValidationError(f"Invalid {field} value: {data.get(field)}") from err
    
    # Validate breakdown sums (with tolerance for floating point)
    # Only validate if breakdown data was available from API
    breakdown_available = data.get("_breakdown_available", False)
    
    if "import_usage" in validated_data:
        peak_import = validated_data.get("peak_import_usage", 0)
        offpeak_import = validated_data.get("offpeak_import_usage", 0)
        shoulder_import = validated_data.get("shoulder_import_usage", 0)
        period_sum = peak_import + offpeak_import + shoulder_import
        
        # Only validate if breakdown data was available from API
        if breakdown_available:
            tolerance = 0.01  # 10 Wh tolerance
            if abs(period_sum - validated_data["import_usage"]) > tolerance:
                _LOGGER.warning(
                    "Import usage breakdown mismatch for %s: total=%.3f, sum=%.3f (diff=%.3f)",
                    date_str, validated_data["import_usage"], period_sum,
                    abs(period_sum - validated_data["import_usage"])
                )
        elif period_sum == 0.0 and validated_data["import_usage"] > 0:
            # Breakdown data not available - this is expected, log at debug level
            _LOGGER.debug(
                "Import usage breakdown unavailable for %s: total=%.3f, breakdown sum=0.000 "
                "(time period data not provided by API)",
                date_str, validated_data["import_usage"]
            )
    
    # Validate export breakdown sums
    if "export_usage" in validated_data:
        peak_export = validated_data.get("peak_export_usage", 0)
        offpeak_export = validated_data.get("offpeak_export_usage", 0)
        shoulder_export = validated_data.get("shoulder_export_usage", 0)
        period_sum = peak_export + offpeak_export + shoulder_export
        
        # Only validate if breakdown data was available from API
        if breakdown_available:
            tolerance = 0.01
            if abs(period_sum - validated_data["export_usage"]) > tolerance:
                _LOGGER.warning(
                    "Export usage breakdown mismatch for %s: total=%.3f, sum=%.3f (diff=%.3f)",
                    date_str, validated_data["export_usage"], period_sum,
                    abs(period_sum - validated_data["export_usage"])
                )
        elif period_sum == 0.0 and validated_data["export_usage"] > 0:
            # Breakdown data not available - this is expected, log at debug level
            _LOGGER.debug(
                "Export usage breakdown unavailable for %s: total=%.3f, breakdown sum=0.000 "
                "(time period data not provided by API)",
                date_str, validated_data["export_usage"]
            )
    
    # Validate cost calculation
    # Tolerance of 0.015 absorbs floating-point rounding on cent-level API values
    if all(k in validated_data for k in ["import_cost", "export_credit", "net_cost"]):
        calculated_net = validated_data["import_cost"] - validated_data["export_credit"]
        if abs(calculated_net - validated_data["net_cost"]) > 0.015:
            _LOGGER.warning(
                "Net cost mismatch for %s: calculated=%.2f, stored=%.2f",
                date_str, calculated_net, validated_data["net_cost"]
            )
    
    # Remove internal metadata before returning
    validated_data.pop("_breakdown_available", None)
    
    return validated_data


def _as_optional_float(value: Any) -> float | None:
    """Return value as a float, or None if it isn't a real number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def validate_billed_usage(data: Any) -> dict[str, Any] | None:
    """Validate /usage/billed data and return its most recent billed period.

    The endpoint returns one summary per bill. Only the latest period (by
    toDate) is kept. fromDate and toDate are both inclusive. Malformed
    periods are skipped rather than failing the whole response. Returns
    None when there are no valid periods (e.g. no bill issued yet).
    """
    if not isinstance(data, list):
        raise DataValidationError(f"Billed usage data must be a list, got {type(data).__name__}")

    periods = []
    for entry in data:
        if not isinstance(entry, dict):
            _LOGGER.warning("Skipping non-dict billed usage period: %s", describe_shape(entry))
            continue
        try:
            from_date = datetime.strptime(entry["fromDate"], "%Y-%m-%d").date()
            to_date = datetime.strptime(entry["toDate"], "%Y-%m-%d").date()
        except (KeyError, TypeError, ValueError):
            _LOGGER.warning("Skipping billed usage period with invalid dates: %s", describe_shape(entry))
            continue
        if to_date < from_date:
            _LOGGER.warning("Skipping billed usage period ending before it starts: %s", describe_shape(entry))
            continue
        periods.append((from_date, to_date, entry))

    if not periods:
        return None

    from_date, to_date, latest = max(periods, key=lambda period: period[1])
    return {
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
        "days": (to_date - from_date).days + 1,
        "consumption_mj": _as_optional_float(latest.get("consumptionMj")),
        "consumption_kwh": _as_optional_float(latest.get("consumptionKwh")),
        "total_charges_dollar": _as_optional_float(latest.get("totalChargesDollar")),
        "is_pricing_reliable": latest.get("isPricingReliable"),
    }


def validate_meter_reading(bills: Any, consumer_number: str) -> dict[str, Any] | None:
    """Return the meter register read from a consumer's latest bill in /bills.

    /bills returns every bill on the login, with consumerNumber as an int
    (services hold it as a string), so matching compares strings. Only the
    first meter's first register is used - gas meters have one. Returns
    None when the consumer has no bill or its latest bill has no register.
    """
    if not isinstance(bills, list):
        raise DataValidationError(f"Bills data must be a list, got {type(bills).__name__}")

    consumer_bills = []
    for bill in bills:
        if not isinstance(bill, dict) or str(bill.get("consumerNumber")) != str(consumer_number):
            continue
        try:
            to_date = datetime.strptime(bill["toDate"], "%Y-%m-%d").date()
        except (KeyError, TypeError, ValueError):
            _LOGGER.warning("Skipping bill with invalid toDate for consumer %s", consumer_number)
            continue
        consumer_bills.append((to_date, bill))

    if not consumer_bills:
        return None

    _, latest = max(consumer_bills, key=lambda item: item[0])
    meter_readings = latest.get("meterReadings")
    if not isinstance(meter_readings, list) or not meter_readings or not isinstance(meter_readings[0], dict):
        return None
    meter = meter_readings[0]
    registers = meter.get("registers")
    if not isinstance(registers, list) or not registers or not isinstance(registers[0], dict):
        return None
    if len(meter_readings) > 1 or len(registers) > 1:
        _LOGGER.debug("Bill for consumer %s has multiple meters/registers - using the first", consumer_number)
    register = registers[0]

    return {
        "meter_number": meter.get("meterNumber"),
        "reading_date": meter.get("readingDate"),
        "previous_read": _as_optional_float(register.get("previousRead")),
        "current_read": _as_optional_float(register.get("currentRead")),
        "read_type": register.get("readType"),
        "estimated": latest.get("estimated"),
        "from_date": latest.get("fromDate"),
        "to_date": latest.get("toDate"),
    }


def sanitize_sensor_name(name: str) -> str:
    """Sanitize a name for use as a sensor name."""
    if not name:
        return "Unknown"
    
    # Remove/replace problematic characters
    sanitized = name.replace("/", "_").replace("\\", "_")
    sanitized = "".join(c for c in sanitized if c.isalnum() or c in " -_.")
    
    # Limit length
    if len(sanitized) > 50:
        sanitized = sanitized[:47] + "..."
    
    return sanitized.strip()


def validate_config_data(config: dict[str, Any]) -> None:
    """Validate configuration data."""
    required_fields = ["username", "password"]
    
    for field in required_fields:
        if field not in config:
            raise DataValidationError(f"Configuration missing required field: {field}")
        
        value = config[field]
        if not value or not isinstance(value, str) or not value.strip():
            raise DataValidationError(f"Configuration field '{field}' must be a non-empty string")
    
    # Validate email format for username
    username = config["username"]
    if "@" not in username or "." not in username.split("@")[-1]:
        raise DataValidationError("Username must be a valid email address")
    
    _LOGGER.debug("Configuration validation passed")