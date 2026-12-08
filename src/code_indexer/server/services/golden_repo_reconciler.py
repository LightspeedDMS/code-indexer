"""
Golden Repo Registry Reconciler (Bug #1317).

Detects `golden_repos` registry rows -- PostgreSQL in cluster mode, SQLite
in solo mode -- whose on-disk clone is absent ("registry-orphans") and
removes them via the existing remove_golden_repo() cascade so the row, the
alias pointer file, and the global registry entry are all cleaned up
consistently. Without this, steady-state search keeps reporting confusing
per-repo "not found on filesystem" errors for rows that can never resolve.

This module deliberately does NOT re-implement removal/cascade logic
(Messi Rule #4, anti-duplication): remove_golden_repo() already handles a
missing on-disk clone gracefully (treats GoldenRepoNotFoundError as "nothing
to clean up on disk" and still removes the registry row, the alias pointer,
the global registry entry, and cascades to any activated repos), so
reconcile just needs to find the orphans and call it.

SAFETY (code-review hardening, Bug #1317 follow-up):

`get_actual_repo_path()` decides "absent" via `os.path.exists()`, which
swallows EVERY OSError (ENOENT, ESTALE, EIO, ETIMEDOUT, EACCES) and returns
False. This project has a documented reality
(project_nfs_host_down_hangs_systemd.md): when the CoW/NFS host node is
down, hard NFS mounts on other nodes go stale/hang, so `exists()` returns
False for EVERY repo -- indistinguishable from "all orphaned" at this
layer. A destructive sweep must never let mount health decide whether it
tears down the whole registry. Two guards defend against this:

1. A positive health check on `golden_repos_dir` itself before sweeping
   (`_golden_repos_dir_is_healthy`) -- skips the sweep entirely if the base
   directory is not a healthy, accessible directory.
2. A circuit-breaker (`ORPHAN_FRACTION_ABORT_THRESHOLD`): a real orphan set
   is always a small minority of the registry. If more than half of all
   registered repos resolve absent, the sweep aborts without deleting
   anything on the first occurrence -- that shape usually means an
   infra/mount problem, not orphans (see Bug #1382 below for the
   confirmation-based exception).

CIRCUIT-BREAKER CONFIRMATION (Bug #1382 follow-up):

A live staging incident showed the Bug #1317 circuit-breaker above has no
path to recovery: a genuine, persistent registry-orphan set (8/14 = 57%,
from a crash-recovery gap where the DB was restored but on-disk clones were
not) tripped the >50% threshold on EVERY restart for ~2 months, with only a
repeated log-only WARNING and no way to ever clean up. Two additions close
this gap without weakening the original protection:

1. Persisted, cross-restart confirmation counter
   (`golden_repo_reconcile_breaker_state` table -- SQLite solo /
   PostgreSQL cluster, via the SAME `_sqlite_backend` GoldenRepoManager
   already uses, Messi Rule #4 anti-duplication). Each high-ratio abort
   records a stable fingerprint (sorted, comma-joined) of the orphan-
   candidate alias set. If the SAME fingerprint is observed on
   `CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD` (3) CONSECUTIVE sweeps, each
   with a healthy `golden_repos_dir`, the sweep treats this as confirmed
   genuine orphans (not an infra blip) and proceeds with removal. A
   base-dir-unhealthy event (real infra flapping) or a normal within-
   threshold sweep resets the counter, so genuine NFS instability -- or an
   unstable/changing absent-repo set -- can never accumulate toward
   confirmation. This preserves the original safety: a one-off high-ratio
   event still aborts every time on first occurrence.
2. Health-check escalation (`HealthCheckService.
   _collect_golden_repo_reconcile_breaker_failures`): a currently-tripped
   breaker now surfaces as a DEGRADED `/health` `failure_reasons` entry
   immediately (not after months of silent restarts), reusing the existing
   admin-visible health surface rather than inventing a new alerting
   mechanism.

WALL-CLOCK OBSERVATION GATING (Bug #1382 follow-up, rolling-deploy hardening):

The confirmation counter above counts SWEEPS, not elapsed time. This
project's cluster does rolling deploys: node-1, node-2, and node-3 each
restart (and each run this sweep once at startup) within a few minutes of
each other. Without gating, that single rolling-deploy event alone reaches
3 "consecutive" confirmations -- collapsing what was designed to be
evidence "genuinely spread over real operational time" into "one restart
wave," a much weaker safety bar than intended. `_record_breaker_observation_with_time_gate`
closes this: a same-fingerprint observation is only persisted as a new
confirmation (and only increments the count) if at least
`MIN_BREAKER_OBSERVATION_GAP_SECONDS` has elapsed since the previously
recorded `last_observed_at`; an observation arriving sooner is treated as a
duplicate no-op (count and persisted state both left unchanged). A
DIFFERENT fingerprint, or the base-dir-unhealthy reset, are never gated --
only the same-fingerprint increment path is.

Additionally, a healthy repo (clone resolves) that is registered as
globally active but whose `-global` alias pointer file is missing (the
#1315 fallback symptom) is REPAIRED by re-writing the pointer -- never
deleted. This is the real steady-state cure for that symptom; #1315's
index_path fallback remains the safety net for anything reconcile does not
(yet) observe.

Finally, a single-flight guard (via the existing
`job_tracker.register_job_if_no_conflict` / `DuplicateJobError` cluster-
atomic gate, the same primitive already used by
`GoldenRepoManager._register_lifecycle_after_registration`) prevents every
uvicorn worker / cluster node from firing a duplicate sweep at startup.
When no `job_tracker` is wired (e.g. tests, solo CLI paths), the guard is
simply skipped -- the sweep itself is safe to run concurrently since
`remove_golden_repo()` already tolerates a second call for an alias another
worker already removed (raises, caught here as `orphans_failed`).
"""

