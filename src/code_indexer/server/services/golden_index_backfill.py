"""one DRY engine for golden-repo index backfill.

Several index types (SCIP, FTS, temporal later) share the SAME reconcile shape: the
leader periodically scans the golden-repos dir, finds repos MISSING index X that are
ELIGIBLE for it, and ENQUEUES a per-repo build — throttled by a per-repo cooldown
marker (a failed build must not re-fire every cycle) and bounded per cycle (no
thundering herd over hundreds of repos).

Only two things vary, and they are the whole of the per-type policy:
  * index policy   — is it present? / is it eligible? / how do you enqueue one repo?
  * enqueue backend — SCIP funnels to its serialized DELEGATED sandbox queue; FTS
    submits a POD_PULL cross-pod-claimable job so every pod builds distinct repos in
    parallel (FTS is a cheap LOCAL tantivy build, no shared-sandbox bottleneck).

:class:`GoldenIndexBackfillReconciler.run_cycle` owns the loop, the cooldown marker
and the bound exactly ONCE; each :class:`IndexBackfillPolicy` supplies the three
varying hooks. Leader-gating stays in the caller (the lifespan loop), unchanged.
"""

from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Optional,
    Protocol,
    Tuple,
    runtime_checkable,
)

from code_indexer.global_repos.control_plane_metadata import (
    KIND_ALIAS,
    METADATA_FILE_DIRS,
)
from code_indexer.server.services.query_analytics_export_service import (
    CIDX_EXPORTS_DIR,
)

logger = logging.getLogger(__name__)

#: Directories directly under golden-repos that hold cidx's own control state and
#: are never a repository: the alias pointer files, and the query
#: analytics exports. The directory scan used to take every non-dot directory for
#: a repo, so ``aliases`` was enqueued for an FTS build -- whose attempt marker
#: then created ``aliases/.code-indexer`` -- and the build failed. Dot-directories
#: (``.versioned``, ``.write_mode``, ``.locks``) were already skipped.
GOLDEN_REPOS_CONTROL_DIRS = frozenset(
    {METADATA_FILE_DIRS[KIND_ALIAS], CIDX_EXPORTS_DIR}
)


def delegated_store_disables_backfill(kind: str) -> Optional[str]:
    """Why the *kind* backfill sweep does not run here, or None (local store).

    The FTS and semantic backfill builds an index IN PLACE in a golden repo's
    directory on this pod. Under a delegated IndexStore that directory is a
    checkout of a published version (or nothing, on a pod that never served
    it): a build there would change one pod's copy without publishing it, and
    finding "missing" would mean checking every repository out. A repository
    is indexed, FTS included, by its add and refresh, which build and publish
    through the IndexStore.
    """
    from code_indexer.server.startup.index_store_wiring import server_index_store

    if server_index_store().is_local:
        return None
    return (
        f"{kind} backfill sweep disabled: index_store_backend='delegated' -- an "
        "in-place build would change this pod's checkout without publishing it; "
        "add and refresh build and publish through the IndexStore"
    )


_disabled_logged: set = set()


def log_backfill_disabled(kind: str, reason: str) -> None:
    """Log *reason* at INFO the first time *kind* is skipped in this process,
    at DEBUG afterwards (the sweep ticks every few minutes)."""
    if kind in _disabled_logged:
        logger.debug(reason)
        return
    _disabled_logged.add(kind)
    logger.info(reason)


@dataclass
class BackfillCounts:
    """Per-cycle outcome tally (returned + logged). Generic across index types."""

    scanned: int = 0
    present: int = 0  # already indexed — nothing to do
    not_eligible: int = 0  # no discoverable/indexable project for this type
    cooldown_skipped: int = 0  # attempted within the cooldown window — retried later
    enqueued: int = 0  # a per-repo build was enqueued this cycle
    errors: int = 0  # per-repo failure (never aborts the cycle)

    def as_dict(self) -> Dict[str, int]:
        return asdict(self)


@runtime_checkable
class IndexBackfillPolicy(Protocol):
    """The per-index-type strategy the engine drives. Small + pure of loop mechanics."""

    #: short label for logs (e.g. "scip", "fts").
    name: str
    #: cooldown-attempt marker filename under ``<repo>/.code-indexer/`` (kept per type so
    #: adopting the engine never resets an existing type's cooldowns).
    attempt_marker: str

    def is_present(self, repo_path: Path) -> bool:
        """True iff ``repo_path`` already has a BUILT index of this type.

        Existence only. Whether that index is still CURRENT is decided by the
        engine via :meth:`index_dir`, so no policy has to remember the check.
        """
        ...

    def is_fresh(self, repo_path: Path) -> bool:
        """True iff an existing index still matches the clone it was built from.

        Separate from :meth:`is_present` because existence and currency are
        different questions, and conflating them is what let an index drift
        arbitrarily far behind its clone. Policies answer with their own rules --
        SCIP layers a no-index token and a DB-shape check on the shared
        ``.build_commit`` convention -- and a policy that cannot be rebuilt cheaply
        returns ``True`` to opt out.
        """
        ...

    def eligibility(self, repo_path: Path) -> Optional[Any]:
        """Return per-repo enqueue metadata when the repo is eligible for this index,
        else ``None`` (skip). The returned value is opaque to the engine and handed
        straight back to :meth:`enqueue`."""
        ...

    def enqueue(self, alias: str, repo_path: Path, meta: Any) -> Optional[bool]:
        # ^ invariant False => the job was already queued
        ...


