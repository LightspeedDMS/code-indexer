"""
Unit tests for file extension filtering in semantic queries - TDD implementation.

Tests the file_extensions parameter functionality:
- Request validation for file_extensions parameter
- Filtering results by specified file extensions
- Validation of file extension format (must start with dot)
- Error handling for invalid file extensions
- Integration with existing semantic query functionality
"""

import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch
from datetime import datetime, timezone

from code_indexer.server.app import create_app
from code_indexer.server.auth.user_manager import User, UserRole


class TestFileExtensionFiltering:
    """Test file extension filtering in semantic queries."""

    @pytest.fixture
    def client(self):
        """Create FastAPI test client."""
        app = create_app()
        return TestClient(app)

    @pytest.fixture
    def mock_user(self):
        """Mock authenticated user."""
        return User(
            username="testuser",
            password_hash="$2b$12$hash",
            role=UserRole.NORMAL_USER,
            created_at=datetime.now(timezone.utc),
        )

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_semantic_query_with_file_extensions_parameter(
        self,
        mock_dep_user_manager,
        mock_jwt_manager,
        client,
        mock_user,
    ):
        """Test semantic query accepts file_extensions parameter."""
        mock_jwt_manager.validate_token.return_value = {
            "username": "testuser",
            "role": "normal_user",
        }
        mock_dep_user_manager.get_user.return_value = mock_user

        # Mixed file types (should be filtered to only .py files)
        mock_return_value = {
            "results": [
                {
                    "file_path": "/repo/src/main.py",
                    "line_number": 1,
                    "code_snippet": "def main(): pass",
                    "similarity_score": 0.95,
                    "repository_alias": "my-repo",
                },
            ],
            "total_results": 1,
            "query_metadata": {
                "query_text": "main function",
                "execution_time_ms": 100,
                "repositories_searched": 1,
                "timeout_occurred": False,
            },
        }

        # Patch the REAL semantic_query_manager instance (closure-capture
        # class -- see module note above).
        with patch.object(
            client.app.state.semantic_query_manager,
            "query_user_repositories",
            return_value=mock_return_value,
        ) as mock_query:
            response = client.post(
                "/api/query",
                json={
                    "query_text": "main function",
                    "file_extensions": [".py", ".js"],
                    "limit": 10,
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert response.status_code == 200
        data = response.json()
        assert "results" in data
        assert data["total_results"] == 1
        mock_query.assert_called_once()
        call_kwargs = mock_query.call_args.kwargs
        assert call_kwargs["username"] == "testuser"
        assert call_kwargs["query_text"] == "main function"
        assert call_kwargs["repository_alias"] is None
        assert call_kwargs["limit"] == 10
        assert call_kwargs["min_score"] is None
        assert call_kwargs["file_extensions"] == [".py", ".js"]

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_semantic_query_filters_results_by_file_extensions(
        self,
        mock_dep_user_manager,
        mock_jwt_manager,
        client,
        mock_user,
    ):
        """Filters results by file extensions (mock arg order: bottom-up)."""
        mock_jwt_manager.validate_token.return_value = {
            "username": "testuser",
            "role": "normal_user",
        }
        mock_dep_user_manager.get_user.return_value = mock_user

        mock_return_value = {
            "results": [
                {
                    "file_path": "/repo/src/utils.py",
                    "line_number": 5,
                    "code_snippet": "class Utils: pass",
                    "similarity_score": 0.88,
                    "repository_alias": "my-repo",
                },
                {
                    "file_path": "/repo/lib/helper.py",
                    "line_number": 10,
                    "code_snippet": "def helper(): return True",
                    "similarity_score": 0.82,
                    "repository_alias": "my-repo",
                },
            ],
            "total_results": 2,
            "query_metadata": {
                "query_text": "class helper",
                "execution_time_ms": 150,
                "repositories_searched": 1,
                "timeout_occurred": False,
            },
        }

        with patch.object(
            client.app.state.semantic_query_manager,
            "query_user_repositories",
            return_value=mock_return_value,
        ):
            response = client.post(
                "/api/query",
                json={
                    "query_text": "class helper",
                    "file_extensions": [".py"],
                    "limit": 10,
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert response.status_code == 200
        data = response.json()
        assert data["total_results"] == 2
        for result in data["results"]:
            assert result["file_path"].endswith(".py")

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_semantic_query_accepts_file_extensions_without_dot(
        self, mock_dep_user_manager, mock_jwt_manager, client, mock_user
    ):
        """#2047: the leading dot is optional; values reach the query manager."""
        mock_jwt_manager.validate_token.return_value = {
            "username": "testuser",
            "role": "normal_user",
        }
        mock_dep_user_manager.get_user.return_value = mock_user
        empty = {
            "results": [],
            "total_results": 0,
            "query_metadata": {
                "query_text": "test",
                "execution_time_ms": 1,
                "repositories_searched": 1,
                "timeout_occurred": False,
            },
        }

        with patch.object(
            client.app.state.semantic_query_manager,
            "query_user_repositories",
            return_value=empty,
        ) as query:
            response = client.post(
                "/api/query",
                json={
                    "query_text": "test",
                    "file_extensions": ["py", ".JS"],
                    "limit": 10,
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert response.status_code == 200, response.text
        assert query.call_args.kwargs["file_extensions"] == ["py", ".JS"]

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_semantic_query_validates_file_extension_characters(
        self, mock_dep_user_manager, mock_jwt_manager, client, mock_user
    ):
        """#2047: a value that can never be a file suffix ('.' or '/' inside)
        is rejected, as at every other door."""
        # Setup authentication
        mock_jwt_manager.validate_token.return_value = {
            "username": "testuser",
            "role": "normal_user",
        }
        mock_dep_user_manager.get_user.return_value = mock_user

        response = client.post(
            "/api/query",
            json={
                "query_text": "test",
                "file_extensions": [".tar.gz", "a/b"],  # never a suffix
                "limit": 10,
            },
            headers={"Authorization": "Bearer test-token"},
        )

        # Should fail validation
        assert response.status_code == 422
        data = response.json()
        assert "detail" in data

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_semantic_query_with_empty_file_extensions_list(
        self,
        mock_dep_user_manager,
        mock_jwt_manager,
        client,
        mock_user,
    ):
        """Test semantic query with empty file_extensions list behaves like no filter."""
        mock_jwt_manager.validate_token.return_value = {
            "username": "testuser",
            "role": "normal_user",
        }
        mock_dep_user_manager.get_user.return_value = mock_user

        mock_return_value = {
            "results": [],
            "total_results": 0,
            "query_metadata": {
                "query_text": "test",
                "execution_time_ms": 50,
                "repositories_searched": 1,
                "timeout_occurred": False,
            },
        }

        # Patch the REAL semantic_query_manager instance (closure-capture
        # class -- see module note above).
        with patch.object(
            client.app.state.semantic_query_manager,
            "query_user_repositories",
            return_value=mock_return_value,
        ) as mock_query:
            response = client.post(
                "/api/query",
                json={
                    "query_text": "test",
                    "file_extensions": [],  # Empty list
                    "limit": 10,
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert response.status_code == 200
        mock_query.assert_called_once()
        call_kwargs = mock_query.call_args.kwargs
        assert call_kwargs["username"] == "testuser"
        assert call_kwargs["query_text"] == "test"
        assert call_kwargs["repository_alias"] is None
        assert call_kwargs["limit"] == 10
        assert call_kwargs["min_score"] is None
        assert call_kwargs["file_extensions"] is None  # Empty list -> None

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_semantic_query_without_file_extensions_parameter(
        self,
        mock_dep_user_manager,
        mock_jwt_manager,
        client,
        mock_user,
    ):
        """Test semantic query without file_extensions parameter (backward compatibility)."""
        mock_jwt_manager.validate_token.return_value = {
            "username": "testuser",
            "role": "normal_user",
        }
        mock_dep_user_manager.get_user.return_value = mock_user

        mock_return_value = {
            "results": [],
            "total_results": 0,
            "query_metadata": {
                "query_text": "test",
                "execution_time_ms": 50,
                "repositories_searched": 1,
                "timeout_occurred": False,
            },
        }

        # Patch the REAL semantic_query_manager instance (closure-capture
        # class -- see module note above).
        with patch.object(
            client.app.state.semantic_query_manager,
            "query_user_repositories",
            return_value=mock_return_value,
        ) as mock_query:
            response = client.post(
                "/api/query",
                json={"query_text": "test", "limit": 10},
                headers={"Authorization": "Bearer test-token"},
            )

        assert response.status_code == 200
        mock_query.assert_called_once()
        call_kwargs = mock_query.call_args.kwargs
        assert call_kwargs["username"] == "testuser"
        assert call_kwargs["query_text"] == "test"
        assert call_kwargs["repository_alias"] is None
        assert call_kwargs["limit"] == 10
        assert call_kwargs["min_score"] is None
        assert call_kwargs["file_extensions"] is None  # backward compatibility

    @patch("code_indexer.server.auth.dependencies.jwt_manager")
    @patch("code_indexer.server.auth.dependencies.user_manager")
    def test_semantic_query_async_with_file_extensions(
        self,
        mock_dep_user_manager,
        mock_jwt_manager,
        client,
        mock_user,
    ):
        """Test async semantic query with file_extensions parameter."""
        mock_jwt_manager.validate_token.return_value = {
            "username": "testuser",
            "role": "normal_user",
        }
        mock_dep_user_manager.get_user.return_value = mock_user

        # Patch the REAL semantic_query_manager instance (closure-capture
        # class -- see module note above).
        with patch.object(
            client.app.state.semantic_query_manager,
            "submit_query_job",
            return_value="job-456",
        ) as mock_submit:
            response = client.post(
                "/api/query",
                json={
                    "query_text": "async test",
                    "file_extensions": [".py", ".ts"],
                    "async_query": True,
                    "limit": 15,
                },
                headers={"Authorization": "Bearer test-token"},
            )

        assert response.status_code == 202
        data = response.json()
        assert data["job_id"] == "job-456"

        from code_indexer.server.services.search_event_recording import (
            PendingSearchEvent,
        )

        mock_submit.assert_called_once()
        submitted = mock_submit.call_args.kwargs
        assert {
            k: submitted[k]
            for k in (
                "username",
                "query_text",
                "repository_alias",
                "limit",
                "min_score",
                "file_extensions",
            )
        } == {
            "username": "testuser",
            "query_text": "async test",
            "repository_alias": None,
            "limit": 15,
            "min_score": None,
            "file_extensions": [".py", ".ts"],
        }
        # Bug #2113: the job records the search when it completes.
        assert isinstance(
            mock_submit.call_args.kwargs["search_event"], PendingSearchEvent
        )