import logging
import os
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from code_indexer.server.repositories.golden_repo_manager import (
    GoldenRepoManager,
    GoldenRepoNotFoundError,
)
from code_indexer.server.services.job_tracker import DuplicateJobError
from code_indexer.server.services.metadata_reader import read_current_commit

if TYPE_CHECKING:
    # Type-checking only: the Bug #1523 global-orphan pass annotates its
    # activator parameter precisely, while the RUNTIME import stays deferred
    # inside the function -- the same deferral the surrounding code already
    # uses for this class (see _run_sweep's Pass 3 and remove_golden_repo).
    from code_indexer.global_repos.global_activation import GlobalActivator

logger = logging.getLogger(__name__)

DEFAULT_RECONCILE_SUBMITTER = "system-reconcile"

# A real orphan set is always a small minority of the registry. Anything
# above this fraction is treated as an infra/mount problem, not orphans.
ORPHAN_FRACTION_ABORT_THRESHOLD = 0.5

# Bug #1382: number of CONSECUTIVE sweeps that must observe the SAME
# orphan-candidate set, each with a healthy golden_repos_dir, before the
# circuit-breaker treats a high absent-fraction as confirmed genuine
# orphans (rather than an infra/mount blip) and proceeds with removal
# despite exceeding ORPHAN_FRACTION_ABORT_THRESHOLD. See
# golden_repo_reconcile_breaker_state (sqlite_backends.py /
# golden_repo_metadata_backend.py) for the persisted cross-restart counter.
CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD = 3

# Bug #1382 rolling-deploy hardening: minimum wall-clock gap (seconds) that
# must elapse since the previously recorded observation before a
# same-fingerprint sweep is allowed to increment the consecutive-
# confirmation count. This project's cluster does rolling deploys where
# node-1/node-2/node-3 each restart (and each run this sweep once at
# startup) within minutes of each other; without this gate, one rolling
# deploy alone could reach CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD "consecutive"
# confirmations, collapsing what is supposed to be evidence "genuinely
# spread over real operational time" into "one restart wave." 30 minutes
# comfortably exceeds a typical multi-node rolling-restart window (minutes)
# while being negligible against the real cadence of genuinely separate
# restarts (hours/days) -- the actual historical incident this all traces
# back to (Bug #1382's staging incident) persisted for ~2 months.
MIN_BREAKER_OBSERVATION_GAP_SECONDS = 30 * 60

RECONCILE_OPERATION_TYPE = "golden_repo_reconcile_sweep"
RECONCILE_SWEEP_SENTINEL_ALIAS = "__golden_repo_reconcile_sweep__"


@dataclass
class ReconcileResult:
    """Summary of one reconcile pass over the golden_repos registry."""

    orphans_found: List[str] = field(default_factory=list)
    orphans_removed: List[str] = field(default_factory=list)
    orphans_failed: List[str] = field(default_factory=list)
    pointers_repaired: List[str] = field(default_factory=list)
    pointers_repair_failed: List[str] = field(default_factory=list)
    # healthy repos whose stale global_repos.index_path was repointed
    # to the actual on-disk clone path (and those whose repair failed).
    index_paths_repaired: List[str] = field(default_factory=list)
    index_paths_repair_failed: List[str] = field(default_factory=list)
    # Index staleness: healthy repos whose on-disk git HEAD has advanced past the
    # commit SHA recorded in their index metadata -- a stale index invisible
    # to the scheduler's normal change-detection cycle.
    stale_indexes_found: List[str] = field(default_factory=list)
    stale_indexes_refreshed: List[str] = field(default_factory=list)
    stale_indexes_failed: List[str] = field(default_factory=list)
    # Bug #1523: the REVERSE direction -- a live global-registry entry whose
    # `golden_repos` row is already gone. Distinct from orphans_* above,
    # which track rows whose on-disk clone is absent.
    global_orphans_found: List[str] = field(default_factory=list)
    global_orphans_removed: List[str] = field(default_factory=list)
    global_orphans_failed: List[str] = field(default_factory=list)
    healthy_count: int = 0
    aborted: bool = False
    abort_reason: Optional[str] = None
    # Bug #1382: circuit-breaker confirmation bookkeeping. Only meaningful
    # when the absent-fraction exceeded ORPHAN_FRACTION_ABORT_THRESHOLD this
    # sweep; 0 otherwise.
    circuit_breaker_consecutive_count: int = 0
    circuit_breaker_confirmed_proceed: bool = False
    # Content seam: registered repos with no index state on THIS pod while
    # content_backend='delegated'. The repository is with content-service, so
    # that absence is not evidence it is gone -- never treated as orphans.
    orphans_unconfirmed_delegated: List[str] = field(default_factory=list)


def _repositories_delegated(golden_repo_manager: Any) -> bool:
    """True when the repositories are not on this pod (content seam).

    Either the running server's backend or the manager's own says so. Only a
    real ``True`` from the manager counts, so a duck-typed stand-in keeps the
    local behaviour.
    """
    from code_indexer.server.startup.content_backend_wiring import (
        is_content_seam_delegated,
    )

    if is_content_seam_delegated():
        return True
    probe = getattr(golden_repo_manager, "repositories_are_delegated", None)
    return callable(probe) and probe() is True


def _get_breaker_backend(golden_repo_manager: GoldenRepoManager) -> Optional[Any]:
    """
    Resolve the shared golden-repo-metadata storage backend used to persist
    circuit-breaker confirmation state across restarts (Bug #1382).

    This is the SAME backend instance GoldenRepoManager already uses for its
    own registry rows (`_sqlite_backend` -- SQLite in solo mode, PostgreSQL
    in cluster mode via StorageFactory), reused here rather than inventing a
    new storage layer (Messi Rule #4: anti-duplication). Returns None if
    unavailable; callers degrade gracefully to "always treat as
    unconfirmed".
    """
    return getattr(golden_repo_manager, "_sqlite_backend", None)


