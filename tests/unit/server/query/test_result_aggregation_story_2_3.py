"""Unit tests for Story 2.3 - Result Aggregation.

Verifies that composite query results properly include source_repo metadata
and maintain repository_alias for composite repo.
"""

from code_indexer.server.query.semantic_query_manager import QueryResult


class TestStory23ResultAggregation:
    """Tests for Story 2.3 acceptance criteria."""

    def test_query_result_has_source_repo_field(self):
        """AC1: Results include source_repo identifier for each match."""
        # Create a QueryResult
        result = QueryResult(
            file_path="repo1/auth.py",
            line_number=10,
            code_snippet="def authenticate():",
            similarity_score=0.95,
            repository_alias="my-composite-project",
            source_repo="repo1",  # This field should exist
        )

        # Verify source_repo field exists and is accessible
        assert hasattr(result, "source_repo")
        assert result.source_repo == "repo1"

    def test_query_result_source_repo_in_to_dict(self):
        """Verify source_repo is included in to_dict() output."""
        result = QueryResult(
            file_path="repo2/user.py",
            line_number=5,
            code_snippet="class User:",
            similarity_score=0.88,
            repository_alias="my-composite-project",
            source_repo="repo2",
        )

        result_dict = result.to_dict()

        # source_repo should be in dictionary
        assert "source_repo" in result_dict
        assert result_dict["source_repo"] == "repo2"

    def test_query_result_optional_source_repo_for_single_repos(self):
        """Verify source_repo is optional (None for single repos)."""
        # Single repo result without source_repo
        result = QueryResult(
            file_path="auth.py",
            line_number=10,
            code_snippet="def authenticate():",
            similarity_score=0.95,
            repository_alias="my-single-repo",
            source_repo=None,  # None for single repos
        )

        assert result.source_repo is None

        # to_dict should handle None gracefully
        result_dict = result.to_dict()
        assert "source_repo" in result_dict
        assert result_dict["source_repo"] is None
