"""Logs must never carry the customer's personal data, at any level.

Users are asked to turn on DEBUG logging and paste their logs into public
GitHub issues, so a raw API response or a customer's name, email, phone,
birth date, loyalty number or street address must not appear in any log
record. Shapes (types, counts, key names) are fine: they're what's needed
to debug a changed API response.

Every value below is fake; each test asserts none of them reaches a log.
"""
from __future__ import annotations

from datetime import datetime
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.red_energy.api import RedEnergyAPI, RedEnergyAuthError
from custom_components.red_energy.config_flow import validate_input
from custom_components.red_energy.coordinator import RedEnergyDataCoordinator
from custom_components.red_energy.data_validation import (
    DataValidationError,
    validate_billed_usage,
    validate_customer_data,
    validate_properties_data,
)

FAKE_NAME = "Sentinel Q Personname"
FAKE_EMAIL = "sentinel.person@example.com"
FAKE_EMAIL_LOCAL = "sentinel.person"
FAKE_PHONE = "0400 000 999"
FAKE_BIRTH_DATE = "1901-02-03"
FAKE_LOYALTY = "LOYALTY-SENTINEL-77"
FAKE_STREET = "SENTINEL STREET"

PERSONAL_VALUES = (
    FAKE_NAME,
    FAKE_EMAIL,
    FAKE_EMAIL_LOCAL,
    FAKE_PHONE,
    FAKE_BIRTH_DATE,
    FAKE_LOYALTY,
    FAKE_STREET,
)

RAW_CUSTOMER = {
    "customerNumber": 1000001,
    "title": "MX",
    "name": FAKE_NAME,
    "birthDate": FAKE_BIRTH_DATE,
    "email": FAKE_EMAIL,
    "phone": FAKE_PHONE,
    "loyaltyId": FAKE_LOYALTY,
    "accounts": [{"customerNumber": 1000001, "accountNumber": 2000002}],
}

RAW_PROPERTY = {
    "propertyPhysicalNumber": 3000003,
    "accountNumber": 2000002,
    "address": {"house": "1", "street": FAKE_STREET, "suburb": "TESTVILLE", "postcode": "9999"},
    "consumers": [{
        "consumerNumber": "4000004",
        "utility": "E",
        "status": "ON",
        "meterType": "INTERVAL",
    }],
}


def assert_no_personal_data(caplog) -> None:
    # caplog.text is the formatted output, tracebacks included.
    rendered = "\n".join(record.getMessage() for record in caplog.records) + "\n" + caplog.text
    leaked = [value for value in PERSONAL_VALUES if value in rendered]
    assert not leaked, f"personal data reached the log: {leaked}"


def _api_returning(json_value) -> RedEnergyAPI:
    api = RedEnergyAPI(MagicMock())
    api._access_token = "test_token"
    api._ensure_valid_token = AsyncMock()
    response = AsyncMock()
    response.status = 200
    response.raise_for_status = MagicMock()
    response.json = AsyncMock(return_value=json_value)
    api._session.get.return_value.__aenter__ = AsyncMock(return_value=response)
    api._session.get.return_value.__aexit__ = AsyncMock(return_value=None)
    return api


