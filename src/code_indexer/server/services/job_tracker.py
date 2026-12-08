"""
JobTracker: Standalone job tracking with hybrid in-memory + SQLite architecture.

Story #310: Epic #261 Story 1A - JobTracker Class, TrackedJob Dataclass, Schema Migration.

Provides:
- TrackedJob: Dataclass representing a tracked operation with full lifecycle state.
- DuplicateJobError: Raised when attempting to register a duplicate active job.
- JobTracker: Hybrid tracker using in-memory dict for O(1) active job lookups
  and SQLite background_jobs table for persistence and historical queries.
- TrackedOperation: Context manager for bounded operations with automatic
  status transitions (pending -> running -> completed/failed).
"""

import json
import logging
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from code_indexer.server.storage.database_manager import DatabaseConnectionManager
from code_indexer.server.storage.shared.job_status_filter import active_repo_job_query

# Story #1586 AC3: cidx.jobs.* OTEL metrics -- no-op when telemetry is
# disabled (JobMetrics.is_active gates every record_* call internally).
# peek_telemetry_manager (not get_telemetry_manager) avoids winning the
# "first call creates a disabled fallback" race from a background thread.
from code_indexer.server.telemetry.manager import peek_telemetry_manager
from code_indexer.server.telemetry.job_metrics import get_job_metrics

logger = logging.getLogger(__name__)

# Fallback error_type bucket used when a fail_job() caller does not pass one
# (backward compatible -- existing callers only ever passed a free-text
# error string, never a typed category).
_UNKNOWN_ERROR_TYPE = "unknown"


# ---------------------------------------------------------------------------
# TrackedJob dataclass
# ---------------------------------------------------------------------------


@dataclass
class TrackedJob:
    """
    Represents a tracked background operation.

    Fields map directly to columns in the background_jobs table.
    Optional fields default to None or 0 for numeric types.
    created_at is set automatically to UTC now when not provided.
    """

    job_id: str
    operation_type: str
    status: str  # "pending", "running", "completed", "failed"
    username: str
    repo_alias: Optional[str] = None
    progress: int = 0
    progress_info: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    error: Optional[str] = None
    result: Optional[Dict[str, Any]] = None
    actor_username: Optional[str] = None


def _job_duration_seconds(job: "TrackedJob", now: datetime) -> float:
    """Compute elapsed seconds for a terminating job (Story #1586 AC3).

    Prefers started_at (set when the job transitioned to "running"); falls
    back to created_at when the job never reached "running" (e.g. failed
    while still pending) so a duration is always available.
    """
    reference = job.started_at or job.created_at
    return max(0.0, (now - reference).total_seconds())


def _record_job_metric(
    job: "TrackedJob",
    duration_seconds: float,
    *,
    error_type: Optional[str] = None,
) -> None:
    """Record a cidx.jobs.completed/failed + cidx.jobs.duration OTEL metric
    for one JobTracker.complete_job()/fail_job() call (Story #1586 AC3).

    error_type is None for the completion path and a (possibly defaulted)
    string for the failure path. No-op when telemetry is disabled OR not
    yet initialized this process; never raises into the job-completion/
    failure path.
    """
    try:
        telemetry_manager = peek_telemetry_manager()
        if telemetry_manager is None:
            return
        job_metrics = get_job_metrics(telemetry_manager)
        if not job_metrics.is_active:
            return
        if error_type is None:
            job_metrics.record_job_completed(
                job_type=job.operation_type,
                duration_seconds=duration_seconds,
            )
        else:
            job_metrics.record_job_failed(
                job_type=job.operation_type,
                error_type=error_type,
                duration_seconds=duration_seconds,
            )
    except Exception as e:
        logger.debug(f"Failed to record job metrics: {e}")


# ---------------------------------------------------------------------------
# Sentinel job_id used by _atomic_insert_or_raise when a unique-violation fires
# but the blocking row has already completed (fell outside the partial-index
# predicate) by the time the follow-up SELECT runs.  Callers (e.g.
# DataRetentionScheduler) see a DuplicateJobError — not a RuntimeError — so they
# skip silently, which is correct: the concurrent worker already ran the job.
CONCURRENT_COMPLETED_SENTINEL = "(concurrent-completed)"

# Bug #1252: bounded retry count for _atomic_insert_or_raise when a
# unique-violation fires but the conflicting row has already vanished
# (completed) by lookup time. 1 initial attempt + up to 2 retries — enough
# for the transient race to clear without risking an unbounded loop
# (Messi Rule #14).
_MAX_ATOMIC_INSERT_ATTEMPTS = 3


# DuplicateJobError exception
# ---------------------------------------------------------------------------


class DuplicateJobError(Exception):
    """
    Raised when attempting to register a job that conflicts with an existing
    active or pending job for the same (operation_type, repo_alias) pair.
    """

    def __init__(
        self,
        operation_type: str,
        repo_alias: Optional[str],
        existing_job_id: str,
    ) -> None:
        self.operation_type = operation_type
        self.repo_alias = repo_alias
        self.existing_job_id = existing_job_id
        super().__init__(
            f"Duplicate job: {operation_type} for {repo_alias} "
            f"(existing: {existing_job_id})"
        )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


class _BackendUniqueViolation(Exception):
    """
    Private marker raised by the backend-insert wrapper when the database
    backend signals a unique-index violation (psycopg IntegrityError /
    UniqueViolation). Narrow type so the atomic-gate logic can catch a
    single specific exception without a broad except Exception net.

    Added by Story #876 Phase B-1. Used by the _atomic_insert_impl /
    _atomic_insert_or_raise helpers on JobTracker (added in follow-up edits).
    """


def is_active_job_unique_violation(exc: BaseException) -> bool:
    """
    True if exc is a unique-violation shape from idx_active_job_per_repo.

    Cross-backend, driver-agnostic detection by exception class name only
    (sqlite3.IntegrityError on SQLite, psycopg.errors.UniqueViolation on
    PostgreSQL) — no driver import required. Matches the classification
    already used on the INSERT path (Bug #1252/#1235) inside
    _atomic_insert_impl, extracted here as the single source of truth
    (Bug #1256, Messi Rule #4 anti-duplication) so the UPDATE path
    (BackgroundJobManager._execute_job's update_status(running) call) can
    classify the identical benign race for logging purposes without
    duplicating the check.
    """
    return type(exc).__name__ in ("IntegrityError", "UniqueViolation")


