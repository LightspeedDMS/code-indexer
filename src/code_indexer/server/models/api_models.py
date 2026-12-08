"""
API models for CIDX Server endpoints.

Provides Pydantic models for new endpoint requests and responses.
Following CLAUDE.md Foundation #1: No mocks - these represent real data structures.
"""

import platform
from typing import Dict, List, Optional, Any
from datetime import datetime
from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer
from enum import Enum


class _OmitFalseContentUnavailable(BaseModel):
    """Result-model base carrying the Bug #1991 ``content_unavailable`` flag.

    The key is serialized only when true, so ordinary results keep exactly
    the JSON shape they had before the flag existed.
    """

    content_unavailable: bool = Field(
        default=False,
        description="Present and true only when the matched chunk's content "
        "could not be read; the snippet/content is then empty (Bug #1991)",
    )

    # Deliberately NO return annotation: an annotated return type replaces
    # the model's typed serialization schema (OpenAPI) with that type.
    @model_serializer(mode="wrap")
    def _omit_false_content_unavailable(self, handler: SerializerFunctionWrapHandler):
        data: Dict[str, Any] = handler(self)
        if not data.get("content_unavailable"):
            data.pop("content_unavailable", None)
        return data


class QueryResultItem(_OmitFalseContentUnavailable):
    """Individual query result item."""

    file_path: str
    line_number: int
    code_snippet: str
    similarity_score: float
    repository_alias: str

    # Universal timestamp fields for staleness detection
    file_last_modified: Optional[float] = Field(
        None,
        description="Unix timestamp when file was last modified (None if stat failed)",
    )
    indexed_timestamp: Optional[float] = Field(
        None, description="Unix timestamp when file was indexed"
    )


