"""
Global Repos Lifecycle Manager for CIDX Server.

Manages the lifecycle of all global repository background services:
- QueryTracker: Reference counting for active queries
- CleanupManager: Automatic deletion of old index versions
- RefreshScheduler: Periodic repository refresh scheduling

Coordinates startup, shutdown, and graceful cleanup of these services.
"""

from code_indexer.server.middleware.correlation import get_correlation_id

import logging
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from code_indexer.server.repositories.background_jobs import BackgroundJobManager
    from code_indexer.server.utils.config_manager import ServerResourceConfig
    from code_indexer.server.storage.shared.snapshot_manager import (
        VersionedSnapshotManager,
    )

from ...global_repos.query_tracker import QueryTracker
from ...global_repos.cleanup_manager import CleanupManager
from ...global_repos.refresh_scheduler import RefreshScheduler
from ...global_repos.shared_operations import GlobalRepoOperations
from ..services.cidx_meta_backup import get_cidx_meta_path
from ..services.config_service import get_config_service


logger = logging.getLogger(__name__)


class GlobalReposLifecycleManager:
    """
    Lifecycle manager for global repository background services.

    Coordinates the startup and shutdown of:
    - QueryTracker (singleton)
    - CleanupManager (depends on QueryTracker)
    - RefreshScheduler (depends on QueryTracker and CleanupManager)

    Ensures proper initialization order and graceful shutdown.
    """

    def __init__(
        self,
        golden_repos_dir: str,
        background_job_manager: Optional["BackgroundJobManager"] = None,
        resource_config: Optional["ServerResourceConfig"] = None,
        job_tracker=None,
        snapshot_manager: Optional["VersionedSnapshotManager"] = None,
        golden_repo_metadata_backend: Optional[Any] = None,
        git_backend: Optional[Any] = None,
        index_store: Optional[Any] = None,
        index_spend_alarm: Optional[Any] = None,
    ):
        """
        Initialize the lifecycle manager.

        Args:
            golden_repos_dir: Path to golden repos directory
            background_job_manager: Optional job manager for dashboard visibility (server mode)
            resource_config: Optional resource configuration (timeouts, etc.)
            job_tracker: Optional JobTracker for dashboard visibility (Story #314)
            snapshot_manager: Optional VersionedSnapshotManager for CoW snapshot coordination
                (Commit 1 injection point — forwarded to RefreshScheduler).
            golden_repo_metadata_backend: Optional GoldenRepoMetadataBackend
                (Bug #1390) — forwarded to RefreshScheduler so filesystem
                reconciliation can update golden_repos_metadata (bare-alias-keyed)
                alongside global_repos. None (default) lets RefreshScheduler
                resolve its own fallback lazily (solo mode / not yet available).
            git_backend: the related change Phase 3 git seam — forwarded to
                RefreshScheduler so its golden-repo clone/checkout/pull/refresh
                git runs through the configured backend (LocalGitBackend by
                default; the git-service-backed backend when git_backend='delegated').
                None lets RefreshScheduler default to LocalGitBackend.
            index_store: IndexStore step 2 — forwarded to RefreshScheduler so a
                refresh publishes its built index and snapshots a checked-out
                version when index_store_backend='delegated'. None keeps the
                local store.
            index_spend_alarm: Optional IndexSpendAlarm (Story #2118) —
                forwarded to RefreshScheduler, whose gate defers system
                refreshes of an alias with a runaway refresh embedding volume.
                None leaves submissions ungated.
        """
        self.golden_repos_dir = Path(golden_repos_dir)

        # Ensure directory structure exists
        self.golden_repos_dir.mkdir(parents=True, exist_ok=True)

        # Create singleton QueryTracker
        self.query_tracker = QueryTracker()

        # Create CleanupManager with QueryTracker dependency
        # Story #1457 AC13 PT-13 follow-up: min_retention_age_getter is
        # consulted LIVE on every retention check (never cached), reading
        # the Web UI Config Screen's snapshot_min_retention_age_seconds
        # setting -- runtime-configurable with no server restart, mirroring
        # how refresh_scheduler.py reads snapshot_retention_keep_last live.
        self.cleanup_manager = CleanupManager(
            query_tracker=self.query_tracker,
            check_interval=1.0,  # Check every second
            job_tracker=job_tracker,
            min_retention_age_getter=(
                lambda: (
                    get_config_service().get_config().snapshot_min_retention_age_seconds
                )
            ),
        )

        # Bug #1845 remediation round 2 (Defect 3): use the same canonical
        # cidx-meta resolver as reader-side lease publication. This keeps the
        # cleanup and reader lease roots from silently diverging.
        config_service = get_config_service()
        config_manager = getattr(config_service, "config_manager", None)
        if config_manager is None:
            # Keep construction compatible with lightweight config-service
            # adapters used by existing lifecycle tests. CleanupManager will
            # refuse to guess liveness if a versioned snapshot is later
            # processed without a wired root.
            logger.warning(
                "Config service has no config_manager; snapshot-reader lease "
                "root remains unwired"
            )
        else:
            self.cleanup_manager.set_lease_root(
                get_cidx_meta_path(config_manager.server_dir)
            )

        # Bug #1084 Phase A5: hand the snapshot manager to the CleanupManager so
        # versioned-snapshot deletion is backend-correct (cow-daemon DELETE /
        # FlexClone free / local rmtree) instead of rmtree-only — which leaks the
        # daemon registry row / FlexClone volume. Deletion stays behind the
        # CleanupManager's QueryTracker refcount gate.
        if snapshot_manager is not None:
            self.cleanup_manager.set_snapshot_manager(snapshot_manager)

        # Create GlobalRepoOperations for config access
        self.global_ops = GlobalRepoOperations(str(self.golden_repos_dir))

        # Create RefreshScheduler with all dependencies
        #
        # Bug #1393 follow-up: job_tracker MUST be forwarded here. Without
        # it, RefreshScheduler._job_tracker stays None in every real server
        # process (even though this manager itself receives job_tracker
        # correctly from startup/lifespan.py), which makes
        # check_refresh_not_in_progress()'s fail-fast guard a permanent
        # no-op -- the activation/refresh race Bug #1393 was meant to close
        # never actually gets caught in production.
        # Issue #1546 Phase 2: lazily-memoized AliasLockStoreFactory, built
        # on first actual use via _resolve_alias_lock_store() below -- never
        # at construction time. Mirrors the CleanupManager
        # min_retention_age_getter lambda above, which also defers its
        # get_config_service() read until the value is genuinely needed.
        self._alias_lock_store_factory: Optional[Any] = None

        self.refresh_scheduler = RefreshScheduler(
            golden_repos_dir=str(self.golden_repos_dir),
            config_source=self.global_ops,
            query_tracker=self.query_tracker,
            cleanup_manager=self.cleanup_manager,
            background_job_manager=background_job_manager,
            resource_config=resource_config,
            job_tracker=job_tracker,
            snapshot_manager=snapshot_manager,
            golden_repo_metadata_backend=golden_repo_metadata_backend,
            git_backend=git_backend,
            index_store=index_store,
            alias_lock_db_backed_enabled_getter=self._alias_lock_db_backed_enabled,
            alias_lock_store_resolver=self._resolve_alias_lock_store,
            # Story #2118: defers system refreshes of a runaway alias.
            index_spend_alarm=index_spend_alarm,
        )
        # ^ why the scheduler's alias pointers; a fenced run can schedule a snapshot path another run published (#329)
        self.cleanup_manager.set_alias_manager(self.refresh_scheduler.alias_manager)

        # Track running state
        self._running = False
        self._job_tracker = job_tracker  # Story #314: dashboard visibility

        logger.debug(
            f"GlobalReposLifecycleManager initialized for {self.golden_repos_dir}",
            extra={"correlation_id": get_correlation_id()},
        )

    def _alias_lock_db_backed_enabled(self) -> bool:
        """Issue #1546 Phase 2: live read of the operator-controlled
        rollout flag (AliasLockConfig.db_backed_enabled, Web UI Config
        Screen) on EVERY call -- never cached -- so a flag flip takes
        effect immediately, with no server restart required."""
        from ..utils.config_manager import AliasLockConfig

        alc = get_config_service().get_config().alias_lock_config or AliasLockConfig()
        return bool(alc.db_backed_enabled)

    def _resolve_alias_lock_store(self):
        """Issue #1546 Phase 2: lazily construct and memoize the
        AliasLockStoreFactory on first actual use, then delegate to its
        resolve() (PostgreSQL/SQLite dispatch via is_postgres_storage_mode()).
        Deferred construction mirrors this class's own
        min_retention_age_getter lambda above -- neither requires
        get_config_service() to be bootstrapped before
        GlobalReposLifecycleManager itself is built."""
        if self._alias_lock_store_factory is None:
            from ..services.alias_lock_store.factory import AliasLockStoreFactory

            server_config = get_config_service().get_config()
            cluster = getattr(server_config, "cluster", None)
            # ^ why only an explicit cluster.node_id is unique; the hostname fallback is not
            node_id = (cluster.node_id or "") if cluster is not None else ""
            self._alias_lock_store_factory = AliasLockStoreFactory(
                postgres_dsn=getattr(server_config, "postgres_dsn", None),
                golden_repos_dir=str(self.golden_repos_dir),
                node_id=node_id,
            )
        return self._alias_lock_store_factory.resolve()

    def is_running(self) -> bool:
        """
        Check if lifecycle manager is running.

        Returns:
            True if background services are active
        """
        return self._running

    def start(self, *, initial_marker_cleanup: bool = True) -> None:
        """
        Start all background services.

        Startup order:
        1. CleanupManager (depends on QueryTracker)
        2. RefreshScheduler (depends on QueryTracker and CleanupManager)

        Idempotent: Safe to call multiple times
        """
        if self._running:
            logger.debug(
                "GlobalReposLifecycleManager already running",
                extra={"correlation_id": get_correlation_id()},
            )
            return

        logger.info(
            "Starting global repos background services",
            extra={"correlation_id": get_correlation_id()},
        )

        # Start CleanupManager first
        self.cleanup_manager.start()
        logger.debug(
            "CleanupManager started", extra={"correlation_id": get_correlation_id()}
        )

        # Start RefreshScheduler
        if initial_marker_cleanup:
            self.refresh_scheduler.start()
        else:
            self.refresh_scheduler.start(initial_marker_cleanup=False)
        logger.debug(
            "RefreshScheduler started", extra={"correlation_id": get_correlation_id()}
        )

        # Trigger reconciliation in background thread (non-blocking, Story #236)
        # Failures must not block startup per AC7
        def _run_reconcile() -> None:
            # Story #314: Register startup_reconcile job for dashboard visibility
            tracked_job_id = None
            if self._job_tracker is not None:
                try:
                    tracked_job_id = f"startup-reconcile-{uuid.uuid4().hex[:8]}"
                    self._job_tracker.register_job(
                        tracked_job_id,
                        "startup_reconcile",
                        username="system",
                        repo_alias="server",
                    )
                    self._job_tracker.update_status(tracked_job_id, status="running")
                except Exception as e:
                    logger.debug(f"Failed to register startup_reconcile job: {e}")
                    tracked_job_id = None

            try:
                logger.info(
                    "Starting golden repos reconciliation",
                    extra={"correlation_id": get_correlation_id()},
                )
                self.refresh_scheduler.reconcile_golden_repos()
                logger.info(
                    "Golden repos reconciliation completed",
                    extra={"correlation_id": get_correlation_id()},
                )
                if tracked_job_id and self._job_tracker is not None:
                    try:
                        self._job_tracker.complete_job(tracked_job_id)
                    except Exception as e:
                        logger.debug(
                            f"Failed to complete startup_reconcile job {tracked_job_id}: {e}"
                        )
            except Exception as exc:
                logger.warning(
                    f"Golden repos reconciliation failed during startup (non-fatal): {exc}",
                    extra={"correlation_id": get_correlation_id()},
                )
                if tracked_job_id and self._job_tracker is not None:
                    try:
                        self._job_tracker.fail_job(tracked_job_id, error=str(exc))
                    except Exception as e:
                        logger.debug(
                            f"Failed to mark startup_reconcile job {tracked_job_id} as failed: {e}"
                        )

        reconcile_thread = threading.Thread(
            target=_run_reconcile,
            name="golden-repos-reconcile",
            daemon=True,
        )
        reconcile_thread.start()
        logger.debug(
            "Golden repos reconciliation thread started",
            extra={"correlation_id": get_correlation_id()},
        )

        self._running = True
        logger.info(
            "Global repos background services started successfully",
            extra={"correlation_id": get_correlation_id()},
        )

    def stop(self) -> None:
        """
        Stop all background services gracefully.

        Shutdown order (reverse of startup):
        1. RefreshScheduler
        2. CleanupManager

        Waits for threads to exit gracefully.

        Idempotent: Safe to call multiple times
        """
        if not self._running:
            logger.debug(
                "GlobalReposLifecycleManager already stopped",
                extra={"correlation_id": get_correlation_id()},
            )
            return

        logger.info(
            "Stopping global repos background services",
            extra={"correlation_id": get_correlation_id()},
        )

        # Stop RefreshScheduler first (reverse order)
        self.refresh_scheduler.stop()
        logger.debug(
            "RefreshScheduler stopped", extra={"correlation_id": get_correlation_id()}
        )

        # Stop CleanupManager
        self.cleanup_manager.stop()
        logger.debug(
            "CleanupManager stopped", extra={"correlation_id": get_correlation_id()}
        )

        self._running = False
        logger.info(
            "Global repos background services stopped successfully",
            extra={"correlation_id": get_correlation_id()},
        )
