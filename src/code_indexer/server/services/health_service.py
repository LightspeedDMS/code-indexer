"""
Health Check Service.

Provides real system health monitoring following CLAUDE.md Foundation #1: No mocks.
All operations use real system checks, database connections, and service monitoring.
"""

from code_indexer.server.middleware.correlation import get_correlation_id

from contextlib import contextmanager
from contextvars import ContextVar
import os
import subprocess

import psutil
import time
import logging
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from starlette.datastructures import State
from datetime import datetime, timezone

from ..models.api_models import (
    AuditHealthInfo,
    HealthCheckResponse,
    ServiceHealthInfo,
    SystemHealthInfo,
    HealthStatus,
    VolumeInfo,
)
from code_indexer.server.features.registry import (
    degraded_reasons as feature_degraded_reasons,
    feature_health_payload,
)
from code_indexer.server.services import audit_capture
from code_indexer.server.services.search_event_health import (
    process_search_event_health,
    search_event_drop_reasons,
)
from ...config import ConfigManager
from .database_health_service import (
    DatabaseHealthStatus,
    DatabaseHealthResult,
    get_database_health_service,
    health_writes_stopped,
)
from .config_service import get_config_service
from code_indexer.server.logging_utils import format_error_log
from code_indexer.server.storage.database_manager import DatabaseConnectionManager
from code_indexer.server.services.golden_repo_reconciler import (
    CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD,
)
from code_indexer.server.services.fleet_migration.quarantine import (
    UNRECOVERABLE_FAILURE_CAUSE,
    reconcile_stale_quarantine_rows,
)

logger = logging.getLogger(__name__)


_health_app_state: ContextVar[Optional[State]] = ContextVar(
    "health_app_state", default=None
)


@contextmanager
def using_health_app_state(state: Optional[State]) -> Iterator[None]:
    """Evaluate health using the state of the app that owns the refresher."""
    token = _health_app_state.set(state)
    try:
        yield
    finally:
        _health_app_state.reset(token)


def _app_state_for_health() -> State:
    state = _health_app_state.get()
    if state is not None:
        return state
    from ..app import app

    app_state: State = app.state
    return app_state


# Health thresholds
MEMORY_WARNING_THRESHOLD = 80.0  # 80% memory usage
MEMORY_CRITICAL_THRESHOLD = 90.0  # 90% memory usage (Story #727 AC3: updated from 95%)
DISK_WARNING_THRESHOLD = 5.0  # 5GB free space (legacy, for root volume only)
DISK_CRITICAL_THRESHOLD = 1.0  # 1GB free space (legacy, for root volume only)
# Percentage-based disk thresholds (used for multi-volume health checks)
# These work correctly regardless of volume size (fixes small boot volume false positives)
DISK_WARNING_THRESHOLD_PERCENT = 80.0  # 80% used = 20% free = warning
DISK_CRITICAL_THRESHOLD_PERCENT = 90.0  # 90% used = 10% free = critical
RESPONSE_TIME_WARNING = 1000  # 1 second
RESPONSE_TIME_CRITICAL = 5000  # 5 seconds
MAX_FAILURE_REASONS = 3  # Story #727 AC5: Limit displayed failure reasons
FLEET_MIGRATION_DEDUP_STATE_MAX_ENTRIES = 50  # Story #1560 AC16
PG_CONNECT_TIMEOUT_SECONDS = 5  # Timeout for PostgreSQL connectivity check

# Bug #1864: distinguish a clean scheduler startup from a process that never
# reached the lifespan startup block while keeping the health probe fail-open.
_HNSW_STARTUP_ERROR_ABSENT = object()

# CPU sustained threshold detection (Story #727 AC4)
CPU_SUSTAINED_THRESHOLD = 95.0  # CPU % threshold for sustained high load detection
MIN_CPU_READINGS_FOR_DEGRADED = 3  # Minimum readings needed for 30s assessment
MIN_CPU_READINGS_FOR_UNHEALTHY = 6  # Minimum readings needed for 60s assessment
MAX_CPU_HISTORY_SIZE = 120  # Safety limit to prevent unbounded growth

# Bytes-to-megabytes conversion constant (Story #358)
BYTES_PER_MB = 1024 * 1024

# Bug #1433: bounded-timeout golden-repos-directory readability probe.
# A hard-hung NFS mount's stat()/readdir() can block indefinitely in
# uninterruptible D-state; running the probe as a killable subprocess (not
# a same-process thread) is what makes the bound genuine.
GOLDEN_REPOS_HEALTH_TIMEOUT_SECONDS = 3
GOLDEN_REPOS_HEALTH_SUBPROCESS_GRACE_SECONDS = 2
GOLDEN_REPOS_TIMEOUT_EXIT_CODE = 124  # GNU coreutils `timeout` exit convention


def _load_thresholds_from_config() -> None:
    """
    Load health thresholds from ConfigService (Story #3 Phase 2 AC4-AC8).

    Updates module-level threshold constants from ConfigService if available.
    Falls back to hardcoded defaults if ConfigService is unavailable.
    """
    global MEMORY_WARNING_THRESHOLD, MEMORY_CRITICAL_THRESHOLD
    global DISK_WARNING_THRESHOLD_PERCENT, DISK_CRITICAL_THRESHOLD_PERCENT
    global CPU_SUSTAINED_THRESHOLD

    try:
        config_service = get_config_service()
        config = config_service.get_config()
        if config.health_config is not None:
            MEMORY_WARNING_THRESHOLD = (
                config.health_config.memory_warning_threshold_percent
            )
            MEMORY_CRITICAL_THRESHOLD = (
                config.health_config.memory_critical_threshold_percent
            )
            DISK_WARNING_THRESHOLD_PERCENT = (
                config.health_config.disk_warning_threshold_percent
            )
            DISK_CRITICAL_THRESHOLD_PERCENT = (
                config.health_config.disk_critical_threshold_percent
            )
            CPU_SUSTAINED_THRESHOLD = (
                config.health_config.cpu_sustained_threshold_percent
            )
    except Exception as e:
        logger.warning(
            format_error_log(
                "DEPLOY-GENERAL-039",
                f"Could not read health config, using defaults: {e}",
            )
        )


def _audit_health_info() -> AuditHealthInfo:
    """This process's audit capture telemetry (O(1), no I/O)."""
    return AuditHealthInfo(
        records_dropped_since_boot=audit_capture.records_dropped_since_boot(),
        node_id=audit_capture.audit_node_id(),
    )