class HealthStatus(str, Enum):
    """System health status levels."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class ServiceHealthInfo(BaseModel):
    """Health information for individual services."""

    status: HealthStatus
    response_time_ms: int = Field(..., description="Response time in milliseconds")
    error_message: Optional[str] = Field(
        None, description="Error message if service is unhealthy"
    )


class VolumeInfo(BaseModel):
    """Information about a mounted volume."""

    mount_point: str = Field(..., description="Mount point path (e.g., /, /home)")
    device: str = Field(..., description="Device path (e.g., /dev/sda1)")
    fstype: str = Field(..., description="Filesystem type (e.g., ext4, xfs)")
    total_gb: float = Field(..., description="Total capacity in GB")
    used_gb: float = Field(..., description="Used space in GB")
    free_gb: float = Field(..., description="Free space in GB")
    used_percent: float = Field(..., description="Used space as percentage")
    free_percent: float = Field(..., description="Free space as percentage")


class SystemHealthInfo(BaseModel):
    """System resource health information."""

    memory_usage_percent: float = Field(..., description="Memory usage as percentage")
    cpu_usage_percent: float = Field(..., description="CPU usage as percentage")
    active_jobs: int = Field(..., description="Number of active background jobs")
    disk_free_space_gb: float = Field(..., description="Free disk space in GB")
    python_version: str = Field(
        default_factory=platform.python_version,
        description="Python version of the server process (see docs/server/auto-update.md)",
    )
    disk_used_space_gb: float = Field(
        default=0.0, description="Used disk space in GB (Story #712 AC5)"
    )
    disk_free_percent: float = Field(
        default=0.0, description="Free disk space as percentage (Story #712 AC5)"
    )
    disk_used_percent: float = Field(
        default=0.0, description="Used disk space as percentage (Story #712 AC5)"
    )
    disk_read_kb_s: float = Field(
        default=0.0, description="Disk read speed in KB/s (interval-averaged)"
    )
    disk_write_kb_s: float = Field(
        default=0.0, description="Disk write speed in KB/s (interval-averaged)"
    )
    net_rx_kb_s: float = Field(
        default=0.0, description="Network receive speed in KB/s (interval-averaged)"
    )
    net_tx_kb_s: float = Field(
        default=0.0, description="Network transmit speed in KB/s (interval-averaged)"
    )
    process_rss_mb: float = Field(
        default=0.0, description="CIDX server process RSS in MB"
    )
    index_memory_mb: float = Field(
        default=0.0, description="Total index memory footprint in MB (HNSW heap + FTS)"
    )
    swap_used_mb: float = Field(default=0.0, description="Swap space used in MB")
    swap_total_mb: float = Field(default=0.0, description="Total swap space in MB")
    volumes: List["VolumeInfo"] = Field(
        default_factory=list, description="List of mounted non-removable volumes"
    )


class AuditHealthInfo(BaseModel):
    """Per-process audit capture telemetry (informational only)."""

    records_dropped_since_boot: int = Field(
        ...,
        description="Audit records this server process could not write since "
        "it started. Per-process; read it together with node_id. Never "
        "affects the overall health status.",
    )
    node_id: Optional[str] = Field(
        default=None,
        description="Cluster node id stamped on this process's audit rows "
        "(null in solo mode).",
    )


class SearchEventLogHealthInfo(BaseModel):
    """Per-process search event log telemetry (Bug #2114)."""

    events_dropped_since_start: int = Field(
        ...,
        description="Search events this server process dropped because its "
        "recording queue was full, since it started. Dropped searches are "
        "missing from Query Analytics exports. Per-process; read it together "
        "with node_id.",
    )
    seconds_since_last_drop: Optional[float] = Field(
        default=None,
        description="Seconds since this process last dropped a search event "
        "(null when it never has).",
    )
    node_id: str = Field(
        ..., description="node_id stamped on this process's search event rows."
    )


class HealthCheckResponse(BaseModel):
    """Health check endpoint response."""

    status: HealthStatus = Field(..., description="Overall system health status")
    timestamp: datetime = Field(..., description="Health check timestamp")
    services: Dict[str, ServiceHealthInfo] = Field(
        ..., description="Individual service health"
    )
    system: SystemHealthInfo = Field(..., description="System resource information")
    failure_reasons: List[str] = Field(
        default_factory=list,
        description="List of failure reasons when status is DEGRADED or UNHEALTHY "
        "(Story #727 AC5). Limited to 3 entries with '+N more' indicator if more exist.",
    )
    last_golden_repo_reconcile_auto_heal: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Issue #1383: informational-only record of the most recent "
        "confirmed golden-repo registry-reconcile circuit-breaker auto-removal "
        "event (removed_aliases + occurred_at ISO timestamp), or null if none "
        "has ever fired. This is a HISTORICAL, already-resolved event -- it "
        "deliberately does NOT factor into `status`/`failure_reasons` (those "
        "report CURRENT, unresolved conditions). Populated from "
        "HealthCheckService.get_golden_repo_reconcile_auto_heal_event() so an "
        "operator can discover it via this /health field without log-searching.",
    )
    # Any: a dynamic, nested JSON payload (a bounded list of per-repo
    # dicts under 'repos') -- mirrors the identical Dict[str, Any]
    # typing on the sibling field above, for the same reason.
    fleet_migration_dedup_state: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Story #1560 AC13/AC14/AC16: per-golden-repo record of "
        "duplicate point_id groups auto-resolved (deleted) during fleet "
        "migration, or null if none currently active. UNLIKE "
        "last_golden_repo_reconcile_auto_heal, this DOES factor into "
        "`status`/`failure_reasons` (AC15) -- lost search coverage is a "
        "real, current degradation, not a resolved historical event. "
        "Schema: {'affected_total': int, 'repos': [{'golden_alias': str, "
        "'records_deleted': int, 'collection_total': int, 'loss_ratio': "
        "float, 'incomplete': true, 'dropped_at': str|null (ISO-8601 UTC)}"
        ", ...]}. 'repos' is bounded to at most 50 entries (AC16), ordered "
        "by (dropped_at DESC, alias ASC) with NULL dropped_at sorted last "
        "on both backends (AC17/R3); 'affected_total' is the UNBOUNDED "
        "count. Cleared entries (AC8) are excluded. Populated from "
        "HealthCheckService.get_fleet_migration_dedup_state_summary().",
    )
    audit: Optional[AuditHealthInfo] = Field(
        default=None,
        description="Unified audit capture telemetry for this process: the "
        "count of audit records dropped since boot and this node's id. "
        "Informational only -- it never factors into `status` or "
        "`failure_reasons`, so an audit store hiccup can never drain a node.",
    )
    search_events: Optional[SearchEventLogHealthInfo] = Field(
        default=None,
        description="Bug #2114: search events this process dropped on queue "
        "overflow (null when the search event log is not running). A drop in "
        "the last 15 minutes also adds a DEGRADED reason (never unhealthy).",
    )
    # Any: the block is assembled by server/features/registry.py from
    # cidx_sdk HealthReport objects, with every value coerced to JSON.
    features: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Feature add-ons in this process: sdk_version, loaded "
        "(name, version, requires_sdk, source, started, health reports) and "
        "installed_not_enabled. Null when this process did not load features "
        "(no server lifespan). Informational: never changes `status`.",
    )


class RepositoryFilesInfo(BaseModel):
    """Repository file statistics."""

    total: int = Field(..., description="Total number of files in repository")
    indexed: int = Field(..., description="Number of indexed files")
    by_language: Dict[str, int] = Field(
        ..., description="File counts by programming language"
    )