def _index_is_outdated(policy: "IndexBackfillPolicy", repo_path: Path) -> bool:
    """True when this policy's index exists but no longer matches the clone.

    Applied in the engine, not repeated in each policy, for the same reason the
    cooldown and the per-cycle bound are: it is loop mechanics every index type
    needs, and a policy that has to remember it is one that will eventually forget.
    """
    try:
        return not policy.is_fresh(repo_path)
    except Exception as exc:  # a policy hook must never abort the sweep
        logger.warning(
            "golden_index_backfill[%s]: freshness check failed for %s: %s",
            getattr(policy, "name", "?"),
            repo_path,
            exc,
        )
        return False


def _cooldown_active(marker: Path, cooldown_seconds: int, now: float) -> bool:
    """True iff ``marker`` was touched within ``cooldown_seconds`` of ``now``.
    Fail-open (False) on any stat error — a marker glitch must not wedge a repo."""
    if cooldown_seconds <= 0:
        return False
    try:
        return marker.exists() and (now - marker.stat().st_mtime) < cooldown_seconds
    except OSError:
        return False


class GoldenIndexBackfillReconciler:
    """Scan the golden-repos dir and enqueue a per-repo build for repos missing index X.

    One implementation of the loop, the cooldown marker and the per-cycle bound; the
    per-type :class:`IndexBackfillPolicy` supplies present/eligible/enqueue.
    """

    def __init__(
        self, golden_repos_dir: str | Path, *, clock: Callable[[], float] = time.time
    ) -> None:
        self._root = Path(golden_repos_dir)
        self._clock = clock

    def run_cycle(
        self,
        policy: IndexBackfillPolicy,
        *,
        max_enqueue: int,
        cooldown_seconds: int,
        entries: Optional[Iterable[Tuple[str, Path]]] = None,
        mark_on_enqueue: bool = True,
        should_defer: Optional[Callable[[str, Path], bool]] = None,
    ) -> BackfillCounts:
        """Enqueue up to ``max_enqueue`` per-repo builds for repos missing this index.

        Idempotent + resumable WITHOUT a durable cursor: each cycle re-scans, so
        already-built repos drop out and the sweep converges. A single bad repo is
        counted and logged but never aborts the cycle.

        ``entries`` replaces the golden-repos directory scan with the caller's
        ``(alias, repo_path)`` pairs (e.g. from the registry), so the alias need
        not be the directory's name -- a versioned snapshot or a repo registered
        in place has a path whose last component is not its alias.
        """
        counts = BackfillCounts()
        if entries is None:
            if not self._root.is_dir():
                return counts
            candidates: Iterable[Tuple[str, Path]] = (
                (e.name, e)
                for e in sorted(self._root.iterdir(), key=lambda p: p.name)
                if not e.name.startswith(".")
                and e.name not in GOLDEN_REPOS_CONTROL_DIRS
                and e.is_dir()
            )
        else:
            # The caller's own list (e.g. the registry, on a pod that holds only
            # index state): taken as given -- a repo's index-state dir need not
            # exist on this pod yet, and a stray dir here is not a repo.
            candidates = entries
        now = self._clock()
        for alias, entry in candidates:
            if counts.enqueued >= max_enqueue:
                break
            counts.scanned += 1
            try:
                if policy.is_present(entry) and not _index_is_outdated(policy, entry):
                    counts.present += 1
                    continue
                # Cooldown is checked BEFORE eligibility (which may walk NFS), so a
                # recently-attempted repo isn't re-walked every cycle only to be skipped.
                marker = entry / ".code-indexer" / policy.attempt_marker
                if _cooldown_active(marker, cooldown_seconds, now):
                    counts.cooldown_skipped += 1
                    continue
                meta = policy.eligibility(entry)
                if meta is None:
                    counts.not_eligible += 1
                    continue
                if should_defer is not None and should_defer(alias, entry):
                    counts.not_eligible += 1
                    continue
                if mark_on_enqueue:
                    marker.parent.mkdir(parents=True, exist_ok=True)
                    marker.touch()
                if policy.enqueue(alias, entry, meta) is False:
                    continue
                counts.enqueued += 1
                logger.info(
                    "golden_index_backfill[%s]: enqueued build for '%s'",
                    policy.name,
                    alias,
                )
            except Exception as exc:  # one bad repo never aborts the cycle
                counts.errors += 1
                logger.warning(
                    "golden_index_backfill[%s]: reconcile failed for '%s': %s",
                    policy.name,
                    alias,
                    exc,
                )
        return counts
