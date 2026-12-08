"""
Unit tests for SCIP workspace cleanup admin endpoints (Story #647 - AC4, AC5).

Tests admin API endpoints for workspace cleanup:
- AC4: POST /api/admin/scip-cleanup-workspaces - Manual cleanup trigger
- AC5: GET /api/admin/scip-cleanup-status - Cleanup status visibility

TDD Approach: Tests written FIRST, endpoints implemented to pass tests.

Since modular phase 4d the routes are the cidx-scip feature's admin router
(``routers()``, permission ``manage_users``) and the service is the one the
feature's ``on_startup`` installs (``runtime.WORKSPACE_CLEANUP``); the core
mounts the router behind its own authentication, as here.
"""

from typing import Iterator

import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch
from datetime import datetime, timezone

from code_indexer.server.app import create_app
from code_indexer.server.auth.user_manager import User, UserRole
from cidx_scip.server import runtime
from cidx_scip.server.workspace_cleanup import CleanupResult, WorkspaceCleanupService
from tests.unit.server._scip_feature import mount_scip_routes


def _scip_client(tmp_path) -> Iterator[TestClient]:
    """The app with the scip feature's routers mounted and its cleanup
    service installed, as a server with "scip" enabled has them."""
    app = mount_scip_routes(create_app())
    runtime.WORKSPACE_CLEANUP.install(
        WorkspaceCleanupService(
            job_manager=None, workspace_root=str(tmp_path), retention_days=7
        )
    )
    try:
        yield TestClient(app)
    finally:
        runtime.WORKSPACE_CLEANUP.uninstall()


def _cleanup_service() -> WorkspaceCleanupService:
    service: WorkspaceCleanupService | None = runtime.WORKSPACE_CLEANUP.get()
    assert service is not None
    return service


