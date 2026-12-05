"""Usage export to a file under the Home Assistant config directory.

The export holds usage and cost figures, consumer numbers and dates. It is
built from an allowlist of fields, so customer details, addresses, property
names and property IDs (which can be address-derived) never reach the file.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import secrets
from datetime import date, datetime, time, timedelta
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .api import RedEnergyAPIError
from .const import DOMAIN
from .coordinator import RedEnergyDataCoordinator, service_has_interval_usage
from .data_validation import DataValidationError, validate_usage_data

# Never www/: Home Assistant serves that folder without authentication.
EXPORT_DIR = "red_energy_exports"

# Longest single /usage/interval request; longer exports are split.
CHUNK_DAYS = 90

DAILY_FIELDS = (
    "date", "unit", "usage",
    "import_usage", "export_usage",
    "import_cost", "export_credit", "net_cost",
    "peak_import_usage", "offpeak_import_usage", "shoulder_import_usage",
    "peak_export_usage", "offpeak_export_usage", "shoulder_export_usage",
    "max_demand_kw", "carbon_emission_tonne",
)
BILLED_FIELDS = (
    "from_date", "to_date", "days",
    "consumption_mj", "consumption_kwh", "total_charges_dollar",
)
CSV_COLUMNS = tuple(dict.fromkeys(
    ("account", "service", "consumer_number", "record_type", *DAILY_FIELDS, *BILLED_FIELDS)
))

# "|" and the full-width forms (U+FF1D and friends) are read as formulas too.
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "|", "\uff1d", "\uff0b", "\uff0d", "\uff20", "\uff5c")
_CSV_CONTROL_PREFIXES = ("\t", "\r", "\n")
# Leading characters a spreadsheet may skip over; the last two (BOM and
# zero-width space) don't count as whitespace to str.isspace().
_CSV_IGNORABLE = re.compile(r"^[\s\ufeff\u200b]+")


async def async_export_usage(
    hass: HomeAssistant, export_format: str, days: int
) -> tuple[str, bool]:
    """Write the last `days` complete days of usage to a new file.

    Returns the file path, and whether Red Energy refused part of the range.
    """
    end = dt_util.now().date() - timedelta(days=1)
    start = end - timedelta(days=days - 1)

    accounts: list[dict[str, Any]] = []
    for entry_data in list(hass.data.get(DOMAIN, {}).values()):
        coordinator: RedEnergyDataCoordinator | None = entry_data.get("coordinator")
        if coordinator is None or not coordinator.data:
            continue
        for property_id, property_data in coordinator.data.get("usage_data", {}).items():
            services = []
            for service in property_data.get("property", {}).get("services", []):
                if (
                    service.get("type") not in coordinator.services
                    or not service.get("consumer_number")
                    or not service.get("active", True)
                ):
                    continue
                services.append(
                    await _async_export_service(coordinator, property_id, service, start, end)
                )
            # A label, not the property ID: that can be built from the address.
            accounts.append({"account": f"account_{len(accounts) + 1}", "services": services})

    if not accounts:
        raise HomeAssistantError("There is no Red Energy data to export yet")

    export = {
        "exported_at": dt_util.now().isoformat(timespec="seconds"),
        "from_date": start.isoformat(),
        "to_date": end.isoformat(),
        "accounts": accounts,
    }
    content = _to_csv(export) if export_format == "csv" else json.dumps(export, indent=2)
    incomplete = any(
        service["unavailable_ranges"] for account in accounts for service in account["services"]
    )

    folder = hass.config.path(EXPORT_DIR)
    # Generated here only - nothing from the caller or the account goes in.
    filename = (
        f"red_energy_usage_{dt_util.now():%Y%m%d_%H%M%S}_{secrets.token_hex(4)}.{export_format}"
    )
    try:
        path = await hass.async_add_executor_job(write_export_file, folder, filename, content)
    except OSError as err:
        raise HomeAssistantError(
            f"Could not write the export file in {folder}: {err.strerror}"
        ) from err
    return path, incomplete


async def _async_export_service(
    coordinator: RedEnergyDataCoordinator,
    property_id: str,
    service: dict[str, Any],
    start: date,
    end: date,
) -> dict[str, Any]:
    """Collect one service's usage between start and end (both inclusive)."""
    result: dict[str, Any] = {
        "service": service["type"],
        "consumer_number": str(service["consumer_number"]),
        "daily_data": [],
        "billed_periods": [],
        "unavailable_ranges": [],
    }

    # Gas and BASIC meters have no daily data, only the latest billed period.
    if not service_has_interval_usage(service):
        billed = coordinator.get_billed_usage(property_id, service["type"])
        if billed and billed["to_date"] >= start.isoformat() and billed["from_date"] <= end.isoformat():
            result["billed_periods"].append({field: billed.get(field) for field in BILLED_FIELDS})
        return result

    # The coordinator only holds the current billing period, so fetch the
    # requested days.
    by_date: dict[str, dict[str, Any]] = {}
    chunk_start = start
    try:
        await coordinator._async_ensure_authenticated()
        while chunk_start <= end:
            chunk_end = min(chunk_start + timedelta(days=CHUNK_DAYS - 1), end)
            raw = await coordinator.api.get_usage_data(
                service["consumer_number"],
                datetime.combine(chunk_start, time.min),
                datetime.combine(chunk_end, time.min),
            )
            if raw.get("error"):
                result["unavailable_ranges"].append(
                    {"from_date": chunk_start.isoformat(), "to_date": chunk_end.isoformat()}
                )
            else:
                for entry in validate_usage_data(raw)["usage_data"]:
                    if start.isoformat() <= entry["date"] <= end.isoformat():
                        by_date[entry["date"]] = {field: entry.get(field) for field in DAILY_FIELDS}
            chunk_start = chunk_end + timedelta(days=1)
    except (RedEnergyAPIError, DataValidationError, aiohttp.ClientError, TimeoutError) as err:
        raise HomeAssistantError(
            "Could not fetch usage from Red Energy, so no export file was written"
        ) from err

    result["daily_data"] = [by_date[day] for day in sorted(by_date)]
    return result


