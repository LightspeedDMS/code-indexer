"""
Unit tests for Git MCP Handlers (Story #626 - F2 & F3).

Tests F2: Status/Inspection operations:
- git_status: Get repository status (staged, unstaged, untracked)
- git_diff: Get diff output
- git_log: Get commit history

Tests F3: Staging/Commit operations:
- git_stage: Stage files for commit
- git_unstage: Unstage files
- git_commit: Create commit with dual attribution

All tests use mocked GitOperationsService to avoid real git operations.
"""

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, cast
from unittest.mock import patch

import pytest

# Import the handlers package at module load so the fixtures' string-target
# patches (e.g. "code_indexer.server.mcp.handlers.git_operations_service") resolve
# even when this file is run in isolation — otherwise the submodule isn't registered
# on `code_indexer.server.mcp` until some other test imports it.
import code_indexer.server.mcp.handlers  # noqa: F401
from code_indexer.server.auth.user_manager import User, UserRole
from code_indexer.server.services.git_operations_service import GitCommandError


@pytest.fixture(autouse=True)
def _app_state(bind_server_app_attr):
    state = SimpleNamespace()
    bind_server_app_attr("app", SimpleNamespace(state=state))
    return state


@pytest.fixture
def mock_user():
    """Create mock user for testing."""
    return User(
        username="testuser",
        role=UserRole.NORMAL_USER,
        password_hash="dummy_hash",
        created_at=datetime.now(),
        email="testuser@example.com",
    )


@pytest.fixture
def mock_git_service():
    """Create mock GitOperationsService."""
    with patch(
        "code_indexer.server.mcp.handlers.git_operations_service"
    ) as mock_service:
        yield mock_service


@pytest.fixture
def mock_repo_manager(tmp_path, _app_state):
    """Create mock ActivatedRepoManager."""
    with patch("code_indexer.server.mcp.handlers.ActivatedRepoManager") as MockClass:
        mock_instance = MockClass.return_value
        repo = tmp_path / "test-repo"
        (repo / ".git").mkdir(parents=True)
        mock_instance.get_activated_repo_path.return_value = repo
        mock_instance.get_repository.return_value = {"golden_repo_alias": "test-repo"}
        _app_state.activated_repo_manager = mock_instance
        yield mock_instance


def _extract_response_data(mcp_response: dict) -> dict:
    """Extract actual response data from MCP wrapper."""
    content = mcp_response["content"][0]
    return cast(dict, json.loads(content["text"]))


