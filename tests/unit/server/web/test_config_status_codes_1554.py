"""Issue #1554: /admin/config/{section} (and sibling config routes) must return
the correct HTTP status code when a write is REJECTED, not a blanket 200.

Root cause: `_create_config_page_response()` builds a `TemplateResponse` with no
`status_code` parameter, so every response it produces -- success AND rejection
alike -- is HTTP 200. The failure was only observable by parsing the rendered
HTML body for a string like "Invalid CSRF token". Any caller that checks the
status code (the normal, correct thing to do) reads a rejected write as a
successful one. This violates the project's anti-silent-failure rule (Messi
Rule #13): a failed operation must not be indistinguishable from a successful
one.

These tests exercise the REAL FastAPI app via TestClient (real request/response,
no mocking of the response object) and assert on the genuine HTTP status code
of genuinely rejected writes -- a mismatched CSRF token, an unknown config
section, and a field that fails `_validate_config_section` -- plus a regression
guard that the SUCCESS path still returns 200.
"""

from __future__ import annotations

import re
import secrets
import string
import tempfile
from pathlib import Path
from typing import Dict, Tuple
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

_TOKEN_USERNAME_BYTES = 8
_TEST_TIMEOUT = 60


def _make_test_password() -> str:
    from code_indexer.server.auth.password_strength_validator import (
        PasswordStrengthValidator,
    )

    validator = PasswordStrengthValidator()
    specials = "!@#%^&*"
    alphabet = string.ascii_letters + string.digits + specials
    for _ in range(10):
        chars = [
            secrets.choice(string.ascii_uppercase),
            secrets.choice(string.ascii_lowercase),
            secrets.choice(string.digits),
            secrets.choice(specials),
        ] + [secrets.choice(alphabet) for _ in range(16)]
        secrets.SystemRandom().shuffle(chars)
        candidate = "".join(chars)
        ok, _ = validator.validate(candidate, username="testuser")
        if ok:
            return candidate
    raise AssertionError("_make_test_password() exhausted all attempts")


def _scrape_csrf_token(html: str) -> str:
    match = re.search(r'<input[^>]+name="csrf_token"[^>]+value="([^"]+)"', html)
    assert match is not None, "CSRF token not found in HTML"
    return match.group(1)


@pytest.fixture
def tmpdir_path():
    with tempfile.TemporaryDirectory() as d:
        yield Path(d)


@pytest.fixture
def app_with_db(tmpdir_path):
    from code_indexer.server.app import create_app
    from code_indexer.server.services.config_service import reset_config_service
    from code_indexer.server.storage.database_manager import DatabaseSchema

    DatabaseSchema(str(tmpdir_path / "test.db")).initialize_database()
    with patch.dict("os.environ", {"CIDX_SERVER_DATA_DIR": str(tmpdir_path)}):
        reset_config_service()
        app = create_app()
        yield app
        reset_config_service()


@pytest.fixture
def client(app_with_db):
    with TestClient(app_with_db) as c:
        yield c


@pytest.fixture
def admin_session(client, tmpdir_path, app_with_db):
    from code_indexer.server.auth.user_manager import UserManager, UserRole

    um = UserManager(
        use_sqlite=True, db_path=str(tmpdir_path / "data" / "cidx_server.db")
    )
    username = secrets.token_hex(_TOKEN_USERNAME_BYTES)
    password = _make_test_password()
    created_user = um.create_user(
        username=username, password=password, role=UserRole.ADMIN
    )
    assert created_user.username == username, (
        f"User creation must report the requested username back; "
        f"got {created_user.username!r}"
    )

    resp = client.get("/login")
    csrf = _scrape_csrf_token(resp.text)
    login = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": csrf},
        cookies=resp.cookies,
        follow_redirects=False,
    )
    assert login.status_code == 303, f"Login failed: {login.status_code}"
    for name, val in login.cookies.items():
        client.cookies.set(name, val)
    return login.cookies