class RepositoryStorageInfo(BaseModel):
    """Repository storage statistics."""

    repository_size_bytes: int = Field(
        ..., description="Total repository size in bytes"
    )
    index_size_bytes: int = Field(..., description="Index size in bytes")
    embedding_count: int = Field(..., description="Number of embeddings stored")


class RepositoryActivityInfo(BaseModel):
    """Repository activity statistics."""

    created_at: datetime = Field(..., description="Repository creation timestamp")
    last_sync_at: Optional[datetime] = Field(
        None, description="Last synchronization timestamp"
    )
    last_accessed_at: Optional[datetime] = Field(
        None, description="Last access timestamp"
    )
    sync_count: int = Field(default=0, description="Number of successful syncs")


class RepositoryHealthInfo(BaseModel):
    """Repository health assessment."""

    score: float = Field(..., description="Health score between 0.0 and 1.0")
    issues: List[str] = Field(
        default_factory=list, description="List of identified health issues"
    )


class RepositoryStatsResponse(BaseModel):
    """Repository statistics endpoint response."""

    repository_id: str = Field(..., description="Repository identifier")
    files: RepositoryFilesInfo = Field(..., description="File statistics")
    storage: RepositoryStorageInfo = Field(..., description="Storage statistics")
    activity: RepositoryActivityInfo = Field(..., description="Activity statistics")
    health: RepositoryHealthInfo = Field(..., description="Health assessment")


class FileInfo(BaseModel):
    """Individual file information."""

    path: str = Field(..., description="Relative file path within repository")
    size_bytes: int = Field(..., description="File size in bytes")
    modified_at: datetime = Field(..., description="Last modification timestamp")
    language: Optional[str] = Field(None, description="Detected programming language")
    is_indexed: bool = Field(..., description="Whether file is currently indexed")


class PaginationInfo(BaseModel):
    """Pagination metadata."""

    page: int = Field(..., description="Current page number (1-based)")
    limit: int = Field(..., description="Items per page")
    total: int = Field(..., description="Total number of items")
    has_next: bool = Field(..., description="Whether more pages are available")


class FileListResponse(BaseModel):
    """File listing endpoint response."""

    files: List[FileInfo] = Field(..., description="List of files")
    pagination: PaginationInfo = Field(..., description="Pagination information")


class SemanticSearchRequest(BaseModel):
    """Semantic search request."""

    query: str = Field(
        ..., min_length=1, max_length=1000, description="Search query text"
    )
    limit: int = Field(
        default=10, ge=1, le=100, description="Maximum number of results"
    )
    include_source: bool = Field(
        default=True, description="Whether to include source code in results"
    )
    # Filter parameters (Story #375): wire through to vector store search
    path_filter: Optional[str] = Field(
        default=None,
        description="Filter by file path pattern (e.g. '*/src/*')",
    )
    language: Optional[str] = Field(
        default=None,
        description="Filter by programming language (e.g. 'python')",
    )
    exclude_language: Optional[str] = Field(
        default=None,
        description="Exclude files of specified language",
    )
    exclude_path: Optional[str] = Field(
        default=None,
        description="Exclude files matching path pattern (e.g. '*/tests/*')",
    )
    accuracy: Optional[str] = Field(
        default=None,
        description="Search accuracy profile ('fast', 'balanced', 'high')",
    )
    no_embedding_cache_shortcut: bool = Field(
        default=False,
        description=(
            "When True, skip the query-embedding cache read for this request "
            "(cache write still occurs so future requests benefit). "
            "Useful for freshness-critical searches where a cached embedding "
            "might not reflect the current query intent. Default: false."
        ),
    )


# Hard cap on candidates a single internal search may retrieve. Rerank and
# access-filter over-fetch raise the retrieval limit above the public
# per-request cap (100) up to this value. Single source of truth; re-exported
# by code_indexer.server.mcp.reranking.
MAX_CANDIDATE_LIMIT = 200


class InternalSemanticSearchRequest(SemanticSearchRequest):
    """Server-internal semantic search request.

    Built by server code (query manager, multi-repo search) from an internal
    retrieval limit that may include rerank/access-filter over-fetch. Never a
    public request body: the public SemanticSearchRequest keeps its le=100
    contract, while this type allows up to MAX_CANDIDATE_LIMIT.
    """

    limit: int = Field(
        default=10,
        ge=1,
        le=MAX_CANDIDATE_LIMIT,
        description="Maximum number of candidates to retrieve (internal)",
    )


