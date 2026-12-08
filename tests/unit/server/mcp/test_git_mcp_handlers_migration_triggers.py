"""
Unit tests for Bug #639: MCP handlers bypass Story #636 migration triggers.

Tests verify that MCP git_push, git_pull, and git_fetch handlers call
the wrapper methods (push_to_remote, pull_from_remote, fetch_from_remote)
that contain migration triggers, instead of calling low-level git methods
directly.

CRITICAL: These tests use REAL GitOperationsService with MOCKED _trigger_migration_if_needed
to verify the migration trigger is called without actually running migration logic.
This follows Anti-Mock Rule #1: Real systems only, minimal mocking.
"""

import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch
import pytest

from code_indexer.server.auth.user_manager import User, UserRole
from code_indexer.server.services.git_operations_service import GitOperationsService
from code_indexer.server.mcp import handlers


@pytest.fixture
def mock_user():
    """Create mock user for testing."""
    return User(
        username="testuser",
        role=UserRole.NORMAL_USER,
        password_hash="dummy_hash",
        created_at=datetime.now(),
    )


USERNAME = "testuser"
REPO_ALIAS = "test-repo"


@pytest.fixture
def activated_clone(tmp_path: Path) -> Path:
    """A real activated clone at ``<activated_repos_dir>/<user>/<alias>``
    whose stored origin carries credentials: push, pull and fetch remove them from
    the stored URL before any network call, so the clone must exist."""
    clone = tmp_path / "activated-repos" / USERNAME / REPO_ALIAS
    clone.mkdir(parents=True)
    for args in (
        ["init", "-q"],
        ["remote", "add", "origin", "https://user:pw@example.com/o/r.git"],
    ):
        subprocess.run(["git", *args], cwd=clone, check=True, capture_output=True)
    return clone


@pytest.fixture
def real_git_service_with_mocked_migration(
    activated_clone: Path, monkeypatch: pytest.MonkeyPatch
):
    """
    Create REAL GitOperationsService with migration trigger mocked.

    This follows Anti-Mock Rule #1: Use real implementation, mock only the
    specific behavior we're testing (migration trigger). The low-level git
    network calls are stubbed; the stored-URL sanitization that precedes
    them runs for real against ``activated_clone``.
    """
    # Create real GitOperationsService instance
    service = GitOperationsService()
    # The real ActivatedRepoManager resolves the clone under this directory.
    service.activated_repo_manager.activated_repos_dir = os.path.realpath(
        activated_clone.parent.parent
    )

    # Mock only the migration trigger method
    monkeypatch.setattr(service, "_trigger_migration_if_needed", MagicMock())

    # Mock the low-level git methods to avoid actual git operations
    monkeypatch.setattr(
        service,
        "git_push",
        MagicMock(
            return_value={
                "success": True,
                "pushed_commits": 2,
                "remote": "origin",
                "branch": "main",
            }
        ),
    )
    monkeypatch.setattr(
        service,
        "git_pull",
        MagicMock(
            return_value={
                "success": True,
                "fetched_commits": 1,
                "remote": "origin",
                "branch": "main",
            }
        ),
    )
    monkeypatch.setattr(
        service,
        "git_fetch",
        MagicMock(
            return_value={
                "success": True,
                "refs_updated": 3,
                "remote": "origin",
            }
        ),
    )

    # Mock activated_repo_manager to return the real clone's path
    monkeypatch.setattr(
        service.activated_repo_manager,
        "get_activated_repo_path",
        MagicMock(return_value=str(activated_clone)),
    )

    return service


@pytest.fixture
def mock_repo_manager():
    """Create mock ActivatedRepoManager."""
    with patch("code_indexer.server.mcp.handlers.ActivatedRepoManager") as MockClass:
        mock_instance = MockClass.return_value
        mock_instance.get_activated_repo_path.return_value = "/tmp/test-repo"
        yield mock_instance


def _extract_response_data(mcp_response: dict) -> dict:
    """Extract actual response data from MCP wrapper."""
    content = mcp_response["content"][0]
    return cast(dict, json.loads(content["text"]))