@pytest.fixture
def config_csrf(client, admin_session):
    """A VALID csrf token, scraped from the real /admin/config page, paired
    with the real signed csrf cookie the TestClient already holds."""
    resp = client.get("/admin/config", cookies=admin_session)
    assert resp.status_code == 200
    return _scrape_csrf_token(resp.text)


@pytest.mark.parametrize("matches", [True, False])
def test_signed_csrf_validation_logs_no_token_material(
    matches: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from fastapi import Request, Response
    from itsdangerous import URLSafeTimedSerializer

    from code_indexer.server.web.pages import _shared

    monkeypatch.setattr(
        _shared, "_get_csrf_serializer", lambda: URLSafeTimedSerializer("fixture-key")
    )
    stored = "synthetic-stored-token-with-suffix"
    submitted = stored if matches else "synthetic-mismatched-token-with-suffix"
    response = Response()
    _shared.set_csrf_cookie(response, stored)
    cookie = response.headers["set-cookie"].split(";", 1)[0].encode()
    request = Request({"type": "http", "headers": [(b"cookie", cookie)]})

    with caplog.at_level(logging.DEBUG, logger=_shared.logger.name):
        assert _shared.validate_login_csrf_token(request, submitted) is matches

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == _shared.logger.name
    ]
    assert messages
    assert not any(
        token[start : start + 8] in message
        for token in (stored, submitted)
        for start in range(len(token) - 7)
        for message in messages
    )


@pytest.mark.slow
@pytest.mark.timeout(_TEST_TIMEOUT)
class TestCSRFRejectionStatusCode:
    def test_mismatched_csrf_token_returns_403(
        self, client, admin_session, config_csrf
    ) -> None:
        """A genuinely rejected write (submitted CSRF token does not match the
        signed CSRF cookie) must return 403, not 200. This is the exact
        scenario from Issue #1554: a caller checking only the status code
        must be able to tell the write was rejected."""
        resp = client.post(
            "/admin/config/search_event_log",
            data={
                "csrf_token": "this-does-not-match-the-real-cookie-value",
                "search_event_log_retention_days": "30",
            },
            cookies=admin_session,
            follow_redirects=True,
        )
        assert resp.status_code == 403, (
            f"Issue #1554: rejected write (bad CSRF token) must return 403, "
            f"got {resp.status_code}. Body: {resp.text[:300]}"
        )
        assert "invalid csrf token" in resp.text.lower()

    def test_absent_csrf_token_returns_403(
        self, client, admin_session, config_csrf
    ) -> None:
        """A POST with NO csrf_token field at all is also a genuine rejection
        and must not be indistinguishable (via status code) from success."""
        resp = client.post(
            "/admin/config/search_event_log",
            data={"search_event_log_retention_days": "30"},
            cookies=admin_session,
            follow_redirects=True,
        )
        assert resp.status_code == 403, (
            f"Issue #1554: rejected write (absent CSRF token) must return 403, "
            f"got {resp.status_code}. Body: {resp.text[:300]}"
        )


@pytest.mark.slow
@pytest.mark.timeout(_TEST_TIMEOUT)
class TestInvalidSectionStatusCode:
    def test_unknown_section_returns_400(
        self, client, admin_session, config_csrf
    ) -> None:
        resp = client.post(
            "/admin/config/this_section_does_not_exist_1554",
            data={"csrf_token": config_csrf, "foo": "bar"},
            cookies=admin_session,
            follow_redirects=True,
        )
        assert resp.status_code == 400, (
            f"Issue #1554: unknown config section must return 400, "
            f"got {resp.status_code}. Body: {resp.text[:300]}"
        )
        assert "invalid section" in resp.text.lower()


