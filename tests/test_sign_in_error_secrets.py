"""aiohttp error text can quote the request URL and the bytes received.

Neither may reach a log record, an exception, or a logged traceback on any
sign-in or token path.
"""
from __future__ import annotations

import logging
import traceback
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.red_energy.api import RedEnergyAPI, RedEnergyAPIError
from custom_components.red_energy.config_flow import ConfigFlow

from tests.test_api_auth_log_redaction import FakeResponse

pytestmark = pytest.mark.asyncio

SECRET = "sess-SECRET-123"
DISCOVERY = FakeResponse(200, {
    "authorization_endpoint": "https://login.example.com/authorize",
    "token_endpoint": "https://login.example.com/token",
})
SESSION_TOKEN = FakeResponse(200, {"status": "SUCCESS", "sessionToken": SECRET, "expiresAt": "later"})


def _client_error(url: str, status: int = 400) -> aiohttp.ClientResponseError:
    """What aiohttp raises for a response it can't parse."""
    info = aiohttp.RequestInfo(URL(url), "GET", CIMultiDictProxy(CIMultiDict()), URL(url))
    return aiohttp.ClientResponseError(info, (), status=status, message=f"Bad status line {SECRET}")


def _failing(url, **kwargs):
    raise _client_error(url)


def _assert_secret_absent(caplog, error: BaseException | None = None) -> None:
    assert caplog.records, "positive control: the failure is still logged"
    assert SECRET not in caplog.text
    if error is not None:
        assert SECRET not in "".join(traceback.format_exception(error))


@pytest.fixture
def logs(caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.red_energy")
    return caplog


async def test_authorize_url_with_session_token_is_never_quoted(logs):
    session = MagicMock()
    session.post = MagicMock(return_value=SESSION_TOKEN)
    session.get = MagicMock(
        side_effect=lambda url, **kwargs: DISCOVERY
        if url == RedEnergyAPI.DISCOVERY_URL else _failing(url)
    )

    with pytest.raises(RedEnergyAPIError, match="ClientResponseError") as exc:
        await RedEnergyAPI(session).authenticate("test@example.com", "testpass")

    assert "sessionToken" not in "".join(traceback.format_exception(exc.value))
    assert "sessionToken=" not in logs.text
    _assert_secret_absent(logs, exc.value)


async def test_unexpected_credential_test_error_logs_the_type_only(logs):
    api = RedEnergyAPI(MagicMock())
    api.authenticate = AsyncMock(side_effect=RuntimeError(SECRET))

    assert await api.test_credentials("test@example.com", "testpass") is False

    assert "RuntimeError" in logs.text
    _assert_secret_absent(logs)


async def test_token_refresh_error_is_reraised_without_details(logs):
    session = MagicMock()
    session.get = MagicMock(return_value=DISCOVERY)
    session.post = MagicMock(side_effect=_failing)
    api = RedEnergyAPI(session)

    # Still a ClientError, so the coordinator keeps retrying it.
    with pytest.raises(aiohttp.ClientError, match="ClientResponseError") as exc:
        await api.authenticate_with_refresh_token("refresh")

    assert SECRET not in str(exc.value)
    assert SECRET not in "".join(traceback.format_exception(exc.value))


@pytest.mark.parametrize("error", [
    _client_error("https://login.example.com/token", status=503),
    RuntimeError(SECRET),
], ids=["client-error", "unexpected"])
async def test_browser_sign_in_errors_log_the_type_only(logs, error):
    flow = ConfigFlow()
    flow.hass = MagicMock()
    api = RedEnergyAPI(MagicMock())
    api._get_discovery_data = AsyncMock(return_value=DISCOVERY._payload)
    login = await api.async_create_browser_login()
    api._exchange_code_for_tokens = AsyncMock(side_effect=error)
    flow._browser_api, flow._browser_login = api, login

    result = await flow.async_step_browser(
        {"callback_url": f"au.com.redenergy://callback?code=c&state={login.state}"}
    )

    assert result["errors"]
    _assert_secret_absent(logs)


async def test_discovery_error_before_browser_sign_in_logs_the_type_only(logs):
    session = MagicMock()
    session.get = MagicMock(side_effect=_failing)

    await RedEnergyAPI(session).async_create_browser_login()

    assert "ClientResponseError" in logs.text
    _assert_secret_absent(logs)
