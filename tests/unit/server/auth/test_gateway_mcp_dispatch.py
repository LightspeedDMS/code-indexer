"""The /mcp auth dispatch routes trusted-gateway bearer tokens.

Verifies get_current_user_for_mcp's Priority 1.5 branch: a token the gateway
authenticator claims is validated+provisioned into a User; an invalid gateway token
becomes 401; a non-gateway token is left alone (authenticate never called) and falls
through to the existing OAuth/JWT path.
"""

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from code_indexer.server.auth import dependencies as deps
from code_indexer.server.auth.gateway_jwt_validator import GatewayTokenError


def _req(token: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/mcp",
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
            "client": ("192.0.2.10", 1234),
            "state": {},
        }
    )


class _FakeUser:
    username = "gwuser"


class _FakeAuthenticator:
    def __init__(self, *, handles, user=None, raise_error=None):
        self._handles = handles
        self._user = user
        self._raise = raise_error
        self.authenticate_called = False

    def handles(self, token):
        return self._handles

    async def authenticate(self, token):
        self.authenticate_called = True
        if self._raise is not None:
            raise self._raise
        return self._user


@pytest.fixture
def isolated_deps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(deps, "mcp_credential_manager", None)
    monkeypatch.setattr(deps, "elevated_session_manager", None)
    monkeypatch.setattr(deps, "server_config", None)
    monkeypatch.setattr(deps, "oauth_manager", None)


async def test_gateway_token_returns_provisioned_user(
    isolated_deps, monkeypatch: pytest.MonkeyPatch
):
    user = _FakeUser()
    monkeypatch.setattr(
        deps,
        "gateway_identity_authenticator",
        _FakeAuthenticator(handles=True, user=user),
    )
    result = await deps.get_current_user_for_mcp(_req("gw-token"))
    assert result is user


async def test_invalid_gateway_token_is_401(
    isolated_deps, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        deps,
        "gateway_identity_authenticator",
        _FakeAuthenticator(
            handles=True, raise_error=GatewayTokenError("bad signature")
        ),
    )
    with pytest.raises(HTTPException) as exc:
        await deps.get_current_user_for_mcp(_req("gw-token"))
    assert exc.value.status_code == 401


async def test_non_gateway_token_falls_through_untouched(
    isolated_deps, monkeypatch: pytest.MonkeyPatch
):
    # handles() False -> authenticate must never run; request falls through to the
    # existing OAuth/JWT path, which (unconfigured here) rejects with an HTTPException.
    monkeypatch.setattr(deps, "user_manager", None)
    monkeypatch.setattr(deps, "jwt_manager", None)
    fake = _FakeAuthenticator(handles=False)
    monkeypatch.setattr(deps, "gateway_identity_authenticator", fake)
    with pytest.raises(HTTPException):
        await deps.get_current_user_for_mcp(_req("some-other-token"))
    assert fake.authenticate_called is False


async def test_no_authenticator_wired_is_noop(
    isolated_deps, monkeypatch: pytest.MonkeyPatch
):
    # Default deployment (gateway auth disabled) -> None -> branch skipped entirely.
    monkeypatch.setattr(deps, "gateway_identity_authenticator", None)
    monkeypatch.setattr(deps, "user_manager", None)
    monkeypatch.setattr(deps, "jwt_manager", None)
    with pytest.raises(HTTPException):
        await deps.get_current_user_for_mcp(_req("anything"))