def _stored_origin(clone: Path) -> str:
    """The clone's stored origin URL."""
    return subprocess.run(
        ["git", "config", "--get", "remote.origin.url"],
        cwd=clone,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class TestGitPushMigrationTrigger:
    """Test that git_push handler triggers migration (Bug #639)."""

    def test_git_push_calls_wrapper_method(
        self, mock_user, real_git_service_with_mocked_migration, activated_clone
    ):
        """
        Test that git_push MCP handler calls _trigger_migration_if_needed before push.

        Story #387: Handler now directly calls _trigger_migration_if_needed
        and git_push_with_pat (instead of going through push_to_remote wrapper).
        """
        # Mock git_push_with_pat on the real service
        real_git_service_with_mocked_migration.git_push_with_pat = MagicMock(
            return_value={
                "success": True,
                "pushed_commits": 2,
            }
        )

        with (
            patch(
                "code_indexer.server.mcp.handlers.git_operations_service",
                real_git_service_with_mocked_migration,
            ),
            patch(
                "code_indexer.server.mcp.handlers._resolve_git_repo_path"
            ) as mock_resolve,
            patch(
                "code_indexer.server.mcp.handlers._get_pat_credential_for_remote"
            ) as mock_get_pat,
        ):
            mock_resolve.return_value = (str(activated_clone), None)
            mock_get_pat.return_value = (
                {
                    "token": "ghp_test",
                    "git_user_name": "Test",
                    "git_user_email": "test@example.com",
                },
                "https://github.com/owner/repo.git",
                None,
            )

            params = {
                "repository_alias": "test-repo",
                "remote": "origin",
                "branch": "main",
            }

            mcp_response = handlers.git_push(params, mock_user)
            data = _extract_response_data(mcp_response)

            # Verify response is successful
            assert data["success"] is True

            # CRITICAL ASSERTION: Migration trigger must be called
            real_git_service_with_mocked_migration._trigger_migration_if_needed.assert_called_once()

            # Verify it was called with correct parameters
            call_args = real_git_service_with_mocked_migration._trigger_migration_if_needed.call_args
            assert call_args[0][0] == str(activated_clone)  # repo_path
            assert call_args[0][1] == "testuser"  # username
            assert call_args[0][2] == "test-repo"  # repo_alias

    def test_git_push_migration_trigger_called_before_push(
        self, mock_user, real_git_service_with_mocked_migration, activated_clone
    ):
        """
        Test that migration trigger is called BEFORE git_push_with_pat operation.

        Story #387: Handler calls _trigger_migration_if_needed directly,
        then git_push_with_pat.
        """
        call_order = []

        # Track call order
        real_git_service_with_mocked_migration._trigger_migration_if_needed.side_effect = (
            lambda *args, **kwargs: call_order.append("migration")
        )
        real_git_service_with_mocked_migration.git_push_with_pat = MagicMock(
            side_effect=lambda *args, **kwargs: (
                call_order.append("git_push_with_pat"),  # type: ignore[func-returns-value]
                {"success": True, "pushed_commits": 1},
            )[1]
        )

        with (
            patch(
                "code_indexer.server.mcp.handlers.git_operations_service",
                real_git_service_with_mocked_migration,
            ),
            patch(
                "code_indexer.server.mcp.handlers._resolve_git_repo_path"
            ) as mock_resolve,
            patch(
                "code_indexer.server.mcp.handlers._get_pat_credential_for_remote"
            ) as mock_get_pat,
        ):
            mock_resolve.return_value = (str(activated_clone), None)
            mock_get_pat.return_value = (
                {
                    "token": "ghp_test",
                    "git_user_name": "Test",
                    "git_user_email": "test@example.com",
                },
                "https://github.com/owner/repo.git",
                None,
            )

            params = {
                "repository_alias": "test-repo",
                "remote": "origin",
                "branch": "main",
            }

            handlers.git_push(params, mock_user)

            # Verify migration was called before git_push_with_pat
            assert call_order == ["migration", "git_push_with_pat"]


class TestGitPullMigrationTrigger:
    """Test that git_pull handler triggers migration (Bug #639)."""

    def test_git_pull_calls_wrapper_method(
        self,
        mock_user,
        real_git_service_with_mocked_migration,
        mock_repo_manager,
        activated_clone,
    ):
        """
        Test that git_pull MCP handler calls pull_from_remote wrapper (which triggers migration).
        """
        with patch(
            "code_indexer.server.mcp.handlers.git_operations_service",
            real_git_service_with_mocked_migration,
        ):
            params = {
                "repository_alias": "test-repo",
                "remote": "origin",
                "branch": "main",
            }

            mcp_response = handlers.git_pull(params, mock_user)
            data = _extract_response_data(mcp_response)

            # Verify response is successful
            assert data["success"] is True

            # CRITICAL ASSERTION: Migration trigger must be called
            real_git_service_with_mocked_migration._trigger_migration_if_needed.assert_called_once()

            # Verify it was called with correct parameters
            call_args = real_git_service_with_mocked_migration._trigger_migration_if_needed.call_args
            assert call_args[0][0] == str(activated_clone)  # repo_path
            assert call_args[0][1] == "testuser"  # username
            assert call_args[0][2] == "test-repo"  # repo_alias
            # The stored origin was made credential-free before the pull.
            assert _stored_origin(activated_clone) == "https://example.com/o/r.git"

    def test_git_pull_migration_trigger_called_before_pull(
        self, mock_user, real_git_service_with_mocked_migration, mock_repo_manager
    ):
        """
        Test that migration trigger is called BEFORE git_pull operation.
        """
        call_order = []

        # Track call order
        real_git_service_with_mocked_migration._trigger_migration_if_needed.side_effect = (
            lambda *args, **kwargs: call_order.append("migration")
        )
        original_git_pull = real_git_service_with_mocked_migration.git_pull
        real_git_service_with_mocked_migration.git_pull = MagicMock(
            side_effect=lambda *args, **kwargs: (
                call_order.append("git_pull"),  # type: ignore[func-returns-value]
                original_git_pull(*args, **kwargs),
            )[1]
        )

        with patch(
            "code_indexer.server.mcp.handlers.git_operations_service",
            real_git_service_with_mocked_migration,
        ):
            params = {
                "repository_alias": "test-repo",
                "remote": "origin",
                "branch": "main",
            }

            handlers.git_pull(params, mock_user)

            # Verify migration was called before git_pull
            assert call_order == ["migration", "git_pull"]


class TestGitFetchMigrationTrigger:
    """Test that git_fetch handler triggers migration (Bug #639)."""

    def test_git_fetch_calls_wrapper_method(
        self,
        mock_user,
        real_git_service_with_mocked_migration,
        mock_repo_manager,
        activated_clone,
    ):
        """
        Test that git_fetch MCP handler calls fetch_from_remote wrapper (which triggers migration).
        """
        with patch(
            "code_indexer.server.mcp.handlers.git_operations_service",
            real_git_service_with_mocked_migration,
        ):
            params = {
                "repository_alias": "test-repo",
                "remote": "origin",
            }

            mcp_response = handlers.git_fetch(params, mock_user)
            data = _extract_response_data(mcp_response)

            # Verify response is successful
            assert data["success"] is True

            # CRITICAL ASSERTION: Migration trigger must be called
            real_git_service_with_mocked_migration._trigger_migration_if_needed.assert_called_once()

            # Verify it was called with correct parameters
            call_args = real_git_service_with_mocked_migration._trigger_migration_if_needed.call_args
            assert call_args[0][0] == str(activated_clone)  # repo_path
            assert call_args[0][1] == "testuser"  # username
            assert call_args[0][2] == "test-repo"  # repo_alias
            # The stored origin was made credential-free before the fetch.
            assert _stored_origin(activated_clone) == "https://example.com/o/r.git"

    def test_git_fetch_migration_trigger_called_before_fetch(
        self, mock_user, real_git_service_with_mocked_migration, mock_repo_manager
    ):
        """
        Test that migration trigger is called BEFORE git_fetch operation.
        """
        call_order = []

        # Track call order
        real_git_service_with_mocked_migration._trigger_migration_if_needed.side_effect = (
            lambda *args, **kwargs: call_order.append("migration")
        )
        original_git_fetch = real_git_service_with_mocked_migration.git_fetch
        real_git_service_with_mocked_migration.git_fetch = MagicMock(
            side_effect=lambda *args, **kwargs: (
                call_order.append("git_fetch"),  # type: ignore[func-returns-value]
                original_git_fetch(*args, **kwargs),
            )[1]
        )

        with patch(
            "code_indexer.server.mcp.handlers.git_operations_service",
            real_git_service_with_mocked_migration,
        ):
            params = {
                "repository_alias": "test-repo",
                "remote": "origin",
            }

            handlers.git_fetch(params, mock_user)

            # Verify migration was called before git_fetch
            assert call_order == ["migration", "git_fetch"]