def csv_safe(value: Any) -> Any:
    """Stop spreadsheet programs running a text cell as a formula.

    Numbers are not strings, so negative figures are left as they are.
    """
    if isinstance(value, str) and (
        value.startswith(_CSV_CONTROL_PREFIXES)
        or _CSV_IGNORABLE.sub("", value).startswith(_CSV_FORMULA_PREFIXES)
    ):
        return f"'{value}"
    return value


def _to_csv(export: dict[str, Any]) -> str:
    """One row per day, or per billed period for gas and BASIC meters."""
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=CSV_COLUMNS)
    writer.writeheader()
    for account in export["accounts"]:
        for service in account["services"]:
            records = [("daily", day) for day in service["daily_data"]]
            records += [("billed_period", period) for period in service["billed_periods"]]
            for record_type, record in records:
                row = {
                    "account": account["account"],
                    "service": service["service"],
                    "consumer_number": service["consumer_number"],
                    "record_type": record_type,
                    **record,
                }
                writer.writerow({key: csv_safe(value) for key, value in row.items()})
    return output.getvalue()


def write_export_file(folder: str, filename: str, content: str) -> str:
    """Create a new owner-only file in an owner-only folder (blocking).

    Never follows a symlink and never replaces an existing file.
    """
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        pass
    # Fails if the folder is a symlink; the file is then created relative to
    # this handle, so the folder can't be swapped underneath us.
    folder_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fchmod(folder_fd, 0o700)
        file_fd = os.open(
            filename,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=folder_fd,
        )
        try:
            with os.fdopen(file_fd, "w", encoding="utf-8", newline="") as file:
                os.fchmod(file.fileno(), 0o600)
                file.write(content)
        except BaseException:
            os.unlink(filename, dir_fd=folder_fd)
            raise
    finally:
        os.close(folder_fd)
    return os.path.join(folder, filename)
