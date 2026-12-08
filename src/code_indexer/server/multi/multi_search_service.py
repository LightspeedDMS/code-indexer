"""
Multi-Repository Search Service.

Orchestrates parallel search execution across multiple repositories with
timeout enforcement, partial failure handling, and ReDoS protection for regex queries.

Implements:
- AC2: Threaded Execution (ThreadPoolExecutor for semantic/FTS/temporal)
- AC3: Subprocess Execution (isolated processes for regex/ReDoS protection)
- AC4: Timeout Enforcement (30s default timeout for all queries)
- AC5: Partial Failure Handling (some repos succeed, others fail)
- AC7: Actionable Error Messages (timeout recommendations)
"""

from code_indexer.server.services.served_index_cache import reads_served_indexes
import contextvars
import logging
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import TimeoutError, as_completed
from pathlib import Path
from typing import Callable, Dict, List, Any, Optional

from .fair_lane_executor import FairLaneExecutor
from .multi_search_config import MultiSearchConfig
from .multi_result_aggregator import MultiResultAggregator
from .models import (
    InternalMultiSearchRequest,
    MultiSearchMetadata,
    MultiSearchRequest,
    MultiSearchResponse,
    UnresolvedRepositoryError,
)
from ..models.api_models import MAX_CANDIDATE_LIMIT
from ..query.filtered_search import (
    SearchBudgetExhausted,
    extension_budget_spent,
    filtered_semantic_search,
)
from code_indexer.server.logging_utils import format_error_log, public_error_message
from code_indexer.server.startup.search_backend_wiring import (
    TEMPORAL_NOT_DELEGATED_MESSAGE,
    active_search_backend,
)
from code_indexer.utils.subprocess_diagnostics import redact_url_credentials

logger = logging.getLogger(__name__)


def _has_requested_extension(
    file_path: str, file_extensions: Optional[List[str]]
) -> bool:
    """#2047 ``file_extensions`` for a delegated result: the backend carries no
    such filter, so the one extension rule is applied to what comes back."""
    from code_indexer.services.extension_filter import (
        normalize_extensions,
        path_matches_extensions,
    )

    extensions = normalize_extensions(file_extensions)
    return extensions is None or path_matches_extensions(file_path, extensions)


def _extension_deadline_of(request: MultiSearchRequest) -> Optional[float]:
    """#2047: the server-computed request deadline. Only search() builds an
    InternalMultiSearchRequest; any other request has no budget."""
    if isinstance(request, InternalMultiSearchRequest):
        return request.extension_deadline
    return None


SEMANTIC_LANE = "semantic"
FTS_LANE = "fts"
REGEX_LANE = "regex"
# ^ why one lane per mode, not one shared pool; fts queued behind semantic => fts p95 5 s instead of 0.5 s; #2226
_LANE_OF_SEARCH_TYPE = {"fts": FTS_LANE, "regex": REGEX_LANE}

# Constants for timeout recommendations
MAX_RECOMMENDED_REPOS = 10
RECOMMENDED_MIN_SCORE = 0.7

# Story #1009: module-level singleton state so the ThreadPoolExecutor is
# reused across MCP handler invocations instead of being torn down each call.
_singleton_instance: Optional["MultiSearchService"] = None
_singleton_lock: threading.Lock = threading.Lock()


def _get_golden_repos_dir() -> str:
    """Get golden_repos_dir from app.state.

    Raises:
        RuntimeError: If golden_repos_dir is not configured in app.state
    """
    from typing import Optional, cast
    from ..app import app as app_module

    golden_repos_dir: Optional[str] = cast(
        Optional[str], getattr(app_module.state, "golden_repos_dir", None)
    )
    if golden_repos_dir:
        return golden_repos_dir

    raise RuntimeError(
        "golden_repos_dir not configured in app.state. "
        "Server must set app.state.golden_repos_dir during startup."
    )