def _record_breaker_observation(backend: Optional[Any], fingerprint: str) -> int:
    """
    Persist one high-ratio observation and return the resulting consecutive
    confirmation count (Bug #1382).

    Fails safe to 1 (i.e. "not yet confirmed") on any backend error or
    unavailability -- a bookkeeping failure must never silently grant
    confirmation to proceed with deletion.
    """
    if backend is None or not hasattr(backend, "record_reconcile_breaker_observation"):
        return 1
    try:
        return int(backend.record_reconcile_breaker_observation(fingerprint))
    except Exception as breaker_error:  # noqa: BLE001 -- best-effort bookkeeping
        logger.error(
            "Bug #1382 reconcile: failed to persist circuit-breaker "
            "observation: %s -- treating as unconfirmed (safe default).",
            breaker_error,
        )
        return 1


def _reset_breaker_state(backend: Optional[Any]) -> None:
    """
    Clear any persisted circuit-breaker confirmation state (Bug #1382).

    Called whenever a sweep sees evidence AGAINST the "stable persistent
    orphan set" hypothesis: a normal low-ratio sweep, or a base-directory
    health-check failure (real infra flapping voids prior confirmations --
    see module docstring).
    """
    if backend is None or not hasattr(backend, "reset_reconcile_breaker_state"):
        return
    try:
        backend.reset_reconcile_breaker_state()
    except Exception as reset_error:  # noqa: BLE001 -- best-effort bookkeeping
        logger.error(
            "Bug #1382 reconcile: failed to reset circuit-breaker state: %s",
            reset_error,
        )


def _record_auto_heal_event(backend: Optional[Any], removed_aliases: List[str]) -> None:
    """
    Persist a discoverable trace of a confirmed circuit-breaker auto-
    removal event (Issue #1383), so an operator who wasn't watching
    /health in real time can still discover after the fact that an
    automatic mass-removal occurred and which repos were affected -- this
    record deliberately survives the _reset_breaker_state() call that
    clears the confirmation counter.

    A no-op when there is nothing to record (empty removed_aliases) or the
    backend doesn't support it.

    Fail-soft: any backend error here must never affect the removal result
    that already happened -- this is a best-effort audit trail, not a gate
    on the removal itself.
    """
    if not removed_aliases:
        return
    if backend is None or not hasattr(backend, "record_reconcile_auto_heal_event"):
        return
    try:
        backend.record_reconcile_auto_heal_event(removed_aliases)
    except Exception as record_error:  # noqa: BLE001 -- best-effort bookkeeping
        logger.error(
            "Bug #1383 reconcile: failed to persist auto-heal event record: %s",
            record_error,
        )


