"""
Cleanup Manager for automatic deletion of old index versions.

Monitors reference counts and deletes old index directories when
no active queries remain. Runs as a background thread with configurable
check interval.
"""

import errno
import gc
import logging
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .query_tracker import QueryTracker
from .snapshot_deletion_errors import SnapshotDeleteError, SnapshotInUseError
from .snapshot_reader_lease import (
    LeaseDirectoryAmbiguousError,
    snapshot_has_live_reader,
)


logger = logging.getLogger(__name__)


def _is_duplicate_job_error(exc: BaseException) -> bool:
    """True when *exc* is JobTracker's ``DuplicateJobError`` (Bug #1844).

    Matched by class NAME rather than by importing the exception, because
    this module is CLI-reachable and must not pull the server-only
    ``code_indexer.server.services.job_tracker`` (and through it the whole
    storage/telemetry stack) into its import graph -- the regression class
    Bug #1468 exists to prevent. That same module's
    ``is_active_job_unique_violation`` already classifies driver exceptions
    by class name for exactly this reason, so the pattern is established
    rather than invented here.
    """
    return type(exc).__name__ == "DuplicateJobError"


class CleanupManager:
    """
    Background manager for cleaning up old index versions.

    Monitors the reference counts from QueryTracker and deletes
    index directories when their ref count reaches zero and they
    are scheduled for cleanup.

    Includes exponential backoff, circuit breaker, and FD monitoring
    to prevent FD exhaustion during cleanup (issue #297).
    """

    MAX_FAILURES = 5
    MAX_BACKOFF_DELAY = 60.0  # seconds
    BASE_BACKOFF_DELAY = 1.0  # seconds
    FD_USAGE_THRESHOLD = 0.80  # 80%
    # ^ why leave "high" only below 75%, not at 80%; usage hovering at 80% => a state flip and a log line every cycle
    FD_USAGE_RECOVERY_THRESHOLD = 0.75
    # ^ why bounded work above the threshold, not a skipped cycle; a cycle holds O(tree depth) fds and deleting releases handles; #2219
    FD_HIGH_MAX_DELETIONS_PER_CYCLE = 1
    FD_HIGH_LOG_INTERVAL_SECONDS = 600.0
    _clock = staticmethod(time.monotonic)

    #: Bug #1844: a snapshot the storage backend refuses to delete because
    #: something still HOLDS it is not a failure, it is "not yet" -- the
    #: identical delete succeeds once the holder lets go. Such an attempt is
    #: retried on this flat cadence instead of the failure backoff, and
    #: without charging the failure budget: charging it is precisely what
    #: burned all five attempts in ~16 seconds and abandoned the snapshot,
    #: leaking its disk permanently.
    IN_USE_RETRY_DELAY_SECONDS = 300.0  # 5 minutes

    #: Hard ceiling on consecutive "still in use" deferrals for one path
    #: (~1 hour at the cadence above). Past it the path is escalated to the
    #: ordinary failure path so the circuit breaker still applies: a
    #: permanently-held snapshot is then reported at CRITICAL and left alone
    #: for TRIPPED_RETRY_DELAY_SECONDS instead of being deferred silently.
    MAX_IN_USE_DEFERRALS = 12

    # ^ why a long fixed delay, not giving up; one operator and ~900 repositories => cleanup must converge without a restart
    TRIPPED_RETRY_DELAY_SECONDS = 3600.0

    #: Story #1457 AC13: default minimum retention age (seconds) a
    #: superseded versioned snapshot must remain undeleted after being
    #: scheduled for cleanup, even once its refcount reaches zero. Closes
    #: the cross-process residual the in-process resolution-scope pin
    #: cannot close (QueryTracker is process-local). Mirrors the existing
    #: PayloadCache default TTL (also 900s).
    MIN_RETENTION_AGE_SECONDS = 900.0

    def __init__(
        self,
        query_tracker: QueryTracker,
        check_interval: float = 1.0,
        job_tracker=None,
        min_retention_age_seconds: float = MIN_RETENTION_AGE_SECONDS,
        min_retention_age_getter: Optional[Callable[[], float]] = None,
        persistence_backend: Optional[Any] = None,
    ):
        """
        Initialize the cleanup manager.

        Args:
            query_tracker: QueryTracker instance for ref count monitoring
            check_interval: How often to check for cleanups (seconds)
            job_tracker: Optional JobTracker for dashboard visibility (Story #314)
            min_retention_age_seconds: Story #1457 AC13 -- minimum seconds a
                scheduled path must remain undeleted since being enqueued,
                independent of and in addition to the refcount-zero gate.
                Defaults to MIN_RETENTION_AGE_SECONDS (900s / 15 min). Used
                as-is when min_retention_age_getter is not provided.
            min_retention_age_getter: Story #1457 AC13 PT-13 follow-up --
                optional callable consulted LIVE on every retention check
                (never cached), taking priority over
                min_retention_age_seconds when provided. Lets the caller wire
                a runtime-configurable source (e.g. Web UI Config Screen)
                without cleanup_manager.py importing the server-only
                ConfigService directly -- keeps this shared/CLI-reachable
                module free of a server dependency and avoids a background
                thread accidentally constructing a real ConfigService() in a
                unit-test context with no server fixtures. None (default)
                preserves today's byte-identical static-value behavior.
            persistence_backend: Bug #1567 -- optional durable backend
                (GoldenRepoMetadataBackend-shaped: schedule_cleanup_deletion/
                list_cleanup_pending_deletions/remove_cleanup_pending_deletion)
                backing the pending-deletion queue. When provided, every
                scheduled path is durably persisted with a WALL-CLOCK
                scheduled_at, and this constructor immediately hydrates the
                in-memory queue from whatever is already durably pending
                (recovering entries a PRIOR process scheduled -- the fix for
                a restart/worker-recycle silently discarding the queue).
                None (default) preserves today's pure in-process behavior
                (e.g. standalone CLI usage with no shared metadata backend).
        """
        self._query_tracker = query_tracker
        self._check_interval = check_interval
        self._cleanup_queue: Set[str] = set()
        self._queue_lock = threading.Lock()
        self._min_retention_age_seconds = min_retention_age_seconds
        self._min_retention_age_getter = min_retention_age_getter
        # Story #1457 AC13 / Bug #1567: enqueue-time per scheduled path, set
        # on first enqueue only (schedule_cleanup may be called more than
        # once for the same path; the ORIGINAL supersession moment is what
        # "scheduled_at" must mean). WALL-CLOCK (time.time()), never
        # time.monotonic() -- the retention floor must survive a process
        # restart, and time.monotonic() has no meaning across processes.
        self._scheduled_at: Dict[str, float] = {}
        # queued paths known to have a durable pending-deletion
        # row (persisted here, or hydrated from the backend). Every node
        # queues the same row; once a PEER deletes the path and removes the
        # row, this node's copy is stale -- see _deleted_by_peer.
        self._durably_pending: Set[str] = set()
        # ^ invariant guarded by _queue_lock; path => monotonic time the loop queues it again after a breaker trip
        self._tripped_retry_at: Dict[str, float] = {}
        # ^ invariant guarded by _queue_lock; paths scheduled after the current pass took its list
        self._scheduled_since_pass: Set[str] = set()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        # Per-path failure tracking for backoff and circuit breaker
        self._failure_counts: Dict[str, int] = {}
        self._next_retry_times: Dict[str, float] = {}
        # Bug #1844: consecutive "the snapshot is still held" deferrals per
        # path, bounded by MAX_IN_USE_DEFERRALS. Deliberately SEPARATE from
        # _failure_counts so a transient "not yet" can never consume the
        # circuit-breaker budget reserved for genuine failures.
        self._in_use_deferrals: Dict[str, int] = {}
        self._stats_lock = threading.Lock()
        self._fd_high_sample: Optional[Tuple[int, int]] = None
        self._fd_high_last_logged = 0.0
        self._fd_state = "normal"
        self._fd_unknown_error: Optional[str] = None
        self._job_tracker = job_tracker  # Story #314: dashboard visibility
        # Bug #1084 Phase A5: backend-aware deletion. When set, snapshot-shaped
        # paths are deleted via VersionedSnapshotManager.delete_snapshot (daemon
        # DELETE / FlexClone free / local rmtree) instead of a bare rmtree that
        # would leave a ghost daemon row or leak a FlexClone volume. The refcount
        # gate in _process_cleanup_queue is unchanged — deletion still only fires
        # once QueryTracker reports zero active queries for the path.
        self._snapshot_manager: Optional[object] = None
        # Bug #1845 remediation round 2 (Defect 3): the shared cross-node
        # lease-coordination root (golden_repos_dir / "cidx-meta"), wired
        # post-construction exactly like _snapshot_manager below -- see
        # set_lease_root(). None until wired means "no lease protection
        # configured", the correct state for CLI/solo/test construction
        # that never touches a real versioned snapshot.
        self._lease_root: Optional[Path] = None
        # Bug #1567: durable pending-deletion queue backend.
        self._persistence_backend: Optional[Any] = None
        if persistence_backend is not None:
            self.set_persistence_backend(persistence_backend)
        self._alias_manager: Optional[Any] = None

    def set_alias_manager(self, alias_manager: Any) -> None:
        """Wire the AliasManager whose current and previous targets cleanup
        must never delete (post-hoc, like set_snapshot_manager)."""
        self._alias_manager = alias_manager
        self._alias_hold_logged: Set[str] = set()

    def _held_by_an_alias(self, index_path: str) -> bool:
        """True while any alias points at ``index_path`` (current or previous
        target), or while the pointers cannot be read (fail closed). Checked
        right before deleting: the path may have been published after it was
        scheduled (two runs can produce the same snapshot path)."""
        if self._alias_manager is None:
            return False
        key = os.path.normpath(index_path)
        try:
            held = key in self._alias_manager.alias_held_paths()
        except Exception as exc:  # noqa: BLE001 - unknown pointers => keep the path
            logger.warning(
                "Deferring cleanup of %s: alias pointers unreadable (%s: %s)",
                index_path,
                type(exc).__name__,
                exc,
            )
            return True
        if not held:
            self._alias_hold_logged.discard(key)
            return False
        if key not in self._alias_hold_logged:
            self._alias_hold_logged.add(key)
            logger.info(
                "Deferring cleanup of %s: an alias still points at it (current "
                "or previous target)",
                index_path,
            )
        else:
            logger.debug("Cleanup of %s still deferred: alias target", index_path)
        return True

    def set_snapshot_manager(self, snapshot_manager: object) -> None:
        """Wire the VersionedSnapshotManager for backend-correct deletion (Bug #1084).

        Set post-construction in lifecycle wiring because the snapshot manager is
        built after the CleanupManager. Non-None enables backend-aware deletion of
        versioned snapshots; deletion still occurs only behind the refcount gate.
        """
        self._snapshot_manager = snapshot_manager

    def set_lease_root(self, lease_root: Path) -> None:
        """Wire the shared cross-node lease-coordination root (Bug #1845
        remediation round 2, Defect 3).

        Mirrors set_snapshot_manager's post-hoc wiring pattern -- the real
        root (``golden_repos_dir / "cidx-meta"``) is known at lifecycle
        construction time in ``global_repos_lifecycle.py``, same as
        ``golden_repos_dir`` itself, so it is wired there immediately
        after construction. This module never imports
        ``get_cidx_meta_path`` or the canonical ``is_versioned_snapshot``
        predicate directly -- both live in server-only modules whose
        import graphs are proven too heavy for this CLI-reachable module
        (see snapshot_reader_lease.py's module docstring for the measured
        evidence).
        """
        if lease_root is None:
            raise ValueError("set_lease_root requires a non-None lease_root")
        self._lease_root = lease_root

    def set_persistence_backend(self, persistence_backend: Any) -> None:
        """Wire the durable pending-deletion backend, post-construction or
        at construction time (Bug #1567).

        Mirrors set_snapshot_manager's post-hoc wiring pattern (the shared
        metadata backend may become available after construction, e.g. in
        lifespan.py). Immediately hydrates the in-memory queue from
        whatever is already durably pending -- recovering exactly what a
        PRIOR process/worker already scheduled.
        """
        self._persistence_backend = persistence_backend
        self._hydrate_from_backend()

    def _hydrate_from_backend(self) -> None:
        """Load every durably-pending path into the in-memory queue/cache
        (Bug #1567).

        Fail-soft: a hydrate failure logs an error and leaves the manager
        running with whatever it already had in memory, rather than
        crashing startup -- the periodic orphan sweep
        (server/services/versioned_snapshot_reconciler.py) is the backstop
        that re-discovers anything a failed hydrate missed.
        """
        if self._persistence_backend is None:
            return
        try:
            pending = self._persistence_backend.list_cleanup_pending_deletions()
        except Exception as exc:
            logger.error(
                f"CleanupManager: failed to hydrate pending-deletion queue "
                f"from durable backend (non-fatal): {exc}"
            )
            return
        with self._queue_lock:
            for entry in pending:
                path = entry["index_path"]
                self._cleanup_queue.add(path)
                self._durably_pending.add(path)
                self._scheduled_at.setdefault(path, float(entry["scheduled_at"]))
        if pending:
            logger.info(
                f"CleanupManager: hydrated {len(pending)} pending deletion(s) "
                f"from durable backend"
            )

    def schedule_cleanup(self, index_path: str) -> None:
        """Schedule index_path for deletion once its ref count reaches zero
        AND the minimum retention age has elapsed (Story #1457 AC13).

        Bug #1567: scheduled_at is a WALL-CLOCK timestamp (time.time()),
        never time.monotonic() -- the retention floor must survive a
        process restart, and monotonic time has no cross-process meaning.
        When a durable persistence_backend is wired, the schedule is ALSO
        persisted there (idempotent -- a re-schedule of an already-queued
        path returns and preserves the ORIGINAL scheduled_at, never
        resetting its age) so a restart/worker-recycle no longer silently
        discards it. A backend write failure is fail-soft (logged, not
        raised) so a transient DB hiccup never blocks a refresh -- the
        periodic orphan sweep is the backstop for anything left
        unpersisted.
        """
        now = time.time()
        scheduled_at = now
        if self._persistence_backend is not None:
            try:
                scheduled_at = float(
                    self._persistence_backend.schedule_cleanup_deletion(index_path, now)
                )
                with self._queue_lock:
                    self._durably_pending.add(index_path)
            except Exception as exc:
                logger.error(
                    f"CleanupManager: failed to durably persist scheduled "
                    f"cleanup for {index_path} (non-fatal, in-memory-only "
                    f"for this process until the next orphan sweep): {exc}"
                )
                scheduled_at = now

        with self._queue_lock:
            self._cleanup_queue.add(index_path)
            self._scheduled_since_pass.add(index_path)
            self._tripped_retry_at.pop(index_path, None)
            # setdefault: schedule_cleanup fires AT the swap that supersedes
            # a version, so "scheduled_at" genuinely is the supersession
            # moment -- a re-schedule of an already-queued (or tripped)
            # path must NOT reset its age.
            self._scheduled_at.setdefault(index_path, scheduled_at)
            logger.info(f"Scheduled cleanup for: {index_path}")

    def get_pending_cleanups(self) -> Set[str]:
        """Return set of paths currently scheduled for cleanup."""
        with self._queue_lock:
            return set(self._cleanup_queue)

    def is_running(self) -> bool:
        """Return True if background cleanup thread is active."""
        return self._running

    def start(self) -> None:
        """Start the cleanup manager background thread. Idempotent."""
        if self._running:
            logger.debug("Cleanup manager already running")
            return
        self._running = True
        self._thread = threading.Thread(target=self._cleanup_loop, daemon=True)
        self._thread.start()
        logger.info("Cleanup manager started")

    def stop(self) -> None:
        """Stop the cleanup manager background thread. Idempotent."""
        if not self._running:
            logger.debug("Cleanup manager already stopped")
            return
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        logger.info("Cleanup manager stopped")

    # ------------------------------------------------------------------
    # Per-path failure tracking (backoff + circuit breaker)
    # ------------------------------------------------------------------

    def _record_failure(self, index_path: str) -> None:
        """Increment failure count for path and schedule next retry via backoff."""
        with self._stats_lock:
            count = self._failure_counts.get(index_path, 0) + 1
            self._failure_counts[index_path] = count
            delay = min(
                self.BASE_BACKOFF_DELAY * (2 ** (count - 1)), self.MAX_BACKOFF_DELAY
            )
            self._next_retry_times[index_path] = time.monotonic() + delay

    def _get_failure_count(self, index_path: str) -> int:
        """Return current consecutive failure count for path."""
        with self._stats_lock:
            return self._failure_counts.get(index_path, 0)

    def _reset_failure_count(self, index_path: str) -> None:
        """Clear failure count, deferral count and retry time for path, after
        a successful deletion or a circuit-breaker trip.

        Bug #1844: the in-use deferral counter is cleared here too -- this is
        the single cleanup point for per-path retry state, and a
        surviving counter would both leak an entry per snapshot ever deferred
        and make a later deferral inherit a stale count and escalate early.
        """
        with self._stats_lock:
            self._failure_counts.pop(index_path, None)
            self._next_retry_times.pop(index_path, None)
            self._in_use_deferrals.pop(index_path, None)

    def _get_backoff_delay(self, index_path: str) -> float:
        """Return backoff delay in seconds for current failure count (capped at MAX_BACKOFF_DELAY)."""
        with self._stats_lock:
            count = self._failure_counts.get(index_path, 0)
        if count == 0:
            return 0.0
        return float(
            min(self.BASE_BACKOFF_DELAY * (2 ** (count - 1)), self.MAX_BACKOFF_DELAY)
        )

    def _is_ready_for_retry(self, index_path: str) -> bool:
        """Return True if backoff period for path has elapsed."""
        with self._stats_lock:
            next_retry = self._next_retry_times.get(index_path, 0.0)
        return time.monotonic() >= next_retry

    # ------------------------------------------------------------------
    # FD monitoring
    # ------------------------------------------------------------------

    # ^ invariant None = not applicable (no /proc/self/fd or no finite limit); a failed read raises => unknown, never recovery
    def _measure_fd_usage(self) -> Optional[Tuple[int, int]]:
        fd_dir = "/proc/self/fd"
        if not os.path.isdir(fd_dir):
            return None
        import resource

        soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft_limit <= 0:
            return None
        return len(os.listdir(fd_dir)), soft_limit

    def _note_fd_usage(self) -> bool:
        sample: Optional[Tuple[int, int]] = None
        unknown_error: Optional[str] = None
        try:
            sample = self._measure_fd_usage()
        except Exception as exc:
            unknown_error = type(exc).__name__
        with self._stats_lock:
            was_high = self._fd_state == "high"
        threshold = (
            self.FD_USAGE_RECOVERY_THRESHOLD if was_high else self.FD_USAGE_THRESHOLD
        )
        high = sample is not None and sample[0] / sample[1] >= threshold
        throttled = high or unknown_error is not None
        state = "unknown" if unknown_error else ("high" if high else "normal")
        now = self._clock()
        with self._stats_lock:
            previous = self._fd_state
            due = state != previous or (
                now - self._fd_high_last_logged >= self.FD_HIGH_LOG_INTERVAL_SECONDS
            )
            self._fd_state = state
            self._fd_high_sample = sample if high else None
            self._fd_unknown_error = unknown_error
            if throttled and due:
                self._fd_high_last_logged = now
        limit_text = (
            f"cleanup continues with at most "
            f"{self.FD_HIGH_MAX_DELETIONS_PER_CYCLE} deletion per cycle"
        )
        if throttled and due and unknown_error is not None:
            logger.warning(
                f"File descriptor usage unknown (reading /proc/self/fd failed: "
                f"{unknown_error}); {limit_text}"
            )
        elif throttled and due and sample is not None:
            logger.warning(
                f"File descriptor usage is above threshold ({sample[0]} of soft "
                f"limit {sample[1]}); {limit_text}"
            )
        elif previous != "normal" and state == "normal":
            logger.info("File descriptor usage is back below threshold")
        return throttled

    def fd_usage_health_reasons(self) -> List[str]:
        with self._stats_lock:
            sample = self._fd_high_sample
            unknown_error = self._fd_unknown_error
        limit_text = (
            f"old index version cleanup is limited to "
            f"{self.FD_HIGH_MAX_DELETIONS_PER_CYCLE} deletion per cycle"
        )
        if unknown_error is not None:
            return [
                f"File descriptor usage unknown in a server process (reading "
                f"/proc/self/fd failed: {unknown_error}); {limit_text}"
            ]
        if sample is None:
            return []
        return [
            f"File descriptor usage is {sample[0]} of soft limit {sample[1]} "
            f"(high from {self.FD_USAGE_THRESHOLD:.0%}, clears below "
            f"{self.FD_USAGE_RECOVERY_THRESHOLD:.0%}) in a server process; "
            f"{limit_text}"
        ]

    # ------------------------------------------------------------------
    # Deletion
    # ------------------------------------------------------------------

    def _robust_delete(self, path: Path) -> None:
        """
        Delete directory robustly, handling EMFILE errors.

        Tries shutil.rmtree with an onerror callback that runs gc.collect()
        on EMFILE and retries. Falls back to bottom-up os.walk deletion if
        rmtree itself raises EMFILE.

        Raises:
            OSError: If deletion ultimately fails
        """

        def _onerror(func, failed_path, exc_info):  # type: ignore[no-untyped-def]
            exc = exc_info[1]
            if isinstance(exc, OSError) and exc.errno == errno.EMFILE:
                gc.collect()
                time.sleep(0.05)
                try:
                    func(failed_path)
                except (OSError, TypeError):
                    pass
            else:
                logger.debug(f"rmtree onerror: {func.__name__}({failed_path}): {exc}")
                raise exc

        try:
            shutil.rmtree(str(path), onerror=_onerror)
            return
        except OSError as e:
            if e.errno != errno.EMFILE:
                raise
            logger.warning(
                f"EMFILE during rmtree for {path}, switching to bottom-up deletion"
            )

        # Bottom-up fallback: files first, then empty dirs
        for dirpath, dirnames, filenames in os.walk(str(path), topdown=False):
            for fname in filenames:
                try:
                    os.unlink(os.path.join(dirpath, fname))
                except OSError as e:
                    logger.debug(f"Fallback unlink failed: {e}")
            for dname in dirnames:
                try:
                    os.rmdir(os.path.join(dirpath, dname))
                except OSError as e:
                    logger.debug(f"Fallback rmdir failed: {e}")
            gc.collect()

        try:
            os.rmdir(str(path))
        except OSError:
            pass

        if path.exists():
            raise OSError(
                errno.ENOTEMPTY, "Partial deletion - directory still exists", str(path)
            )

    def _remove_persisted(self, index_path: str) -> None:
        """Remove a durably-pending deletion row for ``index_path`` (Bug
        #1567), a no-op when no persistence_backend is wired.

        Called only after a path is actually deleted. Fail-soft: a backend
        failure here must never affect the caller, which already completed
        the action this row was tracking -- a stale row that survives will
        just be re-hydrated on the next restart and no-op harmlessly (the
        path is already gone).
        """
        if self._persistence_backend is None:
            return
        try:
            self._persistence_backend.remove_cleanup_pending_deletion(index_path)
        except Exception as exc:
            logger.error(
                f"CleanupManager: failed to remove durable pending-deletion "
                f"row for {index_path} (non-fatal): {exc}"
            )

    def _deleted_by_peer(self, index_path: str) -> bool:
        """whether another node already deleted *index_path*.

        Every node hydrates the same durable pending-deletion rows, and the
        cluster claim only serialises them: once the claim holder deletes
        the path and removes its row, the other nodes still have it queued
        and used to delete it again (failing on ENOENT). A path this node
        knows had a durable row, whose row is now gone, was finished by a
        peer. A path never durably recorded here (its persist failed) is
        never skipped this way, and a listing failure answers False (the
        deletion is idempotent anyway)."""
        with self._queue_lock:
            known_durable = index_path in self._durably_pending
        if not known_durable or self._persistence_backend is None:
            return False
        try:
            pending = self._persistence_backend.list_cleanup_pending_deletions()
        except Exception as exc:
            logger.debug(
                f"CleanupManager: could not re-read pending deletions before "
                f"deleting {index_path} ({exc}); deleting (idempotent)"
            )
            return False
        return all(entry["index_path"] != index_path for entry in pending)

    def _drop_peer_deleted(
        self, index_path: str, tracked_job_id: Optional[str]
    ) -> None:
        """Forget a path a peer already deleted, and release its claim with
        a result that says so (never a failure)."""
        with self._queue_lock:
            self._cleanup_queue.discard(index_path)
            self._scheduled_at.pop(index_path, None)
            self._durably_pending.discard(index_path)
        self._reset_failure_count(index_path)
        logger.info(f"Cleanup of {index_path} already done by another node")
        if tracked_job_id and self._job_tracker is not None:
            try:
                self._job_tracker.complete_job(
                    tracked_job_id,
                    result={"deleted": False, "already_deleted_by_peer": True},
                )
            except Exception as exc:
                logger.debug(
                    f"Failed to complete index_cleanup job {tracked_job_id}: {exc}"
                )

    def _delete_index(self, index_path: str) -> None:
        """Delete an index path.

        Bug #1084 Phase A5: versioned snapshots are deleted through the wired
        :class:`VersionedSnapshotManager` so the deletion is backend-correct
        (cow-daemon: daemon DELETE keeps the SQLite registry consistent; ONTAP:
        FlexClone client frees the volume; local: rmtree inside the manager).
        Non-snapshot paths (and the case where no snapshot manager is wired) fall
        back to the original robust rmtree. This method only runs AFTER the
        refcount-zero gate in :meth:`_process_cleanup_queue`.
        """
        sm = self._snapshot_manager
        if sm is not None and sm.is_versioned_snapshot(index_path):  # type: ignore[attr-defined]
            logger.debug(f"Backend-deleting versioned snapshot: {index_path}")
            # version_path is the authoritative identifier; backend implementations
            # derive (namespace, name) from the path. alias is unused in the
            # CloneBackend-delegated path, so pass empty string.
            deleted = sm.delete_snapshot("", index_path)  # type: ignore[attr-defined]
            # Bug #1844: the return value used to be DISCARDED. A backend that
            # reports failure by returning False was therefore read as success,
            # so the caller dropped the path from the queue AND deleted its
            # durable pending-deletion row -- a permanent, invisible disk leak
            # (Messi Rule #13). Fail loudly instead; the caller's handler keeps
            # the path queued for a later retry.
            if not deleted:
                raise SnapshotDeleteError(
                    f"Snapshot backend reported failure deleting "
                    f"'{index_path}' (returned {deleted!r})"
                )
            return

        path = Path(index_path)
        if not path.exists():
            logger.debug(f"Index path already deleted: {index_path}")
            return
        if not path.is_dir():
            logger.warning(f"Index path is not a directory: {index_path}")
            return
        self._robust_delete(path)
        logger.debug(f"Removed directory: {index_path}")

    # ------------------------------------------------------------------
    # Cluster-atomic claim + bounded "still in use" deferral (Bug #1844)
    # ------------------------------------------------------------------

    def _claim_path_for_deletion(self, index_path: str) -> "tuple[bool, Optional[str]]":
        """Claim ``index_path`` fleet-wide before deleting it.

        Args:
            index_path: the snapshot path this process wants to delete.

        Returns:
            ``(claimed, tracked_job_id)``. ``claimed`` is False ONLY when a
            peer node/worker already holds the claim, in which case the
            caller must skip this path for this cycle. ``tracked_job_id`` is
            None when no job was registered (no tracker wired, or a
            non-duplicate registration failure); the caller proceeds anyway,
            since losing dashboard visibility must never stop a deletion.
        """
        if self._job_tracker is None:
            return True, None
        register = getattr(self._job_tracker, "register_job_if_no_conflict", None)
        if register is None:
            return True, None

        tracked_job_id = f"index-cleanup-{uuid.uuid4().hex[:8]}"
        try:
            register(
                tracked_job_id,
                "index_cleanup",
                username="system",
                repo_alias=index_path,
            )
        except Exception as exc:
            if _is_duplicate_job_error(exc):
                logger.debug(
                    f"Skipping cleanup for {index_path}: another node or "
                    f"worker already holds the deletion claim ({exc})"
                )
                return False, None
            logger.debug(f"Failed to register index_cleanup job: {exc}")
            return True, None

        try:
            self._job_tracker.update_status(tracked_job_id, status="running")
        except Exception as exc:
            logger.debug(f"Failed to mark index_cleanup job running: {exc}")
        return True, tracked_job_id

    def _defer_in_use(self, index_path: str, exc: SnapshotInUseError) -> bool:
        """Record a bounded "the snapshot is still held" deferral.

        Args:
            index_path: the snapshot whose deletion was refused.
            exc: the classified refusal, carrying the backend's errno.

        Returns:
            True when the path was deferred -- leave it queued and do NOT
            charge the failure budget. False once the budget is exhausted
            (``MAX_IN_USE_DEFERRALS`` deferrals already granted), meaning the
            caller must escalate to the ordinary failure path; that ceiling
            is what keeps this terminating (Messi Rule #14).
        """
        with self._stats_lock:
            granted = self._in_use_deferrals.get(index_path, 0)
            if granted >= self.MAX_IN_USE_DEFERRALS:
                return False
            deferrals = granted + 1
            self._in_use_deferrals[index_path] = deferrals
            self._next_retry_times[index_path] = (
                time.monotonic() + self.IN_USE_RETRY_DELAY_SECONDS
            )

        logger.info(
            f"Deferring cleanup of {index_path}: still in use "
            f"(errno={exc.errno_name}, {exc.detail}). Deferral "
            f"{deferrals}/{self.MAX_IN_USE_DEFERRALS}, retrying in "
            f"{self.IN_USE_RETRY_DELAY_SECONDS:.0f}s."
        )
        return True

    def _defer_or_escalate_reader_lease(
        self, index_path: str, refusal: SnapshotInUseError
    ) -> None:
        """A reader lease still blocks ``index_path``: defer within the budget;
        once it is spent, escalate to the failure path (never delete)."""
        if self._defer_in_use(index_path, refusal):
            return
        logger.warning(
            f"Snapshot {index_path} is still blocked by a reader lease after "
            f"{self.MAX_IN_USE_DEFERRALS} deferrals ({refusal.detail}); "
            f"escalating to the failure path so the circuit breaker applies."
        )
        self._handle_cleanup_failure(index_path, refusal, None)

    def _handle_cleanup_failure(
        self,
        index_path: str,
        error: BaseException,
        tracked_job_id: Optional[str],
    ) -> None:
        """Record a genuine cleanup failure: log it loudly, charge the
        failure budget, and mark the tracked job failed.

        Extracted (Bug #1844) because it is now reached from two places --
        the generic handler, and the escalation branch when a path exhausts
        its in-use deferral budget -- so "this cleanup failed" has exactly
        one definition. Behaviour is unchanged from the previous inline
        version.
        """
        logger.error(f"Failed to clean up {index_path}: {error}", exc_info=True)
        self._record_failure(index_path)

        if tracked_job_id and self._job_tracker is not None:
            try:
                self._job_tracker.fail_job(tracked_job_id, error=str(error))
            except Exception as exc:
                logger.debug(
                    f"Failed to mark index_cleanup job {tracked_job_id} "
                    f"as failed: {exc}"
                )

    # ------------------------------------------------------------------
    # Background loop
    # ------------------------------------------------------------------

    def _cleanup_loop(self) -> None:
        """Background thread: poll cleanup queue at check_interval."""
        logger.debug("Cleanup loop started")
        while self._running:
            try:
                self._process_cleanup_queue()
            except Exception as e:
                logger.error(f"Error in cleanup loop: {e}", exc_info=True)
            sleep_remaining = self._check_interval
            while sleep_remaining > 0 and self._running:
                sleep_chunk = min(0.1, sleep_remaining)
                time.sleep(sleep_chunk)
                sleep_remaining -= sleep_chunk
        logger.debug("Cleanup loop exited")

    def _process_cleanup_queue(self) -> None:
        """
        Process the cleanup queue and delete eligible paths.

        Applies FD monitoring (at most FD_HIGH_MAX_DELETIONS_PER_CYCLE
        deletions while usage is high), circuit breaker (after MAX_FAILURES
        drop the path for TRIPPED_RETRY_DELAY_SECONDS, then queue it again
        with a fresh budget), and exponential backoff (skip until delay elapses).
        Registers index_cleanup jobs in JobTracker for dashboard visibility (Story #314).
        """
        fd_usage_high = self._note_fd_usage()
        deletion_attempts = 0

        now = time.monotonic()
        with self._queue_lock:
            for path in [p for p, due in self._tripped_retry_at.items() if now >= due]:
                del self._tripped_retry_at[path]
                self._cleanup_queue.add(path)
            paths_to_check = list(self._cleanup_queue)
            self._scheduled_since_pass.clear()

        for path in paths_to_check:
            if (
                fd_usage_high
                and deletion_attempts >= self.FD_HIGH_MAX_DELETIONS_PER_CYCLE
            ):
                break
            failure_count = self._get_failure_count(path)
            if failure_count >= self.MAX_FAILURES:
                with self._queue_lock:
                    scheduled_meanwhile = path in self._scheduled_since_pass
                    if not scheduled_meanwhile:
                        self._cleanup_queue.discard(path)
                        self._tripped_retry_at[path] = (
                            time.monotonic() + self.TRIPPED_RETRY_DELAY_SECONDS
                        )
                # ^ hazard resetting before the drop => a concurrent schedule_cleanup is lost with the drop
                self._reset_failure_count(path)
                # ^ hazard removing the durable row here => a restart forgets the snapshot; test:test_circuit_breaker_trip_does_not_delete_the_durable_row
                # ^ why keep _scheduled_at, not drop it; the path is retried, its retention age must not restart
                outcome = (
                    "It was scheduled again meanwhile: staying queued with a "
                    "fresh budget."
                    if scheduled_meanwhile
                    else f"Dropping from this process's in-memory queue; "
                    f"retrying with a fresh budget in "
                    f"{self.TRIPPED_RETRY_DELAY_SECONDS:.0f}s, or sooner if "
                    f"it is scheduled again (the durable row survives)."
                )
                logger.critical(
                    f"Circuit breaker tripped for {path}: "
                    f"{failure_count} consecutive failures. {outcome}"
                )
                continue

            if not self._is_ready_for_retry(path):
                logger.debug(f"Path {path} is in backoff window, skipping")
                continue

            ref_count = self._query_tracker.get_ref_count(path)
            if ref_count != 0:
                logger.debug(f"Skipping cleanup for {path}: {ref_count} active queries")
                continue

            # Bug #1845: QueryTracker ends with the request, but cache/index
            # handles can remain open on another node.  A live per-reader
            # lease is the handle-lifetime signal; stale leases expire after
            # a bounded interval when the owning process has crashed.
            #
            # Remediation round 2 (Defects 1+3): classification ("is this a
            # real versioned snapshot at all") is delegated to the already-
            # wired VersionedSnapshotManager facade (same facade _delete_index
            # uses below), never re-derived locally. When it IS versioned we
            # must know for certain whether a reader lease exists -- an
            # unwired lease_root here is a genuine misconfiguration, and
            # silently treating it as "no live reader" would resurrect the
            # exact data-loss bug this file exists to close, so it raises
            # loudly instead of guessing.
            #
            # self._snapshot_manager is typed Optional[object] (not the
            # concrete VersionedSnapshotManager) so this CLI-reachable
            # module never imports the server-only type -- the same
            # layering reason documented on set_lease_root() above. The
            # `# type: ignore[attr-defined]` mirrors the identical,
            # pre-existing pattern already used on
            # sm.is_versioned_snapshot(index_path) in _delete_index above.
            sm = self._snapshot_manager
            if sm is not None and sm.is_versioned_snapshot(path):  # type: ignore[attr-defined]
                lease_root = self._lease_root
                if lease_root is None:
                    raise RuntimeError(
                        f"CleanupManager: {path!r} is a versioned snapshot "
                        "but no lease_root has been wired via "
                        "set_lease_root(); refusing to guess reader "
                        "liveness rather than risk deleting a snapshot a "
                        "live reader still holds"
                    )
                try:
                    has_live_reader = snapshot_has_live_reader(
                        path, lease_root=lease_root
                    )
                except LeaseDirectoryAmbiguousError as exc:
                    logger.warning(
                        "Deferring cleanup for %s: snapshot-reader lease "
                        "directory state is ambiguous (%s)",
                        path,
                        exc,
                    )
                    self._defer_or_escalate_reader_lease(
                        path,
                        SnapshotInUseError(
                            "snapshot reader lease directory is ambiguous",
                            detail="reader lease directory ambiguity",
                        ),
                    )
                    continue
                if has_live_reader:
                    logger.debug("Skipping cleanup for %s: live snapshot reader", path)
                    self._defer_or_escalate_reader_lease(
                        path,
                        SnapshotInUseError(
                            "snapshot has a live reader lease", detail="reader lease"
                        ),
                    )
                    continue

            # Story #1457 AC13: minimum-retention-age floor, ADDED IN
            # ADDITION TO the refcount-zero gate above. Closes the
            # cross-process residual a process-local QueryTracker cannot
            # see (another worker/node's in-flight reader). Re-evaluated
            # on the next poll -- the path stays queued, never dropped.
            with self._queue_lock:
                scheduled_at = self._scheduled_at.get(path, 0.0)
            # Bug #1567: WALL-CLOCK age, matching scheduled_at's now-wall-
            # clock semantics -- time.monotonic() would be meaningless here
            # since scheduled_at may have been hydrated from a durable
            # backend written by a PRIOR process.
            age = time.time() - scheduled_at
            # Story #1457 AC13 PT-13 follow-up: consult the live getter (if
            # provided) on EVERY check rather than caching it -- lets a
            # runtime config change (e.g. Web UI Config Screen) take effect
            # without a server restart, mirroring how refresh_scheduler.py
            # reads snapshot_retention_keep_last live at the point of use.
            effective_min_retention_age_seconds = (
                self._min_retention_age_getter()
                if self._min_retention_age_getter is not None
                else self._min_retention_age_seconds
            )
            if age < effective_min_retention_age_seconds:
                logger.debug(
                    f"Skipping cleanup for {path}: minimum retention age "
                    f"not yet elapsed ({age:.1f}s < "
                    f"{effective_min_retention_age_seconds:.1f}s)"
                )
                continue

            # Story #314: index_cleanup job for dashboard visibility, which
            # Bug #1844 also makes the CLUSTER-ATOMIC claim on this path --
            # the durable pending-deletion queue is shared and unfiltered, so
            # without a claim every node issues this same DELETE.
            # ^ order alias-target check after every other gate, right before the claim + delete; a scheduled path can be published later
            if self._held_by_an_alias(path):
                continue

            claimed, tracked_job_id = self._claim_path_for_deletion(path)
            if not claimed:
                continue
            if self._deleted_by_peer(path):
                self._drop_peer_deleted(path, tracked_job_id)
                continue

            deletion_attempts += 1
            try:
                self._delete_index(path)
                with self._queue_lock:
                    self._cleanup_queue.discard(path)
                    # Story #1457 AC13: clear the age-tracking entry now
                    # that deletion actually happened.
                    self._scheduled_at.pop(path, None)
                    self._durably_pending.discard(path)
                self._remove_persisted(path)
                self._reset_failure_count(path)
                logger.info(f"Deleted old index: {path}")

                if tracked_job_id and self._job_tracker is not None:
                    try:
                        self._job_tracker.complete_job(tracked_job_id)
                    except Exception as e:
                        logger.debug(
                            f"Failed to complete index_cleanup job {tracked_job_id}: {e}"
                        )
            except SnapshotInUseError as in_use:
                # Bug #1844: MUST precede the generic handler below --
                # SnapshotInUseError subclasses SnapshotDeleteError. A
                # snapshot a holder still has open is "not yet", not a
                # failure: charging it to the five-attempt budget is exactly
                # what abandoned the path after ~16 seconds and leaked the
                # disk forever. Deferring keeps the path queued and its
                # durable row intact; once the bounded deferral budget is
                # exhausted _defer_in_use returns False and it falls through
                # to the ordinary failure path below.
                if self._defer_in_use(path, in_use):
                    if tracked_job_id and self._job_tracker is not None:
                        try:
                            # Completing releases the cluster claim; the
                            # result says plainly that nothing was deleted.
                            self._job_tracker.complete_job(
                                tracked_job_id,
                                result={
                                    "deleted": False,
                                    "deferred": "snapshot_in_use",
                                    "errno": in_use.errno_name,
                                },
                            )
                        except Exception as e2:
                            logger.debug(
                                f"Failed to complete deferred index_cleanup "
                                f"job {tracked_job_id}: {e2}"
                            )
                    continue
                logger.warning(
                    f"Snapshot {path} has been reported still-in-use for "
                    f"{self.MAX_IN_USE_DEFERRALS} consecutive deferrals "
                    f"(errno={in_use.errno_name}); escalating to the normal "
                    f"failure path so the circuit breaker applies."
                )
                self._handle_cleanup_failure(path, in_use, tracked_job_id)
            except Exception as e:
                self._handle_cleanup_failure(path, e, tracked_job_id)
