"""red_energy.update_credentials validates, then saves (real Home Assistant)."""
from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized

from custom_components.red_energy.api import (
    RedEnergyAPI,
    RedEnergyAPIError,
    RedEnergyAuthError,
)
from custom_components.red_energy.const import DOMAIN

from tests.real_hass import ACCOUNT, FAKE_EMAIL, FAKE_PASSWORD, add_entry, raw_property
from tests.test_api_auth_log_redaction import FakeResponse

pytestmark = pytest.mark.asyncio

NEW_PASSWORD = "new-password-123"


async def _update(hass, username=FAKE_EMAIL, password=NEW_PASSWORD, context=None):
    await hass.services.async_call(
        DOMAIN, "update_credentials", {"username": username, "password": password},
        blocking=True, context=context,
    )
    await hass.async_block_till_done()


def _coordinator(hass, entry):
    return hass.data[DOMAIN][entry.entry_id]["coordinator"]


def _entry_data(username, account=ACCOUNT, **extra):
    return {
        "username": username, "password": FAKE_PASSWORD,
        "selected_accounts": [account], "services": ["electricity"], **extra,
    }


async def test_new_password_is_saved_and_used_after_reload(real_hass, red_energy):
    entry = await add_entry(real_hass)
    red_energy.password = NEW_PASSWORD

    await _update(real_hass)

    assert entry.data["password"] == NEW_PASSWORD
    assert _coordinator(real_hass, entry).password == NEW_PASSWORD
    red_energy.authenticated_with.clear()
    assert await real_hass.config_entries.async_reload(entry.entry_id)
    assert red_energy.authenticated_with == [NEW_PASSWORD]


@pytest.mark.parametrize("failure", [
    None,  # wrong password
    RedEnergyAPIError("Could not reach Red Energy"),
], ids=["rejected", "unreachable"])
async def test_failure_is_reported_and_old_credentials_stay(real_hass, red_energy, failure):
    entry = await add_entry(real_hass)
    coordinator = _coordinator(real_hass, entry)
    token = coordinator.api._access_token
    red_energy.auth_error = failure

    with pytest.raises(HomeAssistantError) as exc:
        await _update(real_hass, password="not-the-password")

    assert ("reach" in str(exc.value)) == (failure is not None)
    assert entry.data["password"] == FAKE_PASSWORD
    assert coordinator.password == FAKE_PASSWORD
    assert coordinator.api._access_token == token


async def test_only_the_matching_entry_changes(real_hass, red_energy):
    red_energy.properties = [raw_property(), raw_property("2000002", consumer="4000004")]
    first = await add_entry(real_hass)
    other = await add_entry(
        real_hass, data=_entry_data("other@example.com", "2000002"),
        unique_id="other@example.com",
    )
    red_energy.password = NEW_PASSWORD

    await _update(real_hass, username=" Other@Example.com ")

    assert other.data["password"] == NEW_PASSWORD
    assert other.data["username"] == "other@example.com"
    assert first.data["password"] == FAKE_PASSWORD


async def test_unknown_username_is_an_error(real_hass, red_energy):
    entry = await add_entry(real_hass)

    with pytest.raises(ServiceValidationError) as exc:
        await _update(real_hass, username="nobody@example.com")

    assert "nobody@example.com" not in str(exc.value)
    assert entry.data["password"] == FAKE_PASSWORD


async def test_browser_sign_in_entry_is_refused_and_untouched(real_hass, red_energy):
    data = {
        "username": FAKE_EMAIL, "auth_method": "browser", "refresh_token": "token-1",
        "selected_accounts": [ACCOUNT], "services": ["electricity"],
    }
    entry = await add_entry(real_hass, data=dict(data))

    with pytest.raises(ServiceValidationError, match="Re-authenticate"):
        await _update(real_hass)

    assert dict(entry.data) == data
    assert red_energy.authenticated_with == []