def _parse_observed_at(value: Any) -> Optional[datetime]:
    """
    Normalize a persisted `last_observed_at` value into a tz-aware UTC
    datetime (Bug #1382 rolling-deploy hardening).

    The two backends store this differently: SQLite persists an
    ISO-8601 string (`datetime.now(timezone.utc).isoformat()`), while
    PostgreSQL persists a native `datetime` object. Both shapes must be
    handled here since the gating logic is backend-agnostic. Returns None
    on `None` input or an unparseable string -- callers treat that as "gap
    unknown" and must NOT gate on it (a parse failure must never silently
    block confirmation forever).
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return (
            parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        )
    return None


def _peek_breaker_state(backend: Optional[Any]) -> Optional[Dict[str, Any]]:
    """
    Read the currently persisted circuit-breaker state without recording a
    new observation (Bug #1382 rolling-deploy hardening).

    Fails safe to None (i.e. "no prior state") on any backend error or
    unavailability -- the caller falls through to recording a normal
    observation rather than silently granting/denying confirmation based on
    a bookkeeping failure.
    """
    if backend is None or not hasattr(backend, "get_reconcile_breaker_state"):
        return None
    try:
        return backend.get_reconcile_breaker_state()  # type: ignore[no-any-return]
    except Exception as peek_error:  # noqa: BLE001 -- best-effort bookkeeping
        logger.error(
            "Bug #1382 reconcile: failed to peek circuit-breaker state: %s "
            "-- treating as no prior state (safe default).",
            peek_error,
        )
        return None


def _record_breaker_observation_with_time_gate(
    backend: Optional[Any], fingerprint: str
) -> int:
    """
    Record a high-ratio observation, but only increment the persisted
    consecutive-confirmation count for a same-fingerprint observation when
    at least MIN_BREAKER_OBSERVATION_GAP_SECONDS has elapsed since the
    previously recorded observation (Bug #1382 rolling-deploy hardening).

    This closes a gap in the original Bug #1382 confirmation counter: a
    multi-node rolling deploy runs this sweep once per node, all within
    minutes of each other at startup, which could otherwise reach
    CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD "consecutive" confirmations from
    a single rolling-deploy event rather than genuinely time-separated
    incidents.

    A DIFFERENT fingerprint (or no prior state at all) is NEVER gated --
    the reset-to-1 / first-ever-observation behavior is unchanged. The gate
    applies ONLY to the same-fingerprint increment path, and only when the
    elapsed time since the prior observation is known and below the
    threshold; an unparseable/missing `last_observed_at` is treated as "gap
    unknown" and falls through to normal recording (never gates forever on
    a parse failure).
    """
    prior_state = _peek_breaker_state(backend)
    if prior_state is not None and prior_state.get("orphan_fingerprint") == fingerprint:
        prior_observed_at = _parse_observed_at(prior_state.get("last_observed_at"))
        if prior_observed_at is not None:
            elapsed_seconds = (
                datetime.now(timezone.utc) - prior_observed_at
            ).total_seconds()
            if elapsed_seconds < MIN_BREAKER_OBSERVATION_GAP_SECONDS:
                unchanged_count = int(prior_state.get("consecutive_count", 1))
                logger.info(
                    "Bug #1382 reconcile: same-fingerprint observation "
                    "arrived only %.0fs after the previous one (< %ds "
                    "gate) -- treating as a duplicate/no-op (likely a "
                    "multi-node rolling deploy), count stays at %d.",
                    elapsed_seconds,
                    MIN_BREAKER_OBSERVATION_GAP_SECONDS,
                    unchanged_count,
                )
                return unchanged_count

    return _record_breaker_observation(backend, fingerprint)


def _golden_repos_dir_is_healthy(golden_repos_dir: str) -> bool:
    """
    Positive health confirmation for the base golden-repos directory.

    Returns False (never raises) on ANY OSError -- including the stale/hung
    NFS symptoms documented in project_nfs_host_down_hangs_systemd.md -- so
    a sweep never proceeds against an unhealthy mount.
    """
    try:
        return os.path.isdir(golden_repos_dir)
    except OSError as health_error:
        logger.warning(
            "Bug #1317 reconcile: golden_repos_dir '%s' health check failed "
            "(%s) -- treating as unhealthy, skipping sweep.",
            golden_repos_dir,
            health_error,
        )
        return False


def _claim_sweep_single_flight(job_tracker: Any, submitter_username: str) -> str:
    """
    Claim the cluster-atomic single-flight lock for this sweep.

    Callers must only invoke this when a job_tracker is actually wired (see
    reconcile_golden_repo_registry) -- there is nothing to claim otherwise.

    Returns the claimed job_id.

    Raises DuplicateJobError if another worker/node already claimed it.
    """
    job_id = uuid.uuid4().hex
    job_tracker.register_job_if_no_conflict(
        job_id=job_id,
        operation_type=RECONCILE_OPERATION_TYPE,
        username=submitter_username,
        repo_alias=RECONCILE_SWEEP_SENTINEL_ALIAS,
    )
    return job_id


def reconcile_golden_repo_registry(
    golden_repo_manager: GoldenRepoManager,
    submitter_username: str = DEFAULT_RECONCILE_SUBMITTER,
    refresh_scheduler: Optional[Any] = None,
) -> ReconcileResult:
    """
    Scan the golden_repos registry for rows with no on-disk clone and
    submit their removal; repair healthy global repos with a missing alias
    pointer; detect stale indexes and trigger refreshes. See module
    docstring for the full safety contract.

    Args:
        golden_repo_manager: The shared GoldenRepoManager instance.
        submitter_username: Username recorded on the submitted removal jobs
            and the single-flight coordination job.
        refresh_scheduler: Optional RefreshScheduler instance. When provided,
            Pass 4 (Index staleness index staleness detection) compares each healthy
            repo's git HEAD against its indexed commit SHA and triggers a
            refresh for any repo whose index has fallen behind. When None
            (the default, matching all existing callers), Pass 4 is skipped.

    Returns:
        ReconcileResult summarizing orphans found/removed/failed, pointer
        repairs, stale indexes detected/refreshed, the healthy count, and
        whether the sweep aborted early.
    """
    result = ReconcileResult()

    job_tracker = getattr(golden_repo_manager, "job_tracker", None)
    sweep_job_id: Optional[str] = None
    if job_tracker is not None:
        try:
            sweep_job_id = _claim_sweep_single_flight(job_tracker, submitter_username)
        except DuplicateJobError:
            result.aborted = True
            result.abort_reason = (
                "another worker/node is already running the golden-repo "
                "registry reconcile sweep -- skipping (single-flight guard)."
            )
            logger.info("Bug #1317 reconcile: %s", result.abort_reason)
            return result

    try:
        _run_sweep(golden_repo_manager, submitter_username, result, refresh_scheduler)
    except Exception as sweep_error:  # noqa: BLE001 -- sidecar discipline
        logger.error("Bug #1317 reconcile: sweep failed unexpectedly: %s", sweep_error)
        result.aborted = True
        result.abort_reason = f"reconcile sweep failed unexpectedly: {sweep_error}"
        if job_tracker is not None and sweep_job_id is not None:
            try:
                job_tracker.fail_job(sweep_job_id, error=str(sweep_error))
            except Exception:  # noqa: BLE001
                pass
        return result

    if job_tracker is not None and sweep_job_id is not None:
        try:
            job_tracker.complete_job(
                sweep_job_id,
                result={
                    "orphans_removed": len(result.orphans_removed),
                    "pointers_repaired": len(result.pointers_repaired),
                    "index_paths_repaired": len(result.index_paths_repaired),
                    "stale_indexes_refreshed": len(result.stale_indexes_refreshed),
                },
            )
        except Exception as complete_error:  # noqa: BLE001
            logger.error(
                "Bug #1317 reconcile: failed to mark sweep job complete: %s",
                complete_error,
            )

    return result


def _run_sweep(
    golden_repo_manager: GoldenRepoManager,
    submitter_username: str,
    result: ReconcileResult,
    refresh_scheduler: Optional[Any] = None,
) -> None:
    """Core sweep logic: health check -> classify -> circuit-breaker ->
    remove orphans -> repair missing pointers on healthy repos ->
    detect stale indexes (Index staleness)."""
    breaker_backend = _get_breaker_backend(golden_repo_manager)

    if not _golden_repos_dir_is_healthy(golden_repo_manager.golden_repos_dir):
        # A base-dir health-check failure is direct evidence of real infra
        # instability -- it voids any prior circuit-breaker confirmations
        # (Bug #1382) so flapping infra can never accumulate toward the
        # confirmation threshold.
        _reset_breaker_state(breaker_backend)
        result.aborted = True
        result.abort_reason = (
            f"golden_repos_dir '{golden_repo_manager.golden_repos_dir}' is "
            "not a healthy/mounted directory -- refusing to reconcile "
            "(likely an infra/mount problem, not orphans)."
        )
        logger.warning("Bug #1317 reconcile: %s", result.abort_reason)
        return

    repo_rows = golden_repo_manager.list_golden_repos()

    # Pass 1: classify every registered repo WITHOUT deleting anything yet.
    orphan_candidates: List[str] = []
    healthy_rows: List[Any] = []
    for repo_row in repo_rows:
        alias = repo_row["alias"]
        try:
            actual_path = golden_repo_manager.get_actual_repo_path(alias)
            result.healthy_count += 1
            healthy_rows.append((repo_row, actual_path))
        except GoldenRepoNotFoundError:
            orphan_candidates.append(alias)

    if orphan_candidates and _repositories_delegated(golden_repo_manager):
        # get_actual_repo_path() looked at THIS pod, which holds only index
        # state: a miss means "not indexed here", never "repository gone".
        # No seam can confirm a repository's absence, so nothing is removed.
        result.orphans_unconfirmed_delegated = list(orphan_candidates)
        logger.warning(
            "Bug #1317 reconcile: content_backend='delegated' -- %d registered "
            "repo(s) have no index state on this pod (%s); the repositories are "
            "with content-service, so this is not evidence they are gone. NOT "
            "treated as registry-orphans.",
            len(orphan_candidates),
            ",".join(sorted(orphan_candidates)),
        )
        orphan_candidates = []

    total = len(repo_rows)
    absent_fraction = (len(orphan_candidates) / total) if total > 0 else 0.0

    if total > 0 and absent_fraction > ORPHAN_FRACTION_ABORT_THRESHOLD:
        # Bug #1382: consult the persisted, cross-restart confirmation
        # counter before trusting the ratio-only "infra problem"
        # interpretation. Only a STABLE, repeated orphan-candidate set
        # observed across CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD consecutive
        # sweeps -- each with a healthy base directory (guaranteed by the
        # reset above) -- counts as corroborating evidence that this is
        # genuine orphans, not a blip.
        fingerprint = ",".join(sorted(orphan_candidates))
        confirmed_count = _record_breaker_observation_with_time_gate(
            breaker_backend, fingerprint
        )
        result.circuit_breaker_consecutive_count = confirmed_count

        if confirmed_count >= CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD:
            result.circuit_breaker_confirmed_proceed = True
            logger.warning(
                "Bug #1382 reconcile: circuit-breaker CONFIRMED -- the same "
                "%d/%d orphan-candidate set (%s) has now been observed on "
                "%d consecutive sweeps, each with a healthy "
                "golden_repos_dir -- treating as genuine persistent orphans "
                "(not an infra/mount blip) and proceeding with removal.",
                len(orphan_candidates),
                total,
                fingerprint,
                confirmed_count,
            )
            # Issue #1383: do NOT reset the breaker state here anymore --
            # wait until Pass 2 below actually confirms removal succeeded
            # (result.orphans_removed non-empty). If every
            # remove_golden_repo() call fails (e.g. a backend outage
            # mid-sweep), the 3-restart confirmation investment must be
            # preserved so the NEXT restart doesn't have to start counting
            # from zero again -- see the post-Pass-2 gate below.
            # Fall through to Pass 2 below -- proceed exactly like a normal
            # within-threshold sweep.
        else:
            result.orphans_found = orphan_candidates
            result.aborted = True
            result.abort_reason = (
                f"refusing to reconcile: {len(orphan_candidates)}/{total} "
                "golden repos resolve absent -- likely an infra/mount "
                "problem, not orphans. (circuit-breaker confirmation: "
                f"{confirmed_count}/{CIRCUIT_BREAKER_CONFIRMATION_THRESHOLD} "
                "consecutive matching sweeps needed before auto-proceeding "
                "-- Bug #1382.)"
            )
            logger.warning("Bug #1317 reconcile: %s", result.abort_reason)
            return
    else:
        # Ratio within normal bounds this sweep (or empty registry) -- clear
        # any stale confirmation progress from a prior high-ratio streak.
        _reset_breaker_state(breaker_backend)

    # Pass 2: safe to proceed -- remove confirmed orphans.
    for alias in orphan_candidates:
        result.orphans_found.append(alias)
        logger.warning(
            "Bug #1317 reconcile: golden repo '%s' is a registry-orphan "
            "(no on-disk clone) -- submitting removal.",
            alias,
        )
        try:
            # Audited as the reconciler system component; the job itself
            # keeps submitter_username.
            golden_repo_manager.remove_orphaned_golden_repo(
                alias, submitter_username=submitter_username
            )
            result.orphans_removed.append(alias)
        except Exception as removal_error:  # noqa: BLE001 -- reconcile safety
            logger.error(
                "Bug #1317 reconcile: failed to submit removal for "
                "registry-orphan '%s': %s",
                alias,
                removal_error,
            )
            result.orphans_failed.append(alias)

    # Issue #1383: only NOW -- after Pass 2 above proves the confirmed
    # removal actually succeeded for at least one orphan -- clear the
    # confirmed circuit-breaker state and record the discoverable
    # auto-heal trace. Previously the reset happened BEFORE Pass 2 ran, so
    # a total Pass-2 failure (e.g. a backend outage) silently discarded
    # the 3-restart confirmation investment for nothing gained.
    if result.circuit_breaker_confirmed_proceed:
        if result.orphans_removed:
            _reset_breaker_state(breaker_backend)
            _record_auto_heal_event(breaker_backend, result.orphans_removed)
        else:
            logger.warning(
                "Bug #1383 reconcile: circuit-breaker was confirmed but "
                "ALL removal attempts failed this sweep -- preserving the "
                "confirmation state so the next restart does not have to "
                "start counting from zero again."
            )

    # Pass 3: repair healthy global repos (idempotent; never deletes):
    #   (a) Bug #1317 / #1315: a MISSING alias pointer -- clone/index intact,
    #       registry says global, only the pointer JSON is gone. Re-write it.
    #   (b) a STALE global_repos.index_path -- an absolute path baked at
    #       registration under an older data-dir layout (e.g.
    #       /example/old-data/golden-repos/<name>) that no longer
    #       exists after the data dir moved (e.g. /srv/example/golden-repos/<name>),
    #       inconsistent with the on-disk codebase_dir. A resolver that trusts it
    #       lands on a non-existent root (ENOENT / "os error 2"). Repoint it via a
    #       TARGETED update_index_path (no other registry field disturbed) at the
    #       actual on-disk clone path. Deliberately CONSERVATIVE: only repair when
    #       the stored path is absent on disk AND the actual path is a real dir, so
    #       a valid index_path is never churned.
    from code_indexer.global_repos.alias_manager import AliasManager
    from code_indexer.global_repos.global_activation import GlobalActivator

    aliases_dir = os.path.join(golden_repo_manager.golden_repos_dir, "aliases")
    alias_manager = AliasManager(aliases_dir)
    # Same shared cluster registry the read/resolve path uses (PostgreSQL in
    # cluster mode, per-node SQLite in solo mode) -- Bug #1308 deferred resolution.
    global_registry = GlobalActivator(golden_repo_manager.golden_repos_dir).registry

    for repo_row, actual_path in healthy_rows:
        alias = repo_row["alias"]
        global_alias = f"{alias}-global"

        # is_globally_active() constructs a fresh GlobalActivator and reads the
        # shared registry (SQLite/PostgreSQL), so a transient DB error is possible.
        # Keep it inside a try -- a read failure for ONE alias must be recorded and
        # skipped, never propagate out of the loop and abort Pass 3 (both the
        # #1317 pointer repair and the related change index_path repair) for every
        # remaining healthy repo.
        try:
            globally_active = golden_repo_manager.is_globally_active(alias)
        except Exception as active_error:  # reconcile safety
            logger.error(
                "reconcile: failed to check global-active state for '%s': %s -- "
                "skipping its Pass-3 repairs this sweep.",
                alias,
                active_error,
            )
            result.pointers_repair_failed.append(alias)
            continue
        if not globally_active:
            continue

        # (a) alias-pointer repair (Bug #1317)
        try:
            if not alias_manager.alias_exists(global_alias):
                alias_manager.create_alias(
                    alias_name=global_alias, target_path=actual_path, repo_name=alias
                )
                result.pointers_repaired.append(alias)
                logger.warning(
                    "Bug #1317 reconcile: repaired missing alias pointer for "
                    "globally-active repo '%s' (clone healthy, pointer was "
                    "missing -- #1315 fallback symptom).",
                    alias,
                )
        except Exception as repair_error:  # noqa: BLE001
            logger.error(
                "Bug #1317 reconcile: failed to repair alias pointer for '%s': %s",
                alias,
                repair_error,
            )
            result.pointers_repair_failed.append(alias)

        # (b) stale-index_path repair
        try:
            repo_info = global_registry.get_global_repo(global_alias)
            stored_index_path = (repo_info or {}).get("index_path")
            if (
                repo_info is not None
                and stored_index_path
                and stored_index_path != actual_path
                and not os.path.exists(stored_index_path)
                and os.path.isdir(actual_path)
            ):
                if global_registry.update_index_path(global_alias, actual_path):
                    result.index_paths_repaired.append(alias)
                    logger.warning(
                        "the related change reconcile: repointed stale index_path for "
                        "globally-active repo '%s' (%s -> %s).",
                        alias,
                        stored_index_path,
                        actual_path,
                    )
        except Exception as ip_error:  # one repair failure never aborts the reconcile
            logger.error(
                "the related change reconcile: failed to repair index_path for '%s': %s",
                alias,
                ip_error,
            )
            result.index_paths_repair_failed.append(alias)

    # ------------------------------------------------------------------ #
    # Pass 4 (Index staleness): detect repos whose on-disk git HEAD has advanced   #
    # past the commit SHA recorded in the index metadata. A stale index  #
    # in this state is invisible to the refresh scheduler's normal       #
    # has_changes() cycle (local HEAD == upstream HEAD after a successful #
    # pull, so no new changes are detected -- but the index was never    #
    # rebuilt for that HEAD).                                            #
    # ------------------------------------------------------------------ #
    if refresh_scheduler is not None:
        _reconcile_stale_indexes(
            refresh_scheduler,
            golden_repo_manager,
            healthy_rows,
            submitter_username,
            result,
        )

    # Pass 4 (Bug #1523): the REVERSE orphan direction -- global-registry
    # entries whose golden_repos row is already gone.
    _reconcile_global_registry_orphans(golden_repo_manager, repo_rows, result)


def _get_clone_git_head(clone_path: str, *, delegated: bool = False) -> Optional[str]:
    """Return the full git HEAD SHA for an on-disk clone, or None on failure.

    Runs a plain ``git rev-parse HEAD`` with a short timeout. Returns None
    (never raises) on any error so a single unreadable clone never aborts
    the entire staleness sweep.

    ``delegated``: the clone is not on this pod, so git-service is asked through
    the git seam (a versioned snapshot maps to its base clone, the checkout a
    refresh would index). That path RAISES on failure -- the caller logs it
    per repo -- because "no HEAD" would quietly switch staleness detection off
    for every repository.
    """
    if delegated:
        return _get_clone_git_head_delegated(clone_path)
    try:
        head_result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=clone_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:  # best-effort staleness check
        return None
    if head_result.returncode != 0:
        return None
    sha = head_result.stdout.strip()
    return sha if sha else None


def _get_clone_git_head_delegated(clone_path: str) -> Optional[str]:
    """HEAD of the clone git-service holds for *clone_path* (see _get_clone_git_head)."""
    from code_indexer.server.startup.content_backend_wiring import (
        golden_repo_content_root,
    )
    from code_indexer.server.startup.git_backend_wiring import (
        server_delegated_git_backend,
    )

    backend = server_delegated_git_backend()
    if backend is None:
        raise RuntimeError(
            "Index staleness staleness check: content_backend='delegated' needs "
            "git_backend='delegated' -- local git on this pod would read a "
            "directory that holds no repository"
        )
    from code_indexer.services.git_head import is_unborn_head

    root = golden_repo_content_root(
        clone_path, consumer="Index staleness staleness check"
    )
    try:
        sha = backend.rev_parse(str(root), "HEAD", timeout=10).strip()
    except subprocess.CalledProcessError as exc:
        # An empty repository has no commit to compare -- the local path's
        # failed rev-parse answers None too. Any other failure still raises.
        if is_unborn_head(exc):
            return None
        raise
    return sha if sha else None


def _index_commit_matches_head(recorded_commit: str, actual_head: str) -> bool:
    """True when the recorded index commit matches the clone's git HEAD.

    Prefix-tolerant comparison: a recorded value that is a valid hex prefix
    (>= 7 chars) of the actual HEAD is considered the SAME commit. The
    literal ``"unknown"`` (written by config_fixer / git_detection /
    file_identifier on a git-state detection failure) is always treated as
    NOT matching so a reconcile pass records a real SHA.
    """
    recorded_lower = recorded_commit.strip().lower()

    if recorded_lower == "unknown":
        return False

    # Prefix-tolerant: a shorter valid-hex recorded value that is a genuine
    # prefix of the actual HEAD is the same commit, but only when it meets
    # git's minimum abbreviation length of 7 characters.
    is_hex_fragment = len(recorded_lower) >= 7 and all(
        c in "0123456789abcdef" for c in recorded_lower
    )
    if is_hex_fragment and actual_head.lower().startswith(recorded_lower):
        return True

    return recorded_lower == actual_head.lower()


def _reconcile_stale_indexes(
    refresh_scheduler: Any,
    golden_repo_manager: GoldenRepoManager,
    healthy_rows: List[Any],
    submitter_username: str,
    result: ReconcileResult,
) -> None:
    """Pass 4 (Index staleness): detect repos whose index is stale relative to git HEAD.

    For each healthy, globally-active repo (clone exists, survived Pass 1
    classification, registered in the global registry), compare the git HEAD
    of the on-disk clone against the ``current_commit`` SHA stored in the
    index metadata (``.code-indexer/metadata-voyage-ai.json`` or legacy
    ``metadata.json``). If they diverge, trigger a refresh via
    ``RefreshScheduler.trigger_refresh_for_repo(alias)``.

    Guards:
    - Skipped entirely when ``refresh_scheduler`` is None (caller did not
      provide one -- e.g. tests, solo CLI paths).
    - Only globally-active repos are checked -- ``trigger_refresh_for_repo``
      resolves the alias via ``_resolve_global_alias()``, which raises
      ``ValueError`` for any alias not in the global registry. This gate
      mirrors Pass 3's ``is_globally_active()`` check.
    - A repo with no metadata file (never indexed) is silently skipped --
      an uninitialized repo is handled by the scheduler's own repair path.
    - A repo whose git HEAD cannot be read is silently skipped.
    - Each repo is wrapped in its own try/except so an unexpected error for
      one alias never propagates to the rest.

    This is a READ-ONLY staleness detection pass: it mutates nothing in the
    registry or on disk. The only side effect is triggering refresh jobs.

    Disabled under a delegated IndexStore: the recorded commit is
    read from the index on THIS pod, which then holds only the versions it
    served -- so the pass would judge an arbitrary subset, or check every
    repository out to judge them all. Each repository's scheduled refresh
    already asks git (git-service) whether upstream moved and publishes through
    the IndexStore when it did.
    """
    from code_indexer.server.startup.index_store_wiring import server_index_store

    if not server_index_store().is_local:
        logger.info(
            "Index staleness reconcile: index staleness pass disabled: "
            "index_store_backend='delegated' -- this pod holds only the indexes "
            "it served; the scheduled refresh detects upstream changes through "
            "git-service and publishes through the IndexStore"
        )
        return
    delegated = _repositories_delegated(golden_repo_manager)
    for repo_row, actual_path in healthy_rows:
        alias = repo_row["alias"]
        try:
            # Gate: only globally-active repos can be refreshed.
            # trigger_refresh_for_repo() resolves the alias via
            # _resolve_global_alias() which raises ValueError for repos
            # not in the global registry. Mirror Pass 3's gate.
            try:
                globally_active = golden_repo_manager.is_globally_active(alias)
            except Exception as active_error:  # reconcile safety
                logger.error(
                    "Index staleness reconcile: failed to check global-active state "
                    "for '%s': %s -- skipping its staleness check.",
                    alias,
                    active_error,
                )
                result.stale_indexes_failed.append(alias)
                continue
            if not globally_active:
                continue

            recorded_commit = read_current_commit(actual_path)
            if not recorded_commit:
                continue

            if delegated:
                actual_head = _get_clone_git_head(actual_path, delegated=True)
            else:
                actual_head = _get_clone_git_head(actual_path)
            if not actual_head:
                continue

            if _index_commit_matches_head(recorded_commit, actual_head):
                continue

            result.stale_indexes_found.append(alias)
            logger.info(
                "Index staleness reconcile: golden repo '%s' index is stale "
                "(indexed=%s, HEAD=%s) -- triggering refresh.",
                alias,
                recorded_commit[:12],
                actual_head[:12],
            )
            try:
                refresh_scheduler.trigger_refresh_for_repo(
                    alias, submitter_username=submitter_username
                )
                result.stale_indexes_refreshed.append(alias)
            except Exception as refresh_error:  # recorded as failed; reconcile goes on
                logger.error(
                    "Index staleness reconcile: failed to trigger refresh for "
                    "stale index on '%s': %s",
                    alias,
                    refresh_error,
                )
                result.stale_indexes_failed.append(alias)
        except Exception as staleness_error:  # reconcile safety
            logger.error(
                "Index staleness reconcile: unexpected error checking index "
                "staleness for '%s': %s",
                alias,
                staleness_error,
            )


def _list_global_registry_entries(
    activator: "GlobalActivator",
) -> List[Dict[str, Any]]:
    """
    Read every global-registry row; [] on any read failure (Bug #1523).

    `Dict[str, Any]` is not a type escape -- it is exactly the element type
    `GlobalRegistry.list_global_repos()` / its PostgreSQL adapter declare, a
    heterogeneous DB row (str alias/url, bool enable_temporal, dict
    temporal_options).
    """
    try:
        return list(activator.registry.list_global_repos())
    except Exception as list_error:  # noqa: BLE001 -- sidecar discipline
        logger.error(
            "Bug #1523 reconcile: failed to list global-registry entries: %s "
            "-- skipping the global-orphan pass.",
            list_error,
        )
        return []


def _global_entry_repo_name(entry: Dict[str, Any]) -> Optional[str]:
    """
    Bare golden-repo alias for one global-registry row (Bug #1523).

    Prefers the row's own `repo_name` column (present in BOTH the SQLite and
    PostgreSQL `global_repos` schemas), else strips exactly ONE trailing
    `-global` suffix -- Bug #1373's normalization convention, never a blind
    `replace()`, which would corrupt a repo named e.g. `my-global-repo`.
    Returns None when neither yields a usable name, so an unparseable row is
    skipped rather than guessed at.
    """
    repo_name = entry.get("repo_name")
    if isinstance(repo_name, str) and repo_name:
        return repo_name

    alias_name = entry.get("alias_name")
    suffix = "-global"
    if isinstance(alias_name, str) and alias_name.endswith(suffix):
        return alias_name[: -len(suffix)] or None
    return None


def _golden_repo_row_confirmed_absent(
    golden_repo_manager: GoldenRepoManager, repo_name: str
) -> bool:
    """
    Second, INDEPENDENT shared-backend read confirming the row is really gone
    (Bug #1523).

    `_resolve_golden_repo_authoritative` bypasses the per-worker cache, so a
    partial or stale `list_golden_repos()` read cannot promote a live repo to
    "orphan". Chosen over a fleet-wide ratio threshold deliberately: a ratio
    guard would recreate the "can never heal" trap Bug #1382 had to dig this
    reconciler out of. A read failure returns False -- never delete on doubt.
    """
    try:
        return golden_repo_manager._resolve_golden_repo_authoritative(repo_name) is None
    except Exception as confirm_error:  # noqa: BLE001 -- sidecar discipline
        logger.error(
            "Bug #1523 reconcile: could not re-confirm absence of the "
            "golden_repos row for '%s' (%s) -- leaving its global entry "
            "alone (safe default).",
            repo_name,
            confirm_error,
        )
        return False


def _deactivate_global_orphan(
    activator: "GlobalActivator", repo_name: str, result: ReconcileResult
) -> None:
    """
    Deactivate one confirmed global-registry orphan (Bug #1523).

    Reuses the SAME `GlobalActivator.deactivate_golden_repo()` primitive
    remove_golden_repo() calls (Messi Rule #4) -- backend-agnostic via
    GlobalActivator's Bug #1308 deferred registry resolution: PostgreSQL in
    cluster mode, SQLite in solo mode.
    """
    result.global_orphans_found.append(repo_name)
    logger.warning(
        "Bug #1523 reconcile: global-registry entry '%s-global' has no "
        "golden_repos row -- deactivating globally so it stops being "
        "advertised/queryable and its alias can be re-registered.",
        repo_name,
    )
    try:
        activator.deactivate_golden_repo(repo_name)
        result.global_orphans_removed.append(repo_name)
    except Exception as deactivation_error:  # noqa: BLE001
        logger.error(
            "Bug #1523 reconcile: failed to deactivate global-registry orphan '%s': %s",
            repo_name,
            deactivation_error,
        )
        result.global_orphans_failed.append(repo_name)


def _reconcile_global_registry_orphans(
    golden_repo_manager: GoldenRepoManager,
    repo_rows: List[Dict[str, str]],
    result: ReconcileResult,
) -> None:
    """
    Pass 4 -- sweep the REVERSE orphan direction (Bug #1523): a live
    global-registry entry + `-global` alias pointer whose `golden_repos` row
    is already gone.

    Bug #1317's sweep iterates `list_golden_repos()`, so it can never observe
    this shape. The state has no front-door recovery -- removal reports "not
    found" (the row is gone) while the leftover clone directory blocks
    re-registration -- and meanwhile the entry keeps the repo advertised and
    queryable with broken content. remove_golden_repo()'s ordering fix stops
    NEW wedges but cannot heal installations wedged before it shipped.

    Safe to sweep because every global entry is, by construction, backed by a
    golden repo: `register_global_repo` has exactly ONE production writer
    (`GlobalActivator.activate_golden_repo`, only ever called for golden
    repos) and `RESERVED_GLOBAL_NAMES` is empty.
    """
    from code_indexer.global_repos.global_activation import GlobalActivator

    activator = GlobalActivator(golden_repo_manager.golden_repos_dir)
    global_entries = _list_global_registry_entries(activator)
    if not global_entries:
        return

    # Guard: zero rows alongside live global entries is indistinguishable
    # from a total shared-backend read failure. Waiting for the next sweep
    # costs nothing; tearing down the whole global registry does not.
    if not repo_rows:
        logger.warning(
            "Bug #1523 reconcile: %d global-registry entries exist but the "
            "golden_repos read returned ZERO rows -- refusing to treat every "
            "global entry as orphaned. Skipping the global-orphan pass.",
            len(global_entries),
        )
        return

    # Row-orphans that Pass 2 just submitted for removal are INCLUDED here on
    # purpose: their own remove_golden_repo() cascade already deactivates them
    # globally, so skipping them avoids racing that in-flight job.
    known_aliases = {row["alias"] for row in repo_rows}

    for entry in global_entries:
        repo_name = _global_entry_repo_name(entry)
        if repo_name is None or repo_name in known_aliases:
            continue
        if not _golden_repo_row_confirmed_absent(golden_repo_manager, repo_name):
            continue
        _deactivate_global_orphan(activator, repo_name, result)