@pytest.fixture
def debug_logs(caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.red_energy")
    return caplog


@pytest.mark.asyncio
async def test_metadata_refresh_logs_no_customer_or_property_details(debug_logs):
    hass = MagicMock()
    with patch(
        "custom_components.red_energy.coordinator.async_get_clientsession",
        return_value=MagicMock(),
    ):
        coordinator = RedEnergyDataCoordinator(
            hass=hass,
            username=FAKE_EMAIL,
            password="test_pass",
            selected_accounts=["3000003.2000002"],
            services=["electricity"],
        )
    coordinator.api = AsyncMock()
    coordinator.api.get_customer_data = AsyncMock(return_value=RAW_CUSTOMER)
    coordinator.api.get_properties = AsyncMock(return_value=[RAW_PROPERTY])

    await coordinator._async_refresh_metadata()

    assert coordinator._customer_data["name"] == FAKE_NAME  # still parsed, just not logged
    assert debug_logs.records, "positive control: the refresh logs something"
    assert_no_personal_data(debug_logs)


@pytest.mark.asyncio
async def test_usage_response_is_logged_as_shape_not_content(debug_logs):
    raw_usage = [{
        "usageDate": "2026-01-01",
        "halfHours": [],
        "comment": FAKE_NAME,  # stands in for any field Red Energy adds later
    }]
    api = _api_returning(raw_usage)

    await api.get_usage_data("4000004", datetime(2026, 1, 1), datetime(2026, 1, 1))

    assert "halfHours" in debug_logs.text, "shape (key names) is still logged"
    assert_no_personal_data(debug_logs)


@pytest.mark.asyncio
async def test_usage_response_dict_values_are_not_logged(debug_logs):
    api = _api_returning({"error": "unexpected", "detail": FAKE_EMAIL})

    await api.get_usage_data("4000004", datetime(2026, 1, 1), datetime(2026, 1, 1))

    assert_no_personal_data(debug_logs)


@pytest.mark.asyncio
async def test_billed_usage_response_not_logged(debug_logs):
    api = _api_returning([{"fromDate": "2026-01-01", "addressee": FAKE_NAME}])

    await api.get_billed_usage("4000004", datetime(2026, 1, 1), datetime(2026, 3, 31))

    assert_no_personal_data(debug_logs)


@pytest.mark.asyncio
async def test_bills_response_not_logged(debug_logs):
    api = _api_returning([{"billNumber": 1, "addressee": FAKE_NAME, "street": FAKE_STREET}])

    await api.get_bills()

    assert_no_personal_data(debug_logs)


def test_customer_validation_logs_no_name_or_email(debug_logs):
    validate_customer_data({"name": FAKE_NAME, "email": FAKE_EMAIL, "phone": FAKE_PHONE})

    assert debug_logs.records, "positive control: validation logs something"
    assert_no_personal_data(debug_logs)


def test_property_validation_logs_no_address(debug_logs):
    validate_properties_data([RAW_PROPERTY])

    assert_no_personal_data(debug_logs)


def test_synthetic_property_id_from_address_is_not_logged(debug_logs):
    no_id = {"address": {"street": FAKE_STREET, "city": "Testville", "postcode": "9999"}, "consumers": []}

    validate_properties_data([no_id])

    assert_no_personal_data(debug_logs)


def test_invalid_property_error_logs_omit_raw_data(debug_logs):
    with pytest.raises(DataValidationError):
        validate_properties_data([f"{FAKE_NAME} {FAKE_STREET}"])

    assert any(r.levelno >= logging.ERROR for r in debug_logs.records), "positive control"
    assert_no_personal_data(debug_logs)


@pytest.mark.asyncio
async def test_credential_test_error_does_not_log_username(debug_logs):
    api = RedEnergyAPI(MagicMock())
    api.authenticate = AsyncMock(side_effect=RuntimeError("boom"))

    assert await api.test_credentials(FAKE_EMAIL, "pw") is False

    assert "RuntimeError" in debug_logs.text, "positive control: the error is still logged"
    assert_no_personal_data(debug_logs)


def test_unexpected_usage_format_error_logs_shape_not_body(debug_logs):
    api = RedEnergyAPI(MagicMock())

    api._transform_usage_data("not-a-list-or-dict " + FAKE_NAME, "4000004", datetime(2026, 1, 1), datetime(2026, 1, 1))

    assert any(r.levelno >= logging.ERROR for r in debug_logs.records), "positive control"
    assert_no_personal_data(debug_logs)


def test_billed_usage_warnings_log_shape_not_entry(debug_logs):
    validate_billed_usage([
        f"{FAKE_NAME}",
        {"fromDate": "bad", "toDate": "bad", "addressee": FAKE_NAME},
        {"fromDate": "2026-02-01", "toDate": "2026-01-01", "street": FAKE_STREET},
    ])

    assert sum(r.levelno == logging.WARNING for r in debug_logs.records) == 3, "positive control"
    assert_no_personal_data(debug_logs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth_effect",
    [False, RedEnergyAuthError("rejected"), RuntimeError("boom")],
    ids=["rejected", "auth-error", "unexpected"],
)
async def test_config_flow_errors_do_not_log_username(debug_logs, auth_effect):
    api = MagicMock()
    if isinstance(auth_effect, Exception):
        api.test_credentials = AsyncMock(side_effect=auth_effect)
    else:
        api.test_credentials = AsyncMock(return_value=auth_effect)
    with patch("custom_components.red_energy.config_flow.async_get_clientsession"), patch(
        "custom_components.red_energy.config_flow.RedEnergyAPI", return_value=api
    ):
        with pytest.raises(Exception):
            await validate_input(MagicMock(), {"username": FAKE_EMAIL, "password": "pw"})

    assert any(r.levelno >= logging.ERROR for r in debug_logs.records), "positive control"
    assert_no_personal_data(debug_logs)