def _require_non_empty_str(name: str, value: Any) -> None:
    """
    Raise ValueError if value is not a non-empty string.

    Module-level primitive validator shared by atomic job registration
    (Story #876 Phase B-1). Callers invoke it per field rather than via a
    higher-level aggregate helper; the single-primitive approach keeps the
    abstraction boundary minimal and consistent with KISS.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got: {value!r}")


def _dt_to_iso(dt: Optional[datetime]) -> Optional[str]:
    """Convert datetime to ISO-8601 string, or None."""
    if dt is None:
        return None
    return dt.isoformat()


def _serialize_progress_info(value: Optional[Any]) -> Optional[str]:
    """
    Serialize progress_info for SQLite binding.

    SQLite accepts only int, float, str, bytes, and None.  When progress_info
    is a dict (type contract violation or future API change), json.dumps it.
    When it is already a str or None, pass through unchanged.

    Raises:
        TypeError: If the value is a dict containing non-JSON-serializable
            objects (re-raised with a descriptive message), or if the value
            is an unexpected type.  No silent fallback — fail fast
            (Messi Rule #2 anti-fallback).
    """
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, dict):
        try:
            return json.dumps(value)
        except TypeError as exc:
            raise TypeError(
                f"progress_info dict contains non-JSON-serializable value: {exc}"
            ) from exc
    raise TypeError(
        f"progress_info must be None, str, or dict; got {type(value).__name__}"
    )


def _iso_to_dt(s: Optional[str]) -> Optional[datetime]:
    """Parse ISO-8601 string to aware datetime, or None."""
    if not s:
        return None
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _row_to_tracked_job(row) -> TrackedJob:
    """
    Convert a SQLite row (SELECT *) from background_jobs to TrackedJob.

    Column order matches _SELECT_COLUMNS defined below.
    """
    (
        job_id,
        operation_type,
        status,
        created_at_str,
        started_at_str,
        completed_at_str,
        result_json,
        error,
        progress,
        username,
        repo_alias,
        progress_info,
        metadata_json,
        actor_username,
    ) = row
    return TrackedJob(
        job_id=job_id,
        operation_type=operation_type,
        status=status,
        username=username,
        repo_alias=repo_alias,
        progress=progress or 0,
        progress_info=progress_info,
        metadata=json.loads(metadata_json) if metadata_json else None,
        created_at=_iso_to_dt(created_at_str) or datetime.now(timezone.utc),
        started_at=_iso_to_dt(started_at_str),
        completed_at=_iso_to_dt(completed_at_str),
        error=error,
        result=json.loads(result_json) if result_json else None,
        actor_username=actor_username,
    )


def _tracked_job_to_dict(job: TrackedJob) -> Dict[str, Any]:
    """Serialize TrackedJob to a plain dict (datetimes as ISO strings)."""
    return {
        "job_id": job.job_id,
        "operation_type": job.operation_type,
        "status": job.status,
        "username": job.username,
        "repo_alias": job.repo_alias,
        "progress": job.progress,
        "progress_info": job.progress_info,
        "metadata": job.metadata,
        "created_at": _dt_to_iso(job.created_at),
        "started_at": _dt_to_iso(job.started_at),
        "completed_at": _dt_to_iso(job.completed_at),
        "error": job.error,
        "result": job.result,
        "actor_username": job.actor_username,
    }


def _status_priority_sort_key(job_dict: Dict[str, Any]):
    """
    Sort key for get_recent_jobs: running first, then pending/resolving, then completed.

    Story #328: Running jobs must appear above completed jobs regardless of timestamps.
    Within each priority group, most-recently-active timestamp first (descending).
    """
    status = job_dict.get("status", "")
    if status == "running":
        priority = 0
        time_str = job_dict.get("started_at") or job_dict.get("created_at")
    elif status in ("pending", "resolving_prerequisites"):
        priority = 1
        time_str = job_dict.get("created_at")
    else:
        priority = 2
        time_str = job_dict.get("completed_at") or job_dict.get("created_at")

    if time_str:
        dt = datetime.fromisoformat(time_str)
    else:
        dt = datetime.min.replace(tzinfo=timezone.utc)

    return (priority, -dt.timestamp())


# Columns fetched by all SELECT queries — keeps column index mapping single-source.
_SELECT_COLUMNS = (
    "job_id, operation_type, status, created_at, started_at, completed_at, "
    "result, error, progress, username, repo_alias, progress_info, metadata, "
    "actor_username"
)

# Upper bound for backend list_jobs when enumerating candidates for bulk deletion.
_CLEANUP_JOB_FETCH_LIMIT = 10000

# Bug #2123: non-terminal statuses get_recent_jobs reads from the shared store
# (not from this node's memory), so a job running on ANOTHER node is always
# listed, however many newer jobs exist.  Read in the order jobs move through
# them; a later read replaces an earlier entry for the same job_id, so a job
# claimed between two reads is still listed, with its most advanced status.
_ACTIVE_LIST_STATUSES = ("pending", "resolving_prerequisites", "running")

# Bug #2123: rows per query when reading those active jobs from the store.
# Every active row is read: pages continue until a short page.
_ACTIVE_JOBS_PAGE_SIZE = 500

# Bug #2123: pages allowed beyond those the per-status row count (taken just
# before paging) needs, for rows that arrive while paging.  Count // page size
# + this margin is the paging loop's hard ceiling; reaching it logs WARNING.
_ACTIVE_JOBS_PAGE_MARGIN = 2

# Bug #2123: max job ids per batched store-status query when resolving this
# node's in-memory jobs (keeps each IN list below SQLite's parameter limit).
_STORE_STATUS_LOOKUP_CHUNK = 500

# Statuses considered terminal for a background job.  Once a row reaches one
# of these, complete_job/fail_job must never resurrect or overwrite it — the
# first terminal write always wins (Bug #1258).  Mirrors the terminal-status
# set already used by cleanup_old_jobs/_evict_stale_from_memory.
#
# Bug #1348: this MUST match _TERMINAL_JOB_STATUSES in
# storage/sqlite_backends.py and storage/postgres/background_jobs_backend.py
# exactly — those two already guard update_job(guard_terminal_status=True)
# against this same set; a divergent copy here would let the raw-SQLite
# _upsert_job path and the backend path disagree on what counts as terminal
# for the SAME background_jobs table.
#
# Bug #1950: "interrupted" is a terminal status distinct from "failed" for
# a job whose worker process was killed by a server restart/shutdown
# rather than by a genuine failure. It must be treated as terminal here
# too so a stale non-terminal write can never resurrect/overwrite it, same
# guarantee "failed"/"completed"/"cancelled" already get.
_TERMINAL_JOB_STATUSES = (
    "completed",
    "completed_partial",
    "failed",
    "cancelled",
    "interrupted",
)

# The statuses complete_job() may write (same set as DistributedJobClaimer).
_COMPLETION_STATUSES = ("completed", "completed_partial")

# Bug #1950: known error-message markers that identify a job terminated by
# a server restart/shutdown rather than a genuine failure. The system
# already writes one of these distinct messages at the moment a job is
# reclaimed/aborted for this reason (JobTracker's own startup sweep,
# BackgroundJobManager.fail_orphaned_jobs(), and the RuntimeError
# global_repos/refresh_scheduler.py raises when a `cidx index` subprocess
# is killed by SIGTERM during shutdown) -- this is the single source of
# truth for recognizing them, shared with repositories/background_jobs.py.
_RESTART_INTERRUPTION_MARKERS = (
    "orphaned by server restart",
    "job interrupted by server restart",
    "interrupted by server shutdown",
)


def is_restart_interruption_error(error: Optional[str]) -> bool:
    """True if *error* is one of the known restart/shutdown interruption
    messages (Bug #1950) rather than a genuine job failure reason."""
    if not error:
        return False
    lowered = error.lower()
    return any(marker in lowered for marker in _RESTART_INTERRUPTION_MARKERS)


# ---------------------------------------------------------------------------
# JobTracker class
# ---------------------------------------------------------------------------


def _dict_to_tracked_job(d: Dict[str, Any]) -> TrackedJob:
    """
    Convert a backend dict (from BackgroundJobsBackend.get_job / list_jobs)
    to a TrackedJob.  Extra keys (is_admin, cancelled, etc.) are ignored.
    """
    return TrackedJob(
        job_id=d["job_id"],
        operation_type=d["operation_type"],
        status=d["status"],
        username=d["username"],
        repo_alias=d.get("repo_alias"),
        progress=d.get("progress") or 0,
        progress_info=d.get("progress_info"),
        metadata=d.get("metadata"),
        created_at=_iso_to_dt(d.get("created_at")) or datetime.now(timezone.utc),
        started_at=_iso_to_dt(d.get("started_at")),
        completed_at=_iso_to_dt(d.get("completed_at")),
        error=d.get("error"),
        result=d.get("result"),
    )


class JobTracker:
    """
    Hybrid job tracker: in-memory dict for active/pending, SQLite for history.

    Thread safety: All mutations to _active_jobs are protected by _lock.
    SQLite I/O is performed outside the lock to avoid holding it during I/O.

    Uses the EXISTING background_jobs table (no new tables).
    New columns progress_info and metadata are added by the schema migration
    _migrate_background_jobs_job_tracker() in DatabaseSchema.

    Story #521: Accepts an optional storage_backend (BackgroundJobsBackend protocol).
    When provided, all DB persistence is delegated to the backend instead of
    direct DatabaseConnectionManager access.
    """

    def __init__(
        self, db_path: str, storage_backend=None, node_id: Optional[str] = None
    ) -> None:
        """
        Initialise tracker.

        Args:
            db_path: Path to the SQLite database file containing background_jobs.
            storage_backend: Optional BackgroundJobsBackend instance.  When
                provided, all DB operations are delegated to this backend
                instead of direct SQLite access.
            node_id: Story #1400 CRITICAL 3 -- this node's cluster identity.
                Threaded into cleanup_orphaned_jobs_on_startup() (so a
                restart only fails THIS node's orphaned jobs, never another
                node's legitimately-running work) and stamped as
                executing_node on every job registered by this tracker,
                including while still pending.  None in solo/SQLite mode
                (no cluster, node scoping is moot).
        """
        self._backend = storage_backend
        if storage_backend is None:
            self._conn_manager = DatabaseConnectionManager.get_instance(db_path)
        else:
            self._conn_manager = None  # type: ignore[assignment]
        self._active_jobs: Dict[str, TrackedJob] = {}
        self._lock = threading.Lock()
        self._node_id = node_id

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def register_job(
        self,
        job_id: str,
        operation_type: str,
        username: str,
        repo_alias: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> TrackedJob:
        """
        Register a new job with status "pending".

        Adds to in-memory dict immediately and persists to SQLite.

        Args:
            job_id: Unique job identifier (caller-generated UUID).
            operation_type: E.g. "dep_map_analysis", "description_refresh".
            username: User who initiated the job.
            repo_alias: Repository alias (optional, for repo-scoped operations).
            metadata: Arbitrary operation-specific context stored as JSON.

        Returns:
            The newly created TrackedJob.
        """
        job = TrackedJob(
            job_id=job_id,
            operation_type=operation_type,
            status="pending",
            username=username,
            repo_alias=repo_alias,
            metadata=metadata,
        )

        # Persist to SQLite first (outside lock)
        self._insert_job(job)

        # Add to memory
        with self._lock:
            self._active_jobs[job_id] = job

        logger.debug(
            f"JobTracker: registered job {job_id} ({operation_type}, repo={repo_alias})"
        )
        return job

    def register_job_if_no_conflict(
        self,
        job_id: str,
        operation_type: str,
        username: str,
        repo_alias: str,
        metadata: Optional[Dict[str, Any]] = None,
        is_admin: bool = False,
        actor_username: Optional[str] = None,
        stamp_executing_node: bool = True,
    ) -> TrackedJob:
        """
        Atomically register a new pending job unless an active duplicate exists.

        Cluster-atomic replacement for the two-call TOCTOU pattern
        (check_operation_conflict + register_job). The partial unique index
        idx_active_job_per_repo rejects duplicate active jobs at the DB layer,
        so there is no read-then-write race window across cluster nodes.

        repo_alias must be non-empty because the index predicate excludes
        NULL — passing None would silently disable the atomic gate.

        Args:
            is_admin: Whether this is an admin job (persisted to DB on INSERT).
            actor_username: Who actually triggered the job (AC12 audit trail).
                When None, the submitter (username) is the actor.
            stamp_executing_node: Bug #1430 -- default True preserves Story
                #1400 CRITICAL 3 behavior (stamp executing_node=self._node_id
                even while pending, for node-scoped restart cleanup). Callers
                that will NOT dispatch this job to the local pool -- i.e. a
                pod-pull-eligible cluster-mode submission left PENDING for
                cross-node work-stealing -- must pass False so the row is
                born genuinely unclaimed (executing_node NULL). Otherwise
                DistributedJobClaimer.claim_next_job's `executing_node IS
                NULL` predicate can never match the row and it is orphaned
                forever (no node, including the submitter, can claim it).

        Raises:
            ValueError: If any required string field is None, empty, or
                not a string.
            DuplicateJobError: If an active/pending job already exists for
                the same (operation_type, repo_alias) pair. .existing_job_id
                is populated so callers may join the blocking job.
        """
        _require_non_empty_str("job_id", job_id)
        _require_non_empty_str("operation_type", operation_type)
        _require_non_empty_str("username", username)
        _require_non_empty_str("repo_alias", repo_alias)

        job = TrackedJob(
            job_id=job_id,
            operation_type=operation_type,
            status="pending",
            username=username,
            repo_alias=repo_alias,
            metadata=metadata,
        )

        self._atomic_insert_or_raise(
            job,
            is_admin=is_admin,
            actor_username=actor_username,
            stamp_executing_node=stamp_executing_node,
        )

        with self._lock:
            self._active_jobs[job_id] = job

        logger.debug(
            "JobTracker: atomically registered job %s (%s, repo=%s)",
            job_id,
            operation_type,
            repo_alias,
        )
        return job

    def update_status(
        self,
        job_id: str,
        status: Optional[str] = None,
        progress: Optional[int] = None,
        progress_info: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Update in-memory job and persist changes to SQLite.

        If status changes to "running", sets started_at automatically.

        Args:
            job_id: Job to update.
            status: New status value (optional).
            progress: New progress 0-100 (optional).
            progress_info: Human-readable progress description (optional).
            metadata: Replace job metadata (optional).
        """
        now = datetime.now(timezone.utc)

        with self._lock:
            job = self._active_jobs.get(job_id)
            if job is None:
                logger.debug(f"JobTracker.update_status: job {job_id} not in memory")
                return

            if status is not None:
                job.status = status
                if status == "running" and job.started_at is None:
                    job.started_at = now
            if progress is not None:
                job.progress = progress
            if progress_info is not None:
                job.progress_info = progress_info
            if metadata is not None:
                job.metadata = metadata

            # Take a snapshot for SQLite update (outside lock)
            snapshot = TrackedJob(
                job_id=job.job_id,
                operation_type=job.operation_type,
                status=job.status,
                username=job.username,
                repo_alias=job.repo_alias,
                progress=job.progress,
                progress_info=job.progress_info,
                metadata=job.metadata,
                created_at=job.created_at,
                started_at=job.started_at,
                completed_at=job.completed_at,
                error=job.error,
                result=job.result,
            )

        self._upsert_job(snapshot)

    def complete_job(
        self,
        job_id: str,
        result: Optional[Dict[str, Any]] = None,
        status: str = "completed",
    ) -> None:
        """
        Mark job as completed.

        Sets status and completed_at, persists to SQLite,
        then removes from in-memory dict.

        Args:
            job_id: Job to complete.
            result: Optional result dict stored as JSON in SQLite.
            status: The completion variant: "completed", or
                "completed_partial" for work that finished with part of it
                still owed (Bug #679; a partial refresh, Bug #2125).
        """
        if status not in _COMPLETION_STATUSES:
            raise ValueError(f"not a completion status: {status!r}")
        now = datetime.now(timezone.utc)

        with self._lock:
            job = self._active_jobs.pop(job_id, None)

        if job is None:
            self._finalize_absent_job(
                job_id, terminal_status=status, now=now, result=result
            )
            return

        job.status = status
        job.completed_at = now
        job.progress = 100
        if result is not None:
            job.result = result

        # Story #1586 AC3: record cidx.jobs.completed/duration BEFORE the
        # persistence write below.
        _record_job_metric(job, _job_duration_seconds(job, now))

        self._upsert_job(job)
        logger.debug(f"JobTracker: completed job {job_id}")

    def fail_job(
        self, job_id: str, error: str, error_type: Optional[str] = None
    ) -> None:
        """
        Mark job as failed.

        Sets status="failed", completed_at, and error message.
        Persists to SQLite and removes from in-memory dict.

        Args:
            job_id: Job to fail.
            error: Human-readable error description.
            error_type: Optional typed error category (e.g. the failing
                exception's class name) for the cidx.jobs.failed OTEL metric
                (Story #1586 AC3). Defaults to "unknown" when omitted, so
                existing callers that only ever passed a free-text error
                string keep working unchanged (no new required field).
        """
        now = datetime.now(timezone.utc)

        with self._lock:
            job = self._active_jobs.pop(job_id, None)

        if job is None:
            self._finalize_absent_job(
                job_id, terminal_status="failed", now=now, error=error
            )
            return

        job.status = "failed"
        job.completed_at = now
        job.error = error

        # Story #1586 AC3: record cidx.jobs.failed/duration BEFORE the
        # persistence write below.
        _record_job_metric(
            job,
            _job_duration_seconds(job, now),
            error_type=error_type or _UNKNOWN_ERROR_TYPE,
        )

        self._upsert_job(job)
        logger.debug(f"JobTracker: failed job {job_id}: {error}")

    def cancel_job(self, job_id: str) -> None:
        """
        Mark job as cancelled (Bug #1342 symptom 2).

        Sets status="cancelled" and completed_at, persists to SQLite, then
        removes from in-memory dict. Mirrors fail_job's terminal-transition
        contract but for cancellation instead of failure.

        Without this method, BackgroundJobManager writes CANCELLED to the
        shared background_jobs DB row and evicts its OWN in-memory job dict,
        but JobTracker's `_active_jobs[job_id]` entry (last set to "running"
        at job start) is never removed. Since get_recent_jobs() always
        includes `_active_jobs` regardless of the requested time window, the
        cancelled job then shows as permanently "running" in the dashboard
        recent-activity feed until a server restart. Calling cancel_job from
        every cancel-finalization exit path in
        BackgroundJobManager._execute_job closes that gap.

        Args:
            job_id: Job to cancel.
        """
        now = datetime.now(timezone.utc)

        with self._lock:
            job = self._active_jobs.pop(job_id, None)

        if job is None:
            self._finalize_absent_job(job_id, terminal_status="cancelled", now=now)
            return

        job.status = "cancelled"
        job.completed_at = now

        self._upsert_job(job)
        logger.debug(f"JobTracker: cancelled job {job_id}")

    def interrupt_job(self, job_id: str, error: str) -> None:
        """
        Mark job as interrupted by a server restart/shutdown (Bug #1950).

        Sets status="interrupted" (a terminal status DISTINCT from
        "failed"), completed_at, and the restart-interruption error
        message; persists to SQLite/backend and removes from the
        in-memory dict. Mirrors fail_job's terminal-transition contract,
        but for a restart artifact instead of a genuine failure --
        /health's degraded computation counts ONLY status='failed' rows,
        so this keeps a restart artifact from poisoning that count
        forever.

        No OTEL job-failure metric is recorded here, mirroring
        cancel_job's existing behavior: this is not a genuine failure, so
        it must not be attributed as one in job-failure telemetry either.

        Args:
            job_id: Job to mark interrupted.
            error: Human-readable restart-interruption message (e.g.
                "Job interrupted by server restart").
        """
        now = datetime.now(timezone.utc)

        with self._lock:
            job = self._active_jobs.pop(job_id, None)

        if job is None:
            self._finalize_absent_job(
                job_id, terminal_status="interrupted", now=now, error=error
            )
            return

        job.status = "interrupted"
        job.completed_at = now
        job.error = error

        self._upsert_job(job)
        logger.debug(f"JobTracker: interrupted job {job_id}: {error}")

    def _finalize_absent_job(
        self,
        job_id: str,
        terminal_status: str,
        now: datetime,
        result: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
    ) -> None:
        """
        Handle complete_job/fail_job when job_id is absent from _active_jobs.

        Bug #1258: LifecycleBatchRunner.run() is the terminal authority for a
        description-refresh parent job — it calls complete_job/fail_job on the
        SAME job_id that description_refresh_scheduler.on_refresh_complete
        subsequently calls again as a safety net (kept deliberately — it is
        the only finalization path when run() itself never reaches its own
        terminal transition, e.g. an exception before it or a missing-wiring
        early return). By the time the redundant call arrives, the job has
        usually already been popped from _active_jobs, so unconditionally
        logging a WARNING and returning floods the logs with a benign
        "not in memory" message on every successful/failed refresh (240x/36h
        in production).

        Distinguishes two cases by reading the persisted DB row:

        - Row already terminal (completed/failed/cancelled): benign double
          dispatch. The first writer already finalized the row — log DEBUG
          and return WITHOUT writing again (first-terminal-write wins; a
          redundant fail_job must never downgrade an already-completed row,
          and vice versa).
        - Row missing or still non-terminal (e.g. "running"): genuine zombie
          edge — the in-memory object was lost (pop-before-persist DB write
          failure, crash, or a caller reaching complete_job/fail_job without
          ever going through a prior terminal transition). Forces a direct
          terminal DB update so the job is never stuck at a non-terminal
          status forever. Logs at WARNING — unlike the benign case above,
          this path indicates a real gap worth investigating.  When no
          persisted row exists at all, there is nothing to update; logs
          WARNING and returns.
        """
        persisted = self._load_job_from_sqlite(job_id)

        if persisted is not None and persisted.status in _TERMINAL_JOB_STATUSES:
            logger.debug(
                "JobTracker: job %s already terminal (status=%s) — skipping "
                "redundant %s completion (Bug #1258 benign double-dispatch)",
                job_id,
                persisted.status,
                terminal_status,
            )
            return

        if persisted is None:
            logger.warning(
                "JobTracker: job %s not in memory and no persisted row found "
                "— cannot force terminal update",
                job_id,
            )
            return

        logger.warning(
            "JobTracker: job %s not in memory but DB row is non-terminal "
            "(status=%s) — forcing terminal update to %s (Bug #1258 "
            "zombie-prevention fallback)",
            job_id,
            persisted.status,
            terminal_status,
        )
        persisted.status = terminal_status
        persisted.completed_at = now
        if terminal_status in _COMPLETION_STATUSES:
            persisted.progress = 100
            if result is not None:
                persisted.result = result
        else:
            if error is not None:
                persisted.error = error

        self._upsert_job(persisted)

    def get_job(self, job_id: str) -> Optional[TrackedJob]:
        """
        Return job by ID — checks memory first, falls back to SQLite.

        Args:
            job_id: Job identifier.

        Returns:
            TrackedJob or None if not found.
        """
        with self._lock:
            job = self._active_jobs.get(job_id)

        if job is not None:
            return job

        return self._load_job_from_sqlite(job_id)

    def is_cancelled(self, job_id: str) -> bool:
        """
        Return True if the job's 'cancelled' column is set in the DB.

        Reads the persistence layer DIRECTLY, bypassing the in-memory
        _active_jobs dict.  This is intentional: BackgroundJobManager writes
        cancelled=True to SQLite without touching JobTracker's memory, so only
        a direct DB read can observe the cancellation (Bug #853 Codex Issue 1).

        Args:
            job_id: Job identifier.

        Returns:
            True if the DB row has cancelled=1, False if 0 or row not found.
        """
        if self._backend is not None:
            try:
                job_dict = self._backend.get_job(job_id)
                if job_dict is None:
                    return False
                return bool(job_dict.get("cancelled", False))
            except Exception as e:
                logger.warning(
                    "JobTracker.is_cancelled: backend error for %s: %s", job_id, e
                )
                return False

        # Bug #1532 follow-up: route the raw connection through
        # guarded_connection() so close_all() cannot close it mid-read.
        with self._conn_manager.guarded_connection() as conn:
            cursor = conn.execute(
                "SELECT cancelled FROM background_jobs WHERE job_id = ?",
                (job_id,),
            )
            row = cursor.fetchone()
        if row is None:
            return False
        return bool(row[0])

    def get_active_jobs(self) -> List[TrackedJob]:
        """
        Return a snapshot of all active/pending jobs.

        When a backend is configured, queries the DB for running+pending jobs
        so jobs started by other cluster nodes are included.  In-memory entries
        override DB entries for the same job_id (fresher progress data).

        Returns:
            List of TrackedJob instances (copies, not references).
        """
        if self._backend is not None:
            try:
                db_running = self._backend.list_jobs(status="running")
                db_pending = self._backend.list_jobs(status="pending")
                # Build dict keyed by job_id from DB results (converted to TrackedJob)
                merged: Dict[str, TrackedJob] = {}
                for job_dict in db_running + db_pending:
                    merged[job_dict["job_id"]] = _dict_to_tracked_job(job_dict)
                # Override with in-memory TrackedJob objects (fresher progress)
                with self._lock:
                    for job_id, tracked in self._active_jobs.items():
                        if tracked.status in ("running", "pending"):
                            merged[job_id] = tracked
                return list(merged.values())
            except Exception as e:
                logger.warning(
                    "Failed to query backend for active jobs, falling back to in-memory: %s",
                    e,
                )
        with self._lock:
            return list(self._active_jobs.values())

    @staticmethod
    def _build_exclusion_where_clause(exclude_types: List[str]) -> tuple:
        """
        Return (sql_fragment, params_tuple) for NULL-safe operation_type exclusion.

        Uses IS NULL guard so rows with NULL operation_type are never silently
        dropped (SQL NULL NOT IN (...) evaluates to UNKNOWN, not FALSE).

        Raises:
            ValueError: If exclude_types is empty (caller must check truthiness).
        """
        if not exclude_types:
            raise ValueError("exclude_types must be non-empty")
        placeholders = ",".join("?" * len(exclude_types))
        fragment = f"(operation_type IS NULL OR operation_type NOT IN ({placeholders}))"
        return fragment, tuple(exclude_types)

    def _query_sqlite_recent_jobs(
        self,
        seen_ids: set,
        cutoff_iso: Optional[str],
        limit: int,
        exclude_operation_types: Optional[List[str]],
    ) -> List[Dict[str, Any]]:
        """
        Execute the SQLite historical query and return job dicts not in seen_ids.

        Updates seen_ids in-place for each accepted row to prevent intra-query
        duplicates. Caller is responsible for pre-validating limit > 0.
        """
        rows: List[Dict[str, Any]] = []
        for job in self._select_sqlite_job_dicts(
            None, cutoff_iso, limit, exclude_operation_types
        ):
            if job["job_id"] not in seen_ids:
                seen_ids.add(job["job_id"])
                rows.append(job)
        return rows

    def _select_sqlite_job_dicts(
        self,
        status: Optional[str],
        cutoff_iso: Optional[str],
        limit: int,
        exclude_operation_types: Optional[List[str]],
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """Direct-SQLite SELECT (most-recently-created first, from ``offset``)
        with optional exact-status, created_at cutoff and operation_type
        exclusion filters."""
        where_parts: List[str] = []
        params: List[Any] = []

        if status is not None:
            where_parts.append("status = ?")
            params.append(status)

        if cutoff_iso:
            where_parts.append("created_at >= ?")
            params.append(cutoff_iso)

        if exclude_operation_types:
            excl_fragment, excl_params = self._build_exclusion_where_clause(
                exclude_operation_types
            )
            where_parts.append(excl_fragment)
            params.extend(excl_params)

        where_clause = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        sql = (
            f"SELECT {_SELECT_COLUMNS} FROM background_jobs "
            f"{where_clause} ORDER BY created_at DESC LIMIT ? OFFSET ?"
        )
        params.extend([limit, offset])
        # Bug #1532 follow-up: route the raw connection through
        # guarded_connection() so close_all() cannot close it mid-read.
        # Only the actual DB access needs the lock; fetchall() materializes
        # the rows into plain Python data before the lock is released.
        with self._conn_manager.guarded_connection() as conn:
            fetched = conn.execute(sql, params).fetchall()
        return [_tracked_job_to_dict(_row_to_tracked_job(row)) for row in fetched]

    def _count_store_jobs_by_status(self) -> Dict[str, int]:
        """Row count of each _ACTIVE_LIST_STATUSES status in the shared store
        (backend or SQLite) -- an index-backed count of the active statuses
        only, never a GROUP BY over the whole table."""
        statuses = list(_ACTIVE_LIST_STATUSES)
        if self._backend is not None:
            counts: Dict[str, int] = self._backend.count_jobs_by_status(
                statuses=statuses
            )
            return counts
        placeholders = ", ".join("?" * len(statuses))
        with self._conn_manager.guarded_connection() as conn:
            fetched = conn.execute(
                "SELECT status, COUNT(*) FROM background_jobs "
                f"WHERE status IN ({placeholders}) GROUP BY status",
                statuses,
            ).fetchall()
        return {row[0]: int(row[1]) for row in fetched}

    def _fetch_active_page(
        self,
        status: str,
        page_size: int,
        offset: int,
        exclude_operation_types: Optional[List[str]],
    ) -> List[Dict[str, Any]]:
        """One page of ``status`` rows from the shared store."""
        if self._backend is not None:
            page: List[Dict[str, Any]] = self._backend.list_jobs(
                status=status,
                limit=page_size,
                offset=offset,
                exclude_operation_types=exclude_operation_types or None,
            )
            return page
        return self._select_sqlite_job_dicts(
            status, None, page_size, exclude_operation_types, offset=offset
        )

    def _list_active_jobs_from_store(
        self, exclude_operation_types: Optional[List[str]]
    ) -> List[Dict[str, Any]]:
        """Bug #2123: EVERY non-terminal job in the SHARED store, whichever
        node runs it, so the list holds every active job the card counts.

        Pages each status in _ACTIVE_LIST_STATUSES until a short page.  The
        loop is bounded: at most (rows counted just before paging) //
        _ACTIVE_JOBS_PAGE_SIZE + _ACTIVE_JOBS_PAGE_MARGIN pages per status;
        reaching that ceiling without a short page logs WARNING.  A later
        status read replaces an earlier entry for the same job_id, so a job
        that moves on between reads keeps its most advanced status."""
        page_size = _ACTIVE_JOBS_PAGE_SIZE
        counts = self._count_store_jobs_by_status()
        rows_by_id: Dict[str, Dict[str, Any]] = {}
        for status in _ACTIVE_LIST_STATUSES:
            max_pages = int(counts.get(status, 0)) // page_size + (
                _ACTIVE_JOBS_PAGE_MARGIN
            )
            for page_number in range(max_pages):
                page = self._fetch_active_page(
                    status, page_size, page_number * page_size, exclude_operation_types
                )
                for row in page:
                    rows_by_id[row["job_id"]] = row
                if len(page) < page_size:
                    break
            else:
                logger.warning(
                    "JobTracker.get_recent_jobs: '%s' jobs still filled every "
                    "page at the paging ceiling (%d pages of %d); jobs that "
                    "arrived while paging may be missing from this render",
                    status,
                    max_pages,
                    page_size,
                )
        return list(rows_by_id.values())

    def _store_statuses(self, job_ids: List[str]) -> Dict[str, str]:
        """Status of each given job that has a store row, in batched queries
        of at most _STORE_STATUS_LOOKUP_CHUNK ids."""
        statuses: Dict[str, str] = {}
        chunk = _STORE_STATUS_LOOKUP_CHUNK
        for start in range(0, len(job_ids), chunk):
            ids = job_ids[start : start + chunk]
            if self._backend is not None:
                statuses.update(self._backend.get_job_statuses(ids))
                continue
            placeholders = ", ".join("?" * len(ids))
            with self._conn_manager.guarded_connection() as conn:
                fetched = conn.execute(
                    "SELECT job_id, status FROM background_jobs "
                    f"WHERE job_id IN ({placeholders})",
                    ids,
                ).fetchall()
            statuses.update({row[0]: row[1] for row in fetched})
        return statuses

    def _memory_jobs_absent_from_store(
        self, candidates: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Bug #2123: resolve in-memory jobs missing from the store's active
        rows with ONE batched lookup.  A job whose store row exists and is no
        longer active (finished or cancelled elsewhere, e.g. a
        register_job_if_no_conflict copy another node ran) is evicted from
        _active_jobs, so memory converges; only jobs with no store row at all
        (not yet persisted) are returned for listing."""
        statuses = self._store_statuses([j["job_id"] for j in candidates])
        finished = [
            job_id
            for job_id, status in statuses.items()
            if status not in _ACTIVE_LIST_STATUSES
        ]
        if finished:
            with self._lock:
                for job_id in finished:
                    self._active_jobs.pop(job_id, None)
        return [j for j in candidates if j["job_id"] not in statuses]

    def get_recent_jobs(
        self,
        limit: int = 20,
        time_filter: str = "24h",
        exclude_operation_types: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Merge active jobs + recent historical jobs from the store.

        Active jobs are always included regardless of the time filter: EVERY
        running/pending job in the shared store (Bug #2123: a job running on
        another node is not in this node's memory and, once newer jobs exist,
        not in the history window either -- the dashboard card counted it
        while the list hid it).  The store row wins for every job it holds;
        this node's in-memory jobs are added only when the store has no row
        for them (e.g. not yet persisted), so a stale memory copy of a job
        claimed, finished or cancelled elsewhere never overrides the store.
        Historical jobs are filtered by created_at within the time window.

        Args:
            limit: Maximum number of historical records from the store (> 0).
            time_filter: "1h", "24h", "7d", "30d", or "all".
            exclude_operation_types: Optional list of operation_type values to
                omit (e.g. ["xray_search", "xray_explore"]). None returns all.

        Returns:
            List of job dicts (most-recently-created first), deduped by job_id.

        Raises:
            ValueError: If limit is not a positive integer.
        """
        if limit <= 0:
            raise ValueError(f"limit must be a positive integer, got {limit}")

        with self._lock:
            active_snapshot = [
                _tracked_job_to_dict(j) for j in self._active_jobs.values()
            ]

        if exclude_operation_types:
            excl_set = set(exclude_operation_types)
            active_snapshot = [
                j for j in active_snapshot if j.get("operation_type") not in excl_set
            ]

        seen_ids: set = set()
        result: List[Dict[str, Any]] = []
        for job_dict in self._list_active_jobs_from_store(exclude_operation_types):
            if job_dict["job_id"] not in seen_ids:
                seen_ids.add(job_dict["job_id"])
                result.append(job_dict)
        # Memory supplies only jobs the store does not hold, resolved with one
        # batched lookup (finished leftovers are evicted from memory there).
        candidates = [j for j in active_snapshot if j["job_id"] not in seen_ids]
        for job_dict in self._memory_jobs_absent_from_store(candidates):
            seen_ids.add(job_dict["job_id"])
            result.append(job_dict)

        cutoff_iso: Optional[str] = None
        if time_filter != "all":
            delta_map = {"1h": 1, "24h": 24, "7d": 168, "30d": 720}
            hours = delta_map.get(time_filter, 24)
            cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
            cutoff_iso = cutoff.isoformat()

        if self._backend is not None:
            historical = self._backend.list_jobs(
                limit=limit,
                exclude_operation_types=exclude_operation_types or None,
            )
            for job_dict in historical:
                if job_dict["job_id"] in seen_ids:
                    continue
                if cutoff_iso and (job_dict.get("created_at") or "") < cutoff_iso:
                    continue
                seen_ids.add(job_dict["job_id"])
                result.append(job_dict)
            result.sort(key=_status_priority_sort_key)
            return result

        result.extend(
            self._query_sqlite_recent_jobs(
                seen_ids, cutoff_iso, limit, exclude_operation_types
            )
        )
        result.sort(key=_status_priority_sort_key)
        return result

    def query_jobs(
        self,
        operation_type: Optional[str] = None,
        status: Optional[str] = None,
        repo_alias: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """
        Query SQLite with optional filters.

        Args:
            operation_type: Filter by operation type.
            status: Filter by status.
            repo_alias: Filter by repo alias.
            limit: Maximum records to return.

        Returns:
            List of job dicts (most-recently-created first).
        """
        if self._backend is not None:
            rows: List[Dict[str, Any]] = self._backend.list_jobs(
                operation_type=operation_type,
                status=status,
                limit=limit,
            )
            # Apply repo_alias filter client-side (list_jobs has no repo_alias param)
            if repo_alias is not None:
                rows = [r for r in rows if r.get("repo_alias") == repo_alias]
            return rows

        where_parts: List[str] = []
        params: List[Any] = []

        if operation_type is not None:
            where_parts.append("operation_type = ?")
            params.append(operation_type)
        if status is not None:
            where_parts.append("status = ?")
            params.append(status)
        if repo_alias is not None:
            where_parts.append("repo_alias = ?")
            params.append(repo_alias)

        where_clause = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        sql = (
            f"SELECT {_SELECT_COLUMNS} FROM background_jobs "
            f"{where_clause} ORDER BY created_at DESC LIMIT ?"
        )
        params.append(limit)

        # Bug #1532 follow-up: route the raw connection through
        # guarded_connection() so close_all() cannot close it mid-read.
        with self._conn_manager.guarded_connection() as conn:
            fetched = conn.execute(sql, params).fetchall()
        return [_tracked_job_to_dict(_row_to_tracked_job(row)) for row in fetched]

    def has_active_repo_job(
        self,
        aliases: tuple[str, str],
        operations: tuple[str, ...],
        operation_prefix: str,
    ) -> bool:
        if self._backend is not None:
            return bool(
                self._backend.has_active_repo_job(aliases, operations, operation_prefix)
            )
        sql, params = active_repo_job_query("?", aliases, operations, operation_prefix)
        with self._conn_manager.guarded_connection() as conn:
            return conn.execute(sql, params).fetchone() is not None

    def active_job_id(self, operation_type: str, repo_alias: str) -> Optional[str]:
        """The job_id of the active (pending or running) job for
        (*operation_type*, *repo_alias*), or None.

        One direct, cluster-wide lookup -- unlike ``check_operation_conflict``'s
        paginated ``list_jobs`` scan, which can miss the row (Bug #1220). A
        store read failure RAISES: a caller deciding whether it may write must
        never read "could not ask" as "no job".
        """
        return self._find_blocking_active_job_id(operation_type, repo_alias)

    def check_operation_conflict(
        self,
        operation_type: str,
        repo_alias: Optional[str] = None,
    ) -> None:
        """
        Raise DuplicateJobError if an active or pending job exists for the
        same (operation_type, repo_alias) pair.

        Args:
            operation_type: Operation type to check.
            repo_alias: Repository alias (or None for global operations).

        Raises:
            DuplicateJobError: If a conflicting job is found.
        """
        if self._backend is not None:
            try:
                running_jobs = self._backend.list_jobs(
                    status="running", operation_type=operation_type
                )
                pending_jobs = self._backend.list_jobs(
                    status="pending", operation_type=operation_type
                )
                for job_dict in running_jobs + pending_jobs:
                    if job_dict.get("repo_alias") == repo_alias:
                        raise DuplicateJobError(
                            operation_type=operation_type,
                            repo_alias=repo_alias,
                            existing_job_id=job_dict.get("job_id", "unknown"),
                        )
                return
            except DuplicateJobError:
                raise
            except Exception as e:
                logger.warning(
                    "Failed to check operation conflict from backend, falling back to in-memory: %s",
                    e,
                )

        with self._lock:
            for job in self._active_jobs.values():
                if (
                    job.operation_type == operation_type
                    and job.repo_alias == repo_alias
                    and job.status in ("pending", "running")
                ):
                    raise DuplicateJobError(
                        operation_type=operation_type,
                        repo_alias=repo_alias,
                        existing_job_id=job.job_id,
                    )

    def _should_skip_unscoped_orphan_sweep(
        self, backend_type_name: str, is_primary_instance: bool
    ) -> bool:
        """Bug #1549: the SQLite-flavored sweep is unscoped (no time/process
        filter). Skip it when this process isn't confirmed as the sole live
        instance. Postgres is already node_id-scoped -- never skip there."""
        if is_primary_instance or backend_type_name == "BackgroundJobsPostgresBackend":
            return False
        # Finding 2b: under `uvicorn --workers N`, exactly one worker
        # acquires the primary-instance lock and the other N-1 correctly
        # take this branch on EVERY multi-worker startup -- routine, by
        # design, not evidence of a caller bug. Demoted to DEBUG per the
        # established Bug #1535 precedent (demote a happy-path log line
        # rather than allowlisting it); a WARNING here broke the mandatory
        # post-E2E log-audit gate on a normal multi-worker deployment.
        logger.debug(
            "JobTracker.cleanup_orphaned_jobs_on_startup: skipping unscoped "
            "orphan-cleanup sweep -- this process could not confirm it is "
            "the primary server instance (Bug #1549)"
        )
        return True

    def cleanup_orphaned_jobs_on_startup(self, is_primary_instance: bool = True) -> int:
        """
        Mark stale running/pending jobs as interrupted.

        Called once on server startup to handle jobs that were in-flight when
        the server last restarted. See _should_skip_unscoped_orphan_sweep for
        the is_primary_instance semantics (Bug #1549).

        Bug #1950: marked 'interrupted' (not 'failed') -- a restart
        artifact, distinct from a genuine failure.

        Returns:
            Number of orphaned jobs marked as interrupted.
        """
        if self._backend is not None:
            if self._should_skip_unscoped_orphan_sweep(
                type(self._backend).__name__, is_primary_instance
            ):
                return 0
            count: int = int(
                self._backend.cleanup_orphaned_jobs_on_startup(node_id=self._node_id)
            )
            if count:
                logger.info(
                    f"JobTracker.cleanup_orphaned_jobs_on_startup: "
                    f"marked {count} orphaned job(s) as interrupted"
                )
            return count

        if self._should_skip_unscoped_orphan_sweep("", is_primary_instance):
            return 0
        return self._cleanup_legacy_sqlite_orphans()

    def _cleanup_legacy_sqlite_orphans(self) -> int:
        """Direct-SQLite (no injected backend) orphan sweep body.

        Bug #1950: writes status='interrupted' (not 'failed') -- a job
        orphaned by this same process's own restart is a restart artifact,
        never a genuine failure, so it must not count toward /health's
        failed jobs (status='failed' rows completed within the last 24h,
        Bug #1964).
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        orphan_error = "orphaned - server restarted"

        def operation(conn) -> int:
            cursor = conn.execute(
                "SELECT job_id FROM background_jobs WHERE status IN ('running', 'pending')"
            )
            orphaned_ids = [row[0] for row in cursor.fetchall()]
            if orphaned_ids:
                conn.execute(
                    "UPDATE background_jobs SET status = 'interrupted', "
                    "completed_at = ?, error = ? "
                    "WHERE status IN ('running', 'pending')",
                    (now_iso, orphan_error),
                )
            return len(orphaned_ids)

        sqlite_count: int = int(self._conn_manager.execute_atomic(operation))
        if sqlite_count:
            logger.info(
                f"JobTracker.cleanup_orphaned_jobs_on_startup: "
                f"marked {sqlite_count} orphaned job(s) as interrupted"
            )
        return sqlite_count

    def _evict_stale_from_memory(self, operation_type: str, cutoff: datetime) -> None:
        """Remove stale terminal-status jobs from in-memory dict.

        Bug #1950: uses _TERMINAL_JOB_STATUSES (completed/completed_partial/
        failed/cancelled/interrupted) rather than a hardcoded subset -- an
        interrupted or completed_partial job must be evicted exactly like a
        completed/failed/cancelled one, or it leaks in _active_jobs forever.
        """
        with self._lock:
            stale_ids = [
                jid
                for jid, j in self._active_jobs.items()
                if j.operation_type == operation_type
                and j.status in _TERMINAL_JOB_STATUSES
                and j.completed_at is not None
                and j.completed_at < cutoff
            ]
            for jid in stale_ids:
                del self._active_jobs[jid]

    def cleanup_old_jobs(self, operation_type: str, max_age_hours: int = 24) -> int:
        """
        Remove completed jobs of the given operation_type older than max_age_hours.

        Deletes from the persistence store (any terminal status --
        completed/completed_partial/failed/cancelled/interrupted, Bug #1950).
        Also removes matching entries from _active_jobs dict if present.

        Args:
            operation_type: Only jobs of this operation type are considered.
            max_age_hours: Jobs with completed_at older than this are deleted.

        Returns:
            Number of jobs deleted.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        cutoff_iso = cutoff.isoformat()

        if self._backend is not None:
            # Backend cleanup_old_jobs has no operation_type filter, so we
            # enumerate candidates per terminal status and delete individually.
            # Bug #1950: _TERMINAL_JOB_STATUSES includes completed_partial and
            # interrupted -- omitting either here would leave those rows
            # undeleted forever regardless of age.
            count = 0
            for terminal_status in _TERMINAL_JOB_STATUSES:
                candidates = self._backend.list_jobs(
                    operation_type=operation_type,
                    status=terminal_status,
                    limit=_CLEANUP_JOB_FETCH_LIMIT,
                )
                for job_dict in candidates:
                    completed_at_str = job_dict.get("completed_at")
                    if completed_at_str and completed_at_str < cutoff_iso:
                        self._backend.delete_job(job_dict["job_id"])
                        count += 1

            self._evict_stale_from_memory(operation_type, cutoff)
            if count > 0:
                logger.info(
                    f"JobTracker.cleanup_old_jobs: removed {count} old "
                    f"'{operation_type}' job(s) older than {max_age_hours}h"
                )
            return count

        # Bug #1950: build the IN(...) clause from _TERMINAL_JOB_STATUSES so
        # completed_partial/interrupted rows are deleted too, not just the
        # original 3 statuses.
        _placeholders = ", ".join("?" for _ in _TERMINAL_JOB_STATUSES)

        def operation(conn) -> int:
            cursor = conn.execute(
                f"""DELETE FROM background_jobs
                   WHERE operation_type = ?
                   AND status IN ({_placeholders})
                   AND completed_at IS NOT NULL
                   AND completed_at < ?""",
                (operation_type, *_TERMINAL_JOB_STATUSES, cutoff_iso),
            )
            return cursor.rowcount  # type: ignore[no-any-return]

        sqlite_count: int = int(self._conn_manager.execute_atomic(operation))  # type: ignore[arg-type]
        self._evict_stale_from_memory(operation_type, cutoff)

        if sqlite_count > 0:
            logger.info(
                f"JobTracker.cleanup_old_jobs: removed {sqlite_count} old "
                f"'{operation_type}' job(s) older than {max_age_hours}h"
            )
        return sqlite_count

    def get_active_job_count(self) -> int:
        """Return the number of jobs with status 'running' (DB-first for cluster correctness)."""
        if self._backend is not None:
            try:
                counts = self._backend.count_jobs_by_status()
                return counts.get("running", 0)  # type: ignore[no-any-return]
            except Exception as e:
                logger.warning(
                    "Failed to get active job count from backend, falling back to in-memory: %s",
                    e,
                )
        with self._lock:
            return sum(1 for j in self._active_jobs.values() if j.status == "running")

    def get_pending_job_count(self) -> int:
        """Return the number of jobs with status 'pending' (DB-first for cluster correctness)."""
        if self._backend is not None:
            try:
                counts = self._backend.count_jobs_by_status()
                return counts.get("pending", 0)  # type: ignore[no-any-return]
            except Exception as e:
                logger.warning(
                    "Failed to get pending job count from backend, falling back to in-memory: %s",
                    e,
                )
        with self._lock:
            return sum(1 for j in self._active_jobs.values() if j.status == "pending")

    def get_running_jobs_count(self) -> int:
        """Return the count of running jobs.

        Alias for get_active_job_count() using the plural-form name expected by
        MaintenanceState.register_job_tracker() interface (drain-status monitoring).
        """
        return self.get_active_job_count()

    def get_queued_jobs_count(self) -> int:
        """Return the count of pending (queued) jobs.

        Alias for get_pending_job_count() using the plural-form name expected by
        MaintenanceState.register_job_tracker() interface (drain-status monitoring).
        """
        return self.get_pending_job_count()

    # ------------------------------------------------------------------
    # Private SQLite helpers
    # ------------------------------------------------------------------

    def _atomic_insert_or_raise(
        self,
        job: TrackedJob,
        is_admin: bool = False,
        actor_username: Optional[str] = None,
        stamp_executing_node: bool = True,
    ) -> None:
        """
        Insert a job row atomically, translating a unique-index violation on
        idx_active_job_per_repo (Story #876 Phase C) into DuplicateJobError.

        Precondition: job.repo_alias must be non-null (the partial index
        predicate excludes NULL — callers guard via _require_non_empty_str).

        SQLite path catches sqlite3.IntegrityError directly.
        Backend path catches the narrow _BackendUniqueViolation marker that
        _atomic_insert_impl raises in place of psycopg's IntegrityError.

        Bug #1252: if the violation fires but the follow-up lookup finds no
        active blocking row, the conflicting job completed between our INSERT
        and our SELECT — a benign TOCTOU race. The partial index no longer
        has any conflicting active row, so the slot is genuinely free and the
        INSERT should now succeed: retry (bounded by
        _MAX_ATOMIC_INSERT_ATTEMPTS) instead of immediately treating a freed
        slot as a duplicate. A real duplicate (blocking row found) raises
        DuplicateJobError immediately, without retrying. If the
        no-active-row state persists across every bounded attempt (Messi
        Rule #14 — no unbounded loop), falls back to the Bug #1235 behavior
        of DuplicateJobError with CONCURRENT_COMPLETED_SENTINEL rather than
        ever raising a fatal RuntimeError (Messi Rule #2 anti-fallback still
        honored: this is a deliberate, logged, bounded degradation — never a
        silently substituted success).

        Args:
            is_admin: Persisted to the DB row on INSERT (AC12 audit trail).
            actor_username: Persisted to the DB row on INSERT (AC12 audit trail).
            stamp_executing_node: See register_job_if_no_conflict (Bug #1430).
        """
        assert job.repo_alias is not None, (
            "atomic insert requires non-null repo_alias — partial index excludes NULL"
        )
        for attempt in range(1, _MAX_ATOMIC_INSERT_ATTEMPTS + 1):
            try:
                self._atomic_insert_impl(
                    job,
                    is_admin=is_admin,
                    actor_username=actor_username,
                    stamp_executing_node=stamp_executing_node,
                )
                return
            except (sqlite3.IntegrityError, _BackendUniqueViolation):
                pass

            existing_id = self._find_blocking_active_job_id(
                job.operation_type, job.repo_alias
            )
            if existing_id is not None:
                # A real active row is blocking us — genuine duplicate.
                raise DuplicateJobError(
                    operation_type=job.operation_type,
                    repo_alias=job.repo_alias,
                    existing_job_id=existing_id,
                )

            if attempt < _MAX_ATOMIC_INSERT_ATTEMPTS:
                logger.debug(
                    "atomic insert raised unique-violation for (%s, %s) on "
                    "attempt %d/%d but no active row is visible — retrying; "
                    "concurrent worker likely completed the job between "
                    "INSERT and SELECT",
                    job.operation_type,
                    job.repo_alias,
                    attempt,
                    _MAX_ATOMIC_INSERT_ATTEMPTS,
                )

        # Bug #1235: bounded retries exhausted and the no-active-row state
        # persisted on every attempt. Treat as a benign duplicate so the
        # caller (e.g. DataRetentionScheduler, refresh schedulers) skips
        # silently rather than crashing with RuntimeError. We use a sentinel
        # job_id because the actual job_id is no longer visible (it fell
        # outside the partial index predicate when it completed).
        logger.debug(
            "atomic insert raised unique-violation for (%s, %s) repeatedly "
            "with no active row visible after %d attempt(s) — treating as "
            "benign duplicate (concurrent worker completed the job)",
            job.operation_type,
            job.repo_alias,
            _MAX_ATOMIC_INSERT_ATTEMPTS,
        )
        raise DuplicateJobError(
            operation_type=job.operation_type,
            repo_alias=job.repo_alias,
            existing_job_id=CONCURRENT_COMPLETED_SENTINEL,
        )

    def _atomic_insert_impl(
        self,
        job: TrackedJob,
        is_admin: bool = False,
        actor_username: Optional[str] = None,
        stamp_executing_node: bool = True,
    ) -> None:
        """
        Raw INSERT that surfaces partial-unique-index violations.

        Avoids INSERT OR IGNORE / OR REPLACE so sqlite3.IntegrityError is
        raised on duplicates. On the backend path, wraps save_job() in a
        narrow try/except that translates psycopg's IntegrityError /
        UniqueViolation into the _BackendUniqueViolation marker without
        importing psycopg. All other exceptions are re-raised.

        Args:
            is_admin: Persisted to the is_admin column (AC12 audit trail).
            actor_username: Persisted to the actor_username column (AC12).
            stamp_executing_node: See register_job_if_no_conflict (Bug #1430).
        """
        if self._backend is not None:
            try:
                # Use atomic_claim_insert (plain INSERT, no OR IGNORE) so that
                # sqlite3.IntegrityError / psycopg UniqueViolation propagates
                # when idx_active_job_per_repo is violated.  save_job uses
                # INSERT OR IGNORE which silently swallows the violation and
                # makes the try/except below dead code (Bug #1065).
                self._backend.atomic_claim_insert(
                    job_id=job.job_id,
                    operation_type=job.operation_type,
                    status=job.status,
                    created_at=_dt_to_iso(job.created_at) or "",
                    username=job.username,
                    progress=job.progress,
                    started_at=_dt_to_iso(job.started_at),
                    completed_at=_dt_to_iso(job.completed_at),
                    result=job.result,
                    error=job.error,
                    repo_alias=job.repo_alias,
                    progress_info=job.progress_info,
                    metadata=job.metadata,
                    is_admin=is_admin,
                    actor_username=actor_username,
                    # Story #1400 CRITICAL 3: stamp the owning node while
                    # still pending -- closes the gap a running-only stamp
                    # would leave (a crash before this job ever reaches
                    # "running" would otherwise be invisible to node-scoped
                    # cleanup). Bug #1430: a pod-pull-eligible submission
                    # (stamp_executing_node=False) must NOT be stamped --
                    # it is deliberately never dispatched to the submitting
                    # node's local pool, so it must be born genuinely
                    # unclaimed (executing_node NULL) for
                    # DistributedJobClaimer.claim_next_job's `executing_node
                    # IS NULL` predicate to ever match it.
                    executing_node=self._node_id if stamp_executing_node else None,
                )
            except Exception as exc:
                # Narrow detection: translate only the known unique-violation
                # shapes into the marker; re-raise anything else untouched.
                if is_active_job_unique_violation(exc):
                    raise _BackendUniqueViolation(str(exc)) from exc
                raise
            return

        def operation(conn) -> None:
            conn.execute(
                """INSERT INTO background_jobs
                   (job_id, operation_type, status, created_at, started_at,
                    completed_at, result, error, progress, username,
                    is_admin, cancelled, repo_alias, resolution_attempts,
                    progress_info, metadata, actor_username)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?, ?)""",
                (
                    job.job_id,
                    job.operation_type,
                    job.status,
                    _dt_to_iso(job.created_at),
                    _dt_to_iso(job.started_at),
                    _dt_to_iso(job.completed_at),
                    json.dumps(job.result) if job.result is not None else None,
                    job.error,
                    job.progress,
                    job.username,
                    1 if is_admin else 0,
                    job.repo_alias,
                    _serialize_progress_info(job.progress_info),
                    json.dumps(job.metadata) if job.metadata is not None else None,
                    actor_username,
                ),
            )

        self._conn_manager.execute_atomic(operation)

    def _find_blocking_active_job_id(
        self, operation_type: str, repo_alias: str
    ) -> Optional[str]:
        """
        Return the job_id of the active (pending or running) row currently
        blocking a duplicate INSERT for (operation_type, repo_alias).

        Called only after a unique-index violation on
        idx_active_job_per_repo, so the caller can populate
        DuplicateJobError.existing_job_id.

        Returns None if no blocking row is visible — the row vanished
        (completed) between the INSERT and this lookup. The caller
        (_atomic_insert_or_raise, Bug #1252) retries the insert (bounded)
        rather than immediately treating the now-free slot as a duplicate.
        """
        if self._backend is not None:
            # Bug #1220: use the direct backend lookup instead of the paginated
            # list_jobs + Python repo_alias filter approach.  The paginated path
            # can miss the blocking row when it falls outside the top-N results,
            # causing _atomic_insert_or_raise to raise RuntimeError instead of
            # DuplicateJobError.  find_active_job_by_type_and_alias queries by
            # (operation_type, repo_alias, status IN pending/running) directly,
            # with no pagination and no Python-side filtering.
            result: Optional[str] = self._backend.find_active_job_by_type_and_alias(
                operation_type, repo_alias
            )
            return result

        # Bug #1532 follow-up: route the raw connection through
        # guarded_connection() so close_all() cannot close it mid-read.
        with self._conn_manager.guarded_connection() as conn:
            cursor = conn.execute(
                "SELECT job_id FROM background_jobs "
                "WHERE operation_type = ? AND repo_alias = ? "
                "AND status IN ('pending', 'running') LIMIT 1",
                (operation_type, repo_alias),
            )
            row = cursor.fetchone()
        return row[0] if row is not None else None

    def _insert_job(self, job: TrackedJob) -> None:
        """Insert a new job row into background_jobs."""
        if self._backend is not None:
            self._backend.save_job(
                job_id=job.job_id,
                operation_type=job.operation_type,
                status=job.status,
                created_at=_dt_to_iso(job.created_at) or "",
                username=job.username,
                progress=job.progress,
                started_at=_dt_to_iso(job.started_at),
                completed_at=_dt_to_iso(job.completed_at),
                result=job.result,
                error=job.error,
                repo_alias=job.repo_alias,
                progress_info=job.progress_info,
                metadata=job.metadata,
                # Story #1400 CRITICAL 3: stamp the owning node at
                # registration time (even while still pending), so a
                # node-scoped restart-cleanup sweep can tell this job's
                # jobs apart from another node's legitimately-running work.
                executing_node=self._node_id,
            )
            return

        def operation(conn) -> None:
            conn.execute(
                """INSERT OR REPLACE INTO background_jobs
                   (job_id, operation_type, status, created_at, started_at,
                    completed_at, result, error, progress, username,
                    is_admin, cancelled, repo_alias, resolution_attempts,
                    progress_info, metadata)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, 0, ?, ?)""",
                (
                    job.job_id,
                    job.operation_type,
                    job.status,
                    _dt_to_iso(job.created_at),
                    _dt_to_iso(job.started_at),
                    _dt_to_iso(job.completed_at),
                    json.dumps(job.result) if job.result is not None else None,
                    job.error,
                    job.progress,
                    job.username,
                    job.repo_alias,
                    _serialize_progress_info(job.progress_info),
                    json.dumps(job.metadata) if job.metadata is not None else None,
                ),
            )

        self._conn_manager.execute_atomic(operation)

    def _upsert_job(self, job: TrackedJob) -> None:
        """Update an existing job row in background_jobs (by job_id).

        Bug #1348: update_status() takes its snapshot under self._lock but
        persists it OUTSIDE the lock via this method. For a progress-only
        call, job.status is unchanged (e.g. still "running"), so a stale
        snapshot can be persisted AFTER a concurrent terminal write
        (complete_job/fail_job/cancel_job) and revert the row's status back
        to "running" -- the same out-of-lock commit-ordering hazard Bug
        #1344 fixed for BackgroundJobManager, but on this path. Both write
        paths below guard non-terminal writes against clobbering an
        already-terminal row; a terminal job.status is always written
        unconditionally (first-terminal-write-wins, Bug #1258).
        """
        if self._backend is not None:
            self._backend.update_job(
                job.job_id,
                status=job.status,
                started_at=_dt_to_iso(job.started_at),
                completed_at=_dt_to_iso(job.completed_at),
                result=job.result,
                error=job.error,
                progress=job.progress,
                progress_info=job.progress_info,
                metadata=job.metadata,
                guard_terminal_status=True,
            )
            return

        where_clause = "WHERE job_id = ?"
        params: List[Any] = [
            job.status,
            _dt_to_iso(job.started_at),
            _dt_to_iso(job.completed_at),
            json.dumps(job.result) if job.result is not None else None,
            job.error,
            job.progress,
            _serialize_progress_info(job.progress_info),
            json.dumps(job.metadata) if job.metadata is not None else None,
            job.job_id,
        ]
        if job.status not in _TERMINAL_JOB_STATUSES:
            placeholders = ", ".join("?" for _ in _TERMINAL_JOB_STATUSES)
            where_clause += f" AND status NOT IN ({placeholders})"
            params.extend(_TERMINAL_JOB_STATUSES)

        def operation(conn) -> None:
            conn.execute(
                f"""UPDATE background_jobs SET
                   status = ?,
                   started_at = ?,
                   completed_at = ?,
                   result = ?,
                   error = ?,
                   progress = ?,
                   progress_info = ?,
                   metadata = ?
                   {where_clause}""",
                params,
            )

        self._conn_manager.execute_atomic(operation)

    def _load_job_from_sqlite(self, job_id: str) -> Optional[TrackedJob]:
        """Load a single job from SQLite (or backend) by job_id."""
        if self._backend is not None:
            d = self._backend.get_job(job_id)
            if d is None:
                return None
            return _dict_to_tracked_job(d)

        # Bug #1532 follow-up: route the raw connection through
        # guarded_connection() so close_all() cannot close it mid-read.
        with self._conn_manager.guarded_connection() as conn:
            cursor = conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM background_jobs WHERE job_id = ?",
                (job_id,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return _row_to_tracked_job(row)


# ---------------------------------------------------------------------------
# TrackedOperation context manager
# ---------------------------------------------------------------------------


class TrackedOperation:
    """
    Context manager for bounded operations with automatic status transitions.

    On entry:  registers the job (status="pending") and transitions to "running".
    On exit:   if no exception — completes the job (status="completed").
               if exception  — fails the job (status="failed") and re-raises.

    Usage::

        with TrackedOperation(tracker, job_id, "dep_map_analysis", "admin") as job:
            do_work()
            tracker.update_status(job.job_id, progress=50)
    """

    def __init__(
        self,
        tracker: JobTracker,
        job_id: str,
        operation_type: str,
        username: str,
        repo_alias: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.tracker = tracker
        self.job_id = job_id
        self.operation_type = operation_type
        self.username = username
        self.repo_alias = repo_alias
        self.metadata = metadata
        self._job: Optional[TrackedJob] = None

    def __enter__(self) -> TrackedJob:
        self._job = self.tracker.register_job(
            self.job_id,
            self.operation_type,
            self.username,
            self.repo_alias,
            self.metadata,
        )
        self.tracker.update_status(self.job_id, status="running")
        assert self._job is not None  # for type checker
        return self._job

    def __exit__(
        self,
        exc_type: Optional[type],
        exc_val: Optional[BaseException],
        exc_tb: Any,
    ) -> None:
        if exc_type is not None:
            # Story #1586 code-review round 2: a real exception object is
            # always available here (the context manager protocol hands it
            # to us directly), so derive error_type from its class name
            # rather than leaving fail_job() to fall back to "unknown".
            error_type = type(exc_val).__name__ if exc_val is not None else None
            self.tracker.fail_job(
                self.job_id, error=str(exc_val), error_type=error_type
            )
            return  # Do not suppress exception
        self.tracker.complete_job(self.job_id)
        return  # implicit None — do not suppress exceptions