class TestGitStatusHandler:
    """Test git_status MCP handler."""

    def test_git_status_success(self, mock_user, mock_git_service, mock_repo_manager):
        """Test successful git status operation."""
        from code_indexer.server.mcp import handlers

        # Mock GitOperationsService response
        mock_git_service.git_status.return_value = {
            "staged": ["file1.py"],
            "unstaged": ["file2.py"],
            "untracked": ["file3.py"],
        }

        params = {"repository_alias": "test-repo"}

        # Execute handler
        mcp_response = handlers.git_status(params, mock_user)
        data = _extract_response_data(mcp_response)

        # Verify response
        assert data["success"] is True
        assert data["staged"] == ["file1.py"]
        assert data["unstaged"] == ["file2.py"]
        assert data["untracked"] == ["file3.py"]

        # Verify service was called correctly
        mock_git_service.git_status.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value
        )

    def test_git_status_missing_repository(self, mock_user):
        """Test git status with missing repository_alias parameter."""
        from code_indexer.server.mcp import handlers

        params: Dict[
            str, Any
        ] = {}  # Missing repository_alias — Dict[str, Any] matches git handler signatures

        mcp_response = handlers.git_status(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert "Missing required parameter: repository_alias" in data["error"]

    def test_git_status_git_command_error(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Test git status with GitCommandError."""
        from code_indexer.server.mcp import handlers

        # Mock GitCommandError
        error = GitCommandError(
            message="git status failed",
            stderr="fatal: not a git repository",
            returncode=128,
            command=["git", "status"],
        )
        mock_git_service.git_status.side_effect = error

        params = {"repository_alias": "test-repo"}

        mcp_response = handlers.git_status(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert data["error_type"] == "GitCommandError"
        assert data["stderr"] == "fatal: not a git repository"
        assert data["command"] == ["git", "status"]

    def test_git_status_global_golden_reports_worktree_status(
        self, mock_user, mock_git_service
    ):
        from code_indexer.server.mcp import handlers
        from code_indexer.server.mcp.handlers import _legacy

        mock_git_service.git_status.return_value = {
            "staged": [],
            "unstaged": ["file.py"],
            "untracked": [],
        }
        with patch.object(
            _legacy,
            "_resolve_git_repo_path",
            return_value=("/tmp/example-repo", None),
        ) as mock_resolve:
            mcp_response = handlers.git_status(
                {"repository_alias": "example-repo-global"}, mock_user
            )
        data = _extract_response_data(mcp_response)

        assert data["success"] is True
        assert data["staged"] == []
        assert data["unstaged"] == ["file.py"]
        assert data["untracked"] == []
        mock_resolve.assert_called_once_with("example-repo-global", "testuser")
        mock_git_service.git_status.assert_called_once_with(Path("/tmp/example-repo"))

    def test_git_status_global_nonexistent_repo_still_errors(
        self, mock_user, mock_git_service
    ):
        """the related change regression guard: the short-circuit must not bypass the
        repo-existence check normally enforced by ``_resolve_git_repo_path`` — a
        nonexistent ``-global`` alias still returns the "not found" error instead of a
        fake clean status."""
        from code_indexer.server.mcp import handlers
        from code_indexer.server.mcp.handlers import _legacy, files

        with (
            patch.object(
                _legacy,
                "_resolve_git_repo_path",
                return_value=(None, "Repository 'nonexistent-global' not found."),
            ),
            patch.object(files, "_is_write_mode_active") as mock_write_mode,
        ):
            mcp_response = handlers.git_status(
                {"repository_alias": "nonexistent-global"}, mock_user
            )
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert data["error"] == "Repository 'nonexistent-global' not found."
        # Never reached the write-mode / short-circuit check — the resolver's error
        # short-circuits first.
        mock_write_mode.assert_not_called()
        mock_git_service.git_status.assert_not_called()

    def test_git_status_global_local_repo_still_errors(
        self, mock_user, mock_git_service
    ):
        """the related change regression guard: a ``local://``-backed golden repo still returns
        the "does not support git operations" error instead of a fake clean status."""
        from code_indexer.server.mcp import handlers
        from code_indexer.server.mcp.handlers import _legacy, files

        with (
            patch.object(
                _legacy,
                "_resolve_git_repo_path",
                return_value=(
                    None,
                    "Repository 'cidx-meta-global' is a local repository and does not "
                    "support git operations.",
                ),
            ),
            patch.object(files, "_is_write_mode_active") as mock_write_mode,
        ):
            mcp_response = handlers.git_status(
                {"repository_alias": "cidx-meta-global"}, mock_user
            )
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert "does not support git operations" in data["error"]
        mock_write_mode.assert_not_called()
        mock_git_service.git_status.assert_not_called()

    def test_git_status_global_unauthorized_user_still_errors(
        self, mock_user, mock_git_service
    ):
        """the related change regression guard: the Story #387 access-control denial (the
        resolver returns "not found" for repos outside the user's accessible set, by
        design, to avoid leaking existence to unauthorized users) still produces an
        error instead of a fake clean status."""
        from code_indexer.server.mcp import handlers
        from code_indexer.server.mcp.handlers import _legacy, files

        with (
            patch.object(
                _legacy,
                "_resolve_git_repo_path",
                return_value=(None, "Repository 'secret-global' not found."),
            ) as mock_resolve,
            patch.object(files, "_is_write_mode_active") as mock_write_mode,
        ):
            mcp_response = handlers.git_status(
                {"repository_alias": "secret-global"}, mock_user
            )
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert data["error"] == "Repository 'secret-global' not found."
        mock_resolve.assert_called_once_with("secret-global", "testuser")
        mock_write_mode.assert_not_called()
        mock_git_service.git_status.assert_not_called()

    def test_git_status_global_in_write_mode_falls_through_to_git(
        self, mock_user, mock_git_service
    ):
        """A ``-global`` repo currently in write mode (a golden refresh is in flight) is
        NOT read-only, so it must skip the short-circuit and run the real git status."""
        from code_indexer.server.mcp import handlers
        from code_indexer.server.mcp.handlers import _legacy, files

        mock_git_service.git_status.return_value = {
            "staged": [],
            "unstaged": ["x.py"],
            "untracked": [],
        }
        with (
            patch.object(files, "_is_write_mode_active", return_value=True),
            patch.object(
                _legacy, "_resolve_git_repo_path", return_value=("/tmp/test-repo", None)
            ),
        ):
            mcp_response = handlers.git_status(
                {"repository_alias": "example-repo-global"}, mock_user
            )
        data = _extract_response_data(mcp_response)

        assert data["success"] is True
        assert data["unstaged"] == ["x.py"]
        mock_git_service.git_status.assert_called_once_with(Path("/tmp/test-repo"))


class TestGitDiffHandler:
    """Test git_diff MCP handler."""

    def test_git_diff_success(self, mock_user, mock_git_service, mock_repo_manager):
        """Test successful git diff operation."""
        from code_indexer.server.mcp import handlers

        mock_git_service.git_diff.return_value = {
            "diff_text": "diff --git a/file.py b/file.py\n...",
            "files_changed": 1,
        }

        # Bug #696: from_revision is now required by the schema
        params = {"repository_alias": "test-repo", "from_revision": "HEAD"}

        mcp_response = handlers.git_diff(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is True
        assert "diff --git" in data["diff_text"]
        assert data["files_changed"] == 1

    def test_git_diff_with_file_paths(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Test git diff with specific file paths."""
        from code_indexer.server.mcp import handlers

        mock_git_service.git_diff.return_value = {
            "diff_text": "diff --git a/specific.py b/specific.py\n...",
            "files_changed": 1,
        }

        # Bug #696: from_revision is now required by the schema
        params = {
            "repository_alias": "test-repo",
            "from_revision": "HEAD",
            "file_paths": ["specific.py"],
        }

        mcp_response = handlers.git_diff(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is True
        # Bug #696: handler now forwards from_revision, to_revision, path, context_lines, stat_only
        mock_git_service.git_diff.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value,
            file_paths=["specific.py"],
            context_lines=None,
            from_revision="HEAD",
            to_revision=None,
            path=None,
            stat_only=None,
            offset=0,
            limit=None,
        )

    def test_git_diff_missing_repository(self, mock_user):
        """Test git diff with missing repository_alias parameter."""
        from code_indexer.server.mcp import handlers

        params: Dict[
            str, Any
        ] = {}  # Missing repository_alias — Dict[str, Any] matches git handler signatures

        mcp_response = handlers.git_diff(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert "Missing required parameter: repository_alias" in data["error"]


class TestGitLogHandler:
    """Test git_log MCP handler."""

    def test_git_log_success(self, mock_user, mock_git_service, mock_repo_manager):
        """Test successful git log operation."""
        from code_indexer.server.mcp import handlers

        mock_git_service.git_log.return_value = {
            "commits": [
                {
                    "commit_hash": "abc123",
                    "author": "John Doe",
                    "date": "2025-01-01",
                    "message": "Initial commit",
                }
            ]
        }

        params = {"repository_alias": "test-repo", "limit": 10}

        mcp_response = handlers.git_log(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is True
        assert len(data["commits"]) == 1
        assert data["commits"][0]["commit_hash"] == "abc123"

    def test_git_log_with_since_date(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Test git log with since filter (Bug #697: schema key is 'since', not 'since_date')."""
        from code_indexer.server.mcp import handlers

        mock_git_service.git_log.return_value = {"commits": []}

        # Bug #697: schema param is "since" (not "since_date")
        params = {
            "repository_alias": "test-repo",
            "limit": 10,
            "since": "2025-01-10",
        }

        mcp_response = handlers.git_log(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is True
        # Bug #697: handler reads "since" from args and passes as since_date= to service
        mock_git_service.git_log.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value,
            limit=10,
            offset=0,
            since_date="2025-01-10",
            until=None,
            author=None,
            branch=None,
            path=None,
        )

    def test_git_log_default_limit(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Test git log uses default limit when not specified."""
        from code_indexer.server.mcp import handlers

        mock_git_service.git_log.return_value = {"commits": []}

        params = {"repository_alias": "test-repo"}

        mcp_response = handlers.git_log(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is True
        # Bug #697: handler now forwards until, author, branch, path in addition to since_date
        mock_git_service.git_log.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value,
            limit=50,
            offset=0,
            since_date=None,
            until=None,
            author=None,
            branch=None,
            path=None,
        )

    def test_git_log_missing_repository(self, mock_user):
        """Test git log with missing repository_alias parameter."""
        from code_indexer.server.mcp import handlers

        params: Dict[
            str, Any
        ] = {}  # Missing repository_alias — Dict[str, Any] matches git handler signatures

        mcp_response = handlers.git_log(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert "Missing required parameter: repository_alias" in data["error"]


class TestGitStageHandler:
    """Test git_stage MCP handler (F3: Staging/Commit)."""

    def test_git_stage_success(self, mock_user, mock_git_service, mock_repo_manager):
        """Test successful git stage operation."""
        from code_indexer.server.mcp import handlers

        mock_git_service.git_stage.return_value = {
            "success": True,
            "staged_files": ["file1.py", "file2.py"],
        }

        params = {
            "repository_alias": "test-repo",
            "file_paths": ["file1.py", "file2.py"],
        }

        mcp_response = handlers.git_stage(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is True
        assert data["staged_files"] == ["file1.py", "file2.py"]
        mock_git_service.git_stage.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value,
            ["file1.py", "file2.py"],
        )

    def test_git_stage_missing_parameters(self, mock_user):
        """Test git stage with missing required parameters."""
        from code_indexer.server.mcp import handlers

        # Missing repository_alias
        params = {"file_paths": ["file1.py"]}
        mcp_response = handlers.git_stage(params, mock_user)
        data = _extract_response_data(mcp_response)
        assert data["success"] is False
        assert "Missing required parameter: repository_alias" in data["error"]

        # Missing file_paths
        params = {"repository_alias": "test-repo"}  # type: ignore[dict-item]
        mcp_response = handlers.git_stage(params, mock_user)
        data = _extract_response_data(mcp_response)
        assert data["success"] is False
        assert "Missing required parameter: file_paths" in data["error"]

    def test_git_stage_git_command_error(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Test git stage with GitCommandError."""
        from code_indexer.server.mcp import handlers

        error = GitCommandError(
            message="git add failed",
            stderr="fatal: pathspec 'nonexistent.py' did not match any files",
            returncode=128,
            command=["git", "add", "nonexistent.py"],
        )
        mock_git_service.git_stage.side_effect = error

        params = {"repository_alias": "test-repo", "file_paths": ["nonexistent.py"]}

        mcp_response = handlers.git_stage(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert data["error_type"] == "GitCommandError"
        assert "pathspec" in data["stderr"]


class TestGitUnstageHandler:
    """Test git_unstage MCP handler (F3: Staging/Commit)."""

    def test_git_unstage_success(self, mock_user, mock_git_service, mock_repo_manager):
        """Test successful git unstage operation."""
        from code_indexer.server.mcp import handlers

        mock_git_service.git_unstage.return_value = {
            "success": True,
            "unstaged_files": ["file1.py"],
        }

        params = {"repository_alias": "test-repo", "file_paths": ["file1.py"]}

        mcp_response = handlers.git_unstage(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is True
        assert data["unstaged_files"] == ["file1.py"]
        mock_git_service.git_unstage.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value, ["file1.py"]
        )

    def test_git_unstage_missing_parameters(self, mock_user):
        """Test git unstage with missing required parameters."""
        from code_indexer.server.mcp import handlers

        params: Dict[
            str, Any
        ] = {}  # Missing both parameters — Dict[str, Any] matches git handler signatures
        mcp_response = handlers.git_unstage(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert "Missing required parameter" in data["error"]

    def test_git_unstage_git_command_error(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Test git unstage with GitCommandError."""
        from code_indexer.server.mcp import handlers

        error = GitCommandError(
            message="git reset failed",
            stderr="fatal: ambiguous argument 'HEAD'",
            returncode=128,
            command=["git", "reset", "HEAD", "file.py"],
        )
        mock_git_service.git_unstage.side_effect = error

        params = {"repository_alias": "test-repo", "file_paths": ["file.py"]}

        mcp_response = handlers.git_unstage(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert data["error_type"] == "GitCommandError"


class TestGitCommitHandler:
    """Test git_commit MCP handler (F3: Staging/Commit)."""

    def test_git_commit_success_with_email_extraction(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Test successful git commit with email extracted from User object."""
        from code_indexer.server.mcp import handlers

        mock_git_service.git_commit.return_value = {
            "success": True,
            "commit_hash": "abc123",
            "message": "Test commit",
            "author": "testuser@example.com",
            "committer": "service@example.test",
        }

        params = {"repository_alias": "test-repo", "message": "Test commit"}

        mcp_response = handlers.git_commit(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is True
        assert data["commit_hash"] == "abc123"
        assert data["author"] == "testuser@example.com"

        # Verify service was called with extracted email
        mock_git_service.git_commit.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value,
            "Test commit",
            "testuser@example.com",
            "testuser",  # Derived from username
            committer_email=None,
            committer_name=None,
        )

    def test_git_commit_missing_parameters(self, mock_user):
        """Test git commit with missing required parameters."""
        from code_indexer.server.mcp import handlers

        params: Dict[
            str, Any
        ] = {}  # Missing both parameters — Dict[str, Any] matches git handler signatures
        mcp_response = handlers.git_commit(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert "Missing required parameter" in data["error"]

    def test_git_commit_git_command_error(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Test git commit with GitCommandError."""
        from code_indexer.server.mcp import handlers

        error = GitCommandError(
            message="git commit failed",
            stderr="fatal: nothing to commit",
            returncode=1,
            command=["git", "commit", "-m", "Empty commit"],
        )
        mock_git_service.git_commit.side_effect = error

        params = {"repository_alias": "test-repo", "message": "Empty commit"}

        mcp_response = handlers.git_commit(params, mock_user)
        data = _extract_response_data(mcp_response)

        assert data["success"] is False
        assert data["error_type"] == "GitCommandError"
        assert "nothing to commit" in data["stderr"]


class TestGitCommitHandlerCredentialLookup:
    """Test git_commit MCP handler credential lookup for committer identity (Story #402).

    Verifies that git_commit handler:
    - Uses PAT credential identity (git_user_email, git_user_name) for both author and committer
    - Falls back gracefully when no credential is registered
    - Does NOT block the commit when credential lookup raises an exception
    - Handles partial credentials (email only, no name)
    - Treats empty string git_user_email as absent (no override)
    """

    def test_git_commit_with_credential_uses_credential_identity(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Scenario 1: credential with email+name -> both passed to service as committer."""
        from code_indexer.server.mcp import handlers

        credential = {
            "git_user_name": "Alice Smith",
            "git_user_email": "alice@example.test",
            "token": "glpat-secret",
        }

        mock_git_service.git_commit.return_value = {
            "success": True,
            "commit_hash": "def456",
            "message": "Feature work",
            "author": "alice@example.test",
            "committer": "alice@example.test",
        }

        params = {"repository_alias": "test-repo", "message": "Feature work"}

        with patch(
            "code_indexer.server.mcp.handlers._get_pat_credential_for_remote",
            return_value=(
                credential,
                "https://gitlab.example.com/example/alice-repo.git",
                None,
            ),
        ):
            mcp_response = handlers.git_commit(params, mock_user)

        data = _extract_response_data(mcp_response)

        assert data["success"] is True

        # Verify service was called with credential identity as committer params
        mock_git_service.git_commit.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value,
            "Feature work",
            "alice@example.test",  # author_email from credential
            "Alice Smith",  # author_name from credential
            committer_email="alice@example.test",
            committer_name="Alice Smith",
        )

    def test_git_commit_without_credential_falls_back_to_user_identity(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Scenario 2: no credential registered -> falls back to user.email / username."""
        from code_indexer.server.mcp import handlers

        mock_git_service.git_commit.return_value = {
            "success": True,
            "commit_hash": "abc123",
            "message": "Test commit",
            "author": "testuser@example.com",
            "committer": "testuser@example.com",
        }

        params = {"repository_alias": "test-repo", "message": "Test commit"}

        with patch(
            "code_indexer.server.mcp.handlers._get_pat_credential_for_remote",
            return_value=(None, None, "No git credential configured for github.com"),
        ):
            mcp_response = handlers.git_commit(params, mock_user)

        data = _extract_response_data(mcp_response)

        assert data["success"] is True

        # Verify service called with fallback identity (committer_email/committer_name as None)
        mock_git_service.git_commit.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value,
            "Test commit",
            "testuser@example.com",  # user.email fallback
            "testuser",  # username fallback
            committer_email=None,
            committer_name=None,
        )

    def test_git_commit_credential_lookup_exception_does_not_block_commit(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Scenario 3: credential lookup raises exception -> commit proceeds with fallback."""
        from code_indexer.server.mcp import handlers

        mock_git_service.git_commit.return_value = {
            "success": True,
            "commit_hash": "abc123",
            "message": "Test commit",
            "author": "testuser@example.com",
            "committer": "testuser@example.com",
        }

        params = {"repository_alias": "test-repo", "message": "Test commit"}

        with patch(
            "code_indexer.server.mcp.handlers._get_pat_credential_for_remote",
            side_effect=Exception("Database connection failed"),
        ):
            mcp_response = handlers.git_commit(params, mock_user)

        data = _extract_response_data(mcp_response)

        # Commit must succeed despite credential lookup failure
        assert data["success"] is True

        # Verify service was still called with fallback identity
        mock_git_service.git_commit.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value,
            "Test commit",
            "testuser@example.com",
            "testuser",
            committer_email=None,
            committer_name=None,
        )

    def test_git_commit_partial_credential_email_only_uses_email_name_falls_back(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Scenario 5: credential has email but no name -> email from credential, name fallback."""
        from code_indexer.server.mcp import handlers

        credential = {
            "git_user_email": "bob@example.test",
            # No git_user_name
            "token": "glpat-secret",
        }

        mock_git_service.git_commit.return_value = {
            "success": True,
            "commit_hash": "abc123",
            "message": "Test commit",
            "author": "bob@example.test",
            "committer": "bob@example.test",
        }

        params = {"repository_alias": "test-repo", "message": "Test commit"}

        with patch(
            "code_indexer.server.mcp.handlers._get_pat_credential_for_remote",
            return_value=(
                credential,
                "https://gitlab.example.com/example/bob-repo.git",
                None,
            ),
        ):
            mcp_response = handlers.git_commit(params, mock_user)

        data = _extract_response_data(mcp_response)

        assert data["success"] is True

        # Email from credential, name falls back to username (no git_user_name in credential)
        mock_git_service.git_commit.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value,
            "Test commit",
            "bob@example.test",  # author_email from credential
            "testuser",  # name fallback: no args.author_name, use user.username
            committer_email="bob@example.test",
            committer_name=None,  # No name in credential -> None
        )

    def test_git_commit_empty_string_credential_email_treated_as_absent(
        self, mock_user, mock_git_service, mock_repo_manager
    ):
        """Empty string git_user_email in credential must not override user identity."""
        from code_indexer.server.mcp import handlers

        credential = {
            "git_user_email": "",  # Empty -> treat as absent
            "git_user_name": "Alice",
            "token": "glpat-secret",
        }

        mock_git_service.git_commit.return_value = {
            "success": True,
            "commit_hash": "abc123",
            "message": "Test commit",
            "author": "testuser@example.com",
            "committer": "testuser@example.com",
        }

        params = {"repository_alias": "test-repo", "message": "Test commit"}

        with patch(
            "code_indexer.server.mcp.handlers._get_pat_credential_for_remote",
            return_value=(
                credential,
                "https://gitlab.example.com/example/alice-repo.git",
                None,
            ),
        ):
            mcp_response = handlers.git_commit(params, mock_user)

        data = _extract_response_data(mcp_response)

        assert data["success"] is True

        # Empty email -> treat as no credential email -> fallback to user.email
        mock_git_service.git_commit.assert_called_once_with(
            mock_repo_manager.get_activated_repo_path.return_value,
            "Test commit",
            "testuser@example.com",  # user.email fallback (credential email was empty)
            "testuser",  # username fallback
            committer_email=None,
            committer_name=None,
        )