@pytest.mark.slow
@pytest.mark.timeout(_TEST_TIMEOUT)
class TestFieldValidationErrorStatusCode:
    def test_out_of_range_field_returns_400(
        self, client, admin_session, config_csrf
    ) -> None:
        """search_event_log_retention_days must be between 1 and 3650
        (_validate_config_section). A rejected, out-of-range value must
        return 400, not the previous blanket 200."""
        resp = client.post(
            "/admin/config/search_event_log",
            data={
                "csrf_token": config_csrf,
                "search_event_log_retention_days": "999999",
            },
            cookies=admin_session,
            follow_redirects=True,
        )
        assert resp.status_code == 400, (
            f"Issue #1554: field validation failure must return 400, "
            f"got {resp.status_code}. Body: {resp.text[:300]}"
        )
        assert "must be between 1 and 3650" in resp.text.lower()


@pytest.mark.slow
@pytest.mark.timeout(_TEST_TIMEOUT)
class TestSuccessPathStatusCode:
    def test_valid_update_still_returns_200(
        self, client, admin_session, config_csrf
    ) -> None:
        """Regression guard: the SUCCESS path must remain 200 -- the fix must
        not turn a legitimate, accepted write into a non-200 response."""
        resp = client.post(
            "/admin/config/search_event_log",
            data={
                "csrf_token": config_csrf,
                "search_event_log_retention_days": "30",
            },
            cookies=admin_session,
            follow_redirects=True,
        )
        assert resp.status_code == 200, (
            f"Issue #1554: a valid, accepted write must still return 200, "
            f"got {resp.status_code}. Body: {resp.text[:300]}"
        )
        assert "saved successfully" in resp.text.lower()


_SIBLING_ROUTES: Tuple[Tuple[str, Dict[str, str]], ...] = (
    ("/admin/config/reset", {}),
    ("/admin/config/langfuse_pull", {"pull_enabled": "false"}),
    ("/admin/config/cidx_meta_backup", {"enabled": "false"}),
)


@pytest.mark.slow
@pytest.mark.timeout(_TEST_TIMEOUT)
class TestSiblingRoutesCSRFStatusCode:
    """The comments in routes.py mark /config/reset, /config/langfuse_pull,
    and /config/cidx_meta_backup as deliberately declared BEFORE
    /config/{section} to avoid being shadowed -- they share the same
    _create_config_page_response() defect and must be fixed identically."""

    @pytest.mark.parametrize("route,extra_fields", _SIBLING_ROUTES)
    def test_mismatched_csrf_returns_403(
        self, client, admin_session, config_csrf, route, extra_fields
    ) -> None:
        resp = client.post(
            route,
            data={"csrf_token": "wrong-token-value", **extra_fields},
            cookies=admin_session,
            follow_redirects=True,
        )
        assert resp.status_code == 403, (
            f"Issue #1554: {route} rejected write (bad CSRF) must return "
            f"403, got {resp.status_code}. Body: {resp.text[:300]}"
        )