class SearchResultItem(_OmitFalseContentUnavailable):
    """Individual search result."""

    score: float = Field(..., description="Relevance score between 0.0 and 1.0")
    file_path: str = Field(..., description="Path to the file containing the result")
    line_start: int = Field(..., description="Starting line number")
    line_end: int = Field(..., description="Ending line number")
    content: str = Field(..., description="Source code content")
    language: Optional[str] = Field(None, description="Programming language")

    # Universal timestamp fields for staleness detection
    file_last_modified: Optional[float] = Field(
        None,
        description="Unix timestamp when file was last modified (None if stat failed)",
    )
    indexed_timestamp: Optional[float] = Field(
        None, description="Unix timestamp when file was indexed"
    )


class SemanticSearchResponse(BaseModel):
    """Semantic search endpoint response."""

    query: str = Field(..., description="Original search query")
    results: List[SearchResultItem] = Field(..., description="Search results")
    total: int = Field(..., description="Total number of results found")


# File listing query parameters model
class FileListQueryParams(BaseModel):
    """Query parameters for file listing endpoint."""

    page: int = Field(default=1, ge=1, description="Page number (1-based)")
    limit: int = Field(default=50, ge=1, le=500, description="Items per page")
    path_pattern: Optional[str] = Field(
        default=None, description="File path pattern filter"
    )
    language: Optional[str] = Field(
        default=None, description="Programming language filter"
    )
    sort_by: Optional[str] = Field(
        default="path", description="Sort field: path, size, modified_at"
    )
    indexed_only: bool = Field(
        default=False,
        description=(
            "the related change fast path: when true, serve the listing from the index's "
            "path_index (indexed source files only) instead of walking the working "
            "tree over NFS. size_bytes/modified_at are not populated in this mode. "
            "Falls back to the full walk when no index is present."
        ),
    )
    direct_children_of: Optional[str] = Field(
        default=None,
        description=(
            "When set, restrict results to files whose parent directory equals "
            "this value exactly (empty string means the repository root). Used "
            "by browse_directory's and list_files' recursive=False mode "
            "(Bug #1886) so a single glob pattern doesn't have to (and, via "
            "gitignore-style matching, cannot) express a single-level depth "
            "boundary on its own. None (the default) applies no depth "
            "restriction, preserving prior behavior for every other caller."
        ),
    )


# Repository Status Models for Repository Management
class ActivatedRepositorySummary(BaseModel):
    """Summary information for activated repositories."""

    total_count: int = Field(..., description="Total activated repositories")
    synced_count: int = Field(..., description="Number of synced repositories")
    needs_sync_count: int = Field(
        ..., description="Number of repositories needing sync"
    )
    conflict_count: int = Field(
        ..., description="Number of repositories with conflicts"
    )
    recent_activations: List[Dict[str, Any]] = Field(
        ..., description="Recently activated repositories"
    )
    revoked_activations: List[Dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "Activations whose source repositories the caller no longer has "
            "access to: user_alias and access_revoked only, so they can be "
            "found and deactivated"
        ),
    )


class AvailableRepositorySummary(BaseModel):
    """Summary information for available repositories."""

    total_count: int = Field(..., description="Total available repositories")
    not_activated_count: int = Field(
        ..., description="Number of repositories not activated"
    )


class RecentActivity(BaseModel):
    """Recent repository activity information."""

    recent_syncs: List[Dict[str, Any]] = Field(
        ..., description="Recent synchronizations"
    )


class RepositoryStatusSummary(BaseModel):
    """Comprehensive repository status summary."""

    activated_repositories: ActivatedRepositorySummary = Field(
        ..., description="Activated repositories summary"
    )
    available_repositories: AvailableRepositorySummary = Field(
        ..., description="Available repositories summary"
    )
    recent_activity: RecentActivity = Field(
        ..., description="Recent activity information"
    )
    recommendations: List[str] = Field(..., description="Actionable recommendations")


class TemporalIndexOptions(BaseModel):
    """Options for temporal git history indexing."""

    max_commits: Optional[int] = Field(
        default=None, description="Limit commits to index (None = all)", ge=1
    )
    since_date: Optional[str] = Field(
        default=None,
        description="Index commits since date (ISO format YYYY-MM-DD)",
        pattern=r"^\d{4}-\d{2}-\d{2}$",
    )
    diff_context: int = Field(
        default=5,
        description="Number of context lines for git diffs (0-50). "
        "0=no context (minimal storage), 3=git default, "
        "5=recommended (balance), 10=best quality",
        ge=0,
        le=50,
    )
    all_branches: bool = Field(
        default=False,
        description="Index commits from all branches (default: current branch only)",
    )
