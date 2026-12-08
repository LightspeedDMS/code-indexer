"""The dependency-map repair writes cidx-meta (domain files, _domains.json,
_index.md) only while it holds the cidx-meta write lock itself.

Both repair doors -- the Web repair route and the scheduled auto-repair --
run through ``repair_under_catalog_admission``: it detects the map's health
and repairs it while holding the cidx-meta write lock as the dependency map,
and requests the catalog refresh once the repair is done. While any other
owner holds the lock -- cooperative or exclusive -- it refuses (retryable)
before writing anything: the repair rewrites map files in place, so unlike
the staged catalog writers it never writes under another holder.
"""

from __future__ import annotations

import logging
from pathlib import Path
from functools import partial
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    List,
    Optional,
    Protocol,
    Set,
    TypedDict,
)

if TYPE_CHECKING:
    from cidx_depmap._platform import (
        CidxMetaRefreshDebouncer,
        DependencyMapTrackingBackend,
        JobTracker,
        RefreshScheduler,
    )
    from cidx_depmap.server.dep_map_repair_executor import (
        DepMapRepairExecutor,
        RepairResult,
    )


logger = logging.getLogger(__name__)


class _LifecycleRepairService(Protocol):
    @property
    def _lifecycle_invoker(self) -> Optional[Callable[..., Any]]: ...

    @property
    def _job_tracker(self) -> Optional[JobTracker]: ...

    @property
    def _refresh_scheduler(self) -> Optional[RefreshScheduler]: ...

    @property
    def _lifecycle_debouncer(self) -> Optional[CidxMetaRefreshDebouncer]: ...

    def _find_broken_lifecycle_aliases(
        self, *, write_lock_acquired: bool
    ) -> List[str]: ...


class _GoldenRepoManager(Protocol):
    @property
    def golden_repos_dir(self) -> Optional[str | Path]: ...


class _LifecycleRepairOptions(TypedDict, total=False):
    lifecycle_invoker: Callable[..., Any]
    golden_repos_dir: Path
    lifecycle_job_tracker: JobTracker
    lifecycle_refresh_scheduler: RefreshScheduler
    lifecycle_debouncer: CidxMetaRefreshDebouncer
    lifecycle_scan: Callable[[], List[str]]


def lifecycle_repair_options(
    dep_map_service: Optional[_LifecycleRepairService],
    golden_repo_manager: Optional[_GoldenRepoManager],
) -> _LifecycleRepairOptions:
    invoker = (
        dep_map_service._lifecycle_invoker if dep_map_service is not None else None
    )
    golden = (
        golden_repo_manager.golden_repos_dir
        if golden_repo_manager is not None
        else None
    )
    tracker = dep_map_service._job_tracker if dep_map_service is not None else None
    scheduler = (
        dep_map_service._refresh_scheduler if dep_map_service is not None else None
    )
    debouncer = (
        dep_map_service._lifecycle_debouncer if dep_map_service is not None else None
    )
    if (
        invoker is None
        or golden is None
        or tracker is None
        or scheduler is None
        or debouncer is None
    ):
        missing = [
            slot
            for slot, value in (
                ("lifecycle_invoker", invoker),
                ("golden_repos_dir", golden),
                ("job_tracker", tracker),
                ("refresh_scheduler", scheduler),
                ("lifecycle_debouncer", debouncer),
            )
            if value is None
        ]
        logger.debug(
            "DepMap lifecycle repair disabled. Missing: %s", ", ".join(missing)
        )
        return {}
    assert dep_map_service is not None
    return {
        "lifecycle_invoker": invoker,
        "golden_repos_dir": Path(golden),
        "lifecycle_job_tracker": tracker,
        "lifecycle_refresh_scheduler": scheduler,
        "lifecycle_debouncer": debouncer,
        "lifecycle_scan": lambda: dep_map_service._find_broken_lifecycle_aliases(
            write_lock_acquired=True
        ),
    }


def lifecycle_failure_summary(result: RepairResult) -> Optional[str]:
    if result.status not in ("failed", "partial") or (
        not result.lifecycle_failures and result.lifecycle_error is None
    ):
        return None
    summaries = (
        [result.lifecycle_error_summary] if result.lifecycle_error_summary else []
    )
    if result.lifecycle_failures:
        aliases = []
        for alias, failure in sorted(result.lifecycle_failures.items()):
            error_class = failure["error_class"]
            aliases.append(
                f"{alias} ({error_class})" if error_class.isidentifier() else alias
            )
        summaries.append("Lifecycle repair failed for " + ", ".join(aliases))
    return ". ".join(summaries) or "Repair failed"


def repair_outcome(result: RepairResult) -> tuple[bool, Optional[str]]:
    failure_summary = lifecycle_failure_summary(result)
    if failure_summary is not None:
        return False, failure_summary
    if result.status in ("completed", "nothing_to_repair", "partial"):
        return True, None
    return False, "Repair failed"


def _detect_and_repair(
    executor: DepMapRepairExecutor,
    output_dir: Path,
    known_repos: Optional[Set[str]],
    tracking_backend: Optional[DependencyMapTrackingBackend],
) -> RepairResult:
    from cidx_depmap.server.dep_map_health_detector import (
        DepMapHealthDetector,
    )

    if tracking_backend is not None:
        try:
            tracking_backend.get_tracking()
            tracking_backend.update_tracking(status="running", error_message=None)
        except Exception as exc:
            logger.warning("Failed to update tracking backend to running: %s", exc)
    success = False
    error = "Repair failed"
    try:
        health_report = DepMapHealthDetector().detect(
            output_dir, known_repos=known_repos
        )
        result = executor.execute(output_dir, health_report)
        success, failure_summary = repair_outcome(result)
        error = failure_summary or error
        return result
    finally:
        if tracking_backend is not None:
            terminal_status = "completed" if success else "failed"
            try:
                tracking_backend.update_tracking(
                    status=terminal_status,
                    error_message=None if success else error,
                )
            except Exception as exc:
                logger.warning(
                    "Failed to update tracking backend to %s: %s", terminal_status, exc
                )


def repair_under_catalog_admission(
    dep_map_service: Any,
    executor: "DepMapRepairExecutor",
    output_dir: Path,
    known_repos: Optional[Set[str]],
    *,
    tracking_backend: Optional[DependencyMapTrackingBackend] = None,
) -> RepairResult:
    """Detect and repair the dependency map while holding the cidx-meta
    write lock as the dependency map. Raises, before anything is written,
    CatalogLockedExclusively while an exclusive owner holds the catalog and
    CatalogBusy while a cooperative one does (both retryable)."""
    from cidx_depmap._platform import run_admitted_dep_map_repair

    repair = partial(
        _detect_and_repair, executor, output_dir, known_repos, tracking_backend
    )
    refresh_scheduler = getattr(dep_map_service, "_refresh_scheduler", None)
    if refresh_scheduler is None:
        return repair()
    return run_admitted_dep_map_repair(refresh_scheduler, repair)