class HealthCheckService:
    """Service for system health monitoring."""

    def __init__(
        self,
        storage_mode: str = "sqlite",
        postgres_dsn: Optional[str] = None,
        # Any is intentional: no NFS validator protocol exists; duck-typed
        # contract requires only is_mounted() -> bool and get_mount_path() -> str.
        nfs_validator: Optional[Any] = None,
    ):
        """Initialize the health check service with real dependencies.

        Args:
            storage_mode: "sqlite" (default) or "postgres". Controls which
                         backend is used for the database connectivity check.
            postgres_dsn: PostgreSQL DSN for connectivity check when
                         storage_mode == "postgres".
            nfs_validator: Optional NFS validator object (cluster mode only).
                          Must implement is_mounted() -> bool and
                          get_mount_path() -> str. When provided, the NFS
                          golden repo volume is included in dashboard metrics.
        """
        # CLAUDE.md Foundation #1: Direct instantiation of real services only
        try:
            config_manager = ConfigManager.create_with_backtrack()
            self.config = config_manager.get_config()

            # Server data directory. Bug #1569: honor CIDX_SERVER_DATA_DIR
            # exactly as ServerConfigManager does (server/utils/config_manager.py),
            # rather than hardcoding ~/.cidx-server -- otherwise this service
            # reads a different server instance's database when the data
            # directory has been relocated (e.g. Bug #879 IPC path alignment).
            server_dir = Path(
                os.environ.get(
                    "CIDX_SERVER_DATA_DIR", str(Path.home() / ".cidx-server")
                )
            )
            self.data_dir = server_dir / "data"
            self.data_dir.mkdir(parents=True, exist_ok=True)

            # Real database URL for health checks (SQLite mode)
            self.database_url = f"sqlite:///{self.data_dir}/cidx_server.db"

            # Storage-mode awareness
            self.storage_mode = storage_mode
            self.postgres_dsn = postgres_dsn

            # NFS golden repo volume validator (cluster mode only; None = standalone)
            self._nfs_validator = nfs_validator

            # State tracking for interval-averaged I/O metrics
            # These store the previous readings to calculate rates
            self._last_disk_counters: Optional[Any] = None
            self._last_disk_time: Optional[float] = None
            self._last_net_counters: Optional[Any] = None
            self._last_net_time: Optional[float] = None

            # CPU history for sustained threshold detection (Story #727 AC4)
            # List of (timestamp, cpu_percent) tuples for rolling 60s window
            self._cpu_history: List[Tuple[float, float]] = []
            self._cpu_history_lock = (
                threading.Lock()
            )  # Thread safety for concurrent requests

            # Story #3 Phase 2: Load thresholds from ConfigService (AC4-AC8)
            _load_thresholds_from_config()

        except Exception as e:
            logger.error(
                format_error_log(
                    "DEPLOY-GENERAL-040",
                    f"Failed to initialize real dependencies: {e}",
                )
            )
            raise RuntimeError(f"Cannot initialize health check service: {e}")

    def get_system_health(self) -> HealthCheckResponse:
        """
        Get comprehensive system health status.

        Returns:
            Health check response with service and system status
        """
        start_time = time.time()

        # Check individual services
        services = {
            "database": self._check_database_health(),
            "storage": self._check_storage_health(),
        }

        # Get system metrics
        system_info = self._get_system_info()

        # Story #727 AC1: Get all database health via DatabaseHealthService
        # Story #30 Bug Fix: Use singleton to ensure cache is available even when
        # using the uncached method. Health endpoint uses uncached for real-time data.
        db_health_service = get_database_health_service()
        database_health = db_health_service.get_all_database_health()

        # Read ONCE: feeds both the overall status and the features block.
        features = feature_health_payload()

        # Determine overall health status with all indicators (Story #727)
        overall_status, failure_reasons = self._calculate_overall_status(
            services, system_info, database_health, features=features
        )

        # Issue #1383 Finding 1: surface the golden-repo reconcile auto-heal
        # event (if any) directly on the /health response. This is
        # deliberately kept OUT of overall_status/failure_reasons above --
        # it is a historical, already-resolved record, not a current
        # problem -- but it MUST be reachable through a real front door
        # rather than only via the internal helper method.
        auto_heal_event = self.get_golden_repo_reconcile_auto_heal_event()

        # Story #1560 AC13: unlike auto_heal_event above (historical),
        # this field's content DOES feed into overall_status/
        # failure_reasons via _calculate_overall_status() -- see AC15.
        dedup_state_summary = self.get_fleet_migration_dedup_state_summary()

        end_time = time.time()
        logger.info(
            f"Health check completed in {end_time - start_time:.3f} seconds",
            extra={"correlation_id": get_correlation_id()},
        )

        return HealthCheckResponse(
            status=overall_status,
            timestamp=datetime.now(timezone.utc),
            services=services,
            system=system_info,
            failure_reasons=failure_reasons,
            last_golden_repo_reconcile_auto_heal=auto_heal_event,
            fleet_migration_dedup_state=dedup_state_summary,
            audit=_audit_health_info(),
            search_events=process_search_event_health(_health_app_state.get()),
            features=features,
        )

    def _check_database_health(self) -> ServiceHealthInfo:
        """
        Check database connectivity and performance.

        In postgres mode, checks PG connectivity. In sqlite mode, checks SQLite.

        Returns:
            Database service health information
        """
        start_time = time.time()

        try:
            if self.storage_mode == "postgres":
                self._check_pg_connectivity()
            else:
                self._check_sqlite_connectivity()

            response_time = int((time.time() - start_time) * 1000)

            if response_time < RESPONSE_TIME_WARNING:
                status = HealthStatus.HEALTHY
            elif response_time < RESPONSE_TIME_CRITICAL:
                status = HealthStatus.DEGRADED
            else:
                status = HealthStatus.UNHEALTHY

            return ServiceHealthInfo(
                status=status, response_time_ms=response_time, error_message=None
            )

        except Exception as e:
            response_time = int((time.time() - start_time) * 1000)
            logger.error(
                format_error_log(
                    "DEPLOY-GENERAL-041",
                    f"Database health check failed: {e}",
                )
            )

            return ServiceHealthInfo(
                status=HealthStatus.UNHEALTHY,
                response_time_ms=response_time,
                error_message=str(e),
            )

    def _check_pg_connectivity(self) -> None:
        """Verify PostgreSQL connectivity via SELECT 1. Raises on failure."""
        if not self.postgres_dsn:
            raise RuntimeError("postgres_dsn not configured for postgres storage mode")
        import psycopg  # type: ignore

        with psycopg.connect(
            self.postgres_dsn, connect_timeout=PG_CONNECT_TIMEOUT_SECONDS
        ) as conn:
            conn.execute("SELECT 1")

    def _check_sqlite_connectivity(self) -> None:
        """Verify SQLite connectivity via SELECT 1. Raises on failure."""
        try:
            from sqlalchemy import create_engine, text
        except ImportError:
            db_path = self.database_url.replace("sqlite:///", "")
            connection = DatabaseConnectionManager.get_instance(
                db_path
            ).get_connection()
            cursor = connection.cursor()
            try:
                cursor.execute("SELECT 1")
                cursor.fetchone()
            finally:
                cursor.close()
        else:
            engine = create_engine(self.database_url, pool_pre_ping=True)
            try:
                with engine.connect() as connection:
                    connection.execute(text("SELECT 1"))
            finally:
                engine.dispose()

    def _read_golden_repo_reconcile_breaker_state(
        self,
    ) -> Optional[Dict[str, Any]]:
        """
        Read the golden-repo registry-reconcile circuit-breaker's persisted
        state (Bug #1382), written by golden_repo_reconciler.py via
        GoldenRepoMetadataSqliteBackend/PostgresBackend.

        Raises on any DB error (including "table does not exist yet") --
        the caller is responsible for fail-open handling. Mirrors
        _check_sqlite_connectivity/_check_pg_connectivity's storage-mode
        branching.
        """
        if self.storage_mode == "postgres":
            if not self.postgres_dsn:
                return None
            import psycopg  # type: ignore

            with psycopg.connect(
                self.postgres_dsn, connect_timeout=PG_CONNECT_TIMEOUT_SECONDS
            ) as conn:
                row = conn.execute(
                    "SELECT orphan_fingerprint, consecutive_count FROM "
                    "golden_repo_reconcile_breaker_state WHERE id = 1"
                ).fetchone()
        else:
            db_path = self.database_url.replace("sqlite:///", "")
            connection = DatabaseConnectionManager.get_instance(
                db_path
            ).get_connection()
            cursor = connection.cursor()
            try:
                cursor.execute(
                    "SELECT orphan_fingerprint, consecutive_count FROM "
                    "golden_repo_reconcile_breaker_state WHERE id = 1"
                )
                row = cursor.fetchone()
            finally:
                cursor.close()

        if row is None:
            return None
        return {"orphan_fingerprint": row[0], "consecutive_count": row[1]}

    def _collect_golden_repo_reconcile_breaker_failures(
        self,
    ) -> Tuple[bool, bool, List[str]]:
        """
        Bug #1382: surface a persistently-tripped golden-repo registry-
        reconcile circuit-breaker as a DEGRADED health signal, so an admin
        sees it immediately instead of the condition being buried in
        log-only WARNINGs across months of restarts.

        Fail-open: any error reading the breaker state (including "table
        does not exist yet" on a fresh install, or the DB not being ready)
        is treated as "nothing to report" -- this is a best-effort
        visibility aid, never a source of false health alarms.
        """
        try:
            state = self._read_golden_repo_reconcile_breaker_state()
        except Exception as exc:
            logger.debug("Golden-repo reconcile breaker health check skipped: %s", exc)
            return False, False, []

        if state is None:
            return False, False, []

        count = state.get("consecutive_count") or 0
        if count <= 0:
            return False, False, []

        # Issue #1383: enrich the buildup message with the actual at-risk
        # alias set and a "will auto-remove at N/N" framing, so an admin
        # has enough information to intervene manually before the
        # circuit-breaker's confirmation threshold is reached -- a bare
        # count alone doesn't say WHICH repos are at risk.
        fingerprint = state.get("orphan_fingerprint") or ""
        aliases = sorted(a for a in fingerprint.split(",") if a)
        alias_list = ", ".join(aliases) if aliases else "unknown"

        return (
            True,
            False,
            [
                f"Golden-repo reconcile: circuit-breaker held back cleanup "
                f"for {count}/{CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD} "
                f"consecutive sweep(s) -- at-risk golden repos: {alias_list} "
                f"-- will auto-remove at "
                f"{CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD}/"
                f"{CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD} confirmations -- "
                f"needs admin review (Bug #1382)."
            ],
        )

    def _collect_hnsw_orphan_sweep_startup_failures(
        self,
    ) -> Tuple[bool, bool, List[str]]:
        """Report a failed local HNSW orphan-sweep scheduler startup.

        Bug #1864: the scheduler is the mechanism that repairs the existing
        orphan backlog, so a startup failure is a current, unresolved node
        condition and belongs in ``failure_reasons``.  This is deliberately
        separate from ``auto_heal_event``, which records something that has
        already happened and is therefore not a current failure.

        The app-state attribute is set explicitly by lifespan on both the
        successful and failed paths.  A missing attribute means this process
        never reached that startup block (for example, a unit-test or CLI
        process); it is kept as a distinct branch and fails open rather than
        manufacturing a health alarm.  The read is O(1) and any accessor error
        is also fail-open so this hot health path cannot raise.
        """
        try:
            startup_error = getattr(
                _app_state_for_health(),
                "hnsw_orphan_repair_sweep_startup_error",
                _HNSW_STARTUP_ERROR_ABSENT,
            )
        except Exception as exc:
            logger.debug(
                "HNSW orphan-sweep startup health check skipped: %s",
                exc,
            )
            return False, False, []

        if startup_error is _HNSW_STARTUP_ERROR_ABSENT:
            logger.debug(
                "HNSW orphan-sweep startup state absent; lifespan startup "
                "block was never reached."
            )
            return False, False, []

        if startup_error is None:
            return False, False, []

        reason = (
            "HNSW orphan sweep startup failure: this node will NOT repair "
            "orphaned HNSW indexes; see GET /api/admin/hnsw-orphan-sweep/"
            "stats -> local_scheduler for local_process detail; reason: "
            f"{startup_error}"
        )
        return True, False, [reason]

    def _collect_siem_delivery_failures(self) -> Tuple[bool, bool, List[str]]:
        """SIEM delivery reasons: DEGRADED only, never an error.

        A SecOps outage is fleet state; an error here would make /healthz
        answer 503 and drain every node.  O(1): reads the scheduler's
        in-memory view only.  A process that never reached the SIEM startup
        block reports nothing (fail-open on this hot path).
        """
        try:
            from .siem_delivery.health import siem_health_reasons

            state = _app_state_for_health()
            if not hasattr(state, "siem_delivery_startup_error"):
                return False, False, []
            scheduler = getattr(state, "siem_delivery_scheduler", None)
            reasons = siem_health_reasons(
                scheduler.health_inputs() if scheduler is not None else None,
                getattr(state, "siem_delivery_startup_error", None),
            )
        except Exception as exc:
            logger.warning(
                "SIEM delivery health collection failed (%s): %s",
                type(exc).__name__,
                exc,
            )
            return False, False, []
        return bool(reasons), False, reasons

    def _collect_index_spend_alarm_failures(self) -> Tuple[bool, bool, List[str]]:
        """Story #2118 refresh embedding volume alarm: DEGRADED only.

        Alarming aliases with their 24 h sums, or "blind" (aggregate read
        failed, stats recording disabled, unattributed index-time rows, or
        the alarm was never built on this node: lifespan stored None). The
        aggregate is cached 60 s by the alarm; every caller of this method
        is a sync route, so the DB read runs off the event loop. A process
        that never reached the lifespan block reports nothing. A collection
        error reports blind -- never a silent "healthy".
        """
        blind = "Refresh embedding volume alarm blind: "
        try:
            state = _app_state_for_health()
            if not hasattr(state, "index_spend_alarm"):
                return False, False, []
            alarm = state.index_spend_alarm
            if alarm is None:
                reasons = [blind + "the alarm was not started on this node"]
            else:
                reasons = alarm.cached_report().health_reasons()
        except Exception as exc:
            reasons = [blind + f"health collection failed: {type(exc).__name__}"]
        return bool(reasons), False, reasons

    def _collect_refresh_failures(self) -> Tuple[bool, bool, List[str]]:
        """Report unrepairable refreshes and publication refusals from the
        shared metadata store. DEGRADED only: a
        per-repository condition must never drain the node. Every caller of
        this method is a sync route, so the read runs off the event loop. A
        process without a backend registry (it never ran lifespan) reports
        nothing; an unreadable store is reported, never silently healthy."""
        from .refresh_repair_health import (
            refresh_publication_health_reasons,
            unrepairable_refresh_health_reasons,
        )

        registry = getattr(_app_state_for_health(), "backend_registry", None)
        if registry is None:
            return False, False, []
        reasons = unrepairable_refresh_health_reasons(
            registry
        ) + refresh_publication_health_reasons(registry)
        return bool(reasons), False, reasons

    def _collect_stored_credential_failures(self) -> Tuple[bool, bool, List[str]]:
        """Stored credentials no key decrypts (shared DB marks, so every node
        reports them). DEGRADED only. A process without a backend registry
        reports nothing; stored_credential_health_reasons turns a read failure
        into a reason of its own."""
        from .stored_credentials_health import stored_credential_health_reasons

        registry = getattr(_app_state_for_health(), "backend_registry", None)
        if registry is None:
            return False, False, []
        reasons = stored_credential_health_reasons(registry)
        return bool(reasons), False, reasons

    def _collect_catalog_pointer_failures(self) -> Tuple[bool, bool, List[str]]:
        """The catalog alias pointer exists but cannot be used, so restricted
        callers are served the restricted view everywhere. DEGRADED only;
        one small read per health check. A process without a golden
        repositories directory reports nothing."""
        from .cidx_meta_access.served_identity import (
            catalog_pointer_health_reasons,
            state_golden_repos_dir,
        )

        golden = state_golden_repos_dir(_app_state_for_health())
        reasons = catalog_pointer_health_reasons(golden)
        return bool(reasons), False, reasons

    # ^ invariant cleanup fd reasons => DEGRADED only, never UNHEALTHY; reads the last cycle's sample, no I/O; #2219
    def _collect_cleanup_fd_usage_failures(self) -> Tuple[bool, bool, List[str]]:
        try:
            lifecycle = getattr(
                _app_state_for_health(), "global_lifecycle_manager", None
            )
            if lifecycle is None:
                return False, False, []
            reasons = lifecycle.cleanup_manager.fd_usage_health_reasons()
        except Exception as exc:
            reasons = [
                f"File descriptor usage health collection failed: {type(exc).__name__}"
            ]
        return bool(reasons), False, reasons

    def _read_fleet_migration_unrecoverable_aliases(self) -> List[str]:
        """
        Read every golden_alias currently recorded with the PERMANENT
        UNRECOVERABLE_FAILURE_CAUSE ("unrecoverable_corruption") in the
        fleet_migration_quarantine_state table (Bug #1486, written by
        quarantine.py's record_unrecoverable_corruption()).

        Raises on any DB error (including "table does not exist yet") --
        the caller is responsible for fail-open handling. Mirrors
        _read_golden_repo_reconcile_breaker_state's storage-mode
        branching.
        """
        if self.storage_mode == "postgres":
            if not self.postgres_dsn:
                return []
            import psycopg  # type: ignore

            with psycopg.connect(
                self.postgres_dsn, connect_timeout=PG_CONNECT_TIMEOUT_SECONDS
            ) as conn:
                rows = conn.execute(
                    "SELECT golden_alias FROM fleet_migration_quarantine_state "
                    "WHERE failure_cause = %s",
                    (UNRECOVERABLE_FAILURE_CAUSE,),
                ).fetchall()
        else:
            db_path = self.database_url.replace("sqlite:///", "")
            connection = DatabaseConnectionManager.get_instance(
                db_path
            ).get_connection()
            cursor = connection.cursor()
            try:
                cursor.execute(
                    "SELECT golden_alias FROM fleet_migration_quarantine_state "
                    "WHERE failure_cause = ?",
                    (UNRECOVERABLE_FAILURE_CAUSE,),
                )
                rows = cursor.fetchall()
            finally:
                cursor.close()

        return [row[0] for row in rows]

    _DEDUP_STATE_COLUMNS = (
        "golden_alias, duplicate_groups, records_before, records_deleted, "
        "winner_kept_groups, whole_group_deleted_groups, collection_total, "
        "first_dropped_at, dropped_at, cleared_at, cleared_reason"
    )

    @staticmethod
    def _normalize_dedup_timestamp(value: Any) -> Optional[str]:
        """Story #1560 R2: ISO-8601 UTC string regardless of backend --
        SQLite already returns a string; PostgreSQL's psycopg driver
        returns a native datetime for a TIMESTAMPTZ column. Mirrors
        get_golden_repo_reconcile_auto_heal_event()'s established
        normalization exactly (Issue #1383)."""
        if isinstance(value, datetime):
            return value.isoformat()
        if value is None:
            return None
        return str(value)

    def _read_fleet_migration_dedup_state_rows(self) -> List[Dict[str, Any]]:
        """
        Story #1560 AC13/AC14: read every CURRENTLY ACTIVE (uncleared,
        AC8) fleet_migration_dedup_state row.

        Raises on any DB error (including "table does not exist yet")
        -- the caller is responsible for fail-open handling. Mirrors
        _read_fleet_migration_unrecoverable_aliases's exact storage-mode
        branching.
        """
        if self.storage_mode == "postgres":
            if not self.postgres_dsn:
                return []
            import psycopg  # type: ignore

            with psycopg.connect(
                self.postgres_dsn, connect_timeout=PG_CONNECT_TIMEOUT_SECONDS
            ) as conn:
                rows = conn.execute(
                    f"SELECT {self._DEDUP_STATE_COLUMNS} "
                    f"FROM fleet_migration_dedup_state WHERE cleared_at IS NULL"
                ).fetchall()
        else:
            db_path = self.database_url.replace("sqlite:///", "")
            connection = DatabaseConnectionManager.get_instance(
                db_path
            ).get_connection()
            cursor = connection.cursor()
            try:
                cursor.execute(
                    f"SELECT {self._DEDUP_STATE_COLUMNS} "
                    f"FROM fleet_migration_dedup_state WHERE cleared_at IS NULL"
                )
                rows = cursor.fetchall()
            finally:
                cursor.close()

        return [
            {
                "golden_alias": row[0],
                "duplicate_groups": row[1],
                "records_before": row[2],
                "records_deleted": row[3],
                "winner_kept_groups": row[4],
                "whole_group_deleted_groups": row[5],
                "collection_total": row[6],
                "first_dropped_at": self._normalize_dedup_timestamp(row[7]),
                "dropped_at": self._normalize_dedup_timestamp(row[8]),
                "cleared_at": self._normalize_dedup_timestamp(row[9]),
                "cleared_reason": row[10],
            }
            for row in rows
        ]

    def _collect_fleet_migration_dedup_failures(self) -> Tuple[bool, bool, List[str]]:
        """
        Story #1560 AC15: surface a repo with dropped duplicate records
        as a DEGRADED health signal -- ALWAYS, regardless of the loss
        ratio (maintainer decision 5: "mark it DEGRADED as soon as the
        condition exists"). Mirrors
        _collect_fleet_migration_unrecoverable_failures()'s exact
        fail-open contract.

        Fail-open: any error reading the table (including "table does
        not exist yet" on a fresh install) is treated as "nothing to
        report".
        """
        try:
            rows = self._read_fleet_migration_dedup_state_rows()
        except Exception as exc:
            logger.debug("Fleet-migration dedup-state health check skipped: %s", exc)
            return False, False, []

        if not rows:
            return False, False, []

        reasons = []
        for row in sorted(rows, key=lambda r: r["golden_alias"]):
            collection_total = row["collection_total"] or 0
            records_deleted = row["records_deleted"] or 0
            loss_ratio = (
                records_deleted / collection_total if collection_total > 0 else 0.0
            )
            reasons.append(
                f"Fleet migration: repo '{row['golden_alias']}' dropped "
                f"{records_deleted} duplicate record(s) out of "
                f"{collection_total} (loss ratio {loss_ratio:.4%}) -- "
                f"index completeness affected, repo remains fully "
                f"queryable (Story #1560)."
            )
        return True, False, reasons

    def _reconcile_fleet_migration_quarantine_state(self) -> None:
        """
        Bug #1564: re-validate and reap stale fleet-migration quarantine
        rows BEFORE this health check reports (or, via the SAME shared
        persisted backend, before FleetMigrationScheduler's next tick
        skips) based on them.

        HealthCheckService holds no `golden_repo_manager` reference by
        design (a minimal, self-contained /health surface) -- the
        manager is resolved here via the module-level
        `get_golden_repo_manager()` accessor (app.state). This must
        degrade gracefully (log at DEBUG, do nothing) when the server
        has not finished starting up yet, or in a unit-test context
        that never wired `app.state.golden_repo_manager` -- /health
        must remain resilient regardless.
        """
        if health_writes_stopped():
            return
        try:
            from code_indexer.server.repositories.golden_repo_manager import (
                get_golden_repo_manager,
            )

            state = _health_app_state.get()
            golden_repo_manager = (
                getattr(state, "golden_repo_manager", None)
                if state is not None
                else get_golden_repo_manager()
            )
            if golden_repo_manager is None:
                return
        except Exception as exc:
            logger.debug(
                "Bug #1564: fleet-migration quarantine reconciliation "
                "skipped -- golden_repo_manager unavailable: %s",
                exc,
            )
            return

        try:
            reconcile_stale_quarantine_rows(golden_repo_manager)
        except Exception as exc:  # pragma: no cover -- defense in depth
            logger.warning(
                "Bug #1564: fleet-migration quarantine reconciliation "
                "failed unexpectedly -- /health will report the PRE-"
                "reconciliation state this cycle: %s",
                exc,
            )

    def _collect_fleet_migration_unrecoverable_failures(
        self,
    ) -> Tuple[bool, bool, List[str]]:
        """
        Bug #1486 High Finding 4: surface a permanently-unrecoverable
        fleet-migration repo (chunks.db corrupt, legacy source already
        gone) as a DEGRADED health signal, mirroring
        _collect_golden_repo_reconcile_breaker_failures() (Bug #1382) --
        the same established pattern for "something has been wrong for a
        while and needs an admin to notice", reusing the EXISTING
        /health failure_reasons surface rather than inventing a new
        alerting mechanism.

        Fail-open: any error reading the table (including "table does
        not exist yet" on a fresh install, or the DB not being ready) is
        treated as "nothing to report" -- this is a best-effort
        visibility aid, never a source of false health alarms.

        Bug #1564: BEFORE reading, re-validates and reaps stale
        quarantine rows (see `_reconcile_fleet_migration_quarantine_
        state()`) -- otherwise a manually/out-of-band repaired repo, or
        one whose golden repo no longer exists, stays permanently
        reported here.
        """
        self._reconcile_fleet_migration_quarantine_state()

        try:
            aliases = self._read_fleet_migration_unrecoverable_aliases()
        except Exception as exc:
            logger.debug(
                "Fleet-migration unrecoverable-corruption health check skipped: %s",
                exc,
            )
            return False, False, []

        if not aliases:
            return False, False, []

        alias_list = ", ".join(sorted(aliases))
        return (
            True,
            False,
            [
                f"Fleet migration: {len(aliases)} golden repo(s) "
                f"permanently UNRECOVERABLE (chunks.db corrupt, legacy "
                f"source already gone) -- requires manual data recovery: "
                f"{alias_list} (Bug #1486)."
            ],
        )

    def _read_golden_repo_reconcile_auto_heal_event(
        self,
    ) -> Optional[Dict[str, Any]]:
        """
        Read the golden-repo registry-reconcile auto-heal event's persisted
        trace (Issue #1383), written by golden_repo_reconciler.py via
        GoldenRepoMetadataSqliteBackend/PostgresBackend after a confirmed
        circuit-breaker auto-removal actually succeeds.

        Raises on any DB error (including "table does not exist yet") --
        the caller is responsible for fail-open handling. Mirrors
        _read_golden_repo_reconcile_breaker_state's storage-mode
        branching.
        """
        if self.storage_mode == "postgres":
            if not self.postgres_dsn:
                return None
            import psycopg  # type: ignore

            with psycopg.connect(
                self.postgres_dsn, connect_timeout=PG_CONNECT_TIMEOUT_SECONDS
            ) as conn:
                row = conn.execute(
                    "SELECT removed_aliases, occurred_at FROM "
                    "golden_repo_reconcile_auto_heal_event WHERE id = 1"
                ).fetchone()
        else:
            db_path = self.database_url.replace("sqlite:///", "")
            connection = DatabaseConnectionManager.get_instance(
                db_path
            ).get_connection()
            cursor = connection.cursor()
            try:
                cursor.execute(
                    "SELECT removed_aliases, occurred_at FROM "
                    "golden_repo_reconcile_auto_heal_event WHERE id = 1"
                )
                row = cursor.fetchone()
            finally:
                cursor.close()

        if row is None:
            return None
        removed_aliases_raw, occurred_at = row
        removed_aliases = [a for a in (removed_aliases_raw or "").split(",") if a]
        return {"removed_aliases": removed_aliases, "occurred_at": occurred_at}

    def get_golden_repo_reconcile_auto_heal_event(self) -> Optional[Dict[str, Any]]:
        """
        Issue #1383: independently queryable, INFORMATIONAL-ONLY surface
        for discovering the most recent confirmed golden-repo reconcile
        auto-removal event after the fact.

        This deliberately does NOT feed into _calculate_overall_status /
        failure_reasons -- unlike
        _collect_golden_repo_reconcile_breaker_failures() (a CURRENT,
        unresolved condition), this reports a HISTORICAL event that has
        already been resolved by the auto-removal itself. Reporting it as
        DEGRADED would mislabel an already-fixed situation as an ongoing
        problem. It exists purely so an operator who wasn't watching
        /health in real time can still discover, without log-searching,
        that an automatic mass-removal occurred and which repos were
        affected.

        Fail-open: any error (including "table does not exist yet" on a
        fresh install) returns None rather than raising.
        """
        try:
            event = self._read_golden_repo_reconcile_auto_heal_event()
        except Exception as exc:
            logger.debug("Golden-repo reconcile auto-heal event read skipped: %s", exc)
            return None

        if event is None:
            return event

        # Normalize occurred_at to a JSON-serializable ISO string regardless
        # of backend: SQLite already stores/returns an ISO string, while
        # PostgreSQL's psycopg driver returns a native datetime object for a
        # TIMESTAMPTZ column. This method is now surfaced directly on the
        # /health response payload (Issue #1383 Finding 1 remediation), so
        # both backends must produce the same representation there.
        occurred_at = event.get("occurred_at")
        if isinstance(occurred_at, datetime):
            event["occurred_at"] = occurred_at.isoformat()

        return event

    @staticmethod
    def _order_dedup_rows_for_health(
        rows: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Story #1560 AC16/AC17/R3: explicit, backend-agnostic ordering
        -- (dropped_at DESC, alias ASC), NULL dropped_at sorted LAST
        regardless of backend. Done in PYTHON (never a SQL ORDER BY) so
        PostgreSQL's and SQLite's differing NULL-ordering semantics can
        never cause the two backends to disagree. ISO-8601 strings sort
        lexicographically in chronological order, so a plain string
        sort with reverse=True achieves DESC; pre-sorting by alias first
        gives the ASC tie-break (stable sort preserves it)."""
        with_ts = sorted(
            (r for r in rows if r.get("dropped_at")),
            key=lambda r: r["golden_alias"],
        )
        with_ts.sort(key=lambda r: r["dropped_at"], reverse=True)
        without_ts = sorted(
            (r for r in rows if not r.get("dropped_at")),
            key=lambda r: r["golden_alias"],
        )
        return with_ts + without_ts

    @staticmethod
    def _dedup_row_to_health_entry(row: Dict[str, Any]) -> Dict[str, Any]:
        """Story #1560 AC14: per-repo health entry with an explicit
        loss_ratio and incomplete=True flag (Messi #13 anti-silent-
        failure -- a healthy HTTP status must never imply complete
        search coverage)."""
        collection_total = row["collection_total"] or 0
        records_deleted = row["records_deleted"] or 0
        loss_ratio = records_deleted / collection_total if collection_total > 0 else 0.0
        return {
            "golden_alias": row["golden_alias"],
            "records_deleted": records_deleted,
            "collection_total": collection_total,
            "loss_ratio": loss_ratio,
            "incomplete": True,
            "dropped_at": row.get("dropped_at"),
        }

    def get_fleet_migration_dedup_state_summary(self) -> Optional[Dict[str, Any]]:
        """
        Story #1560 AC13/AC14/AC16/AC17: independently queryable /health
        surface for duplicate-point-id auto-resolution outcomes.

        Returns None on any read error (fail-open) or when there are NO
        currently-active (uncleared) rows -- distinct from an empty
        dict, so a caller can tell "nothing to report" from "the
        feature reported zero repos".
        """
        try:
            rows = self._read_fleet_migration_dedup_state_rows()
        except Exception as exc:
            logger.debug("Fleet-migration dedup-state summary read skipped: %s", exc)
            return None

        if not rows:
            return None

        ordered = self._order_dedup_rows_for_health(rows)
        bounded = ordered[:FLEET_MIGRATION_DEDUP_STATE_MAX_ENTRIES]
        repos = [self._dedup_row_to_health_entry(row) for row in bounded]

        return {"affected_total": len(rows), "repos": repos}

    def _check_storage_health(self) -> ServiceHealthInfo:
        """
        Check storage system health and availability.

        Returns:
            Storage service health information
        """
        start_time = time.time()

        try:
            # Check disk space (use percentage for consistency with multi-volume checks)
            # Note: memory/RAM is NOT checked here — it is reported separately by
            # _collect_resource_failures() to avoid duplicate "Storage: High memory usage"
            # entries in failure_reasons (Bug #737).
            # v10.4.10 (#71): use the data directory volume, not root, so the
            # health badge reflects the actual data volume filling up.
            data_path = "/"
            try:
                from code_indexer.server.services.config_service import (
                    get_config_service,
                )

                config = get_config_service().get_config()
                candidate = getattr(config, "server_dir", None) or "/"
                if os.path.isdir(candidate):
                    data_path = candidate
                else:
                    logger.debug(
                        "Storage health: server_dir '%s' is not a directory, "
                        "falling back to '/'",
                        candidate,
                    )
            except RuntimeError as exc:
                # Config service not yet initialized (common at early startup);
                # fall back to root volume.
                logger.debug(
                    "Storage health: config not available, falling back to '/': %s", exc
                )
            except Exception as exc:
                # Unexpected error resolving config; log at warning so operators
                # can investigate misconfiguration while the check still proceeds.
                logger.warning(
                    "Storage health: unexpected error resolving data_path, "
                    "falling back to '/': %s",
                    exc,
                )
            disk_usage = psutil.disk_usage(data_path)
            free_space_gb = disk_usage.free / (1024**3)
            disk_used_percent = disk_usage.percent

            response_time = int((time.time() - start_time) * 1000)

            # Determine status based on disk usage only
            if disk_used_percent < DISK_WARNING_THRESHOLD_PERCENT:
                status = HealthStatus.HEALTHY
            elif disk_used_percent < DISK_CRITICAL_THRESHOLD_PERCENT:
                status = HealthStatus.DEGRADED
            else:
                status = HealthStatus.UNHEALTHY

            error_message = None
            if disk_used_percent >= DISK_WARNING_THRESHOLD_PERCENT:
                error_message = f"Low disk space: {disk_used_percent:.0f}% used ({free_space_gb:.1f}GB free)"

            return ServiceHealthInfo(
                status=status,
                response_time_ms=response_time,
                error_message=error_message,
            )

        except Exception as e:
            response_time = int((time.time() - start_time) * 1000)
            logger.error(
                format_error_log(
                    "GIT-GENERAL-043",
                    f"Storage health check failed: {e}",
                )
            )

            return ServiceHealthInfo(
                status=HealthStatus.UNHEALTHY,
                response_time_ms=response_time,
                error_message=str(e),
            )

    def _resolve_golden_repos_dir(self) -> Optional[str]:
        """
        Resolve the golden-repos directory path (Bug #1433), reusing the
        SAME app.state.golden_repos_dir resolution already established by
        stats_service._get_golden_repos_dir() / mcp/handlers/_utils.py --
        never a third path-resolution variant.

        Returns None when not yet configured (fresh install, or a unit/CLI
        test context where the server never went through startup). This is
        explicitly NOT a failure -- callers must skip the probe entirely,
        mirroring the RuntimeError-fallback pattern _check_storage_health()
        already uses for its own config-service lookup.
        """
        try:
            golden_repos_dir = getattr(
                _app_state_for_health(), "golden_repos_dir", None
            )
        except Exception as exc:
            logger.debug(
                "Golden-repos storage health check skipped: could not "
                "resolve golden_repos_dir: %s",
                exc,
            )
            return None

        if not golden_repos_dir:
            logger.debug(
                "Golden-repos storage health check skipped: "
                "golden_repos_dir not yet configured in app.state."
            )
            return None

        return str(golden_repos_dir)

    def _probe_golden_repos_dir_readable(
        self, golden_repos_dir: str
    ) -> Tuple[bool, Optional[str]]:
        """
        Bounded-timeout readability probe for the golden-repos directory
        (Bug #1433).

        A hard-hung NFS mount's stat()/readdir() syscall can block
        indefinitely in uninterruptible D-state -- a same-process thread
        stuck there cannot be interrupted or killed and would leak forever.
        Running the probe as a subprocess (killable) genuinely bounds it, so
        /health can never hang past a fixed budget regardless of the
        underlying mount's state.

        Returns (is_readable, error_message). Never raises.
        """
        try:
            result = subprocess.run(
                [
                    "timeout",
                    f"{GOLDEN_REPOS_HEALTH_TIMEOUT_SECONDS}s",
                    "ls",
                    golden_repos_dir,
                ],
                capture_output=True,
                timeout=GOLDEN_REPOS_HEALTH_TIMEOUT_SECONDS
                + GOLDEN_REPOS_HEALTH_SUBPROCESS_GRACE_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return False, (
                f"golden-repos directory '{golden_repos_dir}' did not "
                f"respond within {GOLDEN_REPOS_HEALTH_TIMEOUT_SECONDS}s "
                "(possible hung mount)"
            )
        except OSError as exc:
            return False, f"golden-repos directory probe failed: {exc}"

        if result.returncode == GOLDEN_REPOS_TIMEOUT_EXIT_CODE:
            return False, (
                f"golden-repos directory '{golden_repos_dir}' timed out "
                f"after {GOLDEN_REPOS_HEALTH_TIMEOUT_SECONDS}s (possible "
                "hung mount)"
            )

        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="replace").strip()
            return False, (
                f"golden-repos directory '{golden_repos_dir}' not "
                f"readable: {stderr or f'exit code {result.returncode}'}"
            )

        return True, None

    def _collect_golden_repos_storage_failures(
        self,
    ) -> Tuple[bool, bool, List[str]]:
        """
        Bug #1433: fold a bounded-timeout golden-repos-directory readability
        probe into /health's DEGRADED/UNHEALTHY signal.

        During a real staging incident, a node whose CoW/NFS storage host
        was down kept reporting /health -> healthy (DB connectivity was
        fine; the generic storage check only looks at root-volume disk
        space %) while every real query failed with
        "[Errno 5] Input/output error" reading golden-repos. This check
        closes that gap.

        Skips (returns no failure) when golden_repos_dir is not yet
        configured -- fresh install / test context -- never a false
        UNHEALTHY signal.
        """
        golden_repos_dir = self._resolve_golden_repos_dir()
        if golden_repos_dir is None:
            return False, False, []

        is_readable, error_message = self._probe_golden_repos_dir_readable(
            golden_repos_dir
        )
        if is_readable:
            return False, False, []

        return False, True, [f"Golden repos storage: {error_message}"]

    def _get_system_info(self) -> SystemHealthInfo:
        """
        Get current system resource information with interval-averaged metrics.

        CPU, disk I/O, and network I/O are calculated as interval averages
        between calls rather than spot readings, providing more meaningful
        performance metrics for dashboard display.

        Returns:
            System health information with interval-averaged I/O rates
        """
        current_time = time.time()

        # Get memory usage
        memory = psutil.virtual_memory()
        memory_percent = memory.percent

        # Get CPU usage - interval=None for interval-averaged measurement
        # This returns the average CPU usage since the last call (or 0.0 on first call)
        cpu_percent = psutil.cpu_percent(interval=None)

        # Get disk space (AC5: Complete disk metrics with used/free and percentages)
        disk_usage = psutil.disk_usage("/")
        free_space_gb = disk_usage.free / (1024**3)
        used_space_gb = disk_usage.used / (1024**3)
        # psutil provides percent as used percentage
        disk_used_percent = disk_usage.percent
        disk_free_percent = 100.0 - disk_used_percent

        # Calculate disk I/O rates (KB/s) from counter diffs
        disk_counters = psutil.disk_io_counters()
        disk_read_kb_s = 0.0
        disk_write_kb_s = 0.0

        if (
            self._last_disk_counters is not None
            and self._last_disk_time is not None
            and disk_counters is not None
        ):
            elapsed = current_time - self._last_disk_time
            if elapsed > 0:
                bytes_read_diff = (
                    disk_counters.read_bytes - self._last_disk_counters.read_bytes
                )
                bytes_write_diff = (
                    disk_counters.write_bytes - self._last_disk_counters.write_bytes
                )
                disk_read_kb_s = (bytes_read_diff / 1024) / elapsed
                disk_write_kb_s = (bytes_write_diff / 1024) / elapsed

        # Update disk state for next call
        self._last_disk_counters = disk_counters
        self._last_disk_time = current_time

        # Calculate network I/O rates (KB/s) from counter diffs
        net_counters = psutil.net_io_counters()
        net_rx_kb_s = 0.0
        net_tx_kb_s = 0.0

        if (
            self._last_net_counters is not None
            and self._last_net_time is not None
            and net_counters is not None
        ):
            elapsed = current_time - self._last_net_time
            if elapsed > 0:
                bytes_recv_diff = (
                    net_counters.bytes_recv - self._last_net_counters.bytes_recv
                )
                bytes_sent_diff = (
                    net_counters.bytes_sent - self._last_net_counters.bytes_sent
                )
                net_rx_kb_s = (bytes_recv_diff / 1024) / elapsed
                net_tx_kb_s = (bytes_sent_diff / 1024) / elapsed

        # Update network state for next call
        self._last_net_counters = net_counters
        self._last_net_time = current_time

        # Get active job count
        active_jobs = self._get_active_jobs_count()

        # Get all mounted volumes
        volumes = self._get_mounted_volumes()

        # Process-specific metrics (Story #358)
        process = psutil.Process(os.getpid())
        process_rss_mb = process.memory_info().rss / BYTES_PER_MB

        swap = psutil.swap_memory()
        swap_used_mb = swap.used / BYTES_PER_MB
        swap_total_mb = swap.total / BYTES_PER_MB

        # Index memory from caches (HNSW heap + FTS mmap) - direct call avoids
        # race condition where SystemMetricsCollector background cache stays at 0.0
        from ..cache import get_total_index_memory_mb

        index_memory_mb = get_total_index_memory_mb()

        return SystemHealthInfo(
            memory_usage_percent=memory_percent,
            cpu_usage_percent=cpu_percent,
            active_jobs=active_jobs,
            disk_free_space_gb=free_space_gb,
            disk_used_space_gb=used_space_gb,
            disk_free_percent=disk_free_percent,
            disk_used_percent=disk_used_percent,
            disk_read_kb_s=disk_read_kb_s,
            disk_write_kb_s=disk_write_kb_s,
            net_rx_kb_s=net_rx_kb_s,
            net_tx_kb_s=net_tx_kb_s,
            volumes=volumes,
            process_rss_mb=process_rss_mb,
            index_memory_mb=index_memory_mb,
            swap_used_mb=swap_used_mb,
            swap_total_mb=swap_total_mb,
        )

    def _collect_database_failures(
        self, database_health: List[DatabaseHealthResult]
    ) -> Tuple[bool, bool, List[str]]:
        """
        Check all database health and collect failures (Story #727 AC1).

        Args:
            database_health: List of DatabaseHealthResult from DatabaseHealthService

        Returns:
            Tuple of (has_warning, has_error, failure_reasons)
        """
        reasons: List[str] = []
        has_warning = False
        has_error = False

        for db_result in database_health:
            if db_result.status == DatabaseHealthStatus.ERROR:
                has_error = True
                for check_name, check in db_result.checks.items():
                    if not check.passed:
                        reasons.append(
                            f"{db_result.display_name} DB: {check.error_message or check_name}"
                        )
                        break
            elif db_result.status == DatabaseHealthStatus.WARNING:
                has_warning = True
                for check_name, check in db_result.checks.items():
                    if not check.passed:
                        reasons.append(
                            f"{db_result.display_name} DB: {check.error_message or check_name}"
                        )
                        break

        return has_warning, has_error, reasons

    def _collect_volume_failures(
        self, volumes: List[VolumeInfo]
    ) -> Tuple[bool, bool, List[str]]:
        """
        Check all volumes for low disk space (Story #727 AC2).

        Args:
            volumes: List of VolumeInfo from _get_mounted_volumes()

        Returns:
            Tuple of (has_warning, has_error, failure_reasons)
        """
        reasons: List[str] = []
        has_warning = False
        has_error = False

        for volume in volumes:
            # Use percentage-based thresholds (fixes false positives on small volumes like /boot)
            if volume.used_percent >= DISK_CRITICAL_THRESHOLD_PERCENT:
                has_error = True
                reasons.append(
                    f"Volume {volume.mount_point}: {volume.used_percent:.0f}% used ({volume.free_gb:.1f}GB free)"
                )
            elif volume.used_percent >= DISK_WARNING_THRESHOLD_PERCENT:
                has_warning = True
                reasons.append(
                    f"Volume {volume.mount_point}: {volume.used_percent:.0f}% used ({volume.free_gb:.1f}GB free)"
                )

        return has_warning, has_error, reasons

    def _collect_resource_failures(
        self, memory_percent: float, cpu_percent: float
    ) -> Tuple[bool, bool, List[str]]:
        """
        Check RAM and CPU thresholds (Story #727 AC3, AC4).

        Args:
            memory_percent: Current memory usage percentage
            cpu_percent: Current CPU usage percentage

        Returns:
            Tuple of (has_warning, has_error, failure_reasons)
        """
        reasons: List[str] = []
        has_warning = False
        has_error = False

        # AC3: RAM thresholds
        if memory_percent >= MEMORY_CRITICAL_THRESHOLD:
            has_error = True
            reasons.append(f"RAM: {memory_percent:.0f}%")
        elif memory_percent >= MEMORY_WARNING_THRESHOLD:
            has_warning = True
            reasons.append(f"RAM: {memory_percent:.0f}%")

        # AC4: CPU sustained thresholds
        cpu_degraded, cpu_unhealthy = self._check_cpu_sustained(cpu_percent)
        if cpu_unhealthy:
            has_error = True
            reasons.append(f"CPU: {cpu_percent:.0f}% sustained >60s")
        elif cpu_degraded:
            has_warning = True
            reasons.append(f"CPU: {cpu_percent:.0f}% sustained >30s")

        return has_warning, has_error, reasons

    def _check_cpu_sustained(self, current_cpu: float) -> Tuple[bool, bool]:
        """
        Check if CPU >95% for sustained periods (Story #727 AC4).

        Tracks CPU history over rolling 60-second window and checks:
        - 30+ seconds sustained >95% = degraded
        - 60+ seconds sustained >95% = unhealthy

        Thread-safe: Uses lock to protect _cpu_history from concurrent access.

        Args:
            current_cpu: Current CPU percentage reading

        Returns:
            Tuple of (is_degraded, is_unhealthy)
        """
        now = time.time()

        with self._cpu_history_lock:
            # Add current reading to history
            self._cpu_history.append((now, current_cpu))

            # Prune entries older than 60 seconds
            self._cpu_history = [(t, c) for t, c in self._cpu_history if now - t <= 60]

            # Safety limit to prevent unbounded growth
            if len(self._cpu_history) > MAX_CPU_HISTORY_SIZE:
                self._cpu_history = self._cpu_history[-MAX_CPU_HISTORY_SIZE:]

            # Take snapshot for analysis outside lock
            history_snapshot = list(self._cpu_history)

        # Analysis proceeds outside lock using snapshot
        if len(history_snapshot) < MIN_CPU_READINGS_FOR_DEGRADED:
            return False, False

        # Check readings in last 30 seconds
        readings_30s = [c for t, c in history_snapshot if now - t <= 30]
        # Check readings in last 60 seconds (already pruned to 60s max)
        readings_60s = [c for t, c in history_snapshot]

        # Degraded: CPU >95% sustained for 30+ seconds
        is_degraded = len(readings_30s) >= MIN_CPU_READINGS_FOR_DEGRADED and all(
            c > CPU_SUSTAINED_THRESHOLD for c in readings_30s
        )

        # Unhealthy: CPU >95% sustained for 60+ seconds
        is_unhealthy = len(readings_60s) >= MIN_CPU_READINGS_FOR_UNHEALTHY and all(
            c > CPU_SUSTAINED_THRESHOLD for c in readings_60s
        )

        return is_degraded, is_unhealthy

    def _calculate_overall_status(
        self,
        services: Dict[str, ServiceHealthInfo],
        system_info: SystemHealthInfo,
        database_health: List[DatabaseHealthResult],
        features: Optional[Dict[str, Any]] = None,
    ) -> Tuple[HealthStatus, List[str]]:
        """
        Calculate overall system health based on all indicators (Story #727).

        Args:
            services: Dictionary of service health information
            system_info: System resource information
            database_health: List of DatabaseHealthResult from DatabaseHealthService
            features: the ``features`` health block (feature add-ons); a
                report that is not healthy is DEGRADED only, never an error

        Returns:
            Tuple of (overall_status, failure_reasons)
        """
        failure_reasons: List[str] = []
        has_warning = False
        has_error = False

        # AC1: Database health
        db_warn, db_err, db_reasons = self._collect_database_failures(database_health)
        has_warning = has_warning or db_warn
        has_error = has_error or db_err
        failure_reasons.extend(db_reasons)

        # AC2: Volume health
        vol_warn, vol_err, vol_reasons = self._collect_volume_failures(
            system_info.volumes
        )
        has_warning = has_warning or vol_warn
        has_error = has_error or vol_err
        failure_reasons.extend(vol_reasons)

        # AC3 & AC4: RAM and CPU thresholds
        res_warn, res_err, res_reasons = self._collect_resource_failures(
            system_info.memory_usage_percent, system_info.cpu_usage_percent
        )
        has_warning = has_warning or res_warn
        has_error = has_error or res_err
        failure_reasons.extend(res_reasons)

        # Bug #1382: golden-repo registry-reconcile circuit-breaker
        # escalation (see module docstring in golden_repo_reconciler.py).
        grb_warn, grb_err, grb_reasons = (
            self._collect_golden_repo_reconcile_breaker_failures()
        )
        has_warning = has_warning or grb_warn
        has_error = has_error or grb_err
        failure_reasons.extend(grb_reasons)

        # Bug #1864: a failed local sweep startup is CURRENT and UNRESOLVED,
        # so escalate it alongside the reconcile-breaker and fleet-migration
        # failures.  It is not an auto_heal_event, which records history only.
        hos_warn, hos_err, hos_reasons = (
            self._collect_hnsw_orphan_sweep_startup_failures()
        )
        has_warning = has_warning or hos_warn
        has_error = has_error or hos_err
        failure_reasons.extend(hos_reasons)

        # SIEM delivery: DEGRADED only (err is always False by construction).
        siem_warn, _siem_err, siem_reasons = self._collect_siem_delivery_failures()
        has_warning = has_warning or siem_warn
        failure_reasons.extend(siem_reasons)

        # Story #2118: refresh embedding volume alarm -- DEGRADED only.
        isa_warn, _isa_err, isa_reasons = self._collect_index_spend_alarm_failures()
        has_warning = has_warning or isa_warn
        failure_reasons.extend(isa_reasons)

        refresh_warn, _refresh_err, refresh_reasons = self._collect_refresh_failures()
        has_warning = has_warning or refresh_warn
        failure_reasons.extend(refresh_reasons)

        # Feature add-ons (modular phase 4a): a report that is not healthy
        # (even "unhealthy") is DEGRADED only -- an add-on's trouble never
        # drains the node.
        feature_reasons = feature_degraded_reasons(features)
        has_warning = has_warning or bool(feature_reasons)
        failure_reasons.extend(feature_reasons)
        # Stored credentials needing re-entry -- DEGRADED only.
        scr_warn, _scr_err, scr_reasons = self._collect_stored_credential_failures()
        has_warning = has_warning or scr_warn
        failure_reasons.extend(scr_reasons)

        # Unusable catalog alias pointer -- DEGRADED only.
        cap_warn, _cap_err, cap_reasons = self._collect_catalog_pointer_failures()
        has_warning = has_warning or cap_warn
        failure_reasons.extend(cap_reasons)

        # Bug #2219: high descriptor usage throttles cleanup -- DEGRADED only.
        cfd_warn, _cfd_err, cfd_reasons = self._collect_cleanup_fd_usage_failures()
        has_warning = has_warning or cfd_warn
        failure_reasons.extend(cfd_reasons)

        # Bug #2114: search events dropped recently on this node -- DEGRADED
        # only (a full recording queue never drains a node).
        sed_reasons = search_event_drop_reasons(
            process_search_event_health(_health_app_state.get())
        )
        has_warning = has_warning or bool(sed_reasons)
        failure_reasons.extend(sed_reasons)

        # Bug #1539's cidx-meta conflict-resolution quarantine escalation
        # (Bug #1555 Defect B) is RETIRED: Bug #1555's root-cause fix made
        # CidxMetaBackupSync.sync() a plain mirror-push that can never
        # raise ConflictResolutionFailedError, so this condition can never
        # occur again -- see cidx_meta_backup/sync.py's module docstring.

        # Bug #1486 High Finding 4: fleet-migration permanent
        # unrecoverable-corruption escalation (see quarantine.py's
        # record_unrecoverable_corruption()/is_permanently_unrecoverable()).
        fmu_warn, fmu_err, fmu_reasons = (
            self._collect_fleet_migration_unrecoverable_failures()
        )
        has_warning = has_warning or fmu_warn
        has_error = has_error or fmu_err
        failure_reasons.extend(fmu_reasons)

        # Story #1560 AC15: duplicate-point-id auto-resolution outcome
        # escalation (maintainer decision 5 -- DEGRADED as soon as the
        # condition exists, unconditionally, regardless of loss ratio).
        fmd_warn, fmd_err, fmd_reasons = self._collect_fleet_migration_dedup_failures()
        has_warning = has_warning or fmd_warn
        has_error = has_error or fmd_err
        failure_reasons.extend(fmd_reasons)

        # Bug #1433: golden-repos storage readability (bounded-timeout
        # probe) -- see _collect_golden_repos_storage_failures() docstring.
        grs_warn, grs_err, grs_reasons = self._collect_golden_repos_storage_failures()
        has_warning = has_warning or grs_warn
        has_error = has_error or grs_err
        failure_reasons.extend(grs_reasons)

        # Check individual service statuses (database, storage services)
        # Issue #3: Add error messages to failure_reasons when services fail
        for name, svc in services.items():
            if svc.status == HealthStatus.UNHEALTHY:
                has_error = True
                if svc.error_message:
                    failure_reasons.append(f"{name.capitalize()}: {svc.error_message}")
            elif svc.status == HealthStatus.DEGRADED:
                has_warning = True
                if svc.error_message:
                    failure_reasons.append(f"{name.capitalize()}: {svc.error_message}")

        # Determine overall status
        if has_error:
            status = HealthStatus.UNHEALTHY
        elif has_warning:
            status = HealthStatus.DEGRADED
        else:
            status = HealthStatus.HEALTHY

        # Codex review Finding F8: whenever active Story #1560 dedup-state
        # reasons exist, RESERVE/PRIORITIZE them ahead of every other
        # category before truncating -- staging's real /health already
        # carries MAX_FAILURE_REASONS non-dedup reasons (2 volume-usage +
        # 1 fleet-migration-unrecoverable), so positional truncation
        # alone silently swallowed the dedup reason into "+N more" on
        # every observation, making it permanently invisible on /health.
        # `fmd_reasons` is `failure_reasons`'s own subset (Story #1560
        # AC15's block above), so this preserves every OTHER reason's
        # relative order unchanged -- only the dedup reasons move to the
        # front.
        if fmd_reasons:
            fmd_reason_set = set(fmd_reasons)
            failure_reasons = fmd_reasons + [
                reason for reason in failure_reasons if reason not in fmd_reason_set
            ]

        # AC5: Limit to MAX_FAILURE_REASONS with "+N more" indicator
        if len(failure_reasons) > MAX_FAILURE_REASONS:
            extra_count = len(failure_reasons) - MAX_FAILURE_REASONS
            failure_reasons = failure_reasons[:MAX_FAILURE_REASONS] + [
                f"+{extra_count} more"
            ]

        return status, failure_reasons

    def _get_mounted_volumes(self) -> list:
        """
        Get all mounted non-removable volumes.

        Filters out:
        - Virtual filesystems (tmpfs, devtmpfs, proc, sysfs, etc.)
        - Removable media (typically detected by mount options)
        - Network filesystems (nfs, cifs, smbfs)
        - Snap/loop mounts

        Returns:
            List of VolumeInfo for each real mounted volume
        """
        volumes = []

        # Filesystem types to exclude (virtual, network, removable)
        excluded_fstypes = {
            "tmpfs",
            "devtmpfs",
            "proc",
            "sysfs",
            "devpts",
            "securityfs",
            "cgroup",
            "cgroup2",
            "pstore",
            "debugfs",
            "hugetlbfs",
            "mqueue",
            "fusectl",
            "configfs",
            "binfmt_misc",
            "autofs",
            "tracefs",
            "nfs",
            "nfs4",
            "cifs",
            "smbfs",
            "squashfs",  # Snap packages
            "overlay",  # Docker overlays
            "fuse.snapfuse",
        }

        # Mount point prefixes to exclude
        excluded_prefixes = (
            "/snap/",
            "/sys/",
            "/proc/",
            "/dev/",
            "/run/",
        )

        try:
            partitions = psutil.disk_partitions(all=False)

            for partition in partitions:
                # Skip excluded filesystem types
                if partition.fstype.lower() in excluded_fstypes:
                    continue

                # Skip excluded mount point prefixes
                if partition.mountpoint.startswith(excluded_prefixes):
                    continue

                # Skip loop devices (snap packages, ISO mounts)
                if partition.device.startswith("/dev/loop"):
                    continue

                try:
                    usage = psutil.disk_usage(partition.mountpoint)
                    total_gb = usage.total / (1024**3)
                    used_gb = usage.used / (1024**3)
                    free_gb = usage.free / (1024**3)
                    used_percent = usage.percent
                    free_percent = 100.0 - used_percent

                    volumes.append(
                        VolumeInfo(
                            mount_point=partition.mountpoint,
                            device=partition.device,
                            fstype=partition.fstype,
                            total_gb=total_gb,
                            used_gb=used_gb,
                            free_gb=free_gb,
                            used_percent=used_percent,
                            free_percent=free_percent,
                        )
                    )
                except (PermissionError, OSError) as e:
                    # Skip volumes we can't access
                    logger.debug(
                        f"Cannot access volume {partition.mountpoint}: {e}",
                        extra={"correlation_id": get_correlation_id()},
                    )
                    continue

        except Exception as e:
            logger.warning(
                format_error_log(
                    "GIT-GENERAL-044",
                    f"Failed to get mounted volumes: {e}",
                )
            )

        # Include NFS golden repo volume when in cluster mode with mounted NFS
        _nfs_val = getattr(self, "_nfs_validator", None)
        if _nfs_val is not None:
            try:
                if _nfs_val.is_mounted():
                    nfs_mount_path = _nfs_val.get_mount_path()
                    usage = psutil.disk_usage(nfs_mount_path)
                    total_gb = usage.total / (1024**3)
                    used_gb = usage.used / (1024**3)
                    free_gb = usage.free / (1024**3)
                    used_percent = usage.percent
                    free_percent = 100.0 - used_percent

                    # Determine actual fstype from partition info; fall back to "nfs"
                    nfs_fstype = "nfs"
                    try:
                        for partition in psutil.disk_partitions(all=True):
                            if partition.mountpoint == nfs_mount_path:
                                nfs_fstype = partition.fstype
                                break
                    except Exception as fstype_err:
                        logger.debug(
                            f"Cannot determine NFS fstype, defaulting to 'nfs': {fstype_err}",
                            extra={"correlation_id": get_correlation_id()},
                        )

                    volumes.append(
                        VolumeInfo(
                            mount_point=nfs_mount_path,
                            device="Golden Repos (NFS)",
                            fstype=nfs_fstype,
                            total_gb=total_gb,
                            used_gb=used_gb,
                            free_gb=free_gb,
                            used_percent=used_percent,
                            free_percent=free_percent,
                        )
                    )
            except (PermissionError, OSError) as e:
                logger.debug(
                    f"Cannot access NFS golden repo volume: {e}",
                    extra={"correlation_id": get_correlation_id()},
                )

        return volumes

    def _get_active_jobs_count(self) -> int:
        """
        Get count of active background jobs.

        Queries the background job management system for active jobs.

        Returns:
            Number of active jobs
        """
        try:
            state = _health_app_state.get()
            if state is None:
                from ...server.app import background_job_manager
            else:
                background_job_manager = getattr(state, "background_job_manager", None)
            if background_job_manager:
                return background_job_manager.get_active_job_count()
        except Exception as e:
            logger.warning(
                format_error_log(
                    "GIT-GENERAL-045",
                    f"Failed to get active job count: {e}",
                )
            )

        # Return 0 if job manager not available or failed to query
        return 0


# Lazy singleton - initialized on first call to get_health_service()
# or on first import of the module-level `health_service` alias.
_health_service_instance: Optional[HealthCheckService] = None


def get_health_service(
    storage_mode: str = "sqlite",
    postgres_dsn: Optional[str] = None,
    # Any is intentional: no NFS validator protocol exists; duck-typed
    # contract requires only is_mounted() -> bool and get_mount_path() -> str.
    nfs_validator: Optional[Any] = None,
) -> HealthCheckService:
    """
    Get or create the singleton HealthCheckService instance.

    On first call, creates the instance with the given parameters.
    Subsequent calls return the existing instance regardless of parameters
    (call reset_health_service() to force re-creation in tests).

    Args:
        storage_mode: "sqlite" (default) or "postgres".
        postgres_dsn: PostgreSQL DSN required when storage_mode == "postgres".
        nfs_validator: Optional NFS validator for golden repo volume monitoring.
                      Duck-typed: must implement is_mounted() -> bool and
                      get_mount_path() -> str.

    Returns:
        The singleton HealthCheckService instance.
    """
    global _health_service_instance
    if _health_service_instance is None:
        _health_service_instance = HealthCheckService(
            storage_mode=storage_mode,
            postgres_dsn=postgres_dsn,
            nfs_validator=nfs_validator,
        )
    return _health_service_instance


def _reset_health_service_for_testing() -> None:
    """Reset the singleton for test isolation. Never call in production."""
    global _health_service_instance
    _health_service_instance = None


# Backward-compatible module-level alias.
# Callers that do `from .health_service import health_service` get the
# singleton on demand without needing to call get_health_service() explicitly.
class _LazyHealthServiceProxy:
    """Proxy that lazily forwards attribute access to get_health_service()."""

    def __getattr__(self, name: str):  # type: ignore[override]
        return getattr(get_health_service(), name)


health_service: Any = _LazyHealthServiceProxy()