@pytest.mark.slow
@pytest.mark.timeout(_TEST_TIMEOUT)
class TestApiKeySaveValidationStatusCode:
    """POST /admin/config/api-keys/{platform} (save_api_key) shares the same
    _create_config_page_response() defect as the config-section routes: a
    rejected API-key save reported HTTP 200, so a caller checking only the
    status code could believe a credential was stored when it was not."""

    def test_mismatched_csrf_token_returns_403(
        self, client, admin_session, config_csrf
    ) -> None:
        # CSRF validation runs before any token-format check, so a plain
        # placeholder string is sufficient here.
        resp = client.post(
            "/admin/config/api-keys/github",
            data={
                "csrf_token": "this-does-not-match-the-real-cookie-value",
                "token": "placeholder",
            },
            cookies=admin_session,
            follow_redirects=True,
        )
        assert resp.status_code == 403, (
            f"Issue #1554: rejected API-key save (bad CSRF) must return 403, "
            f"got {resp.status_code}. Body: {resp.text[:300]}"
        )
        assert "invalid csrf token" in resp.text.lower()

    def test_invalid_platform_returns_400(
        self, client, admin_session, config_csrf
    ) -> None:
        resp = client.post(
            "/admin/config/api-keys/bitbucket",
            data={"csrf_token": config_csrf, "token": "placeholder"},
            cookies=admin_session,
            follow_redirects=True,
        )
        assert resp.status_code == 400, (
            f"Issue #1554: unsupported platform must return 400, "
            f"got {resp.status_code}. Body: {resp.text[:300]}"
        )
        assert "invalid platform" in resp.text.lower()

    def test_invalid_token_format_returns_400(
        self, client, admin_session, config_csrf
    ) -> None:
        """A malformed GitHub token genuinely raises TokenValidationError
        inside CITokenManager.save_token -- not a contrived/mocked failure."""
        resp = client.post(
            "/admin/config/api-keys/github",
            data={"csrf_token": config_csrf, "token": "not-a-valid-github-token"},
            cookies=admin_session,
            follow_redirects=True,
        )
        assert resp.status_code == 400, (
            f"Issue #1554: invalid token format must return 400, "
            f"got {resp.status_code}. Body: {resp.text[:300]}"
        )
        assert "invalid token format" in resp.text.lower()


@pytest.mark.slow
@pytest.mark.timeout(_TEST_TIMEOUT)
class TestApiKeySaveFailureStatusCode:
    def test_save_failure_returns_500(self, client, admin_session, config_csrf) -> None:
        """A genuine backend/storage failure (not a client input error) must
        surface as 500. CITokenManager.save_token -- an injected storage
        dependency of the save_api_key route handler, not the handler itself
        -- is patched to raise, since no other reachable code path in this
        handler can deterministically trigger a real backend failure. The
        patch replaces the whole method, so it never reaches real
        token-format validation -- the token value below is a placeholder."""
        with patch(
            "code_indexer.server.services.ci_token_manager.CITokenManager.save_token",
            side_effect=RuntimeError("simulated storage failure"),
        ):
            resp = client.post(
                "/admin/config/api-keys/github",
                data={"csrf_token": config_csrf, "token": "placeholder"},
                cookies=admin_session,
                follow_redirects=True,
            )
        assert resp.status_code == 500, (
            f"Issue #1554: genuine save failure must return 500, "
            f"got {resp.status_code}. Body: {resp.text[:300]}"
        )
        assert "failed to save api key" in resp.text.lower()


@pytest.mark.slow
@pytest.mark.timeout(_TEST_TIMEOUT)
class TestApiKeySaveLegacyWriteRefused:
    def test_refused_legacy_write_returns_409(
        self, client, admin_session, config_csrf, caplog
    ) -> None:
        """A cluster node older than 12.90 is still running (gate closed by a
        test double) and this node has no legacy key file: the save is
        refused with the retry message, as a conflict, not a server error."""
        import logging

        from code_indexer.server.services.stored_secret_key import (
            StoredSecretCipher,
        )

        caplog.set_level(logging.WARNING)
        with patch.object(StoredSecretCipher, "v2_writes_allowed", return_value=False):
            resp = client.post(
                "/admin/config/api-keys/github",
                data={"csrf_token": config_csrf, "token": "ghp_" + "a" * 36},
                cookies=admin_session,
                follow_redirects=True,
            )
        assert resp.status_code == 409, resp.text[:300]
        assert "upgrade in progress" in resp.text.lower()
        door = [
            r
            for r in caplog.records
            if r.name == "code_indexer.server.web.routes"
            and r.levelno >= logging.WARNING
        ]
        # The app's queue logging hands each record to caplog twice.
        assert len({(r.getMessage(), r.created) for r in door}) <= 1
        assert all(r.exc_info is None for r in door)


if __name__ == "__main__":
    import pytest as _pytest

    raise SystemExit(_pytest.main([__file__, "-v"]))