@pytest.mark.e2e
class TestSCIPCleanupWorkspacesEndpointAC4:
    """AC4: Manual Cleanup Trigger endpoint tests."""

    @pytest.fixture
    def client(self, tmp_path):
        """Create FastAPI test client."""
        yield from _scip_client(tmp_path)

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_cleanup_workspaces_success_returns_200(
        self, mock_dep_user_manager, mock_jwt_manager, client
    ):
        """
        Given admin authentication
        When POST /api/admin/scip-cleanup-workspaces is called
        Then it should return 200 with cleanup summary

        Bug #1705: the route handler reads the WorkspaceCleanupService
        INSTANCE the feature installed (runtime.WORKSPACE_CLEANUP), so
        patch.object() against that instance reaches the route.
        """
        # Setup authentication for admin
        mock_jwt_manager.validate_token.return_value = {
            "username": "admin",
            "role": "admin",
            "exp": 9999999999,
            "iat": 1234567890,
        }

        admin_user = User(
            username="admin",
            password_hash="$2b$12$hash",
            role=UserRole.ADMIN,
            created_at=datetime.now(timezone.utc),
        )
        mock_dep_user_manager.get_user.return_value = admin_user

        # Mock cleanup result
        cleanup_result = CleanupResult(
            workspaces_scanned=5,
            workspaces_deleted=2,
            workspaces_preserved=3,
            space_reclaimed_bytes=1024 * 1024 * 100,  # 100 MB
            errors=[],
            skipped=[],
            duration_seconds=1.5,
        )

        headers = {"Authorization": "Bearer admin.jwt.token"}
        with patch.object(
            _cleanup_service(),
            "cleanup_workspaces",
            return_value=cleanup_result,
        ) as mock_cleanup_workspaces:
            response = client.post(
                "/api/admin/scip-cleanup-workspaces", headers=headers
            )

        assert response.status_code == 200
        response_data = response.json()

        # Verify response structure
        assert "deleted_count" in response_data
        assert "preserved_count" in response_data
        assert "space_freed_mb" in response_data
        assert "errors" in response_data

        # Verify response values
        assert response_data["deleted_count"] == 2
        assert response_data["preserved_count"] == 3
        assert response_data["space_freed_mb"] == 100.0
        assert response_data["errors"] == []

        # Verify cleanup_workspaces was called
        mock_cleanup_workspaces.assert_called_once()

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_cleanup_workspaces_with_errors_returns_200_with_error_details(
        self, mock_dep_user_manager, mock_jwt_manager, client
    ):
        """
        Given cleanup encounters errors
        When POST /api/admin/scip-cleanup-workspaces is called
        Then it should return 200 with error details in response
        """
        # Bug #1705: patch the shared service instance the route reads.
        mock_jwt_manager.validate_token.return_value = {
            "username": "admin",
            "role": "admin",
            "exp": 9999999999,
            "iat": 1234567890,
        }

        admin_user = User(
            username="admin",
            password_hash="$2b$12$hash",
            role=UserRole.ADMIN,
            created_at=datetime.now(timezone.utc),
        )
        mock_dep_user_manager.get_user.return_value = admin_user

        # Mock cleanup result with errors
        cleanup_result = CleanupResult(
            workspaces_scanned=5,
            workspaces_deleted=2,
            workspaces_preserved=2,
            space_reclaimed_bytes=1024 * 1024 * 50,
            errors=["Failed to delete workspace cidx-scip-job123"],
            skipped=[],
            duration_seconds=1.5,
        )

        svc = _cleanup_service()
        headers = {"Authorization": "Bearer admin.jwt.token"}
        with patch.object(svc, "cleanup_workspaces", return_value=cleanup_result):
            response = client.post(
                "/api/admin/scip-cleanup-workspaces", headers=headers
            )

        assert response.status_code == 200
        response_data = response.json()

        assert response_data["deleted_count"] == 2
        assert response_data["preserved_count"] == 2
        assert len(response_data["errors"]) == 1
        assert "cidx-scip-job123" in response_data["errors"][0]

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_cleanup_workspaces_non_admin_returns_403(
        self, mock_dep_user_manager, mock_jwt_manager, client
    ):
        """
        Given non-admin user authentication
        When POST /api/admin/scip-cleanup-workspaces is called
        Then it should return 403 Forbidden
        """
        # Setup authentication for power user
        mock_jwt_manager.validate_token.return_value = {
            "username": "poweruser",
            "role": "power_user",
            "exp": 9999999999,
            "iat": 1234567890,
        }

        power_user = User(
            username="poweruser",
            password_hash="$2b$12$hash",
            role=UserRole.POWER_USER,
            created_at=datetime.now(timezone.utc),
        )
        mock_dep_user_manager.get_user.return_value = power_user

        headers = {"Authorization": "Bearer power.jwt.token"}
        response = client.post("/api/admin/scip-cleanup-workspaces", headers=headers)

        assert response.status_code == 403

    def test_cleanup_workspaces_no_auth_returns_401(self, client):
        """
        Given no authentication
        When POST /api/admin/scip-cleanup-workspaces is called
        Then it should return 401 Unauthorized
        """
        response = client.post("/api/admin/scip-cleanup-workspaces")

        assert response.status_code == 401
        assert "www-authenticate" in response.headers


