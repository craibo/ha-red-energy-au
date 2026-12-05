"""Password-flow auth logging must never include secrets.

Users are asked to enable DEBUG logging and paste logs into public GitHub
issues, so the PKCE verifier, Okta sessionToken/stateToken and the
authorization code must not appear in any log record.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from custom_components.red_energy.api import (
    RedEnergyAPI,
    RedEnergyAPIError,
    RedEnergyAuthError,
    RedEnergyCallbackError,
)

SESSION_TOKEN = "sess-SECRET-123"
AUTH_CODE = "code-SECRET-456"
STATE_TOKEN = "state-SECRET-789"
BODY_SECRET = "sentinel.person@example.com"


class FakeResponse:
    def __init__(self, status, payload=None, headers=None, text=""):
        self.status = status
        self._payload = payload
        self._text = text
        self.headers = headers or {}

    async def json(self, content_type="application/json"):
        if self._payload is None and self._text:
            raise ValueError("not JSON")
        return self._payload

    async def text(self):
        return self._text

    def raise_for_status(self):
        if self.status >= 400:
            raise aiohttp.ClientResponseError(MagicMock(), (), status=self.status)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.mark.asyncio
async def test_password_flow_debug_logs_contain_no_secrets(caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.red_energy")
    session = MagicMock()
    session.get = MagicMock(
        return_value=FakeResponse(
            302,
            headers={"Location": f"au.com.redenergy://callback?code={AUTH_CODE}&state=x"},
        )
    )
    api = RedEnergyAPI(session)
    seen_verifier: list[str] = []

    async def fake_session_token(username, password):
        return SESSION_TOKEN, "2099-01-01T00:00:00.000Z"

    async def fake_discovery():
        return {
            "authorization_endpoint": "https://login.example.com/authorize",
            "token_endpoint": "https://login.example.com/token",
        }

    async def fake_exchange(token_endpoint, auth_code, client_id, code_verifier):
        assert auth_code == AUTH_CODE
        seen_verifier.append(code_verifier)
        api._access_token = "at"

    api._get_session_token = fake_session_token
    api._get_discovery_data = fake_discovery
    api._exchange_code_for_tokens = fake_exchange

    assert await api.authenticate("test@example.com", "testpass")

    log_text = caplog.text
    assert seen_verifier and seen_verifier[0] not in log_text
    assert SESSION_TOKEN not in log_text
    assert AUTH_CODE not in log_text


@pytest.mark.asyncio
async def test_okta_non_success_status_log_omits_state_token(caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.red_energy")
    session = MagicMock()
    session.post = MagicMock(
        return_value=FakeResponse(
            200,
            payload={
                "status": "MFA_REQUIRED",
                "stateToken": STATE_TOKEN,
                "_embedded": {"factors": [{"factorType": "email"}]},
            },
        )
    )
    api = RedEnergyAPI(session)

    with pytest.raises(RedEnergyAuthError, match="MFA_REQUIRED"):
        await api._get_session_token("test@example.com", "testpass")

    assert STATE_TOKEN not in caplog.text
    assert "MFA_REQUIRED" in caplog.text


# Error bodies can echo the username or other personal data back, so error
# paths may log only the status, a safe error code and the body's shape -
# and must not carry the body in the exception either.

def assert_body_absent(caplog, error) -> None:
    assert BODY_SECRET not in caplog.text, "response body reached the log"
    assert BODY_SECRET not in str(error), "response body reached the exception"


@pytest.fixture
def debug_logs(caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.red_energy")
    return caplog


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(401, {"errorCode": "E0000004", "errorSummary": BODY_SECRET, "login": BODY_SECRET}),
        FakeResponse(401, text=f"<html>{BODY_SECRET}</html>"),
        FakeResponse(401, [BODY_SECRET]),
        FakeResponse(401, {"errorCode": BODY_SECRET}),
    ],
    ids=["json", "html", "list", "unsafe-code"],
)
async def test_okta_authn_error_omits_body(debug_logs, response):
    session = MagicMock()
    session.post = MagicMock(return_value=response)

    with pytest.raises(RedEnergyAuthError, match="HTTP 401") as exc:
        await RedEnergyAPI(session)._get_session_token("test@example.com", "testpass")

    assert "401" in debug_logs.text
    assert_body_absent(debug_logs, exc.value)


@pytest.mark.asyncio
async def test_okta_authn_error_keeps_error_code(debug_logs):
    session = MagicMock()
    session.post = MagicMock(
        return_value=FakeResponse(401, {"errorCode": "E0000004", "errorSummary": BODY_SECRET})
    )

    with pytest.raises(RedEnergyAuthError, match="E0000004"):
        await RedEnergyAPI(session)._get_session_token("test@example.com", "testpass")

    assert "E0000004" in debug_logs.text
    assert "errorSummary" in debug_logs.text, "shape (key names) is still logged"


@pytest.mark.asyncio
async def test_authorize_without_redirect_omits_body(debug_logs):
    session = MagicMock()
    session.get = MagicMock(return_value=FakeResponse(200, text=f"<html>{BODY_SECRET}</html>"))

    # Okta already accepted the password, so this isn't an auth rejection.
    with pytest.raises(RedEnergyAPIError) as exc:
        await RedEnergyAPI(session)._get_authorization_code(
            "https://login.example.com/authorize", "token", "client", "challenge"
        )

    assert type(exc.value) is RedEnergyAPIError
    assert "200" in debug_logs.text
    assert_body_absent(debug_logs, exc.value)


@pytest.mark.asyncio
async def test_authorize_error_redirect_omits_description(debug_logs):
    location = (
        "au.com.redenergy://callback?error=access_denied"
        "&error_description=sentinel.person%40example.com"
    )
    session = MagicMock()
    session.get = MagicMock(return_value=FakeResponse(302, headers={"Location": location}))

    with pytest.raises(RedEnergyAuthError, match="access_denied") as exc:
        await RedEnergyAPI(session)._get_authorization_code(
            "https://login.example.com/authorize", "token", "client", "challenge"
        )

    assert "access_denied" in debug_logs.text
    assert_body_absent(debug_logs, exc.value)


def test_browser_callback_error_omits_description():
    url = "au.com.redenergy://callback?error=access_denied&error_description=sentinel.person%40example.com"

    with pytest.raises(RedEnergyAuthError, match="access_denied") as exc:
        RedEnergyAPI.parse_browser_callback(url, "state")

    assert BODY_SECRET not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(400, {"error": "invalid_grant", "error_description": BODY_SECRET}),
        FakeResponse(400, text=f"<html>{BODY_SECRET}</html>"),
    ],
    ids=["json", "html"],
)
async def test_token_exchange_error_omits_body(debug_logs, response):
    session = MagicMock()
    session.post = MagicMock(return_value=response)

    with pytest.raises(aiohttp.ClientResponseError) as exc:
        await RedEnergyAPI(session)._exchange_code_for_tokens(
            "https://login.example.com/token", "code", "client", "verifier"
        )

    assert "400" in debug_logs.text
    assert_body_absent(debug_logs, exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (FakeResponse(400, {"error": "invalid_grant", "error_description": BODY_SECRET}), RedEnergyAuthError),
        (FakeResponse(401, text=f"<html>{BODY_SECRET}</html>"), RedEnergyAuthError),
        (FakeResponse(503, text=f"<html>{BODY_SECRET}</html>"), RedEnergyAPIError),
        (FakeResponse(500, {"detail": BODY_SECRET}), RedEnergyAPIError),
    ],
    ids=["rejected-json", "rejected-html", "outage-html", "outage-json"],
)
async def test_token_refresh_error_omits_body(debug_logs, response, expected):
    session = MagicMock()
    session.post = MagicMock(return_value=response)
    api = RedEnergyAPI(session)
    api._refresh_token = "refresh-token"
    api._get_discovery_data = AsyncMock(
        return_value={"token_endpoint": "https://login.example.com/token"}
    )

    with pytest.raises(expected, match=f"HTTP {response.status}") as exc:
        await api._refresh_access_token()

    assert type(exc.value) is expected
    assert not isinstance(exc.value, RedEnergyCallbackError)
    assert_body_absent(debug_logs, exc.value)