class MultiSearchService:
    """
    Orchestrates parallel search execution across multiple repositories.

    Threading Strategy:
    - Semantic/FTS/Temporal: ThreadPoolExecutor (API-bound, threads efficient)
    - Regex: Subprocess isolation (server protection from ReDoS attacks)

    Timeout: 30s default for all queries (configurable)
    """

    @classmethod
    def get_instance(
        cls,
        config: MultiSearchConfig,
        hnsw_index_cache: Optional[Any] = None,
    ) -> "MultiSearchService":
        """Return the module-level singleton, creating it on first call (Story #1009).

        Thread-safe via double-checked locking. Reuses the internal
        ThreadPoolExecutor across MCP handler invocations.
        """
        global _singleton_instance
        if _singleton_instance is None:
            with _singleton_lock:
                if _singleton_instance is None:
                    _singleton_instance = cls(config, hnsw_index_cache=hnsw_index_cache)
        return _singleton_instance

    @classmethod
    def _reset_singleton(cls) -> None:
        """Reset the module-level singleton. For test isolation only.

        Shuts down the executor before clearing the reference so threads
        are released cleanly before the singleton is dropped.
        """
        global _singleton_instance
        with _singleton_lock:
            if _singleton_instance is not None:
                _singleton_instance.thread_executor.shutdown(wait=False)
            _singleton_instance = None

    def __init__(
        self,
        config: MultiSearchConfig,
        hnsw_index_cache: Optional[Any] = None,
    ):
        """
        Initialize multi-search service.

        Args:
            config: Multi-search configuration
            hnsw_index_cache: Optional HNSW index cache for server-side performance
                              (Story #1170). When set, temporal searches build
                              FilesystemVectorStore with cache injection (mirroring
                              the regular semantic search path). None for CLI mode.
        """
        self.config = config
        self.hnsw_index_cache = hnsw_index_cache
        self.thread_executor = FairLaneExecutor(
            {lane: config.max_workers for lane in (SEMANTIC_LANE, FTS_LANE, REGEX_LANE)}
        )
        self._shutdown = False

        # Repo-shard ownership (cluster sharding). None/solo -> caching stays off
        # for fan-out (Bug #881, unchanged). When sharding is active, an OWNED
        # repo warms this pod's cache (bounded to its shard) instead of
        # load-and-discard.
        self._shard_ownership: Optional[Any] = None

    def set_shard_ownership(self, shard_ownership: Any) -> None:
        """Inject shard ownership so owned-repo fan-out searches warm the cache."""
        self._shard_ownership = shard_ownership

    def _owns_for_cache(self, repo_id: str) -> bool:
        """True only when sharding is active AND this node owns ``repo_id``.

        Returns False in solo mode (no ownership injected), preserving the
        fan-out cache-bypass behavior (Bug #881) by default.
        """
        # getattr default keeps instances built via __new__ (some tests) safe.
        shard_ownership = getattr(self, "_shard_ownership", None)
        return shard_ownership is not None and shard_ownership.owns(repo_id)

    def per_repo_limit(self, request: MultiSearchRequest) -> int:
        """Per-repository retrieval limit for every omni search path.

        Bounded by the request limit, the operator per-repo setting
        (omni_max_results_per_repo, UI range up to 10000) AND the internal
        candidate cap, so a raised setting can never fan out thousands of
        results per repository.
        """
        return min(request.limit, self.config.max_results_per_repo, MAX_CANDIDATE_LIMIT)

    def search(self, request: MultiSearchRequest) -> MultiSearchResponse:
        """
        Execute search across multiple repositories.

        Story #51: Converted from async to sync for FastAPI thread pool execution.
        Internal ThreadPoolExecutor is retained for parallel multi-repo search.

        Args:
            request: Multi-search request with repositories, query, and search type

        Returns:
            MultiSearchResponse with results grouped by repository and metadata
        """
        start_time = time.time()

        # #2047: ONE time budget for the whole request, computed HERE by the
        # server (the public request has no such field, so a client value can
        # never be used) and shared by every repository searched below. The
        # validated request is copied field by field from its own type: a
        # public request carries no internal fields; the server's own
        # InternalMultiSearchRequest (MCP omni) keeps its query vector.
        from ..query.filtered_search import extension_overfetch_deadline

        fields = {name: getattr(request, name) for name in type(request).model_fields}
        fields["extension_deadline"] = extension_overfetch_deadline(
            request.file_extensions
        )
        request = InternalMultiSearchRequest.model_construct(**fields)

        # Route to appropriate search strategy
        if request.search_type == "regex":
            response = self._search_regex_subprocess(request)
        else:
            response = self._search_threaded(request)

        # Calculate execution time
        execution_time_ms = int((time.time() - start_time) * 1000)
        response.metadata.execution_time_ms = execution_time_ms

        return response

    def _search_threaded(self, request: MultiSearchRequest) -> MultiSearchResponse:
        """
        Execute search using ThreadPoolExecutor (semantic, FTS, temporal).

        Story #51: Converted from async to sync for FastAPI thread pool execution.

        Args:
            request: Multi-search request

        Returns:
            MultiSearchResponse with aggregated results
        """
        return self._execute_parallel_search(request, self._search_single_repo_sync)

    def _search_regex_subprocess(
        self, request: MultiSearchRequest
    ) -> MultiSearchResponse:
        """
        Execute regex search in isolated subprocesses (ReDoS protection).

        Story #51: Converted from async to sync for FastAPI thread pool execution.

        Each repository search runs in a separate subprocess to protect the server
        from potentially malicious regex patterns that could cause ReDoS attacks.

        Args:
            request: Multi-search request with regex query

        Returns:
            MultiSearchResponse with aggregated results
        """
        return self._execute_parallel_search(
            request, self._search_single_repo_subprocess
        )

    def _execute_parallel_search(
        self, request: MultiSearchRequest, search_func
    ) -> MultiSearchResponse:
        """
        Execute parallel search across repositories using provided search function.

        Story #51: Converted from async to sync for FastAPI thread pool execution.
        ThreadPoolExecutor is used internally for parallel multi-repo search.

        Extracts common logic for threaded and subprocess searches.

        Args:
            request: Multi-search request
            search_func: Function to execute for each repository

        Returns:
            MultiSearchResponse with aggregated results
        """
        repo_results: Dict[str, List[Dict[str, Any]]] = {}
        errors: Dict[str, str] = {}

        # Submit all search tasks. Story #1293 S1b [A2]: copy the calling
        # thread's context (correlation_id, etc.) per repo so it propagates
        # into the worker thread -- ContextVars do NOT cross a bare
        # ThreadPoolExecutor.submit() boundary (Python 3.9). Mirrors the
        # identical contextvars.copy_context() pattern already used by
        # semantic_query_manager.py's "parallel" strategy dispatch.
        future_to_repo = {}
        owner = object()
        lane = _LANE_OF_SEARCH_TYPE.get(request.search_type, SEMANTIC_LANE)
        for repo_id in request.repositories:
            _ctx = contextvars.copy_context()
            future = self.thread_executor.submit_for(
                lane,
                owner,
                _ctx.run,
                self._start_unless_budget_spent,
                search_func,
                repo_id,
                request,
            )
            future_to_repo[future] = repo_id

        from ..services.search_event_context import note_current_repositories
        from ..services.search_event_outcomes import repository_resolved

        # Story #2117: repositories that resolved and then failed (an alias
        # that never resolved is a rejection and is not counted).
        failed: List[str] = []

        # Collect results as they complete
        for future in as_completed(future_to_repo):
            repo_id = future_to_repo[future]

            try:
                result = future.result(timeout=self.config.query_timeout_seconds)
                if result:
                    repo_results[repo_id] = result
                else:
                    repo_results[repo_id] = []
            except SearchBudgetExhausted as e:
                # #2047: reported per repository, never silently dropped.
                errors[repo_id] = str(e)
                failed.append(repo_id)
                logger.info("multi_search: %s", e)
            except TimeoutError:
                error_msg = self._format_timeout_error(request, [repo_id])
                errors[repo_id] = error_msg
                failed.append(repo_id)
                logger.warning(
                    format_error_log(
                        "REPO-GENERAL-023",
                        f"Search timeout for repo {repo_id} after {self.config.query_timeout_seconds}s",
                    )
                )
            except Exception as e:
                # One client-error rule: only a client error keeps its text;
                # any other failure answers a fixed message and its detail
                # (which can name on-disk paths) goes to the server log only.
                from ..query.search_error_policy import classify_search_error

                errors[repo_id] = (
                    public_error_message("Repository or index not found")
                    if isinstance(e, FileNotFoundError)
                    else classify_search_error(e).message
                )
                if repository_resolved(e):
                    failed.append(repo_id)
                logger.error(
                    format_error_log(
                        "REPO-GENERAL-024", f"Search error for repo {repo_id}: {e}"
                    ),
                    exc_info=True,
                )

        # Bug #2111 / Story #2117: the request's search event rows are one
        # per repository that resolved (searched, or failed after resolving).
        note_current_repositories(searched=list(repo_results), failed=failed)

        # Aggregate results with optional score filtering
        aggregator = MultiResultAggregator(
            limit=request.limit, min_score=request.min_score
        )
        aggregated_results = aggregator.aggregate(repo_results)

        # Calculate metadata
        total_results = sum(len(results) for results in aggregated_results.values())
        total_repos_searched = len(repo_results)

        metadata = MultiSearchMetadata(
            total_results=total_results,
            total_repos_searched=total_repos_searched,
            execution_time_ms=0,  # Will be set by caller
        )

        return MultiSearchResponse(
            results=aggregated_results,
            metadata=metadata,
            errors=errors if errors else None,
        )

    def _start_unless_budget_spent(
        self,
        search_func: Callable[[str, MultiSearchRequest], List[Dict[str, Any]]],
        repo_id: str,
        request: MultiSearchRequest,
    ) -> List[Dict[str, Any]]:
        """#2047: run one queued repository's search unless the request's
        shared time budget ran out before this task started (the pool runs
        at most max_workers searches at once, so later repositories start
        late). A search already running is never interrupted."""
        if extension_budget_spent(_extension_deadline_of(request)):
            raise SearchBudgetExhausted(
                "Not searched: the request's search time budget ran out "
                f"before repository {repo_id} could start"
            )
        from ..services.search_event_context import searching_repository

        # Bug #2111: this worker runs in its own copied context; the cache
        # lookups its search makes are kept for repo_id's row.
        with searching_repository(repo_id):
            return search_func(repo_id, request)

    def _search_single_repo_sync(
        self, repo_id: str, request: MultiSearchRequest
    ) -> List[Dict[str, Any]]:
        """
        Search a single repository synchronously (runs in thread pool).

        Routes to appropriate search implementation based on search_type.
        Note: Regex searches use subprocess execution (handled separately).

        Args:
            repo_id: Repository identifier
            request: Multi-search request

        Returns:
            List of search results for this repository

        Raises:
            SearchRequestError: If search type is not supported
            Exception: If search fails
        """
        search_type = request.search_type

        # Search delegation seam: under search_backend='delegated' no index is
        # read here. Semantic and FTS go to the backend; temporal is refused
        # (the backend carries no temporal parameters).
        search_backend = active_search_backend()
        if search_backend is not None:
            return self._search_delegated_sync(search_backend, repo_id, request)

        if search_type == "semantic":
            return self._search_semantic_sync(repo_id, request)
        elif search_type == "fts":
            return self._search_fts_sync(repo_id, request)
        elif search_type == "temporal":
            return self._search_temporal_sync(repo_id, request)
        else:
            from ..query.semantic_query_manager import SearchRequestError

            raise SearchRequestError(f"Unsupported search type: {search_type}")

    def _search_delegated_sync(
        self, search_backend: Any, repo_id: str, request: MultiSearchRequest
    ) -> List[Dict[str, Any]]:
        """Run one repository's semantic/FTS search on the delegated backend.

        Raises:
            SearchRequestError: a temporal search (no delegated route) or an
                unsupported search type -- the caller's own request, so its
                text reaches the client (search_error_policy).
        """
        from ..query.semantic_query_manager import SearchRequestError

        if request.search_type == "temporal":
            logger.error(TEMPORAL_NOT_DELEGATED_MESSAGE)
            raise SearchRequestError(TEMPORAL_NOT_DELEGATED_MESSAGE)
        if request.search_type not in ("semantic", "fts"):
            raise SearchRequestError(f"Unsupported search type: {request.search_type}")
        raw_results = search_backend.search(
            repository_alias=repo_id,
            query_text=request.query,
            search_mode=request.search_type,
            limit=self.per_repo_limit(request),
            min_score=request.min_score,
            language=request.language,
            exclude_language=request.exclude_language,
            path_filter=request.path_filter,
            exclude_path=request.exclude_path,
            accuracy=request.accuracy or "balanced",
        )
        return [
            {
                "file_path": r.get("file_path", ""),
                "line_start": r.get("line_number", 0),
                "line_end": r.get("line_number", 0),
                "score": r.get("similarity_score", 0.0),
                "content": r.get("code_snippet", ""),
                "language": r.get("language", ""),
            }
            for r in raw_results
            if _has_requested_extension(r.get("file_path", ""), request.file_extensions)
        ]

    @reads_served_indexes
    def _search_semantic_sync(
        self, repo_id: str, request: MultiSearchRequest
    ) -> List[Dict[str, Any]]:
        """
        Execute semantic search for a single repository.

        Args:
            repo_id: Repository identifier
            request: Multi-search request

        Returns:
            List of semantic search results

        Raises:
            Exception: If semantic search fails
        """
        # Import here to avoid circular dependency
        from ..services.search_service import SemanticSearchService

        # Create search service
        search_service = SemanticSearchService()

        # Execute search using path resolved via GlobalRegistry (Story #43)
        # Use self._get_repository_path() for consistent path resolution
        try:
            repo_path = self._get_repository_path(repo_id)
            # Bug #881 Phase 3: pass hnsw_cache=None to prevent fan-out searches
            # from populating the global HNSW index cache and causing unbounded
            # memory growth when many repositories are searched concurrently.
            # Story #1148 PART 1: pass precomputed_query_vector so the omni
            # fan-out reuses ONE embedding computed before fan-out, avoiding
            # K separate coalesced_query_embedding calls (K cache key-resolutions).
            # Defect #1148 fix (mixed-config isolation): only reuse the precomputed
            # vector when this repo's embedding service has the SAME provider-config
            # digest as the one used to produce the vector.  A different digest
            # (different provider, model, endpoint, or key) means different vector
            # space / dimension — using the wrong vector would produce incorrect
            # search results ("Query is everything").  Repos with a different digest
            # receive None and embed via their own chokepoint with the correct config.
            effective_precomputed: Optional[List[float]] = None
            # Query vectors are computed by the server: only the server-built
            # InternalMultiSearchRequest carries one.
            server_vector: Optional[List[float]] = None
            server_digest: Optional[str] = None
            if isinstance(request, InternalMultiSearchRequest):
                server_vector = request.precomputed_query_vector
                server_digest = request.precomputed_query_vector_digest
            if server_vector is not None and server_digest:
                try:
                    from code_indexer.server.services.search_service import (
                        EmbeddingProviderFactory,
                        _load_repo_config,
                        _get_http_client_factory,
                    )
                    from code_indexer.server.services.coalescer_registry import (
                        _digest_for_provider,
                        is_fallback_digest,
                    )

                    repo_config = _load_repo_config(repo_path)
                    repo_embedding_service = EmbeddingProviderFactory.create(
                        config=repo_config,
                        http_client_factory=_get_http_client_factory(),
                    )
                    repo_digest = _digest_for_provider(repo_embedding_service)
                    precomp_digest = server_digest
                    allow_reuse = (
                        not is_fallback_digest(precomp_digest)
                        and not is_fallback_digest(repo_digest)
                        and repo_digest == precomp_digest
                    )
                    if allow_reuse:
                        effective_precomputed = server_vector
                    else:
                        logger.debug(
                            "multi_search: repo %s digest %s differs/sentinel — "
                            "embedding via own provider (precomp digest %s)",
                            repo_id,
                            repo_digest[:12] if repo_digest else "",
                            precomp_digest[:12] if precomp_digest else "",
                        )
                except Exception as _dex:  # noqa: BLE001
                    # Digest comparison failed (config missing, factory unavailable,
                    # etc.) — do NOT reuse the precomputed vector; let the repo embed
                    # independently.  Logged at DEBUG; never breaks query path.
                    logger.debug(
                        "multi_search: digest comparison failed for repo %s (%s); "
                        "embedding via own provider",
                        repo_id,
                        _dex,
                    )

            # #2047: the one shared semantic search (filters; file_extensions
            # pushed into ONE store query, so one index load per repository).
            # The per-repo limit may include access-filter over-fetch above
            # the public 100 cap; it is bounded by the operator per-repo
            # setting AND the candidate cap.
            search_items = filtered_semantic_search(
                search_service.search_repository_path,
                query=request.query,
                limit=self.per_repo_limit(request),
                language=request.language,
                path_filter=request.path_filter,
                exclude_language=request.exclude_language,
                exclude_path=request.exclude_path,
                accuracy=request.accuracy,
                no_embedding_cache_shortcut=request.no_embedding_cache_shortcut,
                file_extensions=request.file_extensions,
                precomputed_query_vector=effective_precomputed,
                repo_path=repo_path,
                # Bug #881: fan-out bypasses the cache by default; under cluster
                # sharding an OWNED repo warms this pod's (shard-bounded) cache.
                hnsw_cache=(
                    self.hnsw_index_cache if self._owns_for_cache(repo_id) else None
                ),
            )

            # Convert response to dict format
            results = []
            for item in search_items:
                result_dict = {
                    "file_path": item.file_path,
                    "line_start": item.line_start,
                    "line_end": item.line_end,
                    "score": item.score,
                    "content": item.content,
                    "language": item.language,
                }
                results.append(result_dict)

            return results

        except Exception as e:
            logger.error(
                format_error_log(
                    "REPO-GENERAL-025",
                    f"Failed semantic search for repository {repo_id}: {e}",
                )
            )
            raise

    @reads_served_indexes
    def _search_fts_sync(
        self, repo_id: str, request: MultiSearchRequest
    ) -> List[Dict[str, Any]]:
        """
        Execute FTS search for a single repository.

        Args:
            repo_id: Repository identifier
            request: Multi-search request

        Returns:
            List of FTS search results

        Raises:
            Exception: If FTS search fails
        """
        from .fts_rows import fts_search_rows, open_fts_index

        try:
            # The filters come from the one shared builder (#2047:
            # file_extensions push-down under the request deadline).
            return fts_search_rows(
                open_fts_index(Path(self._get_repository_path(repo_id))),
                request,
                request.query,
                self.per_repo_limit(request),
                _extension_deadline_of(request),
            )

        except Exception as e:
            logger.error(
                format_error_log(
                    "REPO-GENERAL-026",
                    f"Failed FTS search for repository {repo_id}: {e}",
                )
            )
            raise

    @reads_served_indexes
    def _search_temporal_sync(
        self, repo_id: str, request: MultiSearchRequest
    ) -> List[Dict[str, Any]]:
        """
        Execute temporal search for a single repository.

        Args:
            repo_id: Repository identifier
            request: Multi-search request

        Returns:
            List of temporal search results

        Raises:
            Exception: If temporal search fails
        """
        from pathlib import Path as PathLib
        from ...config import ConfigManager
        from ...storage.filesystem_vector_store import FilesystemVectorStore
        from ...services.temporal.temporal_fusion_dispatch import (
            execute_temporal_query_with_fusion,
        )

        try:
            # Get repository path
            repo_path = PathLib(self._get_repository_path(repo_id))

            # Load repository configuration.
            # Bug #1690: load_verified_config() verifies the resolved
            # config genuinely describes repo_path itself, rather than
            # blind-trusting create_with_backtrack()'s silent
            # ancestor-backtrack / bare-Config() defaulting -- which would
            # otherwise feed the temporal fusion dispatch below the WRONG
            # embedder/config settings for this repo.
            config = ConfigManager.load_verified_config(repo_path)

            # This method only ever runs in server context, so the
            # embedding-provider endpoint and daemon-mode fields are reset
            # to server-managed values before the temporal fusion dispatch
            # below constructs the per-commit embedder from them.
            from ..utils.server_managed_provider_settings import (
                enforce_server_managed_provider_settings,
            )

            enforce_server_managed_provider_settings(config)

            # Initialize vector store for temporal search.
            # Story #1170: mirror filesystem_backend.py get_vector_store_client()
            # pattern so the temporal path benefits from the same HNSW/ID cache
            # injection that the regular semantic search path already uses.
            # Bug #1529: server-context temporal data lives at ONE fixed
            # root outside the repo's own tree, derived from the golden
            # alias. repo_id here is ALWAYS a global-repo alias (path
            # resolution is exclusively via backend_registry.global_repos
            # -- see _get_repository_path), and server_temporal_index_root
            # normalizes the query-facing '-global' suffix, so this lands
            # on exactly the directory the write path targets. Rooting the
            # STORE here (not just the dispatch index_path) is required:
            # the store is what actually performs the search.
            from ...services.temporal.temporal_server_paths import (
                resolve_golden_repo_coordinates,
            )

            # Prefer deriving golden_repos_dir STRUCTURALLY from the repo path
            # already resolved above -- it handles both on-disk golden-repo
            # layouts (flat and .versioned/<alias>/v_*), and avoids taking a
            # second hard dependency on app.state for a value the path itself
            # already encodes. Falls back to app.state only when the path is
            # not structurally recognizable.
            _coordinates = resolve_golden_repo_coordinates(repo_path)
            _golden_repos_dir = (
                _coordinates[0]
                if _coordinates is not None
                else PathLib(_get_golden_repos_dir())
            )
            # Delegated IndexStore: this pod holds the recorded temporal version.
            from ..services.temporal_index_store import served_temporal_index_root

            index_dir = served_temporal_index_root(_golden_repos_dir, repo_id)
            id_index_cache = None
            if self.hnsw_index_cache is not None:
                from ...server.cache.id_index_cache import get_global_id_index_cache

                id_index_cache = get_global_id_index_cache()
            from ..services.memory_governor import get_memory_governor

            vector_store_client = FilesystemVectorStore(
                base_path=index_dir,
                project_root=repo_path,
                hnsw_index_cache=self.hnsw_index_cache,
                id_index_cache=id_index_cache,
                memory_governor=get_memory_governor(),
            )

            # Execute temporal query via fusion dispatch (Story #640).
            # NOTE: the shared thread pool (self.thread_executor) is intentionally NOT
            # forwarded as parallel_executor here.  Outer per-repo tasks already run on
            # that bounded pool.  If inner search tasks were also submitted to it, all
            # pool slots would be occupied by outer tasks waiting for inner tasks that
            # can never start => permanent deadlock with >= max_workers repos in flight.
            temporal_results = execute_temporal_query_with_fusion(
                config=config,
                index_path=index_dir,
                vector_store=vector_store_client,
                query_text=request.query,
                limit=self.per_repo_limit(request),
                language=request.language,
                file_path_filter=request.path_filter,
                # Story #1108 (S4): forward per-request cache bypass flag
                no_embedding_cache_shortcut=request.no_embedding_cache_shortcut,
                # Story #1291 AC7/AC8: forward explicit embedder override
                temporal_embedder=request.temporal_embedder,
            )

            # If no temporal index found, raise to match original behavior
            if temporal_results.warning and not temporal_results.results:
                raise FileNotFoundError(
                    f"Temporal index not found for repository {repo_id}"
                )

            # Convert temporal results to standardized format
            results = []
            for temporal_result in temporal_results.results:
                result_dict = {
                    "file_path": temporal_result.file_path,
                    "line_start": 0,
                    "line_end": 0,
                    "score": temporal_result.score,
                    "content": temporal_result.content,
                    "language": "",
                    "commit_hash": temporal_result.metadata.get("commit_hash", ""),
                    "commit_date": temporal_result.temporal_context.get(
                        "commit_date", ""
                    ),
                    "author": temporal_result.temporal_context.get("author_name", ""),
                }
                results.append(result_dict)

            return results

        except Exception as e:
            logger.error(
                format_error_log(
                    "REPO-GENERAL-027",
                    f"Failed temporal search for repository {repo_id}: {e}",
                )
            )
            raise

    @reads_served_indexes
    def _search_single_repo_subprocess(
        self, repo_id: str, request: MultiSearchRequest
    ) -> List[Dict[str, Any]]:
        """
        Search a single repository in isolated subprocess (ReDoS protection).

        Args:
            repo_id: Repository identifier
            request: Multi-search request

        Returns:
            List of search results for this repository

        Raises:
            Exception: If search fails or subprocess times out
        """
        # Create temporary file for subprocess output
        with tempfile.NamedTemporaryFile(
            mode="w+", suffix=".json", delete=False
        ) as tmp_file:
            output_file = tmp_file.name

        try:
            # Build subprocess command for regex search
            # Uses cidx CLI for isolated execution
            cmd = [
                sys.executable,
                "-m",
                "code_indexer.cli",
                "query",
                request.query,
                "--quiet",
                "--limit",
                str(self.per_repo_limit(request)),
                "--fts",
                "--regex",
            ]

            # Add optional filters
            if request.language:
                cmd.extend(["--language", request.language])
            if request.path_filter:
                cmd.extend(["--path-filter", request.path_filter])

            # Get repository path for working directory
            repo_path = self._get_repository_path(repo_id)

            # Execute in subprocess with timeout
            process = subprocess.run(
                cmd,
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=self.config.query_timeout_seconds,
            )

            if process.returncode != 0:
                raise RuntimeError(
                    f"Subprocess failed with exit code {process.returncode}: {redact_url_credentials(process.stderr)}"
                )

            # Parse results from subprocess stdout
            # Quiet mode format: "N. path:line:column"
            results = []
            if process.stdout:
                for line in process.stdout.strip().split("\n"):
                    if not line.strip():
                        continue

                    # Parse format: "1. src/file.py:123:45"
                    try:
                        # Split on first space to separate number from path
                        parts = line.split(". ", 1)
                        if len(parts) < 2:
                            continue

                        # Parse path:line:column
                        location = parts[1]
                        location_parts = location.rsplit(":", 2)

                        if len(location_parts) >= 2:
                            file_path = location_parts[0]
                            line_num = int(location_parts[1])

                            result_dict = {
                                "file_path": file_path,
                                "line_start": line_num,
                                "line_end": line_num,
                                "score": 1.0,  # Regex matches are binary (match/no-match)
                                "content": "",  # Content not available in quiet mode
                                "language": "",
                            }
                            results.append(result_dict)

                    except (ValueError, IndexError) as e:
                        logger.warning(
                            format_error_log(
                                "REPO-GENERAL-028",
                                f"Failed to parse subprocess output line: {line} - {e}",
                            )
                        )
                        continue

            return results

        except subprocess.TimeoutExpired:
            raise TimeoutError(
                f"Subprocess timeout after {self.config.query_timeout_seconds}s"
            )
        except Exception as e:
            logger.error(
                format_error_log(
                    "REPO-GENERAL-029",
                    f"Subprocess search failed for repo {repo_id}: {e}",
                )
            )
            raise
        finally:
            # Cleanup temporary file
            try:
                Path(output_file).unlink(missing_ok=True)
            except Exception:
                pass

    def _get_repository_path(self, repo_id: str) -> str:
        """
        Get file system path for repository.

        Uses GlobalRegistry with alias_name lookup (e.g., "my-repo-global") and
        AliasManager to get the current target path (registry path becomes stale
        after refresh operations).

        Args:
            repo_id: Repository identifier (global alias name, e.g., "my-repo-global")

        Returns:
            File system path to repository

        Raises:
            FileNotFoundError: If repository not found in global repositories
        """
        from code_indexer.server import app as app_module
        from code_indexer.global_repos.alias_manager import (
            AliasManager,
            resolve_alias_or_index_path,
        )

        # Get golden_repos_dir from server configuration
        golden_repos_dir = _get_golden_repos_dir()

        # Look up global repo in BackendRegistry to verify it exists
        backend_registry = getattr(app_module.app.state, "backend_registry", None)
        if not backend_registry:
            raise RuntimeError("backend_registry not initialized on app.state")
        repo_entry = backend_registry.global_repos.get_repo(repo_id)

        # Story #2117: an alias that does not resolve is a rejection, not a
        # failed search (UnresolvedRepositoryError is a FileNotFoundError).
        if not repo_entry:
            raise UnresolvedRepositoryError(
                f"Repository '{repo_id}' not found in global repositories"
            )

        # Use AliasManager to get current target path (registry path becomes stale
        # after refresh operations). Bug #1315: fall back to the registry's own
        # index_path when the alias pointer file is missing/unreadable.
        alias_manager = AliasManager(str(Path(golden_repos_dir) / "aliases"))
        target_path = resolve_alias_or_index_path(
            alias_manager, alias_name=repo_id, repo_entry=repo_entry
        )

        if not target_path:
            raise UnresolvedRepositoryError(
                f"Alias for global repository '{repo_id}' not found"
            )

        # Verify the path exists
        if not Path(target_path).exists():
            raise UnresolvedRepositoryError(
                f"Repository path for '{repo_id}' does not exist: {target_path}"
            )

        # Type assertion: target_path is verified non-None above
        assert isinstance(target_path, str)
        return target_path

    def _format_timeout_error(
        self, request: MultiSearchRequest, timed_out_repos: List[str]
    ) -> str:
        """
        Format actionable timeout error message with recommendations (AC7).

        Args:
            request: Original multi-search request
            timed_out_repos: List of repository IDs that timed out

        Returns:
            Actionable error message with recommendations
        """
        recommendations = []

        # Recommend reducing repositories if many were queried
        if len(request.repositories) > MAX_RECOMMENDED_REPOS:
            recommendations.append(
                f"Reduce repositories from {len(request.repositories)} to {MAX_RECOMMENDED_REPOS} or fewer"
            )

        # Recommend adding filters if not present
        if not request.min_score:
            recommendations.append(
                f"Add --min-score {RECOMMENDED_MIN_SCORE} to filter low-relevance results"
            )

        if not request.path_filter:
            recommendations.append('Add --path-filter "*/src/*" to narrow scope')

        # Build error message
        error_msg = (
            f"Query timeout after {self.config.query_timeout_seconds} seconds. "
            f"Recommendations: {'; '.join(recommendations)}. "
            f"Timed out repositories: {', '.join(timed_out_repos)}"
        )

        return error_msg

    def shutdown(self):
        """Shutdown the executor and clean up resources."""
        self._shutdown = True
        self.thread_executor.shutdown(wait=True)
        logger.info("MultiSearchService shutdown complete")