@pytest.mark.e2e
class TestSCIPCleanupStatusEndpointAC5:
    """AC5: Cleanup Status Visibility endpoint tests."""

    @pytest.fixture
    def client(self, tmp_path):
        """Create FastAPI test client."""
        yield from _scip_client(tmp_path)

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_get_cleanup_status_success_returns_200(
        self, mock_dep_user_manager, mock_jwt_manager, client
    ):
        """
        Given admin authentication
        When GET /api/admin/scip-cleanup-status is called
        Then it should return 200 with cleanup status
        """
        # Bug #1705: patch the shared service instance the route reads.
        mock_jwt_manager.validate_token.return_value = {
            "username": "admin",
            "role": "admin",
            "exp": 9999999999,
            "iat": 1234567890,
        }

        admin_user = User(
            username="admin",
            password_hash="$2b$12$hash",
            role=UserRole.ADMIN,
            created_at=datetime.now(timezone.utc),
        )
        mock_dep_user_manager.get_user.return_value = admin_user

        # Mock status result
        status_result = {
            "last_cleanup_time": "2024-12-31T10:00:00+00:00",
            "workspace_count": 5,
            "oldest_workspace_age": 10.5,
            "total_size_mb": 150.25,
        }

        svc = _cleanup_service()
        headers = {"Authorization": "Bearer admin.jwt.token"}
        with patch.object(
            svc, "get_cleanup_status", return_value=status_result
        ) as mock_get_status:
            response = client.get("/api/admin/scip-cleanup-status", headers=headers)

        assert response.status_code == 200
        response_data = response.json()

        # Verify response structure matches status result
        assert "last_cleanup_time" in response_data
        assert "workspace_count" in response_data
        assert "oldest_workspace_age" in response_data
        assert "total_size_mb" in response_data

        # Verify response values
        assert response_data["last_cleanup_time"] == "2024-12-31T10:00:00+00:00"
        assert response_data["workspace_count"] == 5
        assert response_data["oldest_workspace_age"] == 10.5
        assert response_data["total_size_mb"] == 150.25

        # Verify get_cleanup_status was called
        mock_get_status.assert_called_once()

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_get_cleanup_status_before_first_cleanup_returns_null_time(
        self, mock_dep_user_manager, mock_jwt_manager, client
    ):
        """
        Given cleanup has never run
        When GET /api/admin/scip-cleanup-status is called
        Then last_cleanup_time should be null
        """
        # Bug #1705: patch the shared service instance the route reads.
        mock_jwt_manager.validate_token.return_value = {
            "username": "admin",
            "role": "admin",
            "exp": 9999999999,
            "iat": 1234567890,
        }

        admin_user = User(
            username="admin",
            password_hash="$2b$12$hash",
            role=UserRole.ADMIN,
            created_at=datetime.now(timezone.utc),
        )
        mock_dep_user_manager.get_user.return_value = admin_user

        # Mock status result with null last_cleanup_time
        status_result = {
            "last_cleanup_time": None,
            "workspace_count": 3,
            "oldest_workspace_age": 5.0,
            "total_size_mb": 50.0,
        }
        headers = {"Authorization": "Bearer admin.jwt.token"}
        svc = _cleanup_service()
        with patch.object(svc, "get_cleanup_status", return_value=status_result):
            response = client.get("/api/admin/scip-cleanup-status", headers=headers)

        assert response.status_code == 200
        response_data = response.json()

        assert response_data["last_cleanup_time"] is None
        assert response_data["workspace_count"] == 3

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_get_cleanup_status_non_admin_returns_403(
        self, mock_dep_user_manager, mock_jwt_manager, client
    ):
        """
        Given non-admin user authentication
        When GET /api/admin/scip-cleanup-status is called
        Then it should return 403 Forbidden
        """
        # Setup authentication for power user
        mock_jwt_manager.validate_token.return_value = {
            "username": "poweruser",
            "role": "power_user",
            "exp": 9999999999,
            "iat": 1234567890,
        }

        power_user = User(
            username="poweruser",
            password_hash="$2b$12$hash",
            role=UserRole.POWER_USER,
            created_at=datetime.now(timezone.utc),
        )
        mock_dep_user_manager.get_user.return_value = power_user

        headers = {"Authorization": "Bearer power.jwt.token"}
        response = client.get("/api/admin/scip-cleanup-status", headers=headers)

        assert response.status_code == 403

    def test_get_cleanup_status_no_auth_returns_401(self, client):
        """
        Given no authentication
        When GET /api/admin/scip-cleanup-status is called
        Then it should return 401 Unauthorized
        """
        response = client.get("/api/admin/scip-cleanup-status")

        assert response.status_code == 401
        assert "www-authenticate" in response.headers
