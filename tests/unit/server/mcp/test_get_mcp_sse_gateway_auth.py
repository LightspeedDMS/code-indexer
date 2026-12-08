"""GET /mcp SSE must accept gateway identity_forward JWTs.

Regression test for the fix that routes get_optional_user through
get_current_user_for_mcp (Priority 1.5 gateway JWT path) instead of
get_current_user (which lacks gateway JWT handling).
"""

import pytest
from starlette.requests import Request

from code_indexer.server.auth import dependencies as deps
from code_indexer.server.mcp.protocol import get_optional_user


class _FakeUser:
    username = "gwuser"


class _FakeAuthenticator:
    def __init__(self, *, handles, user=None, raise_error=None):
        self._handles = handles
        self._user = user
        self._raise = raise_error

    def handles(self, token):
        return self._handles

    async def authenticate(self, token):
        if self._raise is not None:
            raise self._raise
        return self._user


def _req(method: str, token: str | None = None) -> Request:
    headers = []
    if token:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/mcp",
            "query_string": b"",
            "headers": headers,
            "client": ("192.0.2.10", 1234),
            "state": {},
        }
    )


@pytest.fixture
def isolated_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "mcp_credential_manager", None)
    monkeypatch.setattr(deps, "elevated_session_manager", None)
    monkeypatch.setattr(deps, "server_config", None)
    monkeypatch.setattr(deps, "oauth_manager", None)
    monkeypatch.setattr(deps, "user_manager", None)
    monkeypatch.setattr(deps, "jwt_manager", None)


async def test_get_optional_user_accepts_gateway_jwt(
    isolated_deps, monkeypatch: pytest.MonkeyPatch
):
    """GET /mcp with a valid gateway identity_forward JWT returns the user."""
    user = _FakeUser()
    monkeypatch.setattr(
        deps,
        "gateway_identity_authenticator",
        _FakeAuthenticator(handles=True, user=user),
    )
    result = await get_optional_user(_req("GET", "gw-token"))
    assert result is user


async def test_get_optional_user_returns_none_without_auth(
    isolated_deps, monkeypatch: pytest.MonkeyPatch
):
    """GET /mcp without credentials returns None (not an exception)."""
    monkeypatch.setattr(deps, "gateway_identity_authenticator", None)
    result = await get_optional_user(_req("GET"))
    assert result is None


async def test_get_optional_user_returns_none_on_invalid_token(
    isolated_deps, monkeypatch: pytest.MonkeyPatch
):
    """GET /mcp with an invalid token returns None (swallowed 401)."""
    from code_indexer.server.auth.gateway_jwt_validator import GatewayTokenError

    monkeypatch.setattr(
        deps,
        "gateway_identity_authenticator",
        _FakeAuthenticator(
            handles=True, raise_error=GatewayTokenError("bad signature")
        ),
    )
    result = await get_optional_user(_req("GET", "bad-token"))
    assert result is None
