"""Unit tests for build_gateway_authenticator (lifespan wiring seam).

Covers the enabled / disabled / fail-safe branches that turn TrustedGatewayConfig into
the live authenticator the /mcp dispatch consumes, and asserts the gateway uses an
ISOLATED identity-link store (distinct from interactive SSO).
"""

import os
from enum import Enum
from typing import TypedDict

from typing_extensions import NotRequired

from code_indexer.server.auth.gateway_auth_wiring import build_gateway_authenticator
from code_indexer.server.auth.gateway_identity_authenticator import (
    GatewayIdentityAuthenticator,
)
from code_indexer.server.auth.oidc.oidc_manager import OIDCManager
from code_indexer.server.utils.config_manager import TrustedGatewayConfig


class _Omitted(Enum):
    VALUE = "omitted"


class _GatewayOptions(TypedDict):
    enabled: bool
    issuer: str
    jwks_uri: str
    audience: str
    username_claim: NotRequired[str]
    email_claim: NotRequired[str]
    groups_claim: NotRequired[str]
    default_role: NotRequired[str]
    require_email_verification: NotRequired[bool]
    enable_jit_provisioning: NotRequired[bool]
    group_mappings: NotRequired[dict[str, str] | list[dict[str, str]] | None]
    leeway_seconds: NotRequired[int]
    allow_email_auto_link: NotRequired[bool]


def _enabled_cfg(
    *,
    enabled: bool = True,
    issuer: str = "https://gateway.test.example.com",
    jwks_uri: str = "https://gateway.test.example.com/oauth/jwks.json",
    audience: str = "cidx-test",
    username_claim: str | _Omitted = _Omitted.VALUE,
    email_claim: str | _Omitted = _Omitted.VALUE,
    groups_claim: str | _Omitted = _Omitted.VALUE,
    default_role: str | _Omitted = _Omitted.VALUE,
    require_email_verification: bool | _Omitted = _Omitted.VALUE,
    enable_jit_provisioning: bool | _Omitted = _Omitted.VALUE,
    group_mappings: dict[str, str]
    | list[dict[str, str]]
    | None
    | _Omitted = _Omitted.VALUE,
    leeway_seconds: int | _Omitted = _Omitted.VALUE,
    allow_email_auto_link: bool | _Omitted = _Omitted.VALUE,
) -> TrustedGatewayConfig:
    options: _GatewayOptions = {
        "enabled": enabled,
        "issuer": issuer,
        "jwks_uri": jwks_uri,
        "audience": audience,
    }
    if username_claim is not _Omitted.VALUE:
        options["username_claim"] = username_claim
    if email_claim is not _Omitted.VALUE:
        options["email_claim"] = email_claim
    if groups_claim is not _Omitted.VALUE:
        options["groups_claim"] = groups_claim
    if default_role is not _Omitted.VALUE:
        options["default_role"] = default_role
    if require_email_verification is not _Omitted.VALUE:
        options["require_email_verification"] = require_email_verification
    if enable_jit_provisioning is not _Omitted.VALUE:
        options["enable_jit_provisioning"] = enable_jit_provisioning
    if group_mappings is not _Omitted.VALUE:
        options["group_mappings"] = group_mappings
    if leeway_seconds is not _Omitted.VALUE:
        options["leeway_seconds"] = leeway_seconds
    if allow_email_auto_link is not _Omitted.VALUE:
        options["allow_email_auto_link"] = allow_email_auto_link
    return TrustedGatewayConfig(**options)


async def test_enabled_builds_authenticator_with_isolated_store(tmp_path):
    db_path = str(tmp_path / "gateway_oauth.db")
    auth = await build_gateway_authenticator(
        _enabled_cfg(),
        user_manager=object(),
        jwt_manager=object(),
        oidc_db_path=db_path,
    )
    assert isinstance(auth, GatewayIdentityAuthenticator)
    # OIDCManager.initialize() created the isolated identity-link store at OUR path,
    # not the shared ~/.cidx-server/oauth.db.
    assert os.path.exists(db_path)


async def test_isolated_store_is_not_the_shared_oauth_db(tmp_path):
    db_path = str(tmp_path / "gateway_oauth.db")
    auth = await build_gateway_authenticator(
        _enabled_cfg(),
        user_manager=object(),
        jwt_manager=object(),
        oidc_db_path=db_path,
    )
    # The wrapped OIDCManager points at the distinct store -> gateway subjects can never
    # collide with the interactive-SSO IdP's subjects in a shared table.
    assert auth is not None
    manager = auth._oidc_manager
    assert isinstance(manager, OIDCManager)
    assert manager.db_path == db_path
    assert not manager.db_path.endswith("oauth.db") or "gateway" in db_path


async def test_disabled_config_returns_none():
    assert (
        await build_gateway_authenticator(
            _enabled_cfg(enabled=False), user_manager=object(), jwt_manager=object()
        )
        is None
    )


async def test_none_config_returns_none():
    assert (
        await build_gateway_authenticator(
            None, user_manager=object(), jwt_manager=object()
        )
        is None
    )


async def test_misconfigured_enabled_fails_safe_to_none():
    # enabled but issuer empty -> GatewayJwtValidator raises ValueError -> caught -> None.
    # Never a partially-wired authenticator.
    bad = TrustedGatewayConfig(enabled=True, issuer="", jwks_uri="x", audience="y")
    assert (
        await build_gateway_authenticator(
            bad, user_manager=object(), jwt_manager=object()
        )
        is None
    )
