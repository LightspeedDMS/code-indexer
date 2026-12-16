"""Tests for Story #883 Phase C — zero duplicate embedding API calls."""

from unittest.mock import patch


# ---------------------------------------------------------------------------
# Test 1: search_repository_path THREADS precomputed_query_vector to _perform_semantic_search
# ---------------------------------------------------------------------------


class TestSearchRepositoryPathPrecomputedVector:
    """Verify search_repository_path threads precomputed_query_vector to _perform_semantic_search.

    Scenario 1: the vector must reach _perform_semantic_search, not just be accepted
    at the surface. We spy on _perform_semantic_search to capture call args.
    """

    def test_search_repository_path_threads_precomputed_vector_to_perform_semantic_search(
        self, tmp_path
    ):
        """Scenario 1: search_repository_path must forward precomputed_query_vector.

        Asserts:
        - search_repository_path accepts precomputed_query_vector without TypeError
        - _perform_semantic_search is called with the exact precomputed_query_vector value
        """
        precomputed = [0.1, 0.2, 0.3, 0.4]

        from code_indexer.server.models.api_models import SemanticSearchRequest
        from code_indexer.server.services.search_service import SemanticSearchService

        svc = SemanticSearchService()

        with patch.object(
            svc,
            "_perform_semantic_search",
            return_value=[],
        ) as mock_perform:
            svc.search_repository_path(
                repo_path=str(tmp_path),
                search_request=SemanticSearchRequest(query="auth logic", limit=5),
                precomputed_query_vector=precomputed,
            )

        mock_perform.assert_called_once()
        call_kwargs = mock_perform.call_args.kwargs
        assert call_kwargs.get("precomputed_query_vector") == precomputed, (
            f"_perform_semantic_search must receive precomputed_query_vector={precomputed}, "
            f"got {call_kwargs.get('precomputed_query_vector')}"
        )
