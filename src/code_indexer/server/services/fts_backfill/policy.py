"""the FTS index-backfill policy + its cross-pod (POD_PULL) build executor.

The FTS backfill rides the DRY :class:`GoldenIndexBackfillReconciler`: the leader
scans + enqueues ONE ``fts_backfill_build`` job per missing repo, and — unlike the
SCIP reconcile, whose delegated sandbox build is a shared serialized bottleneck —
each job is a POD_PULL cross-pod-claimable row, so every pod claims DISTINCT repos
and runs the (cheap, local) tantivy build in PARALLEL. No collisions (DB-level
claim), full cluster utilization.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional

from code_indexer.global_repos import refresh_failure_recovery
from code_indexer.server.repositories.background_jobs import DuplicateJobError
from code_indexer.server.services.index_freshness import build_commit_is_current
from code_indexer.server.utils.index_command_layout import is_pod_local_repo
from code_indexer.services.indexing_lock import create_indexing_lock
from code_indexer.utils.index_store import index_root
from code_indexer.utils.subprocess_env import build_cidx_subprocess_env

from ..fts_index_builder import (
    FtsBuildStatus,
    ensure_fts_index,
    fts_backfill_skip_present,
    fts_index_present,
    FTS_INDEX_DIRNAME,
)

if TYPE_CHECKING:
    from code_indexer.global_repos.refresh_scheduler import RefreshScheduler
    from code_indexer.server.services.job_tracker import JobTracker

logger = logging.getLogger(__name__)

#: POD_PULL operation type for a single-repo FTS build (must match the dispatch key
#: and the POD_PULL_OPS membership — see background_jobs.POD_PULL_OPS).
FTS_BACKFILL_BUILD_OP = "fts_backfill_build"


_ATTEMPT_MARKER = ".fts_backfill_attempt"
_INDEX_WRITERS = (
    "add_golden_repo",
    "change_branch",
    "global_repo_refresh",
    "provider_index_add",
    "provider_temporal_index_rebuild",
    "remove_golden_repo",
    "rename_golden_repo",
    "semantic_backfill_reindex",
    "sync_repository",
)


def _backfill_blocker(
    repo_path: Path, alias: str, job_tracker: Optional[JobTracker]
) -> Optional[str]:
    if create_indexing_lock(index_root(repo_path)).is_held():
        return "indexing lock held"
    if job_tracker is not None:
        bare_alias = alias.removesuffix("-global")
        try:
            if job_tracker.has_active_repo_job(
                (bare_alias, f"{bare_alias}-global"), _INDEX_WRITERS, "add_index_"
            ):
                return "active repository job"
        except Exception as exc:
            logger.debug("FTS backfill could not read jobs for '%s': %s", alias, exc)
            return "job tracker unavailable"
    return None


def fts_backfill_build_executor(
    metadata: Dict[str, Any],
    _progress_callback: Optional[Callable[..., Any]] = None,
    *,
    job_tracker: Optional[JobTracker] = None,
) -> Dict[str, Any]:
    """Dispatch executor: build ONE golden repo's FTS index. Reconstructs the work
    purely from the pod-pull ``metadata`` row (repo_path + alias), so any pod that
    claims the job can run it. Reads its own subprocess env + timeout from config, so
    the executor is self-contained on the claiming pod.

    The heavy lifting (present-check, init-guard, SKIPPED-on-no-files marker, honest
    error detail) all live in :func:`ensure_fts_index` — unchanged by this refactor.
    """
    from code_indexer.server.services.config_service import get_config_service

    repo_path = Path(metadata["repo_path"])
    alias = metadata.get("alias") or repo_path.name
    from ..golden_index_backfill import delegated_store_disables_backfill

    disabled = delegated_store_disables_backfill("FTS")
    if disabled is not None:
        # A row queued before the switch to a delegated IndexStore: building
        # in place would change this pod's checkout without publishing it.
        logger.info("fts_backfill_build: '%s' not built: %s", alias, disabled)
        return {"status": "skipped", "alias": alias, "detail": disabled}
    blocked = _backfill_blocker(repo_path, alias, job_tracker)
    if blocked is not None:
        logger.debug("FTS backfill deferred for '%s': %s", alias, blocked)
        return {
            "status": FtsBuildStatus.DEFERRED.value,
            "alias": alias,
            "detail": blocked,
        }
    timeout: Optional[int] = None
    try:
        cfg = get_config_service().get_config().fts_backfill_sweep_config
        if cfg is not None:
            timeout = int(cfg.build_timeout_seconds)
    except Exception as exc:  # a config glitch must not block the build
        logger.warning("fts_backfill_build: config read failed, no timeout: %s", exc)

    repo_url, refresh_scheduler = _golden_repo_context(alias)
    local_content = is_pod_local_repo(repo_url, alias)
    outcome = ensure_fts_index(
        repo_path,
        alias=alias,
        subprocess_env=build_cidx_subprocess_env(),
        timeout=timeout,
        local_content=local_content,
        defer_on_lock_conflict=True,
    )
    # ^ order record cooldown after a real attempt; deferral leaves the next sweep eligible
    if outcome.status is not FtsBuildStatus.DEFERRED:
        try:
            marker = index_root(repo_path) / _ATTEMPT_MARKER
            marker.touch()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(
                "FTS backfill could not record attempt for '%s': %s", alias, exc
            )
    if outcome.status is FtsBuildStatus.REBUILT and local_content:
        _request_backfill_publication(alias, refresh_scheduler)
    return {
        "status": outcome.status.value,
        "alias": outcome.alias,
        "detail": outcome.detail,
    }


def _golden_repo_context(
    alias: str,
) -> tuple[Optional[str], Optional[RefreshScheduler]]:
    """Resolve the golden repo's URL and the local server's refresh scheduler."""
    try:
        from code_indexer.server.repositories.golden_repo_manager import (
            get_golden_repo_manager,
        )

        manager = get_golden_repo_manager()
        repo = manager.get_golden_repo(alias)
        return getattr(repo, "repo_url", None), getattr(
            manager, "_refresh_scheduler", None
        )
    except Exception as exc:  # the server's state, whatever it is
        logger.debug("fts_backfill_build: no repo_url for %s: %s", alias, exc)
        return None, None


def _request_backfill_publication(
    alias: str, scheduler: Optional[RefreshScheduler]
) -> None:
    if scheduler is None:
        logger.warning("fts_backfill_build: no refresh scheduler for '%s'", alias)
        return
    try:
        scheduler.trigger_refresh_for_repo(alias)
    except refresh_failure_recovery.RefreshDeferredError:
        return
    except DuplicateJobError as exc:
        # ^ hazard active refresh checks FTS before the build finishes => publication still owed
        refresh_failure_recovery.schedule_owed_retry(
            scheduler.golden_repo_metadata,
            exc.repo_alias,
            "publish FTS backfill",
            covered_generation=None,
        )


class FtsBackfillPolicy:
    """:class:`IndexBackfillPolicy` for FTS. Enqueues per-repo POD_PULL build jobs."""

    name = "fts"
    attempt_marker = _ATTEMPT_MARKER

    def __init__(
        self, background_job_manager: Any, *, job_tracker: Optional[JobTracker] = None
    ) -> None:
        self._bjm = background_job_manager
        self._job_tracker = job_tracker

    def is_present(self, repo_path: Path) -> bool:
        return fts_index_present(repo_path)

    def is_fresh(self, repo_path: Path) -> bool:
        # The shared .build_commit convention; SCIP uses the same marker with extra
        # rules of its own. An FTS rebuild is a cheap local tantivy build, so drift
        # is worth acting on as soon as it is observed.
        return build_commit_is_current(
            repo_path, repo_path / ".code-indexer" / FTS_INDEX_DIRNAME
        )

    def should_defer(self, alias: str, repo_path: Path) -> bool:
        blocked = _backfill_blocker(repo_path, alias, self._job_tracker)
        if blocked is None:
            return False
        logger.debug("FTS backfill deferred for '%s': %s", alias, blocked)
        return True

    def eligibility(self, repo_path: Path) -> Optional[Dict[str, Any]]:
        # A repo marked as having no indexable files (config/infra mirror) is a permanent
        # skip — not eligible. Everything else is eligible to attempt; whether it has files
        # is decided by the build itself (which re-marks it SKIPPED if not).
        if fts_backfill_skip_present(repo_path):
            return None
        return {"repo_path": str(repo_path), "alias": repo_path.name}

    def enqueue(self, alias: str, repo_path: Path, meta: Dict[str, Any]) -> bool:
        # metadata= makes the row pod-pull work-stealable; the callable is the
        # local-pool fallback (solo/CLI mode) — both run the same executor.
        try:
            self._bjm.submit_job(
                FTS_BACKFILL_BUILD_OP,
                lambda: fts_backfill_build_executor(
                    meta, job_tracker=self._job_tracker
                ),
                submitter_username="system",
                is_admin=True,
                repo_alias=alias,
                metadata=meta,
            )
        except DuplicateJobError:
            # A build for this repo is already pending/running (a prior cycle) — benign.
            logger.debug("fts_backfill: build for '%s' already queued; skipping", alias)
            return False
        return True