async def test_entry_that_failed_setup_is_fixed_and_reloaded(real_hass, red_energy):
    red_energy.properties = [raw_property(), raw_property("2000002", consumer="4000004")]
    await add_entry(real_hass)  # keeps the service registered
    red_energy.password = NEW_PASSWORD
    broken = await add_entry(
        real_hass, data=_entry_data("other@example.com", "2000002"),
        unique_id="other@example.com", expect_loaded=False,
    )

    await _update(real_hass, username="other@example.com")

    assert broken.data["password"] == NEW_PASSWORD
    assert broken.entry_id in real_hass.data[DOMAIN]


async def test_nothing_personal_is_logged(real_hass, red_energy, caplog):
    entry = await add_entry(real_hass)
    caplog.set_level(logging.DEBUG, logger="custom_components.red_energy")
    caplog.clear()

    with pytest.raises(HomeAssistantError):
        await _update(real_hass, password="wrong-password-456")
    with pytest.raises(ServiceValidationError):
        await _update(real_hass, username="nobody@example.com")
    red_energy.password = NEW_PASSWORD
    await _update(real_hass)

    assert entry.data["password"] == NEW_PASSWORD
    logged = "\n".join(
        record.getMessage() for record in caplog.records
        if record.name.startswith("custom_components.red_energy")
    )
    assert logged
    for secret in (FAKE_EMAIL, "nobody@example.com", NEW_PASSWORD, "wrong-password-456", FAKE_PASSWORD):
        assert secret not in logged


async def test_non_admin_users_are_refused(real_hass, red_energy):
    entry = await add_entry(real_hass)
    await real_hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    user = await real_hass.auth.async_create_user("Guest", group_ids=[GROUP_ID_USER])
    red_energy.password = NEW_PASSWORD

    with pytest.raises(Unauthorized):
        await _update(real_hass, context=Context(user_id=user.id))

    assert entry.data["password"] == FAKE_PASSWORD


async def test_rejected_sign_in_keeps_the_client_tokens():
    """The real client: a failed sign-in must not drop the working session."""
    session = MagicMock()
    session.post = MagicMock(return_value=FakeResponse(401, {"errorCode": "E0000004"}))
    api = RedEnergyAPI(session)
    api._access_token, api._refresh_token = "access", "refresh"

    with pytest.raises(RedEnergyAuthError):
        await api.authenticate(FAKE_EMAIL, "wrong")

    assert (api._access_token, api._refresh_token) == ("access", "refresh")


async def _two_entries_for_one_login(hass, red_energy):
    """Two entries whose usernames differ only in capitals."""
    red_energy.properties = [raw_property(), raw_property("2000002", consumer="4000004")]
    first = await add_entry(hass)
    second = await add_entry(
        hass, data=_entry_data("Test@Example.com", "2000002"), unique_id="Test@Example.com"
    )
    red_energy.password = NEW_PASSWORD
    red_energy.authenticated_with.clear()
    return first, second


async def test_matching_entries_are_checked_once_and_all_saved(
    real_hass, red_energy, monkeypatch
):
    first, second = await _two_entries_for_one_login(real_hass, red_energy)
    sign_in = RedEnergyAPI.authenticate

    async def only_once(api, username, password):
        await sign_in(api, username, password)
        # Anything after the first sign-in would now fail.
        red_energy.auth_error = RedEnergyAPIError("Could not reach Red Energy")
        return True

    monkeypatch.setattr(RedEnergyAPI, "authenticate", only_once)

    await _update(real_hass)

    assert red_energy.authenticated_with == [NEW_PASSWORD]
    for entry in (first, second):
        assert entry.data["password"] == NEW_PASSWORD
        assert _coordinator(real_hass, entry).password == NEW_PASSWORD
    assert second.data["username"] == "Test@Example.com"


async def test_failure_saves_none_of_the_matching_entries(real_hass, red_energy):
    first, second = await _two_entries_for_one_login(real_hass, red_energy)

    with pytest.raises(HomeAssistantError, match="unchanged"):
        await _update(real_hass, password="not-the-password")

    for entry in (first, second):
        assert entry.data["password"] == FAKE_PASSWORD
        assert _coordinator(real_hass, entry).password == FAKE_PASSWORD
