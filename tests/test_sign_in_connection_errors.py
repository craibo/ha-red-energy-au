"""An outage during sign-in is a connection error, not a wrong password.

Drives the real RedEnergyAPI against a faked HTTP session.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from homeassistant import config_entries
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.red_energy.api import RedEnergyAPI, RedEnergyAPIError, RedEnergyAuthError
from custom_components.red_energy.config_flow import ConfigFlow
from custom_components.red_energy.coordinator import RedEnergyDataCoordinator

from tests.test_api_auth_log_redaction import FakeResponse

pytestmark = pytest.mark.asyncio

USER_INPUT = {"username": "test@example.com", "password": "testpass"}
DISCOVERY = FakeResponse(200, {
    "authorization_endpoint": "https://login.example.com/authorize",
    "token_endpoint": "https://login.example.com/token",
})
SESSION_TOKEN = FakeResponse(200, {"status": "SUCCESS", "sessionToken": "s", "expiresAt": "later"})
REDIRECT = FakeResponse(302, headers={"Location": "au.com.redenergy://callback?code=c&state=x"})
TOKENS = FakeResponse(200, {"access_token": "a", "refresh_token": "r", "expires_in": 3600})
OUTAGE = "<html>Service unavailable</html>"


def _session(*, authn=SESSION_TOKEN, discovery=DISCOVERY, authorize=REDIRECT, token=TOKENS):
    """A session answering each sign-in step; an Exception answer is raised."""
    def answer(value):
        if isinstance(value, Exception):
            raise value
        return value

    session = MagicMock()
    session.post = MagicMock(
        side_effect=lambda url, **kwargs: answer(authn if url == RedEnergyAPI.OKTA_AUTH_URL else token)
    )
    session.get = MagicMock(
        side_effect=lambda url, **kwargs: answer(
            discovery if url == RedEnergyAPI.DISCOVERY_URL else authorize
        )
    )
    return session


async def _password_step(session):
    flow = ConfigFlow()
    flow.hass = MagicMock()
    with patch(
        "custom_components.red_energy.config_flow.async_get_clientsession", return_value=session
    ):
        return await flow.async_step_password(USER_INPUT)


@pytest.mark.parametrize("failure", [
    {"authn": FakeResponse(429, {"errorCode": "E0000047"})},
    {"authn": FakeResponse(500, text=OUTAGE)},
    {"authn": FakeResponse(503, text=OUTAGE)},
    {"authn": FakeResponse(404, text=OUTAGE)},
    {"authn": FakeResponse(200, text=OUTAGE)},
    {"authn": aiohttp.ClientConnectionError()},
    {"authn": TimeoutError()},
    {"discovery": FakeResponse(503, text=OUTAGE)},
    {"authorize": FakeResponse(503, text=OUTAGE)},
    {"authorize": FakeResponse(429, text=OUTAGE)},
    {"authorize": FakeResponse(
        302, headers={"Location": "au.com.redenergy://callback?error=temporarily_unavailable"}
    )},
    {"token": FakeResponse(500, text=OUTAGE)},
    {"token": FakeResponse(200, {"unexpected": "shape"})},
], ids=[
    "okta-429", "okta-500", "okta-503", "okta-404", "okta-html-200", "okta-unreachable",
    "okta-timeout", "discovery-503", "authorize-503", "authorize-429", "authorize-error",
    "token-500", "token-bad-shape",
])
async def test_password_sign_in_outage_shows_cannot_connect(failure):
    result = await _password_step(_session(**failure))

    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize("failure", [
    {"authn": FakeResponse(401, {"errorCode": "E0000004"})},
    {"authn": FakeResponse(403, {"errorCode": "E0000006"})},
    {"authn": FakeResponse(400, {"errorCode": "E0000001"})},
    {"authn": FakeResponse(200, {"status": "LOCKED_OUT"})},
    {"authorize": FakeResponse(
        302, headers={"Location": "au.com.redenergy://callback?error=access_denied"}
    )},
], ids=["bad-password", "forbidden", "bad-request", "locked-out", "access-denied"])
async def test_rejected_sign_in_still_shows_auth_failed(failure):
    result = await _password_step(_session(**failure))

    assert result["errors"] == {"base": "auth_failed"}


@pytest.mark.parametrize("error", [
    aiohttp.ClientConnectionError(),
    TimeoutError(),
    aiohttp.ClientResponseError(MagicMock(), (), status=503),
], ids=["unreachable", "timeout", "503"])
async def test_account_fetch_outage_after_sign_in_shows_cannot_connect(error):
    with patch.object(RedEnergyAPI, "get_customer_data", AsyncMock(side_effect=error)):
        result = await _password_step(_session())

    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize("error", [
    aiohttp.ClientConnectionError(),
    aiohttp.ClientResponseError(MagicMock(), (), status=429),
    aiohttp.ClientResponseError(MagicMock(), (), status=503),
], ids=["unreachable", "429", "503"])
async def test_browser_reauth_outage_shows_cannot_connect(error):
    flow = ConfigFlow()
    flow.hass = MagicMock()
    flow.context = {"source": config_entries.SOURCE_REAUTH}
    api = RedEnergyAPI(_session())
    login = await api.async_create_browser_login()
    api._exchange_code_for_tokens = AsyncMock(side_effect=error)
    flow._browser_api, flow._browser_login = api, login

    result = await flow.async_step_browser(
        {"callback_url": f"au.com.redenergy://callback?code=c&state={login.state}"}
    )

    assert result["errors"] == {"base": "cannot_connect"}


def _coordinator(session, auth_method):
    with patch(
        "custom_components.red_energy.coordinator.async_get_clientsession", return_value=session
    ), patch("homeassistant.helpers.frame.report_usage"):
        return RedEnergyDataCoordinator(
            MagicMock(), "test@example.com", "testpass", ["1000001"], ["electricity"],
            auth_method=auth_method, refresh_token="r",
        )


@pytest.mark.parametrize("status", [429, 500, 503])
@pytest.mark.parametrize("auth_method, step", [("password", "authn"), ("browser", "token")])
async def test_sign_in_outage_during_setup_never_starts_reauth(auth_method, step, status):
    coordinator = _coordinator(_session(**{step: FakeResponse(status, text=OUTAGE)}), auth_method)

    with pytest.raises(UpdateFailed) as exc:
        await coordinator._async_update_data_once()

    assert not isinstance(exc.value, ConfigEntryAuthFailed)
    assert isinstance(exc.value.__cause__, RedEnergyAPIError)
    assert not isinstance(exc.value.__cause__, RedEnergyAuthError)
