"""
Activated Repository Manager for CIDX Server.

Manages user-specific activated repositories created from golden repositories.
Supports copy-on-write cloning, branch management, and integration with background jobs.
"""

from code_indexer.server.middleware.correlation import get_correlation_id
from code_indexer.server.cache import get_global_cache, get_global_id_index_cache
from code_indexer.server.utils.cow_utils import _safe_makedirs_cow
from code_indexer.server.repositories.user_dir_permissions import (
    ensure_activated_user_dir,
)
from code_indexer.server.utils.cancellable_subprocess import (
    SubprocessCancelledError,
)
from code_indexer.server.storage.shared.git_backend import (
    DETACHED_HEAD_MARKER,
    GitBackend,
    local_git_backend,
)
from code_indexer.server.storage.shared.snapshot_manager import (
    _ensure_source_tree_readable_for_clone,
)
from code_indexer.server.storage.shared.clone_backend import (
    CloneDestinationExistsError,
    CowDaemonBackend,
    OntapCloneBackend,
)
from code_indexer.server.services.clone_backend_plugin import local_clone_backend
from code_indexer.server.repositories.activated_working_copy import (
    DelegatedWorkingCopies,
    WorkingCopies,
    WorkingCopyUnavailableError,
    working_copies_for,
)
from code_indexer.server.storage.json_column import parse_json_column
from code_indexer.server.services.index_materializer import CHECKED_OUT_MARKER
from code_indexer.utils.index_store import INDEX_VERSION_FIELD, index_root
from code_indexer.utils.subprocess_env import build_cidx_subprocess_env
from code_indexer.utils.credential_redaction import mask_url_credentials
from code_indexer.utils.subprocess_diagnostics import (
    format_called_process_error_diagnostic,
    format_completed_process_diagnostic,
    format_subprocess_failure_diagnostic,
    redact_url_credentials,
)
from code_indexer.config import write_json_atomic
from code_indexer.validation.user_validation import RESERVED_ACTIVATED_REPOS_DIR_NAMES

import json
import os
import shutil
import functools
import subprocess
import logging
import time
import uuid

# yaml import removed - using json for config files
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Any, Callable, Tuple, Union

if TYPE_CHECKING:
    from code_indexer.server.storage.shared.clone_backend import CloneBackend
from pydantic import BaseModel

from .golden_repo_manager import GoldenRepoManager, GoldenRepoError
from .background_jobs import BackgroundJobManager
from .watch_leftover import remove_watch_leftover
from ..services.committer_resolution_service import CommitterResolutionService
from ..services.deactivation_query_drain import wait_for_activated_repo_query_drain
from ..services.job_tracker import DuplicateJobError
from ..git.git_subprocess_env import (
    ensure_remote_url_without_credentials,
    remote_url_without_credentials,
)
from ...config import GitServiceConfig
from ...services.git_hook_manager import GitHookManager


def _dict_row_factory() -> Any:
    """Return psycopg v3 dict_row row factory, loaded lazily."""
    from psycopg.rows import dict_row

    return dict_row


# Story #1032 deactivation helpers — extracted to deactivation_helpers.py per
# opus review M3 (MESSI Rule 6 file-bloat). Re-exported here for backward
# compatibility with tests/callers that patch the manager namespace.
from .deactivation_helpers import (  # noqa: F401, E402 — re-export at original helper location for patch compat
    _fd_anchored_phase1_rename,
    _fd_anchored_rmtree,
    _predeactivation_leak_scan_enabled,
    _safe_purge_trash_entry,
)


class ActivatedRepoError(Exception):
    """Base exception for activated repository operations."""

    pass


class GitOperationError(ActivatedRepoError):
    """Exception raised when git operations fail."""

    pass


# Timeout (seconds) for the lightweight git subprocess calls
# compute_sync_status runs (diff/rev-parse). Matches the pre-existing 30s
# convention already used throughout this module for comparable
# single-command git calls (get_current_branch, sync_with_golden_repository's
# diff step) -- not made independently configurable, consistent with this
# project's "no settings to gate a fix" convention (CLAUDE.md).
_SYNC_STATUS_GIT_TIMEOUT_SECONDS = 30

# Cap on how many conflicted paths are named in conflict_details, mirroring
# sync_with_golden_repository's existing "first 10 for response size" cap.
_MAX_REPORTED_CONFLICT_PATHS = 10

#: ``git status --porcelain`` XY codes of an unmerged path (git-status(1)).
_UNMERGED_PORCELAIN_CODES = frozenset({"DD", "AU", "UD", "UA", "DU", "AA", "UU"})


def _keeps_copy(err: Optional[BaseException]) -> bool:
    # ^ security these release refusals mean the copy may be live or still registered => keep it, never purge (#2430)
    if err is None:
        return False
    from cidx_backend_workspace.clone import (
        CloneRegistrationConflictError,
        CowDaemonReleaseUnsupportedError,
    )

    return isinstance(
        err, (CloneRegistrationConflictError, CowDaemonReleaseUnsupportedError)
    )


class ActivatedRepoCloneNotStartedError(ActivatedRepoError):
    """Bug #1618: raised by `_clone_with_copy_on_write`'s two pre-clone
    guard branches (an in-flight refresh detected via
    `check_refresh_not_in_progress`, or a failed `acquire_write_lock`) --
    both of which fail BEFORE `self._clone_backend.create_clone_at_path(...)`
    is ever reached, so no clone was attempted and no orphan directory can
    possibly exist.

    `_do_activate_repository`'s clone-phase exception handler distinguishes
    this from a genuine (post-clone-attempt) `ActivatedRepoError` so it can
    skip the Bug #1349 orphan-cleanup bounded retry loop entirely --
    running that loop here would burn ~12s of real time.sleep() waiting for
    a clone that could never materialize, and its exhaustion WARNING
    ("a late-materializing async clone may still be in flight") would be
    definitionally false.
    """

    pass


# Bug #1346: bound on how many __cause__/__context__ links _is_cancellation_chain
# will follow before giving up. Real chains here are 1-2 deep (ActivatedRepoError
# wrapping a SubprocessCancelledError); this is a defensive ceiling, not a
# tuned/expected value.
_MAX_EXCEPTION_CHAIN_DEPTH = 10

# Bug #1349/#1350: bounded grace-period retry constants for clone-phase
# orphan cleanup after a clone-phase failure/cancellation. A single-instant
# os.path.exists() check can miss a partial clone directory that an
# async/NFS-backed clone backend (e.g. the CoW Storage Daemon) is still
# materializing a beat after the exception has already propagated. This
# is NOT a timeout on the indexing job itself (Bug #1218 forbids that) --
# it is a short, fixed-iteration-count local retry loop around an
# already-failed/cancelled path, analogous to the SIGTERM->grace->SIGKILL
# bounded wait in cancellable_subprocess.py.
#
# Bug #1350: the original #1349 bound (attempts=5, sleep=0.3s -- worst
# case (5-1)*0.3s = 1.2s) was empirically proven too short on staging:
# 3/3 clone-phase cancellations left PERMANENT orphan clone directories
# because the real CoW-daemon/NFS materialization lag exceeded 1.2s (the
# decisive evidence was the total ABSENCE of the "Removing orphaned
# clone..." WARNING below, proving the loop ran to exhaustion without
# ever observing the directory). Only a LOWER BOUND (>1.2s) was proven --
# the true materialization delay was never measured, so this widened
# ~12s total bound -- (attempts - 1) * sleep_seconds = (13-1) * 1.0s = 12s
# -- is a larger mitigation window, not a proven-sufficient ceiling. It
# remains a fixed, provably-terminating loop (Rule #14); the permanent
# fix is a startup/periodic reconcile sweep for registry-orphan clone
# dirs (mirroring the golden-repo reconciler, Bug #1317) which removes
# the dependency on guessing a materialization deadline entirely.
_ORPHAN_CLEANUP_RETRY_ATTEMPTS = 13
_ORPHAN_CLEANUP_RETRY_SLEEP_SECONDS = 1.0


def _is_cancellation_chain(exc: BaseException) -> bool:
    """Bug #1346: detect whether *exc* (or anything it was raised from) is a
    user-initiated SubprocessCancelledError, as opposed to a genuine failure.

    Both _clone_with_copy_on_write and _run_branch_delta_index re-wrap the
    original SubprocessCancelledError into an ActivatedRepoError before it
    reaches _do_activate_repository's outer exception handler -- one path
    chains explicitly (`raise ... from exc`, setting __cause__), the other
    implicitly (a bare `raise` inside an `except Exception as e:` block,
    which Python sets as __context__). This walks both links, bounded to
    avoid an unbounded loop on a pathological/cyclic chain.
    """
    seen: set = set()
    current: Optional[BaseException] = exc
    depth = 0
    while (
        current is not None
        and depth < _MAX_EXCEPTION_CHAIN_DEPTH
        and id(current) not in seen
    ):
        if isinstance(current, SubprocessCancelledError):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
        depth += 1
    return False


class ActivatedRepo(BaseModel):
    """Model representing an activated repository."""

    user_alias: str
    golden_repo_alias: str
    current_branch: str
    activated_at: str
    last_accessed: str

    def to_dict(self) -> Dict[str, str]:
        """Convert activated repository to dictionary."""
        return {
            "user_alias": self.user_alias,
            "golden_repo_alias": self.golden_repo_alias,
            "current_branch": self.current_branch,
            "activated_at": self.activated_at,
            "last_accessed": self.last_accessed,
        }


# Logger is configured at class level in __init__ method


class ActivatedRepoManager:
    """
    Manages activated repositories for CIDX server users.

    Activated repositories are user-specific instances of golden repositories
    that support branch switching and copy-on-write cloning.
    """

    # Git operation timeout constants (Story #636)
    GIT_COMMAND_TIMEOUT = 30  # seconds for general git commands
    GIT_FETCH_TIMEOUT = 60  # seconds for git fetch operations

    # Bug #1285: fallback CoW clone timeout (seconds) used only when
    # golden_repo_manager.resource_config is unavailable. Kept in sync with
    # ServerResourceConfig.cow_clone_timeout (1 hour, sized for very large
    # repos e.g. a ~1M-file repository, a 40 GB repository). Real deployments always
    # have resource_config wired, so this is defense-in-depth, never the
    # primary source of truth.
    _COW_CLONE_TIMEOUT_DEFAULT: int = 3600  # 1 hour

    def __init__(
        self,
        data_dir: Optional[str] = None,
        golden_repo_manager: Optional[GoldenRepoManager] = None,
        background_job_manager: Optional[BackgroundJobManager] = None,
        clone_backend: Optional["CloneBackend"] = None,
        index_manager: Optional[Any] = None,
        git_backend: Optional[GitBackend] = None,
    ):
        """
        Initialize activated repository manager.

        Args:
            data_dir: Data directory path (defaults to ~/.cidx-server/data)
            golden_repo_manager: Golden repo manager instance
            background_job_manager: Background job manager instance
            clone_backend: Optional CloneBackend for CoW snapshot operations
                (Commit 1 injection point — stored, used in later commits).
            index_manager: Optional ActivatedRepoIndexManager for branch-delta
                reindex after every branch switch (#2412) and after
                activation/sync on a non-default branch (Bug #1203). Switch
                and sync skip it when the golden registration is missing.
                When None, post-activation reindex is skipped
                (safe for legacy callers until lifespan wires this in).
            git_backend: the related change git seam. Defaults to the local git backend (git run
                in-process), i.e. exactly today's behavior; the server injects the
                configured backend via build_git_backend() at startup. Distinct
                from clone_backend, which covers CoW cloning only.
        """
        # all git runs through this seam. Default local => no behavior change.
        self._git_backend: GitBackend = (
            git_backend if git_backend is not None else local_git_backend()
        )

        if data_dir:
            self.data_dir = data_dir
        else:
            home_dir = Path.home()
            self.data_dir = str(home_dir / ".cidx-server" / "data")

        # Resolve any symlinks on the configured activated-repos directory so
        # deactivation helpers (which open the dir with O_NOFOLLOW for
        # security against tampering inside the tree) work correctly when
        # operators deploy this path as a symlink — e.g. cluster setup where
        # `~/.cidx-server/data/activated-repos -> /mnt/cow-storage/activated-repos`
        # so the CoW daemon can clone into its managed filesystem.  The
        # admin-controlled top-level path is safe to resolve; per-user/alias
        # subpaths underneath still get O_NOFOLLOW protection.
        configured_path = os.path.join(self.data_dir, "activated-repos")
        # Bug #1229: use safe helper so a dangling CoW/NFS symlink does not
        # crash the worker with FileExistsError on startup.
        _safe_makedirs_cow(configured_path)
        self.activated_repos_dir = os.path.realpath(configured_path)

        # Cluster mode: PostgreSQL connection pool (Bug #587)
        self._pool: Any = None

        # Set up class-level logger
        self.logger = logging.getLogger(__name__)

        # Set dependencies (Story #683 AC8.2: pass resource_config to GoldenRepoManager)
        if golden_repo_manager is None:
            from code_indexer.server.services.config_service import get_config_service

            resource_config = get_config_service().get_config().resource_config
            golden_repo_manager = GoldenRepoManager(
                data_dir=self.data_dir, resource_config=resource_config
            )
        self.golden_repo_manager = golden_repo_manager
        self.background_job_manager = background_job_manager or BackgroundJobManager()
        self._clone_backend = clone_backend
        # ^ coupled _index_manager with src/code_indexer/server/startup/lifespan.py; assigned post-hoc there
        self._index_manager = index_manager
        # Story #1458 AC13: server's QueryTracker, wired post-hoc via
        # set_query_tracker() (mirrors set_connection_pool). None (CLI/
        # solo, or not-yet-wired server startup) makes the deactivation
        # drain a no-op -- the SAME fail-open contract
        # wait_for_activated_repo_query_drain already has for a None tracker.
        self._query_tracker: Any = None

    def set_connection_pool(self, pool: Any) -> None:
        """Set PostgreSQL connection pool for cluster mode.

        When set, metadata operations use PostgreSQL tables
        instead of JSON files, enabling cross-node visibility.
        """
        self._pool = pool
        self.logger.info(
            "ActivatedRepoManager: using PostgreSQL connection pool (cluster mode)"
        )

    def uses_shared_metadata_stores(self) -> bool:
        """Whether BOTH metadata stores this manager exposes are the SHARED
        (cross-node) ones rather than this node's own local files (Bug #1533).

        Two INDEPENDENT stores are involved, and half wired is not wired:

        1. Activation metadata -- this manager's own PostgreSQL connection
           pool (``set_connection_pool``). Without it, reads hit node-local
           JSON files that are empty for repos activated on any other node,
           and an empty read is indistinguishable from "this repo is not
           activated".
        2. Golden-repo metadata -- ``self.golden_repo_manager``'s backend,
           which must BE the shared one (``has_shared_metadata_backend()``),
           not merely something that was injected. Without it, a lineage
           lookup that correctly resolves the golden alias STILL fails on the
           golden lookup with GoldenRepoNotFoundError ("Loaded 0 golden repos
           from SQLite"), which ``load_golden_temporal_config`` swallows
           fail-open -- silently degrading temporal embedder selection.

        Both halves check CAPABILITY, never mere presence: a pool object that
        cannot hand out connections, or a node-local SQLite backend that
        happened to be injected, would each let a miswired cluster node read
        node-local state -- the exact bug class this guard exists to close.

        Callers whose correctness depends on the cluster-wide view must treat
        False as "I cannot answer", never as a negative answer.
        """
        # `callable`, not `hasattr`: a pool exposing `connection` as a plain
        # (non-callable) attribute cannot hand out connections, so presence
        # alone does not establish the capability being checked for.
        if self._pool is None:
            return False
        if not callable(getattr(self._pool, "connection", None)):
            return False
        return self.golden_repo_manager.has_shared_metadata_backend() is True

    def set_query_tracker(self, query_tracker: Any) -> None:
        """Wire the server's QueryTracker (Story #1458 AC13).

        Used by the deactivation drain (_do_deactivate_single /
        _do_deactivate_composite) to wait for an in-flight, same-worker-
        process activated-repo query to release its refcount before the
        trashed clone's consolidated chunks.db is physically purged.
        """
        self._query_tracker = query_tracker

    def _working_copies(self) -> WorkingCopies:
        """Where this server's activated working copies are (content seam).

        Local by default -- every caller then runs exactly the code it always
        has. Under ``content_backend='delegated'`` the copies are on
        content-service and this returns the delegated store; a server that
        cannot reach them raises ActivatedRepoError (never this pod's disk).
        """
        try:
            return working_copies_for(self._clone_backend, self._git_backend)
        except WorkingCopyUnavailableError as e:
            raise ActivatedRepoError(str(e)) from e

    def _working_copy_exists(self, repo_dir: str) -> bool:
        """Whether the activated working copy at *repo_dir* exists."""
        return self._working_copies().exists(repo_dir)

    def set_shared_repos_dir(self, shared_dir: str) -> None:
        """Set NFS shared directory for activated repo clones in cluster mode."""
        shared_activated = Path(shared_dir) / "activated-repos"
        shared_activated.mkdir(parents=True, exist_ok=True)
        # Same realpath rationale as __init__: deactivation helpers need a
        # resolved path so O_NOFOLLOW on the admin-controlled top-level dir
        # does not block legitimate symlinked deployments.
        self.activated_repos_dir = os.path.realpath(str(shared_activated))
        self.logger.info(
            "ActivatedRepoManager: using shared storage at %s",
            self.activated_repos_dir,
        )
        self._warn_if_activated_storage_not_shared(shared_dir)

    def _warn_if_activated_storage_not_shared(self, shared_dir: str) -> None:
        """Warn loudly when activated-repos is NOT on the same shared volume as
        golden-repos in cluster mode.

        Cluster mode runs multiple pods behind a load balancer. Activation writes
        a per-user working tree to ``activated-repos``; if that directory is on a
        pod-local filesystem (e.g. only ``golden-repos`` was mounted on the shared
        RWX/NFS volume, leaving its ``activated-repos`` sibling on local disk),
        then a repo activated on one pod is invisible to the others -- browse,
        list-files, branch and file-content reads 404 on ~(N-1)/N of requests.
        Detect the split by comparing the backing device of the two sibling
        directories and surface it, since it otherwise manifests only as opaque,
        intermittent 404s. Best-effort: any stat failure is ignored.
        """
        golden = Path(shared_dir) / "golden-repos"
        try:
            if not golden.exists():
                return
            if os.stat(self.activated_repos_dir).st_dev != os.stat(golden).st_dev:
                self.logger.warning(
                    "ActivatedRepoManager: activated-repos (%s) is on a different "
                    "filesystem than golden-repos (%s). In a multi-pod cluster a "
                    "repo activated on one pod will 404 on the others. Mount "
                    "activated-repos on the same shared RWX volume as golden-repos.",
                    self.activated_repos_dir,
                    str(golden),
                )
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Path-traversal defense in depth
    # ------------------------------------------------------------------
    #
    # Independent of any username validation applied at account-creation
    # time (UserManager.create_user/create_oidc_user) --
    # a legacy row created before that validation shipped can still carry
    # an unsafe username, and this layer must contain it regardless.
    # EVERY path built from (username, user_alias) in this class routes
    # through _safe_user_dir / _safe_user_scoped_path, never a bare
    # os.path.join(self.activated_repos_dir, username, ...).

    @staticmethod
    def _is_safe_path_component(value: Optional[str]) -> bool:
        """Structural single-path-component safety check.

        Rejects the exact OS-special components ('.', '..'), embedded path
        separators, and NUL bytes. Deliberately NOT a character allow-list
        (that job belongs to account-creation-time validation) -- this is
        the narrower, independent check that a realpath-based containment
        verification alone cannot fully replace (e.g. a NUL byte raises
        ValueError deep inside os.path functions rather than silently
        misbehaving).

        Also rejects RESERVED_ACTIVATED_REPOS_DIR_NAMES (the same shared
        constant validate_username_path_safe() uses at account-creation
        time). The invariant: a per-user directory built by
        _safe_user_dir is never a server-owned entry of activated_repos_dir
        (e.g. '.trash'), for any stored username.
        """
        if not value:
            return False
        if value in (".", ".."):
            return False
        if value in RESERVED_ACTIVATED_REPOS_DIR_NAMES:
            return False
        if os.sep in value:
            return False
        if os.altsep and os.altsep in value:
            return False
        if "\x00" in value:
            return False
        return True

    def _safe_user_dir(self, username: str) -> str:
        """Return ``activated_repos_dir/<username>``, verified to be a
        single safe path component that realpath-resolves to a DIRECT
        CHILD of ``activated_repos_dir``.

        Raises:
            ActivatedRepoError: If username is unsafe, or the resulting
                path does not resolve strictly inside activated_repos_dir.
        """
        if not self._is_safe_path_component(username):
            raise ActivatedRepoError(
                f"Unsafe username for activated-repo path: {username!r}"
            )
        user_dir = os.path.join(self.activated_repos_dir, username)
        try:
            user_dir_real = os.path.realpath(user_dir)
        except ValueError as e:
            # e.g. embedded NUL byte reaching the OS layer despite the
            # structural check above (defense in depth).
            raise ActivatedRepoError(
                f"Unsafe username for activated-repo path: {username!r}"
            ) from e
        # self.activated_repos_dir is itself realpath'd at assignment time
        # (__init__ / set_shared_repos_dir), so a direct-child comparison
        # via dirname is exact and catches '.', '..', and symlink escapes
        # alike -- os.path.realpath(join(base, '.')) == base, whose dirname
        # is never base (except the filesystem root).
        if os.path.dirname(user_dir_real) != self.activated_repos_dir:
            raise ActivatedRepoError(
                f"Username resolves outside activated-repos root: {username!r}"
            )
        return user_dir

    def _safe_user_scoped_path(self, username: str, *parts: str) -> str:
        """Return ``activated_repos_dir/<username>/<parts...>``, verified
        via realpath to lie strictly under the per-user directory returned
        by :meth:`_safe_user_dir`.

        Covers BOTH halves of the (username, user_alias) pair -- a
        user_alias containing '../'
        is caught here exactly the same way an unsafe username is caught
        in ``_safe_user_dir``.

        Raises:
            ActivatedRepoError: If username is unsafe, or the joined path
                (including any of *parts*) escapes the per-user directory.
        """
        user_dir = self._safe_user_dir(username)
        if not parts:
            return user_dir
        if not all(parts):
            raise ActivatedRepoError(
                f"Unsafe empty path component for activated repo: username={username!r}"
            )
        candidate = os.path.join(user_dir, *parts)
        try:
            candidate_real = os.path.realpath(candidate)
            user_dir_real = os.path.realpath(user_dir)
        except ValueError as e:
            raise ActivatedRepoError(
                f"Unsafe activated-repo path for username={username!r}"
            ) from e
        if candidate_real != user_dir_real and not candidate_real.startswith(
            user_dir_real + os.sep
        ):
            raise ActivatedRepoError(
                "Unsafe activated-repo path escapes user directory "
                f"(username={username!r}, parts={parts!r})"
            )
        return candidate

    # ------------------------------------------------------------------
    # Dual-mode metadata helpers (Bug #587)
    # ------------------------------------------------------------------

    def _save_metadata(self, username: str, user_alias: str, metadata: dict) -> None:
        """Save activated repo metadata (PG or JSON file)."""
        if self._pool is not None:
            self._save_metadata_pg(username, user_alias, metadata)
        else:
            self._save_metadata_file(username, user_alias, metadata)

    def _save_metadata_pg(self, username: str, user_alias: str, metadata: dict) -> None:
        """Save metadata to PostgreSQL (cluster mode)."""
        assert self._pool is not None
        extra = {
            k: v
            for k, v in metadata.items()
            if k
            not in (
                "username",
                "user_alias",
                "golden_repo_alias",
                "path",
                "current_branch",
                "activated_at",
                "last_accessed",
                "git_committer_email",
                "ssh_key_used",
                "is_composite",
                "wiki_enabled",
                # Story #1458 AC11: activation_id has its own dedicated
                # column (backward-compatible ADD COLUMN migration) --
                # excluded here so it is never double-stuffed into the
                # generic metadata_json catch-all blob.
                "activation_id",
            )
        }
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO activated_repos "
                "(username, user_alias, golden_repo_alias, repo_path, current_branch, "
                "activated_at, last_accessed, git_committer_email, ssh_key_used, "
                "is_composite, wiki_enabled, activation_id, metadata_json) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (username, user_alias) DO UPDATE SET "
                "golden_repo_alias = EXCLUDED.golden_repo_alias, "
                "repo_path = EXCLUDED.repo_path, "
                "current_branch = EXCLUDED.current_branch, "
                "last_accessed = EXCLUDED.last_accessed, "
                "git_committer_email = EXCLUDED.git_committer_email, "
                "ssh_key_used = EXCLUDED.ssh_key_used, "
                "is_composite = EXCLUDED.is_composite, "
                "wiki_enabled = EXCLUDED.wiki_enabled, "
                "activation_id = EXCLUDED.activation_id, "
                "metadata_json = EXCLUDED.metadata_json",
                (
                    username,
                    user_alias,
                    metadata.get("golden_repo_alias"),
                    metadata.get("path", ""),
                    metadata.get("current_branch", "main"),
                    metadata.get("activated_at"),
                    metadata.get("last_accessed"),
                    metadata.get("git_committer_email"),
                    metadata.get("ssh_key_used") or None,
                    metadata.get("is_composite", False),
                    metadata.get("wiki_enabled", False),
                    metadata.get("activation_id"),
                    json.dumps(extra) if extra else None,
                ),
            )
            conn.commit()

    def _load_metadata(self, username: str, user_alias: str) -> Optional[dict]:
        """Load activated repo metadata (PG or JSON file)."""
        if self._pool is not None:
            return self._load_metadata_pg(username, user_alias)
        return self._load_metadata_file(username, user_alias)

    def _save_metadata_file(
        self,
        username: str,
        user_alias: str,
        metadata: dict,
    ) -> None:
        """Save metadata to JSON file (standalone mode)."""
        user_dir = self._safe_user_dir(username)
        ensure_activated_user_dir(user_dir)
        metadata_path = self._safe_user_scoped_path(
            username, f"{user_alias}_metadata.json"
        )
        with open(metadata_path, "w") as f:
            json.dump(metadata, f, indent=2, default=str)

    def _load_metadata_file(self, username: str, user_alias: str) -> Optional[dict]:
        """Load metadata from JSON file (standalone mode)."""
        metadata_path = self._safe_user_scoped_path(
            username, f"{user_alias}_metadata.json"
        )
        if not os.path.exists(metadata_path):
            return None
        with open(metadata_path) as f:
            result: dict = json.load(f)
            return result

    def _load_metadata_pg(self, username: str, user_alias: str) -> Optional[dict]:
        """Load metadata from PostgreSQL (cluster mode)."""
        assert self._pool is not None
        with self._pool.connection() as conn:
            with conn.cursor(row_factory=_dict_row_factory()) as cur:
                row = cur.execute(
                    "SELECT * FROM activated_repos WHERE username = %s AND user_alias = %s",
                    (username, user_alias),
                ).fetchone()
        if row is None:
            return None
        return self._pg_row_to_metadata(row)

    def _pg_row_to_metadata(self, row: dict) -> dict:
        """Convert PG row dict to metadata dict format."""
        result = {
            "user_alias": row["user_alias"],
            "username": row["username"],
            "golden_repo_alias": row["golden_repo_alias"],
            "path": row["repo_path"],
            "current_branch": row["current_branch"],
            "activated_at": (str(row["activated_at"]) if row["activated_at"] else None),
            "last_accessed": (
                str(row["last_accessed"]) if row["last_accessed"] else None
            ),
            "git_committer_email": row.get("git_committer_email"),
            "ssh_key_used": row.get("ssh_key_used"),
            "is_composite": bool(row.get("is_composite", False)),
            "wiki_enabled": bool(row.get("wiki_enabled", False)),
            # Story #1458 AC11: dedicated column, NULL for any row inserted
            # before this migration -- degrades gracefully to None.
            "activation_id": row.get("activation_id"),
        }
        metadata_json = row.get("metadata_json")
        if metadata_json:
            extra = parse_json_column(metadata_json, dict, "metadata_json")
            if extra:
                result.update(extra)
        return result

    def get_activation_id(self, username: str, user_alias: str) -> Optional[str]:
        """Return the persisted per-activation UUID token for this
        activated repo, or None (Story #1458 AC11).

        None covers three cases uniformly: the repo is not activated at
        all, its metadata predates this story's field (JSON file with no
        "activation_id" key, or a PG row with a NULL column), or the field
        is present but empty -- callers must always treat None as "no
        clone-generation token available" and fall back to the pure
        path-derived cache key (see FilesystemVectorStore.activation_id).
        """
        metadata = self._load_metadata(username, user_alias)
        if metadata is None:
            return None
        return metadata.get("activation_id")

    def _delete_metadata(self, username: str, user_alias: str) -> None:
        """Delete activated repo metadata (PG or JSON file)."""
        if self._pool is not None:
            self._delete_metadata_pg(username, user_alias)
        else:
            self._delete_metadata_file(username, user_alias)

    def _delete_metadata_file(self, username: str, user_alias: str) -> None:
        """Delete metadata JSON file (standalone mode)."""
        metadata_path = self._safe_user_scoped_path(
            username, f"{user_alias}_metadata.json"
        )
        if os.path.exists(metadata_path):
            os.remove(metadata_path)

    def _delete_metadata_pg(self, username: str, user_alias: str) -> None:
        """Delete metadata from PostgreSQL (cluster mode)."""
        assert self._pool is not None
        with self._pool.connection() as conn:
            conn.execute(
                "DELETE FROM activated_repos WHERE username = %s AND user_alias = %s",
                (username, user_alias),
            )
            conn.commit()

    def _list_user_repos(self, username: str) -> List[dict]:
        """List activated repos for a user (PG or filesystem scan)."""
        if self._pool is not None:
            return self._list_user_repos_pg(username)
        return self._list_user_repos_fs(username)

    def _list_user_repos_fs(self, username: str) -> List[dict]:
        """List activated repos for a user from filesystem (standalone mode)."""
        user_dir = self._safe_user_dir(username)
        if not os.path.exists(user_dir):
            return []
        working_copies = self._working_copies()
        repos = []
        for filename in os.listdir(user_dir):
            if filename.endswith("_metadata.json"):
                metadata_path = os.path.join(user_dir, filename)
                try:
                    with open(metadata_path) as f:
                        repo_data = json.load(f)
                    user_alias = repo_data.get("user_alias", "")
                    repo_dir = self._safe_user_scoped_path(username, user_alias)
                    if working_copies.exists(repo_dir):
                        repo_data.setdefault("username", username)
                        repos.append(repo_data)
                except (json.JSONDecodeError, KeyError, IOError) as e:
                    self.logger.warning(
                        "Skipping corrupted metadata file %s: %s",
                        metadata_path,
                        e,
                    )
                    continue
                except ActivatedRepoError as e:
                    # This is
                    # well-formed JSON -- the metadata file is NOT corrupted.
                    # Its stored user_alias failed the path-safety
                    # containment check (a legacy row predating
                    # account-creation-time username validation,
                    # or on-disk tampering). A distinct message avoids
                    # misdiagnosing a security rejection as data corruption.
                    self.logger.warning(
                        "Skipping metadata file %s: user_alias failed "
                        "path-safety check: %s",
                        metadata_path,
                        e,
                    )
                    continue
        return repos

    def _list_all_repos(self) -> List[dict]:
        """List all activated repos (PG or filesystem scan)."""
        if self._pool is not None:
            return self._list_all_repos_pg()
        return self._list_all_repos_fs()

    def _list_all_repos_fs(self) -> List[dict]:
        """List all activated repos from filesystem (standalone mode).

        Unlike _list_user_repos_fs (which hides dangling registrations so that
        per-user consumers only see usable repos), this admin path includes ALL
        registrations regardless of whether the on-disk directory exists.  Each
        entry carries a boolean ``path_exists`` field so admins can identify and
        clean up dangling registrations.
        """
        if not os.path.exists(self.activated_repos_dir):
            return []
        working_copies = self._working_copies()
        all_repos: List[dict] = []
        for username in os.listdir(self.activated_repos_dir):
            if username in RESERVED_ACTIVATED_REPOS_DIR_NAMES:
                # A server-owned entry (e.g. '.trash'), not a username.
                continue
            user_dir = os.path.join(self.activated_repos_dir, username)
            if not os.path.isdir(user_dir):
                continue
            for filename in os.listdir(user_dir):
                if not filename.endswith("_metadata.json"):
                    continue
                metadata_path = os.path.join(user_dir, filename)
                try:
                    with open(metadata_path) as f:
                        repo_data = json.load(f)
                    user_alias = repo_data.get("user_alias", "")
                    repo_dir = self._safe_user_scoped_path(username, user_alias)
                    repo_data.setdefault("username", username)
                    repo_data["path_exists"] = working_copies.exists(repo_dir)
                    all_repos.append(repo_data)
                except (json.JSONDecodeError, KeyError, IOError) as e:
                    self.logger.warning(
                        "Skipping corrupted metadata file %s: %s",
                        metadata_path,
                        e,
                    )
                    continue
                except ActivatedRepoError as e:
                    # See
                    # _list_user_repos_fs's identical split for the full
                    # rationale -- this is well-formed JSON whose
                    # user_alias failed the path-safety containment check,
                    # not a corrupted file.
                    self.logger.warning(
                        "Skipping metadata file %s: user_alias failed "
                        "path-safety check: %s",
                        metadata_path,
                        e,
                    )
                    continue
        return all_repos

    def _list_user_repos_pg(self, username: str) -> List[dict]:
        """List activated repos for a user from PostgreSQL (cluster mode)."""
        assert self._pool is not None
        with self._pool.connection() as conn:
            with conn.cursor(row_factory=_dict_row_factory()) as cur:
                rows = cur.execute(
                    "SELECT * FROM activated_repos WHERE username = %s ORDER BY user_alias",
                    (username,),
                ).fetchall()
        return [self._pg_row_to_metadata(r) for r in rows]

    def _list_all_repos_pg(self) -> List[dict]:
        """List all activated repos from PostgreSQL (cluster mode).

        Adds a ``path_exists`` boolean to each entry so the admin view is
        consistent with the solo (_list_all_repos_fs) path.
        """
        assert self._pool is not None
        with self._pool.connection() as conn:
            with conn.cursor(row_factory=_dict_row_factory()) as cur:
                rows = cur.execute(
                    "SELECT * FROM activated_repos ORDER BY username, user_alias"
                ).fetchall()
        working_copies = self._working_copies()
        result = []
        for r in rows:
            entry = self._pg_row_to_metadata(r)
            repo_path = r.get("repo_path") or ""
            entry["path_exists"] = bool(repo_path) and working_copies.exists(repo_path)
            result.append(entry)
        return result

    def activate_repository(
        self,
        username: str,
        golden_repo_alias: Optional[str] = None,
        golden_repo_aliases: Optional[List[str]] = None,
        branch_name: Optional[str] = None,
        user_alias: Optional[str] = None,
    ) -> str:
        """
        Activate a repository for a user (background job).

        Supports both single repository and composite repository activation.

        Args:
            username: Username requesting activation
            golden_repo_alias: Golden repository alias to activate (single repo)
            golden_repo_aliases: Golden repository aliases for composite activation
            branch_name: Branch to activate (defaults to golden repo's default branch)
            user_alias: User's alias for the repo (defaults to golden_repo_alias)

        Returns:
            Job ID for tracking activation progress

        Raises:
            ValueError: If both or neither golden_repo parameters provided, or invalid list
            ActivatedRepoError: If golden repo not found or already activated
        """
        # Validate mutual exclusivity and requirements
        if golden_repo_alias and golden_repo_aliases:
            raise ValueError(
                "Cannot specify both golden_repo_alias and golden_repo_aliases"
            )

        # Validate composite repository requirements BEFORE checking if at least one is provided
        # This ensures empty lists get the correct error message
        if golden_repo_aliases is not None:
            if len(golden_repo_aliases) < 2:
                raise ValueError(
                    "Composite activation requires at least 2 repositories"
                )

        if not golden_repo_alias and not golden_repo_aliases:
            raise ValueError(
                "Must specify either golden_repo_alias or golden_repo_aliases"
            )

        # Route to appropriate activation method
        if golden_repo_aliases:
            return self._activate_composite_repository(
                username=username,
                golden_repo_aliases=golden_repo_aliases,
                user_alias=user_alias,
            )

        # Single repository activation (existing logic)
        return self._activate_single_repository(
            username=username,
            golden_repo_alias=golden_repo_alias,  # type: ignore[arg-type]
            branch_name=branch_name,
            user_alias=user_alias,
        )

    def _activate_single_repository(
        self,
        username: str,
        golden_repo_alias: str,
        branch_name: Optional[str] = None,
        user_alias: Optional[str] = None,
    ) -> str:
        """
        Activate a single repository for a user (internal method).

        Args:
            username: Username requesting activation
            golden_repo_alias: Golden repository alias to activate
            branch_name: Branch to activate (defaults to golden repo's default branch)
            user_alias: User's alias for the repo (defaults to golden_repo_alias)

        Returns:
            Job ID for tracking activation progress

        Raises:
            ActivatedRepoError: If golden repo not found or already activated
        """
        # Validate golden repository exists
        golden_repo = self.golden_repo_manager.get_golden_repo(golden_repo_alias)
        if golden_repo is None:
            raise ActivatedRepoError(
                f"Golden repository '{golden_repo_alias}' not found"
            )

        # Set defaults
        if user_alias is None:
            user_alias = golden_repo_alias

        if branch_name is None:
            branch_name = golden_repo.default_branch

        # Check if repository already activated for this user
        # Raises ActivatedRepoError synchronously, here,
        # for an unsafe username/user_alias -- BEFORE the background job
        # below is ever submitted.
        repo_dir = self._safe_user_scoped_path(username, user_alias)

        if (
            self._working_copy_exists(repo_dir)
            and self._load_metadata(username, user_alias) is not None
        ):
            raise ActivatedRepoError(
                f"Repository '{user_alias}' already activated for user '{username}'"
            )

        # Submit background job
        job_id = self.background_job_manager.submit_job(
            "activate_repository",
            self._do_activate_repository,  # type: ignore[arg-type]
            # Function arguments as keyword args
            username=username,
            golden_repo_alias=golden_repo_alias,
            branch_name=branch_name,
            user_alias=user_alias,
            # Job submitter
            submitter_username=username,
            repo_alias=user_alias,  # AC5: Fix unknown repo bug
        )

        return job_id

    def _activate_composite_repository(
        self,
        username: str,
        golden_repo_aliases: List[str],
        user_alias: Optional[str] = None,
    ) -> str:
        """
        Activate a composite repository for a user (internal method).

        This is a stub implementation that will be completed in Story 1.2.

        Args:
            username: Username requesting activation
            golden_repo_aliases: List of golden repository aliases to combine
            user_alias: User's alias for the composite repo

        Returns:
            Job ID for tracking activation progress

        Raises:
            ActivatedRepoError: If validation or activation fails, or the
                content seam is delegated but cannot reach the working copies
        """
        # Content seam: a misconfigured delegated server refuses here, before
        # a job is queued (never falls back to this pod's disk).
        self._working_copies()

        # The default alias is resolved BEFORE the job is submitted: it is the
        # job's repo_alias, and submit_job's atomic (operation_type,
        # repo_alias) claim is what stops two concurrent activations of the
        # same composite -- on this pod or another -- from both passing the
        # job's "already exists" check (the loser's rollback would delete the
        # winner's in-progress composite). A None repo_alias is never claimed.
        if user_alias is None:
            user_alias = self._default_composite_alias(golden_repo_aliases)

        # Submit background job for composite activation
        job_id = self.background_job_manager.submit_job(
            "activate_composite_repository",
            self._do_activate_composite_repository,  # type: ignore[arg-type]
            # Function arguments as keyword args
            username=username,
            golden_repo_aliases=golden_repo_aliases,
            user_alias=user_alias,
            # Job submitter
            submitter_username=username,
            repo_alias=user_alias,  # AC5: Fix unknown repo bug
        )

        return job_id

    @staticmethod
    def _default_composite_alias(golden_repo_aliases: List[str]) -> str:
        """A composite's alias when the caller gives none: its members' names
        joined with ``_``, in the order given."""
        return "_".join(golden_repo_aliases)

    def _activation_pin(self, username: str, user_alias: str) -> Any:
        """Pin the copy's checkout for a whole activation: between seeding its
        index and publishing it, a stale checkout marker left at the path (a
        re-activation) must not let the served-index cache evict it. A path
        that is not safe pins nothing (the activation itself refuses it)."""
        from code_indexer.server.services.served_index_cache import (
            pinned_served_index,
        )

        try:
            path = self._safe_user_scoped_path(username, user_alias)
        except ActivatedRepoError:
            return pinned_served_index()
        return pinned_served_index(path)

    def _do_activate_composite_repository(
        self,
        username: str,
        golden_repo_aliases: List[str],
        user_alias: Optional[str] = None,
        progress_callback: Optional[Callable[[int], None]] = None,
    ) -> Dict[str, Any]:
        """``_run_activate_composite_repository`` with the copy pinned
        (``_activation_pin``)."""
        alias = user_alias or self._default_composite_alias(golden_repo_aliases)
        with self._activation_pin(username, alias):
            return self._run_activate_composite_repository(
                username, golden_repo_aliases, user_alias, progress_callback
            )

    def _run_activate_composite_repository(
        self,
        username: str,
        golden_repo_aliases: List[str],
        user_alias: Optional[str] = None,
        progress_callback: Optional[Callable[[int], None]] = None,
    ) -> Dict[str, Any]:
        """
        Perform actual composite repository activation.

        Creates a composite repository structure using ProxyInitializer and
        CoW clones of each golden repository.

        Content seam (``content_backend='delegated'``): the composite
        directory and its members live on content-service, each member created
        by the same delegated clone as a single activation (files via
        ``/clone-path``, git via git-service, index state seeded on this pod). The
        composite's proxy config and every member's index are this pod's index
        state under the composite path; the member list is the activated
        aliases themselves (see ``_composite_member_list``).

        Args:
            username: Username requesting activation
            golden_repo_aliases: List of golden repository aliases to combine
            user_alias: User's alias for the composite repo
            progress_callback: Optional callback for progress updates

        Returns:
            Result dictionary with success status and message

        Raises:
            ActivatedRepoError: If validation or activation fails
        """

        def update_progress(percent: int, message: str = "") -> None:
            """Helper to update progress with logging."""
            if progress_callback:
                progress_callback(percent)
            if message:
                self.logger.info(
                    f"Composite activation progress ({percent}%): {message}"
                )

        try:
            # Step 0: Validate golden repositories exist
            update_progress(
                5, f"Validating {len(golden_repo_aliases)} golden repositories"
            )
            for alias in golden_repo_aliases:
                if self.golden_repo_manager.get_golden_repo(alias) is None:
                    raise ActivatedRepoError(f"Golden repository '{alias}' not found")

            # Step 1: Determine user_alias (default to joined names if not provided)
            if user_alias is None:
                user_alias = self._default_composite_alias(golden_repo_aliases)
                self.logger.info(
                    f"User alias not provided, defaulting to: {user_alias}"
                )

            update_progress(
                10,
                f"Starting composite activation '{user_alias}' for user '{username}'",
            )

            # Step 2: Create base directory structure
            # Validates BEFORE any directory is
            # created -- an unsafe username/user_alias raises here.
            composite_path_str = self._safe_user_scoped_path(username, user_alias)
            user_dir = self._safe_user_dir(username)
            delegated = self._working_copies().is_delegated
            # Content seam: delegated content backend creates the copies' parents itself.
            if not delegated:
                ensure_activated_user_dir(user_dir)

            composite_path = Path(composite_path_str)

            # Check if already exists
            if self._composite_exists(composite_path, delegated):
                raise ActivatedRepoError(
                    f"Composite repository '{user_alias}' already exists for user '{username}'"
                )

            self._create_composite_dir(composite_path, delegated)
            update_progress(20, f"Created composite directory at {composite_path}")

            # Step 3: Use ProxyInitializer to create proxy configuration
            update_progress(25, "Initializing proxy configuration")
            try:
                from ...proxy.proxy_initializer import ProxyInitializer

                proxy_init = ProxyInitializer(composite_path)
                if delegated:
                    # The composite path on this pod holds index state only:
                    # nothing to discover yet (the members are cloned next)
                    # and no parent proxy to nest under -- the parents are the
                    # user's directory and the activated-repos root.
                    proxy_init.create_proxy_config()
                else:
                    proxy_init.initialize(force=True)
                update_progress(30, "Proxy configuration initialized")

                # Add FilesystemVectorStore and VoyageAI config for composite repos
                self._update_composite_config(composite_path)

            except Exception as e:
                # Activation failure — clean up the partially-created composite
                # directory.  Path is trusted: composite_path =
                # self.activated_repos_dir / username / user_alias, computed
                # entirely from instance state and validated function args in
                # this frame.  No metadata row was ever written (Step 6 comes
                # later), so the rename-to-trash pattern used during
                # deactivation is both unnecessary and inappropriate here.
                self._discard_failed_composite(
                    composite_path, delegated, golden_repo_aliases
                )
                raise ActivatedRepoError(
                    f"Failed to initialize proxy configuration: {str(e)}"
                )

            # Step 4: CoW clone each golden repository as subdirectory
            total_repos = len(golden_repo_aliases)
            cloned_count = 0

            for idx, alias in enumerate(golden_repo_aliases):
                progress_percent = 30 + int((idx / total_repos) * 50)
                update_progress(
                    progress_percent,
                    f"Cloning repository {idx + 1}/{total_repos}: {alias}",
                )

                subrepo_path = composite_path / alias

                try:
                    # Use canonical path resolution for versioned repos (under
                    # a delegated IndexStore: the golden index served here)
                    served_golden = (
                        self._serve_golden_index_here(alias)
                        if self._activated_index().is_delegated()
                        else None
                    )
                    golden_repo_actual_path = (
                        served_golden
                        or self.golden_repo_manager.get_actual_repo_path(alias)
                    )
                    # Reuse existing CoW clone method
                    success = self._clone_with_copy_on_write(
                        str(golden_repo_actual_path),
                        str(subrepo_path),
                        golden_repo_alias=alias,
                    )

                    if not success:
                        raise ActivatedRepoError(
                            f"Failed to clone repository '{alias}'"
                        )

                    cloned_count += 1
                    self.logger.info(
                        f"Successfully cloned {alias} ({cloned_count}/{total_repos})"
                    )

                except Exception as e:
                    # Activation failure during CoW clone — roll back the
                    # partially-created composite directory.  Path is trusted:
                    # composite_path = self.activated_repos_dir / username /
                    # user_alias, freshly created in this function frame.  No
                    # metadata row exists yet (Step 6 writes it only after all
                    # clones succeed), so the deactivation rename-to-trash path
                    # is not applicable here.
                    self.logger.error(
                        f"Failed to clone repository '{alias}': {str(e)}",
                        extra={"correlation_id": get_correlation_id()},
                    )
                    self._discard_failed_composite(
                        composite_path,
                        delegated,
                        golden_repo_aliases,
                        cloned=golden_repo_aliases[:idx],
                    )
                    raise ActivatedRepoError(
                        f"Failed to clone repository '{alias}': {str(e)}"
                    )

            update_progress(80, f"All {total_repos} repositories cloned successfully")

            # Step 5: Refresh discovered repositories using ProxyConfigManager
            update_progress(85, "Discovering cloned repositories")
            try:
                from ...proxy.config_manager import ProxyConfigManager

                proxy_config = ProxyConfigManager(composite_path)
                if delegated:
                    proxy_config.set_repositories(
                        self._composite_member_list(golden_repo_aliases)
                    )
                else:
                    proxy_config.refresh_repositories()
                update_progress(90, "Repository discovery completed")
            except Exception as e:
                # Activation failure during proxy-config refresh — roll back
                # the composite directory.  Path is trusted: composite_path =
                # self.activated_repos_dir / username / user_alias, computed in
                # this frame with no user-controlled traversal.  No metadata row
                # was written (Step 6 follows this block), so the deactivation
                # rename-to-trash path does not apply.
                self.logger.error(
                    f"Failed to refresh repositories: {str(e)}",
                    extra={"correlation_id": get_correlation_id()},
                )
                self._discard_failed_composite(
                    composite_path,
                    delegated,
                    golden_repo_aliases,
                    cloned=golden_repo_aliases,
                )
                raise ActivatedRepoError(
                    f"Failed to refresh repository configuration: {str(e)}"
                )

            # Step 6: Create metadata file with discovered repos
            update_progress(95, "Creating composite repository metadata")
            activated_at = datetime.now(timezone.utc).isoformat()
            # Story #1458 AC11 (Finding 7): a dedicated, guaranteed-unique
            # per-activation UUID -- activated_at alone is second-resolution
            # and collision-prone within one clock tick, insufficient as a
            # per-clone generation/identity token on its own.
            activation_id = str(uuid.uuid4())

            # Get discovered repos from proxy config
            discovered_repos = proxy_config.get_repositories()

            metadata = {
                "user_alias": user_alias,
                "username": username,
                "path": str(composite_path),
                "is_composite": True,
                "golden_repo_aliases": golden_repo_aliases,
                "discovered_repos": discovered_repos,
                "activated_at": activated_at,
                "last_accessed": activated_at,
                "activation_id": activation_id,
            }
            # Delegated IndexStore: the proxy config and every member's index
            # are published (and recorded) so any pod can serve the composite.
            metadata.update(
                self._publish_activated_index(
                    username,
                    user_alias,
                    str(composite_path),
                    metadata,
                    discard=lambda: self._discard_failed_composite(
                        composite_path,
                        delegated,
                        golden_repo_aliases,
                        cloned=golden_repo_aliases,
                    ),
                )
            )

            try:
                self._save_metadata(username, user_alias, metadata)
            except Exception as e:
                # Activation failure: metadata write failed so no row was
                # committed.  Roll back the composite directory.  Path is
                # trusted: composite_path = self.activated_repos_dir / username
                # / user_alias, computed in this frame.  Because _save_metadata
                # raised before completing, there is no registered metadata to
                # clean up via _delete_metadata — path-based rmtree is the
                # correct rollback here.
                self.logger.error(
                    f"Failed to create metadata: {str(e)}",
                    extra={"correlation_id": get_correlation_id()},
                )
                self._discard_failed_composite(
                    composite_path,
                    delegated,
                    golden_repo_aliases,
                    cloned=golden_repo_aliases,
                )
                raise ActivatedRepoError(f"Failed to create metadata: {str(e)}")

            update_progress(
                100, f"Composite repository '{user_alias}' activated successfully"
            )

            self.logger.info(
                f"Successfully activated composite repository '{user_alias}' for user '{username}' "
                f"with {len(golden_repo_aliases)} component repositories"
            )

            return {
                "success": True,
                "message": f"Composite repository '{user_alias}' activated successfully",
                "user_alias": user_alias,
                "is_composite": True,
                "component_count": len(golden_repo_aliases),
                "component_aliases": golden_repo_aliases,
                "activation_timestamp": activated_at,
                "details": {
                    "composite_path": str(composite_path),
                    "repositories_cloned": cloned_count,
                    "proxy_mode_enabled": True,
                },
            }

        except Exception as e:
            error_msg = f"Failed to activate composite repository '{user_alias}' for user '{username}': {str(e)}"
            self.logger.error(error_msg, extra={"correlation_id": get_correlation_id()})

            # Report failure through progress callback
            if progress_callback:
                progress_callback(0)  # Reset progress to indicate failure

            # Re-raise ActivatedRepoError, wrap other exceptions
            if isinstance(e, ActivatedRepoError):
                raise
            raise ActivatedRepoError(error_msg)

    def list_activated_repositories(self, username: str) -> List[Dict[str, Any]]:
        """
        List activated repositories for a user.

        Args:
            username: Username to list repositories for

        Returns:
            List of activated repository dictionaries
        """
        return self._list_user_repos(username)

    def user_has_activated_repo(self, username: str, alias: str) -> bool:
        """Return True if *username* has *alias* in their activated-repo list.

        Used by the bare-to-global fallback (Story #1039) to decide whether
        the fallback should be skipped (activated repo takes precedence).

        Args:
            username: Authenticated user's username.
            alias: Repository alias to look up (bare, no ``-global`` suffix).

        Returns:
            ``True`` when the user has an activated repo whose ``user_alias``
            matches *alias*; ``False`` otherwise.
        """
        return alias in {
            r["user_alias"] for r in self.list_activated_repositories(username)
        }

    def list_all_activated_repositories(self) -> List[Dict[str, Any]]:
        """
        List activated repositories across all users (admin only).

        This method is intended for admin users who need to see all activated
        repositories regardless of which user activated them.

        Returns:
            List of activated repository dictionaries from all users
        """
        return self._list_all_repos()

    def find_repos_by_golden_alias(
        self, golden_repo_alias: str
    ) -> List[Dict[str, Any]]:
        """
        Find all activated repos derived from a specific golden repo.

        Args:
            golden_repo_alias: Golden repository alias to search for

        Returns:
            List of dicts with username, user_alias, is_composite for each match
        """
        matching_repos: List[Dict[str, Any]] = []

        for user_dir_name in self._activated_usernames():
            user_repos = self.list_activated_repositories(user_dir_name)

            for repo_data in user_repos:
                # Handle both single and composite repos
                if repo_data.get("golden_repo_alias") == golden_repo_alias:
                    matching_repos.append(
                        {
                            "username": user_dir_name,
                            "user_alias": repo_data["user_alias"],
                            "is_composite": repo_data.get("is_composite", False),
                        }
                    )
                # For composite repos, check if any sub-repo matches
                elif repo_data.get(
                    "is_composite"
                ) and golden_repo_alias in repo_data.get("golden_repo_aliases", []):
                    matching_repos.append(
                        {
                            "username": user_dir_name,
                            "user_alias": repo_data["user_alias"],
                            "is_composite": True,
                            "is_partial_composite": True,
                        }
                    )

        return matching_repos

    def _activated_usernames(self) -> List[str]:
        """Users that may have activated repositories, for the finders.

        Locally: the per-user directories under activated_repos_dir. Under the
        content seam those directories are not on this pod (only index state
        and solo-mode metadata are), so the registry names the users -- a
        directory scan there would silently find nobody.
        """
        if self._working_copies().is_delegated:
            return sorted(
                {
                    str(r["username"])
                    for r in self._list_all_repos()
                    if r.get("username")
                }
            )
        if not os.path.exists(self.activated_repos_dir):
            return []
        usernames = []
        for user_dir_name in os.listdir(self.activated_repos_dir):
            if user_dir_name in RESERVED_ACTIVATED_REPOS_DIR_NAMES:
                # A server-owned entry (e.g. '.trash'), not a username --
                # skip it rather than treat it as a user directory.
                continue
            user_repos_dir = os.path.join(self.activated_repos_dir, user_dir_name)
            if not os.path.isdir(user_repos_dir):
                continue
            usernames.append(user_dir_name)
        return usernames

    def deactivate_repository(
        self,
        username: str,
        user_alias: str,
        actor_username: Optional[str] = None,
    ) -> str:
        """
        Deactivate a repository for a user (background job).

        Args:
            username: Username of the resource owner (target user)
            user_alias: User's alias for the repository
            actor_username: Who actually triggered the deactivation (AC12).
                When None, defaults to username (self-service). Pass the
                admin's session username when called from an admin route.

        Returns:
            Job ID for tracking deactivation progress

        Raises:
            ActivatedRepoError: If repository not found
        """
        # Bug #1120: gate on the authoritative registry (_load_metadata), NOT on
        # os.path.exists(repo_dir).  In cluster (PG) mode the PG row IS the
        # registration; the on-disk directory may be absent (dangling registration)
        # while the row still exists.  Checking the filesystem caused a permanent
        # 404 when the dir was gone, with no front-door cleanup path.
        # _load_metadata() dispatches to PG (cluster) or JSON file (solo) and is
        # the single source of truth for both modes.
        #
        # Bug #1514: the mirror-image gap.  An activation that fails AFTER
        # creating the on-disk clone but BEFORE writing the metadata
        # registration row leaves an orphan directory with no registry
        # entry.  _do_deactivate_repository (the background-job worker)
        # already has correct orphan-cleanup logic for exactly this case
        # (Bug #1030 Fix A: no metadata, dir exists -> remove dir, return
        # success), but it was unreachable through this front door, which
        # used to raise "not found" whenever metadata was absent -- with
        # no regard for whether an on-disk directory still existed.  Only
        # a request with NEITHER metadata NOR an on-disk directory is a
        # genuine 404; when a directory exists, route through the same
        # background-job path so the existing worker-side cleanup runs.
        # get_activated_repo_path() is the same pre-existing, already-used
        # path-construction primitive _do_deactivate_repository's own
        # orphan branch relies on -- no new path-handling logic is added.
        if self._load_metadata(username, user_alias) is None:
            repo_dir = self.get_activated_repo_path(username, user_alias)
            if not self._working_copy_exists(repo_dir):
                raise ActivatedRepoError(
                    f"Activated repository '{user_alias}' not found for user '{username}'"
                )

        # Submit background job
        job_id = self.background_job_manager.submit_job(
            "deactivate_repository",
            self._do_deactivate_repository,  # type: ignore[arg-type]
            username=username,
            user_alias=user_alias,
            submitter_username=username,
            repo_alias=user_alias,  # AC5: Fix unknown repo bug
            actor_username=actor_username,  # AC12: audit trail
        )

        return job_id

    def switch_branch(
        self, username: str, user_alias: str, branch_name: str, create: bool = False
    ) -> Dict[str, Any]:
        """
        Switch branch for an activated repository with optional branch creation.

        Handles both local and remote repositories gracefully by:
        1. Attempting to fetch from origin if remote is accessible
        2. Falling back to local branch switching if fetch fails
        3. Creating new branches when create=True
        4. Setting up remote tracking branches
        5. Preserving uncommitted changes when possible
        6. Providing clear error messages for different failure scenarios

        Args:
            username: Username
            user_alias: User's alias for the repository
            branch_name: Branch to switch to
            create: Whether to create the branch if it doesn't exist

        Returns:
            Result dictionary with success status, message, and operation details

        Raises:
            ActivatedRepoError: If repository not found
            GitOperationError: If git operations fail after all fallback attempts
        """
        # Validate branch name for security
        self._validate_branch_name(branch_name)

        # Realpath-containment verified here.
        repo_dir = self._safe_user_scoped_path(username, user_alias)

        # Check if repository exists
        if (
            not self._working_copy_exists(repo_dir)
            or self._load_metadata(username, user_alias) is None
        ):
            raise ActivatedRepoError(
                f"Activated repository '{user_alias}' not found for user '{username}'"
            )

        # Bug #1514: self-heal the activated repo's OWN stale-path
        # post-checkout hook BEFORE any of this method's checkout paths
        # (remote-tracking switch, local switch, or create-branch
        # checkout) can trigger it.
        self._ensure_branch_hook_self_heal(repo_dir)

        try:
            # Step 1: Determine if we should attempt to fetch from remote.
            # The stored origin converges to its credential-free URL; the
            # golden repository's credentials are supplied at run time.
            credentials_url = self.prepare_remote_operation(username, user_alias)
            should_fetch, remote_info = self._should_fetch_from_remote(repo_dir)
            fetch_attempted = False
            fetch_successful = False

            if should_fetch:
                # Step 2: Attempt to fetch latest changes from remote
                self.logger.info(
                    f"Attempting to fetch from remote for repository '{user_alias}'"
                )
                fetch_attempted = True
                # via the git seam. A non-zero exit now surfaces as
                # CalledProcessError, caught here so the fallback path and the
                # warning message keep their exact previous shape.
                try:
                    self._git_backend.fetch(
                        repo_dir, "origin", timeout=60, credentials_url=credentials_url
                    )
                    fetch_successful = True
                    self.logger.info(
                        f"Successfully fetched from remote for repository '{user_alias}'"
                    )
                except subprocess.CalledProcessError as e:
                    self.logger.warning(
                        f"Git fetch failed for repository '{user_alias}': {format_called_process_error_diagnostic(e)}. "
                        f"Attempting local branch switching as fallback."
                    )

            # Step 3: Check for uncommitted changes
            uncommitted_changes = []
            # via the git seam; a failed status is tolerated exactly
            # as the old `returncode == 0` guard tolerated it.
            try:
                git_status_output = self._git_backend.status_porcelain(
                    repo_dir, timeout=30
                )
            except subprocess.CalledProcessError:
                git_status_output = ""

            if git_status_output.strip():
                uncommitted_changes = [
                    line.strip()[3:]
                    for line in git_status_output.strip().split("\n")
                    if line.strip()
                ]

            # Step 4: Attempt branch switching with appropriate strategy
            branch_switch_success = False
            branch_created = False
            tracking_branch_created = False
            remote_origin = None

            if fetch_successful:
                # Try with remote tracking branch first
                branch_switch_success = self._switch_to_remote_tracking_branch(
                    repo_dir, branch_name, user_alias
                )
                if branch_switch_success:
                    # Check if we created a tracking branch
                    remote_branch = f"origin/{branch_name}"
                    if self._remote_branch_listed(repo_dir, remote_branch):
                        tracking_branch_created = True
                        remote_origin = remote_branch

            if not branch_switch_success:
                # Fallback to local branch switching
                branch_switch_success = self._switch_to_local_branch(
                    repo_dir, branch_name, user_alias
                )

            if not branch_switch_success and create:
                # Try to create new branch
                try:
                    # via the git seam. CalledProcessError is caught
                    # inline so the failure stays a WARNING (never an escalation
                    # to the enclosing SubprocessError handler).
                    try:
                        self._git_backend.checkout(
                            repo_dir, branch_name, create=True, timeout=30
                        )
                        branch_switch_success = True
                        branch_created = True
                        self.logger.info(
                            f"Created new branch '{branch_name}' in repository '{user_alias}'"
                        )
                    except subprocess.CalledProcessError as e:
                        self.logger.warning(
                            f"Failed to create branch '{branch_name}': {format_called_process_error_diagnostic(e)}"
                        )

                except subprocess.TimeoutExpired:
                    self.logger.warning(
                        f"Timeout while creating branch '{branch_name}'"
                    )

            if not branch_switch_success:
                # Final error - neither remote nor local branch switching worked
                error_msg = (
                    f"Branch '{branch_name}' not found in repository '{user_alias}'"
                )
                if create:
                    error_msg += " and could not be created"
                if fetch_attempted and not fetch_successful:
                    error_msg += f" (fetch from remote failed: {remote_info})"
                raise GitOperationError(error_msg)

            # Step 4: Update metadata
            repo_data = self._load_metadata(username, user_alias)
            if repo_data is None:
                repo_data = {}

            repo_data["current_branch"] = branch_name
            repo_data["last_accessed"] = datetime.now(timezone.utc).isoformat()

            self._save_metadata(username, user_alias, repo_data)

            # ^ why reindex every switch, not only a non-default target; index = branch being left => stale hits; #2412
            # ^ invariant golden registration missing => no reindex; test:test_switch_without_golden_registration_no_reindex
            # ^ see _run_branch_delta_index; skips -global and _index_manager None; test:test_switch_back_serves_default_branch_and_embeds_only_changed_content
            golden_repo_alias_sw = repo_data.get("golden_repo_alias")
            if (
                golden_repo_alias_sw
                and self.golden_repo_manager.get_golden_repo(golden_repo_alias_sw)
                is not None
            ):
                self._run_branch_delta_index(
                    repo_dir, user_alias, **self._publishing_owner(username)
                )

            # Step 5: Return success with detailed operation information
            message = f"Successfully switched to branch '{branch_name}' in repository '{user_alias}'"

            if branch_created:
                message = f"Created and switched to new branch '{branch_name}' in repository '{user_alias}'"
            elif tracking_branch_created:
                message = f"Created local tracking branch for '{remote_origin}' in repository '{user_alias}'"

            if uncommitted_changes:
                message += " with uncommitted changes preserved"

            if fetch_attempted:
                if fetch_successful:
                    message += " (with remote sync)"
                else:
                    message += " (local branch, remote fetch failed)"
            else:
                message += " (local branch)"

            return {
                "success": True,
                "message": message,
                "created_new_branch": branch_created,
                "tracking_branch_created": tracking_branch_created,
                "remote_origin": remote_origin,
                "uncommitted_changes": bool(uncommitted_changes),
                "preserved_files": uncommitted_changes,
            }

        except subprocess.TimeoutExpired:
            raise GitOperationError("Git operation timed out")
        except Exception as e:
            if isinstance(e, (ActivatedRepoError, GitOperationError)):
                raise
            raise GitOperationError(f"Failed to switch branch: {str(e)}")

    def get_current_branch(self, username: str, user_alias: str) -> str:
        """
        Get the current branch name for an activated repository.

        Args:
            username: Username
            user_alias: User's alias for the repository

        Returns:
            Current branch name

        Raises:
            ActivatedRepoError: If repository not found
            GitOperationError: If git operations fail
        """
        # Realpath-containment verified here.
        repo_dir = self._safe_user_scoped_path(username, user_alias)

        # Check if repository exists
        if (
            not self._working_copy_exists(repo_dir)
            or self._load_metadata(username, user_alias) is None
        ):
            raise ActivatedRepoError(
                f"Activated repository '{user_alias}' not found for user '{username}'"
            )

        try:
            # First try to get current branch from git directly
            # via the git seam (same `git symbolic-ref --short HEAD`).
            # A non-zero exit (e.g. detached HEAD) raises CalledProcessError,
            # caught here so the metadata fallback below still runs.
            try:
                current_branch: str = self._git_backend.current_branch(
                    repo_dir, timeout=30
                )
                return current_branch
            except subprocess.CalledProcessError as exc:
                # Delegated: delegated Git backend reports a transport or tool failure as
                # CalledProcessError too. Only a detached HEAD reads the
                # metadata branch; anything else is the caller's error.
                if self._working_copies().is_delegated and (
                    DETACHED_HEAD_MARKER not in str(exc.stderr or "")
                ):
                    raise GitOperationError(
                        f"Failed to get current branch: {redact_url_credentials(exc.stderr or exc)}"
                    ) from exc

            # Fallback to metadata if git command fails
            repo_data = self._load_metadata(username, user_alias)
            if repo_data is not None:
                return str(repo_data.get("current_branch", "main"))
            return "main"

        except subprocess.TimeoutExpired:
            raise GitOperationError("Git operation timed out")
        except GitOperationError:
            raise
        except Exception as e:
            if self._working_copies().is_delegated:
                # The copy is not on this pod: the registry's branch is not an
                # answer to "delegated Git backend failed".
                raise GitOperationError(
                    f"Failed to get current branch: {type(e).__name__}: {e}"
                ) from e
            # Final fallback to metadata
            try:
                repo_data = self._load_metadata(username, user_alias)
                if repo_data is not None:
                    return str(repo_data.get("current_branch", "main"))
                return "main"
            except Exception:
                raise GitOperationError(f"Failed to get current branch: {str(e)}")

    def _remote_branch_listed(self, repo_dir: str, remote_branch: str) -> bool:
        """Whether ``git branch -r --list <remote_branch>`` lists it."""
        if not self._working_copies().is_delegated:
            check_remote = subprocess.run(
                ["git", "branch", "-r", "--list", remote_branch],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                timeout=30,
            )
            return check_remote.returncode == 0 and bool(check_remote.stdout.strip())
        # Content seam: the copy is on delegated content backend; delegated Git backend lists its refs.
        try:
            remotes = self._git_backend.list_branches(repo_dir, remote=True, timeout=30)
        except subprocess.CalledProcessError:
            return False
        return remote_branch in remotes

    def _detect_conflict_paths(
        self, repo_dir: str, username: str, user_alias: str
    ) -> Tuple[Optional[bool], Optional[str]]:
        """Detect real git merge conflicts (unmerged paths) in *repo_dir*.

        Uses `git diff --name-only --diff-filter=U` instead of a full
        `git status --porcelain` worktree scan -- it skips enumerating
        untracked-file directories (git diff still lstats tracked files),
        measured ~2x faster locally, and the gap widens on `hard` NFSv3
        cow-storage, where directory enumeration is far more exposed to a
        wedged mount than a targeted tracked-file check.

        Returns:
            (has_conflicts, conflict_details):
            - (True, details): confirmed real unmerged paths -- details
              names them (capped at _MAX_REPORTED_CONFLICT_PATHS).
            - (False, None): confirmed no unmerged paths.
            - (None, None): could NOT be determined -- the probe itself
              failed (subprocess timeout/OSError, or git exited
              non-zero). Callers MUST treat this as "unknown", NEVER as
              "confirmed clean": on a `hard` NFSv3 mount this path fires
              on a wedged mount (CLAUDE.md documents it as able to block
              FOREVER), exactly when a fabricated "synced" would be most
              misleading.
        """
        if self._working_copies().is_delegated:
            return self._detect_conflict_paths_delegated(repo_dir, username, user_alias)
        try:
            diff_result = subprocess.run(
                ["git", "diff", "--name-only", "--diff-filter=U"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
                timeout=_SYNC_STATUS_GIT_TIMEOUT_SECONDS,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            self.logger.warning(
                "Failed to check for unmerged paths for '%s'/'%s': %s",
                username,
                user_alias,
                e,
            )
            return None, None

        if diff_result.returncode != 0:
            self.logger.warning(
                "git diff --diff-filter=U failed for '%s'/'%s' (exit %s): %s",
                username,
                user_alias,
                diff_result.returncode,
                format_completed_process_diagnostic(diff_result),
            )
            return None, None

        unmerged_paths = [line for line in diff_result.stdout.splitlines() if line]
        return self._conflict_result(unmerged_paths)

    @staticmethod
    def _conflict_result(
        unmerged_paths: List[str],
    ) -> Tuple[Optional[bool], Optional[str]]:
        if not unmerged_paths:
            return False, None

        details = "Unmerged paths: " + ", ".join(
            unmerged_paths[:_MAX_REPORTED_CONFLICT_PATHS]
        )
        return True, details

    def _detect_conflict_paths_delegated(
        self, repo_dir: str, username: str, user_alias: str
    ) -> Tuple[Optional[bool], Optional[str]]:
        """:meth:`_detect_conflict_paths` through the git backend (git-service).

        git-service has no ``--diff-filter``; its status reports unmerged paths as
        ``UU`` (and git's own porcelain uses the two-letter unmerged codes),
        so those lines are the unmerged set. A failed probe is "unknown".
        """
        try:
            status = self._git_backend.status_porcelain(
                repo_dir, timeout=_SYNC_STATUS_GIT_TIMEOUT_SECONDS
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            self.logger.warning(
                "Failed to check for unmerged paths for '%s'/'%s': %s",
                username,
                user_alias,
                e,
            )
            return None, None
        unmerged_paths = [
            line[3:]
            for line in status.splitlines()
            if line[:2] in _UNMERGED_PORCELAIN_CODES
        ]
        return self._conflict_result(unmerged_paths)

    def _rev_parse_ref(
        self, repo_path: str, ref: str, username: str, user_alias: str
    ) -> Optional[str]:
        """Resolve *ref* to a commit SHA in *repo_path*, or None on a miss.

        Only logs on a genuine infrastructure failure (timeout/OSError) --
        a plain non-zero returncode is an expected "miss" when a caller is
        probing multiple candidate refs (e.g. refs/heads then
        refs/remotes/origin fallback); the caller logs once if ALL
        candidates miss.
        """
        if self._working_copies().is_delegated:
            try:
                return self._git_backend.rev_parse(
                    repo_path, ref, timeout=_SYNC_STATUS_GIT_TIMEOUT_SECONDS
                )
            except subprocess.CalledProcessError:
                return None
            except subprocess.TimeoutExpired as e:
                self.logger.warning(
                    "Failed to rev-parse '%s' in '%s' for '%s'/'%s': %s",
                    ref,
                    repo_path,
                    username,
                    user_alias,
                    e,
                )
                return None
        try:
            result = subprocess.run(
                ["git", "rev-parse", ref],
                cwd=repo_path,
                capture_output=True,
                text=True,
                timeout=_SYNC_STATUS_GIT_TIMEOUT_SECONDS,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            self.logger.warning(
                "Failed to rev-parse '%s' in '%s' for '%s'/'%s': %s",
                ref,
                repo_path,
                username,
                user_alias,
                e,
            )
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    def _resolve_golden_repo_path_or_warn(
        self, golden_repo_alias: str, username: str, user_alias: str
    ) -> Optional[str]:
        """Resolve the golden repo's actual clone path, WARNING on any miss.

        Two failure modes handled: (1) get_golden_repo() returns None
        (repo unregistered) -- it always reads the shared storage backend
        directly (SQLite solo / PostgreSQL cluster), never the per-worker
        golden_repos in-memory cache Bug #1314 guards against, so this is
        already cluster-safe without a separate cache-aware resolver; (2)
        get_actual_repo_path() raises GoldenRepoNotFoundError (a
        GoldenRepoError) when the DB row exists but the on-disk clone is
        missing (Bug #1317 registry-orphan state) -- NEVER let this
        escape uncaught.
        """
        golden_repo = self.golden_repo_manager.get_golden_repo(golden_repo_alias)
        if golden_repo is None:
            self.logger.warning(
                "Golden repo '%s' not found while computing sync status for '%s'/'%s'",
                golden_repo_alias,
                username,
                user_alias,
            )
            return None
        try:
            return self.golden_repo_manager.get_actual_repo_path(golden_repo_alias)
        except (GoldenRepoError, ValueError) as e:
            self.logger.warning(
                "Could not resolve golden repo path for '%s' while "
                "computing sync status for '%s'/'%s': %s",
                golden_repo_alias,
                username,
                user_alias,
                e,
            )
            return None

    def _resolve_golden_head_commit(
        self,
        golden_repo_alias: Optional[str],
        current_branch: str,
        username: str,
        user_alias: str,
    ) -> Optional[str]:
        """Resolve the golden repository's HEAD commit for *current_branch*.

        Golden repos are plain clones exposing exactly ONE local head
        (their default branch, e.g. master/main -- verified live: 17 of
        18 golden repos on the dev server have a single local head);
        every OTHER tracked branch lives only under refs/remotes/origin/*.
        Tries refs/heads/{branch} first, falls back to
        refs/remotes/origin/{branch} -- without the fallback, every
        activated repo on a non-default branch (a first-class supported
        flow, see CLAUDE.md's Bug #1203 section) could never resolve a
        golden commit. Reads the commit directly via `git rev-parse`
        rather than `git fetch` -- cheaper and non-mutating.

        Returns:
            The commit SHA, or None (WARNING logged on every degrade
            path) when the golden repo/path/branch cannot be resolved.
            Callers MUST treat None as "cannot verify" -- never fabricate
            "synced".
        """
        if not golden_repo_alias:
            self.logger.warning(
                "No single golden_repo_alias for '%s'/'%s' (composite repo?); "
                "sync status cannot be computed",
                username,
                user_alias,
            )
            return None

        golden_repo_path = self._resolve_golden_repo_path_or_warn(
            golden_repo_alias, username, user_alias
        )
        if golden_repo_path is None:
            return None

        for ref in (
            f"refs/heads/{current_branch}",
            f"refs/remotes/origin/{current_branch}",
        ):
            commit = self._rev_parse_ref(golden_repo_path, ref, username, user_alias)
            if commit is not None:
                return commit

        self.logger.warning(
            "Could not resolve golden branch '%s' (tried refs/heads and "
            "refs/remotes/origin) for '%s'/'%s'",
            current_branch,
            username,
            user_alias,
        )
        return None

    @staticmethod
    def _sync_result(
        current_branch: str,
        sync_status: Optional[str],
        has_conflicts: bool,
        conflict_details: Optional[str],
        last_sync_time: Optional[str],
    ) -> Dict[str, Any]:
        return {
            "current_branch": current_branch,
            "sync_status": sync_status,
            "has_conflicts": has_conflicts,
            "conflict_details": conflict_details,
            "last_sync_time": last_sync_time,
        }

    def compute_sync_status(self, username: str, user_alias: str) -> Dict[str, Any]:
        """
        Compute REAL sync status for an activated repository (Bug #1740 /
        Bug #1743), replacing the previous facade that read
        ``metadata.get("sync_status")`` -- a key nothing ever wrote.

        Classification: "conflict" (real git unmerged paths, see
        _detect_conflict_paths), "needs_sync" (activated HEAD != golden
        branch HEAD), "synced" (HEAD commits match), or None ("unknown"
        -- sync status could not be verified: unresolvable activated
        HEAD, golden repo, or golden branch commit). A WARNING is logged
        on every unverifiable path. This NEVER falls back to "synced" --
        fabricating a claim the server cannot substantiate would
        reproduce #1740's exact original symptom. Read-only inspection
        must never crash, but "never crash" means "report unknown", not
        "report good".

        Args:
            username: Username
            user_alias: User's alias for the repository

        Returns:
            Dict with keys: current_branch, sync_status, has_conflicts,
            conflict_details, last_sync_time. Note: has_conflicts is
            False whenever sync_status is None -- that combination means
            "not confirmed conflicted" (the probe couldn't determine
            anything), not "confirmed clean".

        Raises:
            ActivatedRepoError: If the activated repository is not found
        """
        metadata = self._load_metadata(username, user_alias)
        # Consolidated into the single shared
        # containment helper (this used to be a bespoke inline realpath
        # check -- the ONLY containment check that existed anywhere in
        # this class before this change).
        try:
            repo_dir = self._safe_user_scoped_path(username, user_alias)
        except ActivatedRepoError:
            raise ActivatedRepoError(
                f"Invalid repository alias '{user_alias}' for user '{username}'"
            )
        if metadata is None or not self._working_copy_exists(repo_dir):
            raise ActivatedRepoError(
                f"Activated repository '{user_alias}' not found for user '{username}'"
            )

        current_branch = metadata.get("current_branch") or "main"
        last_sync_time = metadata.get("last_accessed")

        has_conflicts, conflict_details = self._detect_conflict_paths(
            repo_dir, username, user_alias
        )
        if has_conflicts is None:
            # The probe itself could not determine anything (timeout,
            # OSError, or non-zero exit -- already WARNING-logged inside
            # _detect_conflict_paths). NEVER treat this as "confirmed no
            # conflicts" -- report unknown, don't fabricate synced/needs_sync.
            return self._sync_result(current_branch, None, False, None, last_sync_time)
        if has_conflicts:
            return self._sync_result(
                current_branch, "conflict", True, conflict_details, last_sync_time
            )

        activated_head = self._rev_parse_ref(repo_dir, "HEAD", username, user_alias)
        if activated_head is None:
            self.logger.warning(
                "Could not resolve activated HEAD for '%s'/'%s'; sync status "
                "cannot be verified",
                username,
                user_alias,
            )
            return self._sync_result(current_branch, None, False, None, last_sync_time)

        golden_head = self._resolve_golden_head_commit(
            metadata.get("golden_repo_alias"),
            current_branch,
            username,
            user_alias,
        )
        sync_status = (
            None
            if golden_head is None
            else ("synced" if activated_head == golden_head else "needs_sync")
        )
        return self._sync_result(
            current_branch, sync_status, False, None, last_sync_time
        )

    def sync_with_golden_repository(
        self, username: str, user_alias: str
    ) -> Dict[str, Any]:
        """
        Sync activated repository with its golden repository.

        This operation:
        1. Fetches latest changes from the golden repository (origin remote)
        2. Merges changes into the current branch
        3. Updates last_accessed timestamp in metadata

        Args:
            username: Username
            user_alias: User's alias for the repository

        Returns:
            Result dictionary with success status and message

        Raises:
            ActivatedRepoError: If repository not found
            GitOperationError: If git sync operations fail
        """
        # Realpath-containment verified here.
        repo_dir = self._safe_user_scoped_path(username, user_alias)

        # Check if repository exists
        repo_data = self._load_metadata(username, user_alias)
        if not self._working_copy_exists(repo_dir) or repo_data is None:
            raise ActivatedRepoError(
                f"Activated repository '{user_alias}' not found for user '{username}'"
            )

        try:
            current_branch = repo_data.get("current_branch", "master")
            golden_repo_alias = repo_data.get("golden_repo_alias")

            # Check if this is a git repository
            if not self._working_copies().is_git_repo(repo_dir):
                raise GitOperationError(
                    f"Repository '{user_alias}' is not a git repository - sync not supported"
                )

            # Story #636: Check and migrate legacy remotes before fetch
            if (
                golden_repo_alias
                and self.golden_repo_manager.get_golden_repo(golden_repo_alias)
                is not None
            ):
                # Use canonical path resolution to handle versioned repos (Bug #3, #4 fix)
                golden_repo_path = self.golden_repo_manager.get_actual_repo_path(
                    golden_repo_alias
                )
                self._detect_and_migrate_legacy_remotes(repo_dir, golden_repo_path)
            else:
                self.logger.warning(
                    f"Cannot migrate remotes for '{user_alias}': golden repo alias '{golden_repo_alias}' not found"
                )

            # The stored origin converges to its credential-free URL (the
            # sync below fetches from the local golden remote).
            self.prepare_remote_operation(username, user_alias)

            # Step 1: Fetch from golden (local golden repository) - Story #636
            self.logger.info(
                f"Syncing repository '{user_alias}' with golden repository"
            )

            # via the git seam. CalledProcessError is caught here,
            # before the enclosing SubprocessError-family handlers, so both the
            # "not accessible" error and the local-only fallback keep their
            # exact previous shape.
            try:
                self._git_backend.fetch(repo_dir, "golden", timeout=120)
            except subprocess.CalledProcessError as e:
                fetch_stderr = e.stderr or ""
                # Check if this is a network/access error or missing remote
                if "not a git repository" in fetch_stderr.lower():
                    raise GitOperationError(
                        f"Golden repository not accessible for sync: "
                        f"{format_called_process_error_diagnostic(e)}"
                    )
                else:
                    self.logger.warning(
                        f"Git fetch failed for repository '{user_alias}': "
                        f"{format_called_process_error_diagnostic(e)}"
                    )
                    # Continue with local-only sync message
                    return {
                        "success": True,
                        "message": f"Repository '{user_alias}' is up to date (fetch failed, no changes applied)",
                        "changes_applied": False,
                    }

            # Step 2: Check if there are changes to merge
            # Compare current branch with golden branch
            # via the git seam; a failed diff is tolerated exactly as
            # the old `returncode == 0` guard tolerated it (treated as "no changes").
            try:
                changed_files = self._git_backend.diff_name_only(
                    repo_dir, f"HEAD..golden/{current_branch}", timeout=30
                )
            except subprocess.CalledProcessError:
                changed_files = []

            has_changes = bool(changed_files)

            if not has_changes:
                # No changes to sync
                return {
                    "success": True,
                    "message": f"Repository '{user_alias}' is already up to date",
                    "changes_applied": False,
                }

            # Step 3: Merge changes from golden
            # via the git seam. CalledProcessError is rebuilt into the
            # identical conflict/failure messages from e.stdout/e.stderr.
            try:
                self._git_backend.merge(
                    repo_dir, f"golden/{current_branch}", timeout=120
                )
            except subprocess.CalledProcessError as e:
                merge_stdout = e.stdout or ""
                merge_stderr = e.stderr or ""
                # Merge conflict or error
                if (
                    "conflict" in merge_stdout.lower()
                    or "conflict" in merge_stderr.lower()
                ):
                    raise GitOperationError(
                        f"Sync failed due to merge conflicts in repository '{user_alias}'. "
                        "Manual resolution required."
                    )
                else:
                    raise GitOperationError(
                        f"Sync failed for repository '{user_alias}': "
                        f"{format_called_process_error_diagnostic(e)}"
                    )

            # Step 4: Update metadata timestamp
            repo_data["last_accessed"] = datetime.now(timezone.utc).isoformat()

            self._save_metadata(username, user_alias, repo_data)

            # Step 4.5 (Bug #1203): Run branch-aware delta reindex when the
            # current branch differs from the golden repo's default branch.
            # Merged changes on a non-default branch may shift file content
            # relative to the stored embeddings; reindex corrects this.
            # _run_branch_delta_index is a no-op when _index_manager is None
            # or when user_alias ends with '-global'.
            _gr_alias_sync = repo_data.get("golden_repo_alias")
            if _gr_alias_sync:
                _gr_sync = self.golden_repo_manager.get_golden_repo(_gr_alias_sync)
                if _gr_sync is not None and current_branch != _gr_sync.default_branch:
                    self._run_branch_delta_index(
                        repo_dir, user_alias, **self._publishing_owner(username)
                    )

            # Step 5: Return success message with details
            # changed_files was computed from the diff above (the seam
            # returns the same stripped, non-empty --name-only lines).

            self.logger.info(
                f"Successfully synced repository '{user_alias}' with golden repository"
            )

            return {
                "success": True,
                "message": f"Successfully synced repository '{user_alias}' with golden repository",
                "changes_applied": True,
                "files_changed": len(changed_files),
                "changed_files": changed_files[
                    :10
                ],  # Limit to first 10 for response size
            }

        except subprocess.TimeoutExpired:
            raise GitOperationError("Git sync operation timed out")
        except (json.JSONDecodeError, KeyError, IOError) as e:
            raise ActivatedRepoError(f"Failed to read repository metadata: {str(e)}")
        except Exception as e:
            if isinstance(e, (ActivatedRepoError, GitOperationError)):
                raise
            raise GitOperationError(f"Failed to sync repository: {str(e)}")

    def list_repository_branches(
        self, username: str, user_alias: str
    ) -> Dict[str, Any]:
        """
        List all branches available in an activated repository.

        Returns both local and remote branches, indicating the current branch.

        Args:
            username: Username
            user_alias: User's alias for the repository

        Returns:
            Dictionary containing branch information

        Raises:
            ActivatedRepoError: If repository not found
            GitOperationError: If git operations fail
        """
        # Realpath-containment verified here.
        repo_dir = self._safe_user_scoped_path(username, user_alias)

        # Check if repository exists
        repo_data = self._load_metadata(username, user_alias)
        if not self._working_copy_exists(repo_dir) or repo_data is None:
            raise ActivatedRepoError(
                f"Activated repository '{user_alias}' not found for user '{username}'"
            )

        # Check if this is a git repository
        if not self._working_copies().is_git_repo(repo_dir):
            raise GitOperationError(
                f"Repository '{user_alias}' is not a git repository - branch listing not supported"
            )

        try:
            current_branch = repo_data.get("current_branch", "master")

            # Get list of local branches
            # via the git seam; list_branches() already returns the
            # stripped, non-empty lines the old comprehension produced.
            try:
                local_branches = self._git_backend.list_branches(
                    repo_dir, fmt="%(refname:short)", timeout=30
                )
            except subprocess.CalledProcessError as e:
                raise GitOperationError(
                    f"Failed to list local branches: {format_called_process_error_diagnostic(e)}"
                )

            # Get list of remote branches
            remote_branches = []
            try:
                remote_branches = [
                    branch
                    for branch in self._git_backend.list_branches(
                        repo_dir, remote=True, fmt="%(refname:short)", timeout=30
                    )
                    if not branch.endswith("/HEAD")
                ]
            except subprocess.CalledProcessError:
                remote_branches = []

            # Get detailed branch information
            all_branches = []

            for branch in local_branches:
                branch_info = {
                    "name": branch,
                    "type": "local",
                    "is_current": branch == current_branch,
                }

                # Try to get last commit info for this branch
                branch_info.update(self._last_commit_info(repo_dir, branch))

                all_branches.append(branch_info)

            # Add remote branches that don't have local counterparts
            for remote_branch in remote_branches:
                # Extract branch name without remote prefix (e.g., "origin/feature" -> "feature")
                if "/" in remote_branch:
                    remote_name = remote_branch.split("/", 1)[1]
                else:
                    remote_name = remote_branch

                # Skip if we already have this branch locally
                if remote_name not in local_branches:
                    branch_info = {
                        "name": remote_name,
                        "type": "remote",
                        "remote_ref": remote_branch,
                        "is_current": False,
                    }

                    # Try to get commit info for remote branch
                    branch_info.update(self._last_commit_info(repo_dir, remote_branch))

                    all_branches.append(branch_info)

            return {
                "branches": all_branches,
                "current_branch": current_branch,
                "total_branches": len(all_branches),
                "local_branches": len(local_branches),
                "remote_branches": len(
                    [b for b in all_branches if b["type"] == "remote"]
                ),
            }

        except subprocess.TimeoutExpired:
            raise GitOperationError("Branch listing operation timed out")
        except (json.JSONDecodeError, KeyError, IOError) as e:
            raise ActivatedRepoError(f"Failed to read repository metadata: {str(e)}")
        except Exception as e:
            if isinstance(e, (ActivatedRepoError, GitOperationError)):
                raise
            raise GitOperationError(f"Failed to list branches: {str(e)}")

    _LAST_COMMIT_FORMAT = "%H|%s|%ai"

    def _last_commit_info(self, repo_dir: str, ref: str) -> Dict[str, str]:
        """``git log -1`` of *ref* as branch-listing fields; {} when unknown."""
        if self._working_copies().is_delegated:
            try:
                raw = self._git_backend.log_raw(
                    repo_dir, self._LAST_COMMIT_FORMAT, [ref], max_count=1, timeout=10
                )
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                return {}
            output = raw.decode("utf-8", errors="replace")
        else:
            try:
                commit_result = subprocess.run(
                    ["git", "log", "-1", f"--format={self._LAST_COMMIT_FORMAT}", ref],
                    cwd=repo_dir,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            except subprocess.TimeoutExpired:
                return {}  # Skip commit info if it times out
            if commit_result.returncode != 0:
                return {}
            output = commit_result.stdout
        commit_info = output.strip().split("|")
        if not output.strip() or len(commit_info) < 3:
            return {}
        return {
            "last_commit_hash": commit_info[0][:8],  # Short hash
            "last_commit_message": commit_info[1],
            "last_commit_date": commit_info[2],
        }

    def get_repository(
        self, username: str, user_alias: str, *, touch: bool = True
    ) -> Optional[Dict[str, Any]]:
        """
        Get repository metadata with fresh discovered_repos for composite repos.

        For composite repositories, refreshes the discovered_repos list from
        the proxy configuration to ensure it reflects current state.

        Args:
            username: Username
            user_alias: User's alias for the repository
            touch: If True (default), stamp last_accessed and persist metadata.
                   Set to False for read-only admin/dashboard paths so the reaper
                   is not defeated by non-access reads.

        Returns:
            Repository metadata dictionary or None if not found

        Raises:
            ActivatedRepoError: If metadata loading or refresh fails
        """
        # Realpath-containment verified here.
        repo_path = self._safe_user_scoped_path(username, user_alias)

        # Check if repository exists
        metadata = self._load_metadata(username, user_alias)
        if not self._working_copy_exists(repo_path) or metadata is None:
            return None

        try:
            # For composite repos, refresh discovered_repos from config
            if metadata.get("is_composite", False):
                try:
                    from ...proxy.config_manager import ProxyConfigManager

                    proxy_config = ProxyConfigManager(Path(repo_path))
                    metadata["discovered_repos"] = proxy_config.get_repositories()
                except Exception as e:
                    # Log warning but don't fail - use existing discovered_repos
                    self.logger.warning(
                        f"Failed to refresh discovered_repos for '{user_alias}': {str(e)}. "
                        f"Using cached list."
                    )

            if touch:
                # Update last_accessed timestamp
                metadata["last_accessed"] = datetime.now(timezone.utc).isoformat()

                # Save updated metadata
                self._save_metadata(username, user_alias, metadata)

            return metadata

        except (json.JSONDecodeError, KeyError, IOError) as e:
            raise ActivatedRepoError(
                f"Failed to load metadata for repository '{user_alias}': {str(e)}"
            )

    def _activated_index(self) -> Any:
        """The IndexStore facade for activated copies (``ActivatedIndexStore``)."""
        facade = getattr(self, "_activated_index_store", None)
        if facade is None:
            from code_indexer.server.services.activated_index_store import (
                ActivatedIndexStore,
            )

            facade = ActivatedIndexStore()
            self._activated_index_store = facade
        return facade

    def serve_index_here(self, username: str, user_alias: str) -> str:
        """The copy's path, with this pod holding the index version the
        registry records for it (``index_store_backend: delegated``).

        Checks the registry for THIS user first: no registration is
        ``ActivatedRepoError`` ("not found"), before any copy or index is
        touched. A failed checkout raises. Under the local store this is
        ``get_activated_repo_path`` (no registry read, nothing fetched).
        """
        repo_path = self.get_activated_repo_path(username, user_alias)
        facade = self._activated_index()
        if not facade.is_delegated():
            return repo_path
        metadata = self._load_metadata(username, user_alias)
        if metadata is None:
            raise ActivatedRepoError(
                f"Repository '{user_alias}' not found for user '{username}'"
            )
        facade.serve(username, user_alias, repo_path, metadata)
        return repo_path

    def _clone_timeout(self) -> int:
        """The CoW/seed deadline: ``resource_config.cow_clone_timeout``."""
        rc = getattr(self.golden_repo_manager, "resource_config", None)
        timeout: int = (
            getattr(rc, "cow_clone_timeout", self._COW_CLONE_TIMEOUT_DEFAULT)
            if rc is not None
            else self._COW_CLONE_TIMEOUT_DEFAULT
        )
        return timeout

    def registration(self, username: str, user_alias: str) -> Optional[Dict[str, Any]]:
        """The copy's registry entry as stored (no side effects), or None."""
        return self._load_metadata(username, user_alias)

    def seed_index_from_golden(self, username: str, user_alias: str) -> None:
        """Re-create this pod's index state for a registered (single) copy from
        its golden repository's served index, as activation does -- for a copy
        whose own index is held nowhere (IndexStore backfill). Raises."""
        metadata = self._load_metadata(username, user_alias)
        if metadata is None:
            raise ActivatedRepoError(
                f"Repository '{user_alias}' not found for user '{username}'"
            )
        golden_alias = metadata.get("golden_repo_alias")
        if not golden_alias:
            raise ActivatedRepoError(
                f"Repository '{user_alias}' records no golden repository"
            )
        self._seed_index_state(
            self._golden_source_for_activation(golden_alias),
            self.get_activated_repo_path(username, user_alias),
            timeout=self._clone_timeout(),
            cancel_check=None,
            golden_repo_alias=golden_alias,
        )

    def publish_index(
        self, username: str, user_alias: str, *, fresh: bool = False
    ) -> None:
        """Publish the index this pod just built for the copy (a reindex, a
        branch switch or sync) on top of the version it was built from, and
        record the new version in the registry. ``fresh``: over whatever the
        store holds (an index from before publishing existed). No-op under the
        local store. Raises on failure -- including another pod publishing in
        between."""
        facade = self._activated_index()
        if not facade.is_delegated():
            return
        metadata = self._load_metadata(username, user_alias)
        if metadata is None:
            raise ActivatedRepoError(
                f"Repository '{user_alias}' not found for user '{username}'"
            )
        repo_path = self.get_activated_repo_path(username, user_alias)
        # Use the marker this pod wrote at checkout as the CAS base, not the
        # registry's value (which another pod may have updated in between).
        marker = Path(repo_path) / CHECKED_OUT_MARKER
        try:
            marker_version = marker.read_text()
        except OSError:
            marker_version = None
        if marker_version:
            metadata[INDEX_VERSION_FIELD] = marker_version
        metadata.update(
            facade.publish(username, user_alias, repo_path, metadata, fresh=fresh)
        )
        try:
            self._save_metadata(username, user_alias, metadata)
        except Exception:
            self.logger.warning(
                "publish_index: first metadata-save attempt failed for "
                "%s/%s (store version %s); retrying once",
                username,
                user_alias,
                metadata.get(INDEX_VERSION_FIELD, "?"),
                exc_info=True,
            )
            self._save_metadata(username, user_alias, metadata)

    def get_activated_repo_path(self, username: str, user_alias: str) -> str:
        """
        Get the filesystem path to an activated repository.

        Args:
            username: Username
            user_alias: User's alias for the repository

        Returns:
            Absolute path to the activated repository directory

        Raises:
            ActivatedRepoError: If username/user_alias is unsafe or the
                resulting path escapes activated_repos_dir.
        """
        return self._safe_user_scoped_path(username, user_alias)

    def get_wiki_enabled(self, username: str, user_alias: str) -> bool:
        """Check if wiki is enabled for an activated repo (read-only, no side effects).

        Reads the metadata file directly without updating last_accessed or
        writing to disk.  Returns False if the repo does not exist or
        wiki_enabled is not set.

        Args:
            username: Username
            user_alias: User's alias for the repository

        Returns:
            True if wiki is enabled, False otherwise
        """
        metadata = self._load_metadata(username, user_alias)
        if metadata is None:
            return False
        return bool(metadata.get("wiki_enabled", False))

    def touch_last_accessed(
        self,
        username: str,
        user_alias: str,
        throttle_seconds: float = 3600,
    ) -> None:
        """Stamp last_accessed for an activated repo, throttled to avoid excessive writes.

        Reads metadata directly (no composite-repo refresh) and only persists a
        new timestamp when the existing last_accessed is absent or older than
        throttle_seconds.  Non-fatal: all exceptions are caught and logged at
        WARNING so a storage error never aborts the caller (typically the search
        path).

        Args:
            username: Username
            user_alias: User's alias for the repository
            throttle_seconds: Minimum seconds between writes (default 3600 = 1h)
        """
        try:
            metadata = self._load_metadata(username, user_alias)
            if metadata is None:
                return

            existing_ts = metadata.get("last_accessed")
            if existing_ts is not None:
                try:
                    last_dt = datetime.fromisoformat(existing_ts)
                    age_seconds = (datetime.now(timezone.utc) - last_dt).total_seconds()
                    if age_seconds < throttle_seconds:
                        return
                except (ValueError, TypeError):
                    # Unparseable timestamp — treat as absent and refresh
                    pass

            metadata["last_accessed"] = datetime.now(timezone.utc).isoformat()
            self._save_metadata(username, user_alias, metadata)
        except Exception as exc:
            self.logger.warning(
                "touch_last_accessed: failed for %s/%s: %s",
                username,
                user_alias,
                exc,
            )

    def set_wiki_enabled(self, username: str, user_alias: str, enabled: bool) -> None:
        """Set wiki_enabled flag on activated repo metadata.

        Args:
            username: Username
            user_alias: User's alias for the repository
            enabled: True to enable wiki, False to disable

        Raises:
            ActivatedRepoError: If the repository metadata file does not exist
        """
        metadata = self._load_metadata(username, user_alias)
        if metadata is None:
            raise ActivatedRepoError(
                f"Repository '{user_alias}' not found for user '{username}'"
            )
        metadata["wiki_enabled"] = enabled
        self._save_metadata(username, user_alias, metadata)

    def _cleanup_orphaned_clone_after_failure(
        self, activated_repo_path: str, user_alias: str
    ) -> None:
        """Bug #1349: best-effort, BOUNDED-retry removal of a clone-phase
        orphan directory after a clone-phase failure/cancellation.

        A single-instant os.path.exists() check (the #1345 fix) can miss a
        partial clone directory that an async/NFS-backed clone backend
        (e.g. the CoW Storage Daemon) is still materializing a beat after
        the failure/cancellation exception has already propagated past
        the check -- the daemon then finishes the reflink copy afterward,
        leaving a permanent, unregistered orphan on shared storage.

        shutil.rmtree(path, ignore_errors=True) is a safe no-op when the
        path does not exist yet, so the first attempt is unconditional --
        no exists() gate needed (and none is a race). A short, FIXED
        iteration-count retry loop (_ORPHAN_CLEANUP_RETRY_ATTEMPTS,
        provably terminating) then gives late materialization a brief
        grace period to settle: it re-checks and, only if the path has
        reappeared, re-attempts rmtree. In the common (non-racy) case the
        path is already gone after the first rmtree, so the loop exits
        immediately on the first check with NO sleep -- this is a grace
        period on an already-failed/cancelled cleanup path, not a timeout
        on the indexing job itself (Bug #1218 invariant).
        """
        working_copies = self._working_copies()
        if isinstance(working_copies, DelegatedWorkingCopies):
            # delegated content backend's clone is synchronous: nothing materializes after
            # the call returned, so one removal is the whole cleanup.
            self._discard_delegated_copy(working_copies, activated_repo_path)
            return
        existed_before_cleanup = os.path.exists(activated_repo_path)
        shutil.rmtree(activated_repo_path, ignore_errors=True)
        removed_something = existed_before_cleanup
        retry_attempt_that_removed = 0  # 0 == removed on the immediate attempt

        # Only poll-and-retry when the path was NOT yet visible at the
        # initial check -- that is exactly the "async backend hasn't
        # materialized it yet" state this loop exists to wait out. When
        # it WAS already visible, the unconditional rmtree above already
        # removed it, so looping further would only add needless latency
        # to the common, non-racy case.
        if not existed_before_cleanup:
            for attempt in range(1, _ORPHAN_CLEANUP_RETRY_ATTEMPTS):
                time.sleep(_ORPHAN_CLEANUP_RETRY_SLEEP_SECONDS)
                if os.path.exists(activated_repo_path):
                    shutil.rmtree(activated_repo_path, ignore_errors=True)
                    removed_something = True
                    retry_attempt_that_removed = attempt
                    break

        if removed_something:
            # Bug #1349 diagnostic: logging which attempt actually caught the
            # late materialization lets us size _ORPHAN_CLEANUP_RETRY_ATTEMPTS/
            # _ORPHAN_CLEANUP_RETRY_SLEEP_SECONDS against real observed
            # NFS/CoW-daemon lag instead of guessing.
            self.logger.warning(
                f"Removing orphaned clone at '{activated_repo_path}' "
                f"after clone-phase failure/cancellation for '{user_alias}' "
                f"(retry_attempt={retry_attempt_that_removed} of "
                f"{_ORPHAN_CLEANUP_RETRY_ATTEMPTS - 1})",
                extra={"correlation_id": get_correlation_id()},
            )
        else:
            # Bug #1350 diagnostic: the #1349 loop was previously silent on
            # exhaustion, which is exactly why the real staging orphan leak
            # required manual disk inspection to detect instead of showing
            # up in logs. This is a WARNING (not ERROR) because exhaustion
            # is ambiguous: it may be a genuine no-op (the clone truly never
            # wrote anything to disk) or a late-materializing async clone
            # still in flight beyond even this widened window -- either
            # way, it is now directly observable.
            self.logger.warning(
                f"Clone-phase cleanup for '{user_alias}' at "
                f"'{activated_repo_path}' exhausted "
                f"{_ORPHAN_CLEANUP_RETRY_ATTEMPTS} attempts without "
                "observing/removing the directory; a late-materializing "
                "async clone may still be in flight.",
                extra={"correlation_id": get_correlation_id()},
            )

    def _serve_golden_index_here(self, golden_repo_alias: str) -> Optional[str]:
        """The golden repository's served path, with this pod holding its
        published index, for an activation to seed a copy from (the index may
        have been published by another pod; a pod-local clone path can hold
        an older build). Raises when it cannot; None for a golden repo with
        no alias pointer (``get_actual_repo_path`` then reports it)."""
        from code_indexer.global_repos.alias_manager import served_golden_target

        return served_golden_target(
            self.golden_repo_manager.golden_repos_dir, golden_repo_alias
        )

    def _golden_source_for_activation(self, golden_repo_alias: str) -> str:
        """The golden repository's path an activation copies from.

        * local IndexStore: ``get_actual_repo_path``, exactly as before;
        * delegated IndexStore, copies on content-service: the alias target,
          NOT checked out here -- the copy's index comes straight from the
          store (``_seed_index_state``) and its files from content-service, so
          nothing under golden-repos is read on this pod;
        * delegated IndexStore, copies on this disk: the alias target with its
          published index served here (the CoW clone copies it with the files).

        A golden alias without a pointer falls back to ``get_actual_repo_path``,
        which reports it.
        """
        if not self._activated_index().is_delegated():
            return self.golden_repo_manager.get_actual_repo_path(golden_repo_alias)
        if self._working_copies().is_delegated:
            target = self._golden_alias_document(golden_repo_alias).get("target_path")
        else:
            target = self._serve_golden_index_here(golden_repo_alias)
        if isinstance(target, str) and target:
            return target
        return self.golden_repo_manager.get_actual_repo_path(golden_repo_alias)

    def _golden_alias_document(self, golden_repo_alias: str) -> Dict[str, Any]:
        """The ``<golden_repo_alias>-global`` alias document ({} when none)."""
        from code_indexer.global_repos.alias_manager import AliasManager

        aliases = AliasManager(
            os.path.join(self.golden_repo_manager.golden_repos_dir, "aliases")
        )
        return aliases.read_record(f"{golden_repo_alias}-global") or {}

    def _check_out_golden_index(self, golden_repo_alias: str, dest_path: str) -> bool:
        """Check the golden alias's PUBLISHED index out straight into the
        copy's index root (delegated IndexStore). Nothing under golden-repos
        is read: the version comes from the alias document (control-plane
        metadata), the bytes from the store. A failed checkout raises -- never
        an unindexed copy. False when the alias records no published version
        (a pointer written before publishing existed): the caller then seeds
        from the index this pod holds, if any, as before."""
        from code_indexer.server.services.index_materializer import recorded_index
        from code_indexer.server.startup.index_store_wiring import server_index_store

        recorded = recorded_index(self._golden_alias_document(golden_repo_alias))
        if recorded is None:
            return False
        store_alias, version = recorded
        store = server_index_store()
        checkout_as = getattr(store, "checkout_as", None)
        if checkout_as is None:
            raise ActivatedRepoError(
                f"IndexStore {type(store).__name__} cannot check out "
                f"'{store_alias}' for the activated copy"
            )
        dest_index = index_root(dest_path)
        dest_index.parent.mkdir(parents=True, exist_ok=True)
        try:
            checkout_as(store_alias, Path(dest_path), version)
        except Exception as exc:
            raise ActivatedRepoError(
                f"Could not check out the published index of golden repository "
                f"'{golden_repo_alias}' ({store_alias} version {version}) to "
                f"'{dest_index}': {type(exc).__name__}: {exc}"
            ) from exc
        return True

    def _publish_activated_index(
        self,
        username: str,
        user_alias: str,
        activated_repo_path: str,
        metadata: Optional[Dict[str, Any]] = None,
        discard: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """Publish a new activation's index; the registry fields to record.

        *metadata*: the entry about to be registered (a composite's names its
        members, which are published too). Empty under the local store. A
        failure discards the copy (*discard*, default: the single copy -- no
        registration was written yet) and raises.
        """
        facade = self._activated_index()
        if not facade.is_delegated():
            return {}
        try:
            fields: Dict[str, Any] = facade.publish(
                username, user_alias, activated_repo_path, metadata, fresh=True
            )
        except Exception as exc:
            if discard is not None:
                discard()
            else:
                self._discard_failed_activation(activated_repo_path)
            raise ActivatedRepoError(
                f"Failed to publish the index of '{user_alias}': {exc}"
            ) from exc
        return fields

    def _discard_delegated_copy(
        self, working_copies: DelegatedWorkingCopies, activated_repo_path: str
    ) -> None:
        """Remove a failed activation's copy on content-service AND the index
        state this pod seeded for it (never raises; failures are logged)."""
        working_copies.discard(activated_repo_path)
        self._remove_pod_index_state(activated_repo_path)

    @staticmethod
    def _remove_pod_index_state(activated_repo_path: str) -> None:
        """Remove this pod's index state for a delegated copy, and the then
        empty directory that held it. The copy's files are not here."""
        shutil.rmtree(index_root(activated_repo_path), ignore_errors=True)
        try:
            os.rmdir(activated_repo_path)
        except OSError:
            pass  # absent, or something else lives there: leave it

    @staticmethod
    def _composite_member_list(golden_repo_aliases: List[str]) -> List[str]:
        """A composite's members, as local discovery lists them.

        Locally ``ProxyConfigManager.refresh_repositories`` walks the
        composite directory for ``.code-indexer`` dirs, which the CoW clone
        brought along with every member: the sorted member directory names.
        Under the content seam the members' files are not on this pod and
        each member's index is seeded by its clone (no index is an error, see
        ``_seed_index_state``), so the activated aliases ARE that list.
        """
        return sorted(set(golden_repo_aliases))

    def _composite_exists(self, composite_path: Path, delegated: bool) -> bool:
        """Whether the composite's directory exists (content-service's, delegated)."""
        if delegated:
            return self._working_copies().exists(composite_path)
        return composite_path.exists()

    @staticmethod
    def _create_composite_dir(composite_path: Path, delegated: bool) -> None:
        """Create the composite's directory -- delegated, only THIS pod's index
        state for it: content-service creates the directory with the first
        member's clone."""
        if delegated:
            index_root(composite_path).mkdir(parents=True, exist_ok=True)
            return
        composite_path.mkdir(parents=True, exist_ok=True)

    def _discard_failed_composite(
        self,
        composite_path: Path,
        delegated: bool,
        members: List[str],
        cloned: Optional[List[str]] = None,
    ) -> None:
        """Roll back a composite activation that failed before registration.

        Delegated: the members' copies go with the composite directory on
        content-service (one delete), then this pod's index state for it and for
        every member the activation may have seeded (*members*: the proxy
        config does not list them until all are cloned).
        """
        if delegated:
            working_copies = self._working_copies()
            assert isinstance(working_copies, DelegatedWorkingCopies)
            working_copies.discard(composite_path)
            self._remove_pod_composite_index_state(str(composite_path), members)
        else:
            if composite_path.exists():
                shutil.rmtree(composite_path, ignore_errors=True)
            from code_indexer.server.services.composite_content import (
                plain_member_names,
            )

            # ^ security only members THIS attempt cloned; (alias, member) omits the user, another user's row can match (#2430)
            owned = plain_member_names(cloned or [], composite_path)
            self._release_clones_after_failed_activation(
                [str(composite_path / member) for member in owned]
            )

    @classmethod
    def _remove_pod_composite_index_state(
        cls, composite_path: str, members: Optional[List[str]] = None
    ) -> None:
        """Remove THIS pod's index state for a delegated composite: each
        member's (*members* plus those the composite's own proxy config --
        itself pod state -- names), then the composite's. Never touches
        repository files."""
        from code_indexer.server.services.composite_content import (
            plain_member_names,
        )

        named = plain_member_names(members or [], composite_path)
        for member in dict.fromkeys(named + cls._pod_composite_members(composite_path)):
            cls._remove_pod_index_state(os.path.join(composite_path, member))
        cls._remove_pod_index_state(composite_path)

    @staticmethod
    def _pod_composite_members(composite_path: str) -> List[str]:
        """The members the composite's pod proxy config names; [] if none
        (no config, or the config of a single, non-proxy copy).

        A member name that is not one plain path component is skipped (and
        logged, unless it lies inside a listed member): removal must never
        reach outside the composite's directory.
        """
        config_file = index_root(composite_path) / "config.json"
        try:
            with open(config_file) as f:
                config = json.load(f)
            if config.get("proxy_mode") is not True:
                return []  # a single copy's own config, not a composite's
            members = config.get("discovered_repos") or []
        except FileNotFoundError:
            return []
        except (OSError, ValueError, AttributeError) as e:
            logging.getLogger(__name__).warning(
                "Unreadable composite proxy config %s: %s", config_file, e
            )
            return []
        from code_indexer.server.services.composite_content import (
            plain_member_names,
        )

        return plain_member_names(members, composite_path)

    def _owned_clone_paths(
        self, username: str, user_alias: str, metadata: Dict[str, Any]
    ) -> Tuple[str, List[str]]:
        # ^ security root = validated (username, user_alias), never metadata path; test:test_composite_metadata_outside_its_root_is_refused_before_mutation
        from code_indexer.server.services.composite_content import (
            plain_member_names,
        )

        root = self._safe_user_scoped_path(username, user_alias)
        if not metadata.get("is_composite", False):
            return root, [root]
        members = list(metadata.get("golden_repo_aliases") or [])
        stored = str(metadata.get("path") or "")
        if os.path.realpath(stored) != os.path.realpath(root) or (
            plain_member_names(members, root) != members
        ):
            raise ActivatedRepoError(
                f"Composite repository '{user_alias}' has metadata that does not "
                "match its location; refusing to remove it"
            )
        return root, [os.path.join(root, member) for member in members]

    def _plan_clone_release(
        self, clone_paths: List[str], skip_foreign: bool = False
    ) -> List[Callable[[], bool]]:
        # ^ order runs before any file moves; a refusal here leaves the copy untouched (#2430)
        backend = self._clone_backend
        # ^ why skip ONTAP, not release; create_clone_at_path raises there and its delete_clone drops a volume named by basename
        if backend is None or isinstance(backend, OntapCloneBackend):
            return []
        if not isinstance(backend, CowDaemonBackend):
            return [functools.partial(backend.delete_clone, p) for p in clone_paths]
        from cidx_backend_workspace.clone import CloneRegistrationConflictError

        plan: List[Callable[[], bool]] = []
        for clone_path in clone_paths:
            # ^ security a symlinked entry translates to the live copy it points at => never released (#2430)
            if self._has_symlink_below_root(clone_path):
                if skip_foreign:
                    continue
                raise ActivatedRepoError(
                    "A clone of this repository is a symbolic link; refusing to "
                    "release it"
                )
            backend.require_release_support()
            try:
                observed = backend.observe_clone_at_path(clone_path)
            except CloneRegistrationConflictError:
                if not skip_foreign:
                    raise
                continue
            if observed is not None:
                plan.append(functools.partial(backend.release_observed_clone, observed))
        return plan

    def _run_clone_release(self, plan: List[Callable[[], bool]]) -> None:
        # ^ invariant a removed copy's clone-backend registration is released too; a kept daemon row => recreate answers 409 (#2430)
        failures: List[Exception] = []
        for release in plan:
            try:
                if not release():
                    raise ActivatedRepoError(
                        "The clone backend did not release a clone of this repository"
                    )
            except Exception as e:  # noqa: BLE001 — every clone is attempted; a failure is raised below
                self.logger.error(
                    "Failed to release a clone: %s",
                    e,
                    extra={"correlation_id": get_correlation_id()},
                )
                failures.append(e)
        if failures:
            keep = [e for e in failures if _keeps_copy(e)]
            raise (keep or failures)[0]

    def _release_clones(
        self, clone_paths: List[str], skip_foreign: bool = False
    ) -> None:
        self._run_clone_release(self._plan_clone_release(clone_paths, skip_foreign))

    def _has_symlink_below_root(self, path: str) -> bool:
        root = self.activated_repos_dir
        if not path.startswith(root + os.sep):
            return False
        current = root
        for part in path[len(root) + 1 :].split(os.sep):
            current = os.path.join(current, part)
            if os.path.islink(current):
                return True
        return False

    def _restore_refused_copy(self, trash_path: str, repo_dir: str) -> None:
        # ^ security a refused release keeps the copy; a free original name gets it back, else it stays in trash
        if os.path.lexists(repo_dir):
            self.logger.error(
                "Release refused and the original path is taken again; the copy "
                "was kept at %s",
                trash_path,
                extra={"correlation_id": get_correlation_id()},
            )
            return
        os.rename(trash_path, repo_dir)

    def _release_orphan_clones(self, repo_dir: str) -> None:
        # ^ why daemon only, not every backend; LocalCloneBackend.delete_clone = path rmtree before the fd-anchored rename
        backend = self._clone_backend
        if not isinstance(backend, CowDaemonBackend) or not os.path.isdir(repo_dir):
            return
        if self._has_symlink_below_root(repo_dir):
            self.logger.warning(
                "Orphan cleanup: %s is a symbolic link; no clone is released",
                repo_dir,
                extra={"correlation_id": get_correlation_id()},
            )
            return
        from code_indexer.server.services.composite_content import (
            plain_member_names,
        )

        with os.scandir(repo_dir) as entries:
            names = sorted(e.name for e in entries if e.is_dir(follow_symlinks=False))
        members = plain_member_names(names, repo_dir)
        # ^ security a guessed member registered elsewhere = not ours => skipped, never deleted (#2430)
        self._release_clones(
            [os.path.join(repo_dir, member) for member in members] + [repo_dir],
            skip_foreign=True,
        )

    def _release_clones_after_failed_activation(self, clone_paths: List[str]) -> None:
        try:
            self._release_clones(clone_paths)
        except Exception as e:  # noqa: BLE001 — the activation's own error stays the one raised
            self.logger.error(
                "Failed to release clone registration after a failed activation "
                "(the next activation at this path releases it): %s",
                e,
                extra={"correlation_id": get_correlation_id()},
            )

    def _discard_failed_activation(self, activated_repo_path: str) -> None:
        """Remove the copy of an activation that failed after cloning."""
        working_copies = self._working_copies()
        if isinstance(working_copies, DelegatedWorkingCopies):
            self._discard_delegated_copy(working_copies, activated_repo_path)
        else:
            shutil.rmtree(activated_repo_path, ignore_errors=True)
            self._release_clones_after_failed_activation([activated_repo_path])

    def _do_activate_repository(
        self,
        username: str,
        golden_repo_alias: str,
        branch_name: str,
        user_alias: str,
        progress_callback: Optional[Callable[[int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """``_run_activate_repository`` with the copy pinned
        (``_activation_pin``)."""
        with self._activation_pin(username, user_alias):
            return self._run_activate_repository(
                username,
                golden_repo_alias,
                branch_name,
                user_alias,
                progress_callback,
                cancel_check,
            )

    def _run_activate_repository(
        self,
        username: str,
        golden_repo_alias: str,
        branch_name: str,
        user_alias: str,
        progress_callback: Optional[Callable[[int], None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """
        Perform actual repository activation (called by background job).

        Args:
            username: Username requesting activation
            golden_repo_alias: Golden repository alias to activate
            branch_name: Branch to activate
            user_alias: User's alias for the repo
            progress_callback: Optional callback for progress updates (0-100)
            cancel_check: Bug #1342 -- optional zero-arg callable returning
                True when the owning job has been cancelled. This parameter
                is signature-injected by BackgroundJobManager._execute_job
                (mirroring progress_callback) and threaded into the clone
                step (_clone_with_copy_on_write) and the branch-delta
                reindex step (_run_branch_delta_index) so a cancelled
                activation kills its long-running subprocess promptly
                instead of blocking to completion.

        Returns:
            Result dictionary with success status and message
        """

        def update_progress(percent: int, message: str = "") -> None:
            """Helper to update progress with logging."""
            if progress_callback:
                progress_callback(percent)
            if message:
                self.logger.info(
                    f"Activation progress ({percent}%): {message}",
                    extra={"correlation_id": get_correlation_id()},
                )

        try:
            update_progress(
                10,
                f"Starting activation of '{golden_repo_alias}' as '{user_alias}' for user '{username}'",
            )

            golden_repo = self.golden_repo_manager.get_golden_repo(golden_repo_alias)
            if golden_repo is None:
                raise ActivatedRepoError(
                    f"Golden repository '{golden_repo_alias}' not found"
                )

            update_progress(20, "Validating golden repository")

            # Create user directory structure
            # Validated BEFORE any directory is
            # created or cloned into -- this is the exact clone destination
            # an unsafe username/user_alias pair would otherwise
            # target (username='..' + user_alias='golden-repos' resolving
            # one level too high).
            activated_repo_path = self._safe_user_scoped_path(username, user_alias)
            user_dir = self._safe_user_dir(username)
            # The CoW daemon (a different OS user, reached via the service
            # group) must be able to create the clone inside this directory.
            # Content seam: delegated content backend creates the copy's parents itself.
            if not self._working_copies().is_delegated:
                ensure_activated_user_dir(user_dir)
                # ^ security registry row present => never removed; a live repo's directory is not a leftover (#2323)
                if self._load_metadata(username, user_alias) is None:
                    remove_watch_leftover(Path(activated_repo_path), user_alias)

            update_progress(30, "Creating user directory structure")

            # Clone repository with CoW (use canonical path for versioned repos)
            golden_repo_actual_path = self._golden_source_for_activation(
                golden_repo_alias
            )
            update_progress(40, f"Cloning repository from {golden_repo_actual_path}")
            try:
                success = self._clone_with_copy_on_write(
                    golden_repo_actual_path,
                    activated_repo_path,
                    cancel_check=cancel_check,
                    golden_repo_alias=golden_repo_alias,
                )
            except ActivatedRepoCloneNotStartedError:
                # Bug #1618: the clone step was never reached (write-lock
                # acquisition failed, or a refresh was already in flight for
                # this golden repo) -- no clone backend call happened, so no
                # orphan directory can possibly exist. Re-raise immediately
                # WITHOUT invoking the Bug #1349 cleanup grace loop below:
                # running it here would waste ~12s of real time.sleep() and
                # log a definitionally-false "late-materializing async
                # clone" WARNING. This except clause must stay ABOVE the
                # broader `except ActivatedRepoError:` below since this is a
                # subtype of it.
                raise
            except ActivatedRepoError:
                # Bug #1345/#1349: a cancel (or any other failure) during the
                # CLONE phase must not leave an orphaned partial clone
                # directory on disk, mirroring the reindex-phase cleanup
                # below. This is a SECOND, defense-in-depth cleanup attempt:
                # _clone_with_copy_on_write's own except-Exception handler
                # already attempts removal, but a network/NFS-backed clone
                # backend (e.g. the CoW Storage Daemon) can still be
                # materializing the partial directory a beat AFTER that
                # inner cleanup ran -- a single-instant os.path.exists()
                # check (the original #1345 fix) can miss it. The bounded
                # retry loop in _cleanup_orphaned_clone_after_failure gives
                # that late materialization a short, fixed grace period to
                # settle before giving up (Bug #1349).
                self._cleanup_orphaned_clone_after_failure(
                    activated_repo_path, user_alias
                )
                raise

            if not success:
                raise ActivatedRepoError("Failed to clone repository")

            update_progress(60, "Repository clone completed successfully")

            # Switch to requested branch if different from default
            if branch_name != golden_repo.default_branch:
                update_progress(70, f"Switching to branch '{branch_name}'")
                # via the git seam; CalledProcessError is caught here
                # so the rollback + error message are byte-for-byte unchanged.
                try:
                    self._git_backend.checkout(
                        activated_repo_path,
                        branch_name,
                        force_new=True,
                        start_point=f"origin/{branch_name}",
                        timeout=60,
                    )
                except subprocess.CalledProcessError as e:
                    # Activation failure: branch checkout failed — roll back
                    # the cloned directory.  Path is trusted: activated_repo_path
                    # = self.activated_repos_dir / username / user_alias,
                    # computed from instance state and validated args in this
                    # frame.  No metadata row has been written yet (metadata
                    # is persisted only after this block succeeds), so
                    # _delete_metadata is not needed and the deactivation
                    # rename-to-trash path does not apply.
                    self._discard_failed_activation(activated_repo_path)
                    raise GitOperationError(
                        f"Failed to switch to branch '{branch_name}': {format_called_process_error_diagnostic(e)}"
                    )
                update_progress(80, f"Successfully switched to branch '{branch_name}'")
            else:
                update_progress(75, f"Using default branch '{branch_name}'")

            # Note: .code-indexer/config.json already copied by CoW clone (Issue #500)
            # cidx fix-config was already called in _clone_with_copy_on_write()
            # No need to manually create config - it comes from golden repo!

            # Story #641: Resolve git committer email via SSH key discovery
            update_progress(82, "Resolving git committer email via SSH key")
            git_config = GitServiceConfig()
            committer_service = CommitterResolutionService()
            git_committer_email, ssh_key_used = (
                committer_service.resolve_committer_email(
                    golden_repo_url=golden_repo.repo_url,
                    default_email=git_config.default_committer_email or "",
                )
            )

            # Set git config user.email and user.name in activated repository
            if git_committer_email:
                update_progress(
                    85, f"Setting git config user.email to {git_committer_email}"
                )
                # via the git seam; failures stay non-fatal WARNINGs.
                try:
                    self._git_backend.config_set(
                        activated_repo_path,
                        "user.email",
                        git_committer_email,
                        timeout=30,
                    )
                except subprocess.CalledProcessError as e:
                    self.logger.warning(
                        "Failed to set git config user.email: "
                        + format_subprocess_failure_diagnostic(
                            e.cmd, e.returncode, e.stdout, e.stderr
                        )
                    )

                # Set git config user.name (generic for all CIDX users)
                try:
                    self._git_backend.config_set(
                        activated_repo_path, "user.name", "CIDX User", timeout=30
                    )
                except subprocess.CalledProcessError as e:
                    self.logger.warning(
                        "Failed to set git config user.name: "
                        + format_subprocess_failure_diagnostic(
                            e.cmd, e.returncode, e.stdout, e.stderr
                        )
                    )

                self.logger.info(
                    f"Git config set: user.email={git_committer_email}, user.name=CIDX User"
                    + (f", ssh_key_used={ssh_key_used}" if ssh_key_used else "")
                )

            # cidx's index state is never the user's to commit.
            # Non-fatal: git_status/git_stage leave it out regardless.
            try:
                working_copies = self._working_copies()
                if working_copies.is_git_repo(activated_repo_path):
                    working_copies.exclude_index_state(activated_repo_path)
            except Exception as e:
                self.logger.warning(
                    f"Could not exclude .code-indexer/ from git in "
                    f"{activated_repo_path} (status/stage still skip it): {e}"
                )

            # Bug #1203: Run branch-aware delta reindex for non-default branches.
            # The CoW clone copies the golden repo's default-branch index byte-
            # for-byte.  When the activated branch differs, files that diverge
            # from the default branch would return default-branch embeddings.
            # _run_branch_delta_index is a no-op when _index_manager is None or
            # when user_alias ends with '-global'.
            if branch_name != golden_repo.default_branch:
                update_progress(88, f"Reindexing branch '{branch_name}' (branch-delta)")
                try:
                    self._run_branch_delta_index(
                        activated_repo_path,
                        user_alias,
                        cancel_check=cancel_check,
                    )
                except ActivatedRepoError:
                    # Bug #1203 MEDIUM 2: reindex failed BEFORE metadata was written.
                    # Remove the orphaned CoW clone so a failed activation does not
                    # leak a directory with no corresponding metadata.
                    self.logger.warning(
                        f"Removing orphaned clone at '{activated_repo_path}' "
                        f"after reindex failure for '{user_alias}'",
                        extra={"correlation_id": get_correlation_id()},
                    )
                    self._discard_failed_activation(activated_repo_path)
                    raise

            # Create metadata file
            update_progress(90, "Creating repository metadata")
            activated_at = datetime.now(timezone.utc).isoformat()
            # Story #1458 AC11 (Finding 7): see the composite-activation
            # site above for the full rationale -- same dedicated,
            # guaranteed-unique per-activation UUID token.
            activation_id = str(uuid.uuid4())
            metadata = {
                "username": username,
                "user_alias": user_alias,
                "golden_repo_alias": golden_repo_alias,
                "current_branch": branch_name,
                "activated_at": activated_at,
                "last_accessed": activated_at,
                "git_committer_email": git_committer_email,
                "ssh_key_used": ssh_key_used,
                "activation_id": activation_id,
            }
            metadata.update(
                self._publish_activated_index(username, user_alias, activated_repo_path)
            )

            self._save_metadata(username, user_alias, metadata)

            update_progress(95, "Finalizing activation")

            self.logger.info(
                f"Successfully activated repository '{user_alias}' for user '{username}'"
            )

            update_progress(100, f"Repository '{user_alias}' activated successfully")

            return {
                "success": True,
                "message": f"Repository '{user_alias}' activated successfully",
                "user_alias": user_alias,
                "branch": branch_name,
                "activation_timestamp": activated_at,
                "details": {
                    "cloned_from": golden_repo.clone_path,
                    "current_branch": branch_name,
                    "is_default_branch": branch_name == golden_repo.default_branch,
                },
            }

        except Exception as e:
            # Bug #1346: a user-initiated cancel (SubprocessCancelledError,
            # possibly wrapped as an ActivatedRepoError by
            # _clone_with_copy_on_write / _run_branch_delta_index) is NOT a
            # genuine failure -- log it at INFO with a "cancelled by user"
            # framing instead of ERROR, so it does not read as an incident.
            # Genuine failures keep logging ERROR unchanged.
            if _is_cancellation_chain(e):
                error_msg = (
                    f"Activation of '{user_alias}' for user '{username}' "
                    f"was cancelled by user: {str(e)}"
                )
                self.logger.info(
                    error_msg, extra={"correlation_id": get_correlation_id()}
                )
            else:
                error_msg = f"Failed to activate repository '{user_alias}' for user '{username}': {str(e)}"
                self.logger.error(
                    error_msg, extra={"correlation_id": get_correlation_id()}
                )

            # Report failure through progress callback
            if progress_callback:
                progress_callback(0)  # Reset progress to indicate failure

            raise ActivatedRepoError(error_msg)

    def _do_deactivate_repository(
        self, username: str, user_alias: str
    ) -> Dict[str, Any]:
        """
        Perform actual repository deactivation (called by background job).

        Handles both single and composite repository deactivation by detecting
        repository type and routing to appropriate cleanup method.

        Args:
            username: Username requesting deactivation
            user_alias: User's alias for the repository

        Returns:
            Result dictionary with success status and message including resource cleanup details
        """
        from code_indexer.server.services.auto_watch_manager import (
            auto_watch_manager,
        )

        watch_key: Optional[str] = None
        try:
            # ^ coupled path key with mcp/handlers/files.py:_start_auto_watch_if_needed; both use get_activated_repo_path
            watch_key = self.get_activated_repo_path(username, user_alias)
            # ^ order watch exited before any removal below; a live cycle recreates the workspace (#2323)
            auto_watch_manager.stop_watch_for_removal(watch_key)

            # Load metadata to determine repository type
            metadata = self._load_metadata(username, user_alias)

            working_copies = self._working_copies()
            if isinstance(working_copies, DelegatedWorkingCopies):
                return self._do_deactivate_delegated(
                    username, user_alias, metadata, working_copies
                )

            if metadata is None:
                # Orphan cleanup: repo has no metadata but may have a leftover
                # directory.  Treat as "already deactivated" — clean up any
                # remaining artifacts and return success so the reaper does not
                # reschedule this job every cycle (Bug #1030).
                # HIGH #1 fix: replace path-based shutil.rmtree with
                # fd-anchored rename-then-purge so orphan cleanup is also
                # TOCTOU-immune.  If the directory is already gone (ENOENT on
                # opening the username fd or the rename), absorb silently.
                # Realpath-containment verified here
                # too -- a legacy unsafe-username row must not have its
                # orphan-cleanup existence check act on/report a path
                # outside activated_repos_dir.
                repo_dir = self._safe_user_scoped_path(username, user_alias)
                # ^ order release before the discard; a failure raises and keeps the dir for a retry (#2430)
                self._release_orphan_clones(repo_dir)
                if os.path.exists(repo_dir):
                    trash_root = os.path.join(self.activated_repos_dir, ".trash")
                    try:
                        trash_name = _fd_anchored_phase1_rename(
                            activated_repos_dir=self.activated_repos_dir,
                            username=username,
                            user_alias=user_alias,
                        )
                        try:
                            _safe_purge_trash_entry(trash_root, trash_name)
                        except Exception as purge_err:  # noqa: BLE001 — best-effort
                            self.logger.warning(
                                "Bug #1030 orphan cleanup: trash purge incomplete, "
                                "orphan sweeper will retry: %s",
                                str(purge_err),
                            )
                    except FileNotFoundError:
                        # Directory vanished between os.path.exists and rename
                        # open — already gone, treat as success.
                        pass
                    except (OSError, IOError, ValueError) as e:
                        self.logger.warning(
                            "Bug #1030 orphan cleanup: failed to remove repo dir %s: %s",
                            repo_dir,
                            str(e),
                        )
                # _delete_metadata is safe to call when metadata is absent
                try:
                    self._delete_metadata(username, user_alias)
                except Exception as e:
                    self.logger.warning(
                        "Bug #1030 orphan cleanup: _delete_metadata error for %s/%s: %s",
                        username,
                        user_alias,
                        str(e),
                    )
                self.logger.warning(
                    "Bug #1030 orphan cleanup: repository '%s' for user '%s' had no "
                    "metadata — treating as already deactivated",
                    user_alias,
                    username,
                )
                return {
                    "success": True,
                    "message": (
                        f"Repository '{user_alias}' already deactivated "
                        f"(no metadata found) — orphan artifacts cleaned up"
                    ),
                    "user_alias": user_alias,
                }

            # Route to appropriate deactivation method
            if metadata.get("is_composite", False):
                return self._do_deactivate_composite(username, user_alias, metadata)
            else:
                return self._do_deactivate_single(username, user_alias, metadata)

        except Exception as e:
            error_msg = f"Failed to deactivate repository '{user_alias}' for user '{username}': {str(e)}"

            # Critical administrative logging for deactivation failures
            self.logger.error(
                "CRITICAL: Repository deactivation failed",
                extra={
                    "username": username,
                    "user_alias": user_alias,
                    "error": str(e),
                    "error_type": type(e).__name__,
                    "requires_immediate_admin_attention": True,
                    "potential_resource_leak": True,
                },
            )

            raise ActivatedRepoError(error_msg)
        finally:
            if watch_key is not None:
                auto_watch_manager.finish_removal(watch_key)

    def _do_deactivate_delegated(
        self,
        username: str,
        user_alias: str,
        metadata: Optional[Dict[str, Any]],
        working_copies: DelegatedWorkingCopies,
    ) -> Dict[str, Any]:
        """Deactivation when the working copy is on content-service.

        One call removes the whole copy (a composite one included) on the
        storage that holds it; this pod then drops the index state it kept for
        it. Order is the local path's: in-flight queries drained first, the
        copy removed, THEN the registration -- a failed removal raises and
        leaves the registration, so there is never a ghost (a registration
        whose copy is gone, or a live copy with no registration). With no
        metadata this is the orphan cleanup (Bug #1030): remove whatever is
        there and report "already deactivated".
        """
        repo_dir = self._safe_user_scoped_path(username, user_alias)
        cleanup_warnings: List[str] = []
        self.logger.warning(
            "Repository deactivation initiated",
            extra={
                "username": username,
                "user_alias": user_alias,
                "potential_leaks": 0,
                "operation": "deactivation_start",
            },
        )
        if self._query_tracker is not None:
            self._query_tracker.mark_quiescing(repo_dir)
        try:
            wait_for_activated_repo_query_drain(self._query_tracker, repo_dir)
            removed = working_copies.remove(repo_dir)
        finally:
            if self._query_tracker is not None:
                self._query_tracker.clear_quiescing(repo_dir)
        # The copy's published index goes next; a failure raises and keeps the
        # registration, so deactivating again finishes the job.
        self._activated_index().delete(username, user_alias, metadata)
        # A composite's members each have index state under it (a single
        # copy's own config names none, so this is _remove_pod_index_state).
        self._remove_pod_composite_index_state(repo_dir)
        try:
            self._delete_metadata(username, user_alias)
        except (OSError, IOError) as e:
            cleanup_warnings.append(f"Failed to remove metadata: {str(e)}")

        if metadata is None:
            self.logger.warning(
                "Bug #1030 orphan cleanup: repository '%s' for user '%s' had no "
                "metadata — treating as already deactivated",
                user_alias,
                username,
            )
            return {
                "success": True,
                "message": (
                    f"Repository '{user_alias}' already deactivated "
                    f"(no metadata found) — orphan artifacts cleaned up"
                ),
                "user_alias": user_alias,
            }

        cleanup_success = not working_copies.exists(repo_dir) and (
            self._load_metadata(username, user_alias) is None
        )
        if not cleanup_success:
            cleanup_warnings.append(
                "Cleanup verification failed - some resources may remain"
            )
        self.logger.info(
            "Repository deactivation completed",
            extra={
                "username": username,
                "user_alias": user_alias,
                "cleanup_success": cleanup_success,
                "warnings_count": len(cleanup_warnings),
                "size_freed_mb": 0,
                "operation": "deactivation_complete",
            },
        )
        result: Dict[str, Any] = {
            "success": True,
            "message": f"Repository '{user_alias}' deactivated successfully",
            "user_alias": user_alias,
            "resource_summary": {
                "directories_removed": 1 if removed else 0,
                "files_removed": 0,
                "size_freed_mb": 0,
                "potential_leaks": [],
            },
            "cleanup_warnings": cleanup_warnings if cleanup_warnings else None,
            "administrative_notes": {
                "cleanup_verified": cleanup_success,
                "requires_attention": len(cleanup_warnings) > 0,
            },
        }
        if cleanup_warnings:
            result["warnings"] = cleanup_warnings
        return result

    def _do_deactivate_single(
        self, username: str, user_alias: str, metadata: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Perform deactivation for single repository.

        Args:
            username: Username requesting deactivation
            user_alias: User's alias for the repository
            metadata: Repository metadata dictionary

        Returns:
            Result dictionary with success status and cleanup details
        """
        cleanup_warnings = []
        resource_summary = {
            "directories_removed": 0,
            "files_removed": 0,
            "size_freed_mb": 0,
            "potential_leaks": [],
        }

        try:
            # Realpath-containment verified here.
            repo_dir = self._safe_user_scoped_path(username, user_alias)

            # Story #1032 AC6: pre-flight leak scan is OFF by default — runs only
            # when ops flips the bootstrap flag during incident investigation.
            # Walk #1 (os.walk size telemetry) was removed entirely as pure overhead.
            potential_leaks: List[str] = []
            if _predeactivation_leak_scan_enabled():
                potential_leaks = self._detect_resource_leaks(repo_dir, user_alias)
                if potential_leaks:
                    resource_summary["potential_leaks"] = potential_leaks
                    cleanup_warnings.extend(
                        [f"Resource leak detected: {leak}" for leak in potential_leaks]
                    )

            # Administrative logging before cleanup (size/file_count dropped per AC6)
            self.logger.warning(
                "Repository deactivation initiated",
                extra={
                    "username": username,
                    "user_alias": user_alias,
                    "potential_leaks": len(potential_leaks),
                    "operation": "deactivation_start",
                },
            )

            # AC7: rename-then-delete.  Rename is atomic on same-FS (XFS + NFSv4)
            # so the source directory disappears from listings within milliseconds.
            # The slow recursive delete then happens against the trash entry,
            # invisible to UI clients.
            # Phase 1 uses fd-anchored rename (BLOCKER #1 + #2 fix): both the
            # .trash dir and the {username} dir are opened with
            # O_DIRECTORY|O_NOFOLLOW before os.rename is called with dual
            # dir_fd args, so ancestor symlink swaps cannot redirect the rename.
            # Codex RED-review fix: TWO explicit flags, NO post-hoc exists() checks.
            #   rename_was_attempted: did we enter the rename branch at all?
            #   phase1_succeeded:    did the rename helper actually return?
            # Outer metadata-delete uses ONLY these flags — never re-checks
            # filesystem state, which can lie under permission errors and
            # would re-open the ghost-state attack window.
            rename_was_attempted = False
            phase1_succeeded = False
            clones_released = False
            release_error: Optional[Exception] = None
            release_plan = self._plan_clone_release([repo_dir])
            if os.path.exists(repo_dir):
                rename_was_attempted = True
                trash_root = os.path.join(self.activated_repos_dir, ".trash")
                # Codex round-6 HIGH finding #6b: the real admission
                # barrier -- mark this path quiescing BEFORE the drain
                # wait even starts, so a NEW query arriving after this
                # point is refused by track_activated_repo_query()
                # rather than racing the drain-then-rename sequence
                # (drain observes zero -> a late query starts anyway ->
                # rename proceeds -> the query reads a path that's
                # already gone). Cleared in the finally below on every
                # exit path so a later reactivation at this same path is
                # never permanently and incorrectly refused.
                if self._query_tracker is not None:
                    self._query_tracker.mark_quiescing(repo_dir)
                try:
                    # Story #1458 AC13 / Codex HIGH finding (round 5): the
                    # bounded drain for an in-flight, same-worker-process
                    # activated-repo query MUST complete BEFORE the
                    # destructive Phase-1 rename, not after it. The prior
                    # ordering (rename first, drain second) let the rename
                    # yank repo_dir out from under an in-flight reader
                    # before the drain even started checking for
                    # stragglers -- exactly the race this drain exists to
                    # prevent. Keyed by the ORIGINAL, pre-rename repo_dir
                    # -- the SAME path-key format _search_activated_repo's
                    # QueryTracker wiring uses. Fail-open when
                    # self._query_tracker is None (never blocks
                    # deactivation).
                    wait_for_activated_repo_query_drain(self._query_tracker, repo_dir)

                    # Phase 1: fd-anchored atomic rename into .trash.
                    trash_name = _fd_anchored_phase1_rename(
                        activated_repos_dir=self.activated_repos_dir,
                        username=username,
                        user_alias=user_alias,
                    )
                    phase1_succeeded = True  # Only set after rename returns.
                    trash_path = os.path.join(trash_root, trash_name)
                    # ^ order release after the rename, before the metadata delete; its error is re-raised after the finally (#2430)
                    try:
                        self._run_clone_release(release_plan)
                        clones_released = True
                    except Exception as err:  # noqa: BLE001 — re-raised as-is after the finally below
                        release_error = err
                    # Phase 1 done — source dir is gone from user-visible space.
                    # HIGH #2 fix: delete metadata immediately after Phase 1 rename,
                    # BEFORE Phase 2 purge.  In PG/cluster mode, _list_user_repos_pg
                    # reads from PG, so the UI sees the repo gone as soon as the
                    # metadata row is removed.  If Phase 2 later fails, metadata is
                    # already gone (repo is logically deactivated); the orphan sweeper
                    # handles the leftover trash entry.
                    if clones_released:
                        try:
                            self._delete_metadata(username, user_alias)
                        except (OSError, IOError) as meta_err:
                            cleanup_warnings.append(
                                f"Failed to remove metadata after Phase 1: {str(meta_err)}"
                            )
                            self.logger.warning(
                                "Metadata cleanup issue after Phase 1 rename",
                                extra={
                                    "username": username,
                                    "user_alias": user_alias,
                                    "error": str(meta_err),
                                    "impact": "minor",
                                },
                            )

                    # Phase 2: slow recursive delete via fd-anchored helper.
                    if _keeps_copy(release_error):
                        self._restore_refused_copy(trash_path, repo_dir)
                    else:
                        try:
                            _safe_purge_trash_entry(trash_root, trash_name)
                        except Exception as purge_err:  # noqa: BLE001 — phase 2 is best-effort
                            cleanup_warnings.append(
                                f"Trash purge incomplete (will be retried by startup sweeper): {purge_err}"
                            )
                            self.logger.warning(
                                "Trash purge incomplete -- orphan sweeper will retry",
                                extra={
                                    "username": username,
                                    "user_alias": user_alias,
                                    "trash_path": trash_path,
                                    "error": str(purge_err),
                                },
                            )
                        resource_summary["directories_removed"] = 1
                except (OSError, IOError, ValueError) as e:
                    cleanup_warnings.append(
                        f"Failed to remove repository directory: {str(e)}"
                    )
                    # AC6: post-failure diagnostic — surface whatever blocked deletion
                    try:
                        failure_leaks = self._detect_resource_leaks(
                            repo_dir, user_alias
                        )
                        if failure_leaks:
                            resource_summary["potential_leaks"] = failure_leaks
                            cleanup_warnings.extend(
                                [
                                    f"Resource leak detected (post-failure): {leak}"
                                    for leak in failure_leaks
                                ]
                            )
                    except Exception as leak_err:  # noqa: BLE001 — diagnostic best-effort
                        cleanup_warnings.append(
                            f"Post-failure leak detection failed: {leak_err}"
                        )
                    # Log as potential resource leak
                    self.logger.error(
                        "RESOURCE LEAK WARNING: Failed to remove repository directory",
                        extra={
                            "username": username,
                            "user_alias": user_alias,
                            "directory": repo_dir,
                            "error": str(e),
                            "requires_admin_cleanup": True,
                        },
                    )
                finally:
                    # Codex round-6 HIGH finding #6b: clear the quiescing
                    # mark on EVERY exit path (success or failure) -- a
                    # later reactivation at this same path must never be
                    # permanently and incorrectly refused because a prior
                    # deactivation attempt left it marked.
                    if self._query_tracker is not None:
                        self._query_tracker.clear_quiescing(repo_dir)

            if release_error is not None:
                raise release_error

            # Remove metadata via dual-mode helper.
            # GHOST REPO PREVENTION (codex RED-review fix): use the explicit
            # phase1_succeeded flag, NOT os.path.exists() — which returns False
            # on permission errors (e.g. parent chmod 000), creating a ghost-
            # state false-negative.  Logic:
            #   - phase1_succeeded=True:  rename returned → metadata already
            #     deleted in the inner Phase 1 block; _delete_metadata is
            #     idempotent so a second call is safe.
            #   - phase1_succeeded=False AND repo_dir exists: Phase 1 failed
            #     (rename raised or initial existence-check ran on a present
            #     dir but rename never returned). The live dir is on disk →
            #     PRESERVE metadata to avoid ghost state.
            #   - phase1_succeeded=False AND repo_dir absent: orphan-already-
            #     gone state (initial existence-check returned False → outer
            #     block never entered). Metadata is stale → delete it.
            if rename_was_attempted and not phase1_succeeded:
                cleanup_warnings.append(
                    "Phase 1 rename failed -- metadata preserved to prevent "
                    "ghost repo (live dir still on disk, requires admin attention)"
                )
                self.logger.error(
                    "GHOST REPO PREVENTION: skipping metadata delete because "
                    "rename was attempted but did not succeed -- live dir still "
                    "on disk in user namespace",
                    extra={
                        "username": username,
                        "user_alias": user_alias,
                        "repo_dir": repo_dir,
                        "rename_was_attempted": rename_was_attempted,
                        "phase1_succeeded": phase1_succeeded,
                        "requires_admin_cleanup": True,
                    },
                )
            else:
                if not clones_released:
                    self._run_clone_release(release_plan)
                try:
                    self._delete_metadata(username, user_alias)
                except (OSError, IOError) as e:
                    cleanup_warnings.append(f"Failed to remove metadata: {str(e)}")
                    self.logger.warning(
                        "Metadata cleanup issue",
                        extra={
                            "username": username,
                            "user_alias": user_alias,
                            "error": str(e),
                            "impact": "minor",
                        },
                    )

            # Post-cleanup verification
            cleanup_success = not os.path.exists(repo_dir) and (
                self._load_metadata(username, user_alias) is None
            )

            if not cleanup_success:
                cleanup_warnings.append(
                    "Cleanup verification failed - some resources may remain"
                )

            # Administrative logging for successful cleanup
            self.logger.info(
                "Repository deactivation completed",
                extra={
                    "username": username,
                    "user_alias": user_alias,
                    "cleanup_success": cleanup_success,
                    "warnings_count": len(cleanup_warnings),
                    "size_freed_mb": resource_summary["size_freed_mb"],
                    "operation": "deactivation_complete",
                },
            )

            result = {
                "success": True,
                "message": f"Repository '{user_alias}' deactivated successfully",
                "user_alias": user_alias,
                "resource_summary": resource_summary,
                "cleanup_warnings": cleanup_warnings if cleanup_warnings else None,
                "administrative_notes": {
                    "cleanup_verified": cleanup_success,
                    "requires_attention": len(cleanup_warnings) > 0
                    or len(potential_leaks) > 0,
                },
            }

            # Add warnings to result if any exist
            if cleanup_warnings:
                result["warnings"] = cleanup_warnings

            return result

        except Exception as e:
            error_msg = (
                f"Failed to deactivate single repository '{user_alias}': {str(e)}"
            )
            self.logger.error(error_msg, extra={"correlation_id": get_correlation_id()})
            raise ActivatedRepoError(error_msg)

    def _do_deactivate_composite(
        self, username: str, user_alias: str, metadata: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Perform deactivation for composite repository.

        Handles complete cleanup of composite repository including:
        - Stopping any running services
        - Removing all component repositories
        - Removing proxy configuration
        - Removing composite directory
        - Removing metadata file

        Args:
            username: Username requesting deactivation
            user_alias: User's alias for the repository
            metadata: Repository metadata dictionary

        Returns:
            Result dictionary with success status and cleanup details
        """
        cleanup_warnings = []
        components_removed = 0

        try:
            root, member_clones = self._owned_clone_paths(
                username, user_alias, metadata
            )
            repo_path = Path(root)

            self.logger.info(
                f"Starting composite repository deactivation for '{user_alias}'"
            )

            # Step 1: Stop any running services (non-fatal if fails)
            self._stop_composite_services(repo_path)

            # Step 2: Remove entire composite repository directory atomically.
            # BLOCKER #3 fix: replace per-component shutil.rmtree + full-dir
            # shutil.rmtree with a single fd-anchored rename-then-purge:
            #   Phase 1 (fast): rename {username}/{user_alias} into .trash/ with
            #     O_DIRECTORY|O_NOFOLLOW-pinned parent fds — atomic, TOCTOU-immune.
            #   Phase 2 (slow): fd-anchored recursive delete of the trash entry.
            # Components are included in the single rename (they live inside the
            # composite dir), so no per-component rmtree is needed.
            # Codex RED-review fix: TWO explicit flags for composite, no exists()
            # in the outer guard. See _do_deactivate_single for full rationale.
            rename_was_attempted = False
            phase1_succeeded = False
            clones_released = False
            release_error: Optional[Exception] = None
            release_plan = self._plan_clone_release(member_clones)
            if repo_path.exists():
                rename_was_attempted = True
                trash_root = os.path.join(self.activated_repos_dir, ".trash")
                # Codex round-6 HIGH finding #6b: the real admission
                # barrier, mirroring _do_deactivate_single exactly --
                # mark this path quiescing BEFORE the drain wait even
                # starts. Cleared in the finally below on every exit
                # path so a later reactivation is never permanently and
                # incorrectly refused.
                if self._query_tracker is not None:
                    self._query_tracker.mark_quiescing(str(repo_path))
                try:
                    # Story #1458 AC13 / Codex HIGH finding (round 6,
                    # matches Claude's independent finding): the bounded
                    # drain for an in-flight, same-worker-process
                    # activated-repo query MUST complete BEFORE the
                    # destructive Phase-1 rename, not after it --
                    # matching _do_deactivate_single's already-fixed
                    # ordering exactly (a PRIOR version of this comment
                    # falsely claimed this call site already mirrored
                    # that ordering; it only mirrored the drain
                    # mechanics, not the sequencing). Keyed by the
                    # ORIGINAL, pre-rename repo_path.
                    wait_for_activated_repo_query_drain(
                        self._query_tracker, str(repo_path)
                    )

                    trash_name = _fd_anchored_phase1_rename(
                        activated_repos_dir=self.activated_repos_dir,
                        username=username,
                        user_alias=user_alias,
                    )
                    phase1_succeeded = True  # Only set after rename returns.
                    trash_path = os.path.join(trash_root, trash_name)
                    self.logger.info(
                        f"Phase 1 complete: composite repo renamed to trash: {trash_path}"
                    )
                    # ^ order release after the rename, before the metadata delete; see _do_deactivate_single (#2430)
                    try:
                        self._run_clone_release(release_plan)
                        clones_released = True
                    except Exception as err:  # noqa: BLE001 — re-raised as-is after the finally below
                        release_error = err
                    # HIGH #2 fix: delete metadata immediately after Phase 1 rename,
                    # BEFORE Phase 2 purge.  In PG/cluster mode, _list_user_repos_pg
                    # reads from PG, so the UI sees the repo gone as soon as the
                    # metadata row is removed.  If Phase 2 later fails, metadata is
                    # already gone (repo is logically deactivated); the orphan sweeper
                    # handles the leftover trash entry.
                    if clones_released:
                        try:
                            self._delete_metadata(username, user_alias)
                            self.logger.info(
                                f"Removed metadata for '{user_alias}' after Phase 1",
                                extra={"correlation_id": get_correlation_id()},
                            )
                        except (OSError, IOError) as meta_err:
                            cleanup_warnings.append(
                                f"Failed to remove metadata after Phase 1: {str(meta_err)}"
                            )
                            self.logger.warning(
                                "Composite metadata cleanup issue after Phase 1 rename",
                                extra={
                                    "username": username,
                                    "user_alias": user_alias,
                                    "error": str(meta_err),
                                    "impact": "minor",
                                },
                            )

                    # Phase 2: fd-anchored recursive delete.
                    try:
                        if _keeps_copy(release_error):
                            self._restore_refused_copy(trash_path, str(repo_path))
                        else:
                            _safe_purge_trash_entry(trash_root, trash_name)
                            components_removed = 1  # whole composite dir removed
                            self.logger.info(
                                f"Phase 2 complete: composite repository directory purged: {repo_path}"
                            )
                    except Exception as purge_err:  # noqa: BLE001 — phase 2 best-effort
                        cleanup_warnings.append(
                            f"Trash purge incomplete (will be retried by startup sweeper): {purge_err}"
                        )
                        self.logger.warning(
                            "Composite trash purge incomplete -- orphan sweeper will retry",
                            extra={
                                "username": username,
                                "user_alias": user_alias,
                                "trash_path": trash_path,
                                "error": str(purge_err),
                            },
                        )
                except (OSError, IOError, ValueError) as e:
                    cleanup_warnings.append(
                        f"Failed to remove composite directory: {str(e)}"
                    )
                    # AC6: post-failure diagnostic — surface whatever blocked deletion
                    try:
                        failure_leaks = self._detect_resource_leaks(
                            str(repo_path), user_alias
                        )
                        if failure_leaks:
                            cleanup_warnings.extend(
                                [
                                    f"Resource leak detected (post-failure): {leak}"
                                    for leak in failure_leaks
                                ]
                            )
                    except Exception as leak_err:  # noqa: BLE001 — diagnostic best-effort
                        cleanup_warnings.append(
                            f"Post-failure leak detection failed: {leak_err}"
                        )
                    self.logger.error(
                        "RESOURCE LEAK WARNING: Failed to remove composite directory",
                        extra={
                            "username": username,
                            "user_alias": user_alias,
                            "directory": str(repo_path),
                            "error": str(e),
                            "requires_admin_cleanup": True,
                        },
                    )
                finally:
                    # Codex round-6 HIGH finding #6b: clear the quiescing
                    # mark on EVERY exit path (success or failure).
                    if self._query_tracker is not None:
                        self._query_tracker.clear_quiescing(str(repo_path))

            if release_error is not None:
                raise release_error

            # Step 4: Remove metadata via dual-mode helper.
            # GHOST REPO PREVENTION (codex RED-review fix): use explicit
            # phase1_succeeded flag — NOT Path.exists() which false-negatives
            # on permission errors and would re-open the ghost-state attack
            # window. See _do_deactivate_single for full rationale.
            if rename_was_attempted and not phase1_succeeded:
                cleanup_warnings.append(
                    "Phase 1 rename failed -- metadata preserved to prevent "
                    "ghost composite repo (live dir still on disk, requires "
                    "admin attention)"
                )
                self.logger.error(
                    "GHOST COMPOSITE REPO PREVENTION: skipping metadata "
                    "delete because rename was attempted but did not succeed "
                    "-- live composite dir still on disk in user namespace",
                    extra={
                        "username": username,
                        "user_alias": user_alias,
                        "directory": str(repo_path),
                        "rename_was_attempted": rename_was_attempted,
                        "phase1_succeeded": phase1_succeeded,
                        "requires_admin_cleanup": True,
                    },
                )
            else:
                if not clones_released:
                    self._run_clone_release(release_plan)
                try:
                    self._delete_metadata(username, user_alias)
                    self.logger.info(
                        f"Removed metadata for '{user_alias}'",
                        extra={"correlation_id": get_correlation_id()},
                    )
                except (OSError, IOError) as e:
                    cleanup_warnings.append(f"Failed to remove metadata: {str(e)}")
                    self.logger.warning(
                        "Metadata cleanup issue",
                        extra={
                            "username": username,
                            "user_alias": user_alias,
                            "error": str(e),
                            "impact": "minor",
                        },
                    )

            # Post-cleanup verification
            cleanup_success = not repo_path.exists() and (
                self._load_metadata(username, user_alias) is None
            )

            if not cleanup_success:
                cleanup_warnings.append(
                    "Cleanup verification failed - some resources may remain"
                )

            self.logger.info(
                f"Composite repository '{user_alias}' deactivated successfully"
            )

            result = {
                "success": True,
                "message": f"Composite repository '{user_alias}' deactivated successfully",
                "user_alias": user_alias,
                "is_composite": True,
                "components_removed": components_removed,
                "cleanup_warnings": cleanup_warnings if cleanup_warnings else None,
                "administrative_notes": {
                    "cleanup_verified": cleanup_success,
                    "requires_attention": len(cleanup_warnings) > 0,
                },
            }

            if cleanup_warnings:
                result["warnings"] = cleanup_warnings

            return result

        except Exception as e:
            error_msg = (
                f"Failed to deactivate composite repository '{user_alias}': {str(e)}"
            )
            self.logger.error(error_msg, extra={"correlation_id": get_correlation_id()})
            raise ActivatedRepoError(error_msg)

    def _stop_composite_services(self, repo_path: Path) -> None:
        """
        Stop any services running for composite repository.

        Attempts to stop containers gracefully. This is non-fatal - if services
        aren't running or stop fails, deactivation continues.

        Args:
            repo_path: Path to composite repository
        """
        try:
            self.logger.debug(
                f"Attempting to stop services for {repo_path}",
                extra={"correlation_id": get_correlation_id()},
            )

            # Check if .code-indexer directory exists (has configuration)
            config_dir = index_root(repo_path)
            if not config_dir.exists():
                self.logger.debug(
                    "No .code-indexer directory, skipping service stop",
                    extra={"correlation_id": get_correlation_id()},
                )
                return

            # Attempt to stop services using cidx stop command
            # This is the safest way to ensure containers are properly stopped
            result = subprocess.run(
                ["cidx", "stop"],
                cwd=str(repo_path),
                capture_output=True,
                text=True,
                env=build_cidx_subprocess_env(),
                timeout=30,
            )

            if result.returncode == 0:
                self.logger.info(
                    f"Successfully stopped services for composite repository at {repo_path}"
                )
            else:
                # Non-fatal - services might not be running
                self.logger.debug(
                    "Service stop returned non-zero exit code (likely not running): "
                    f"{format_completed_process_diagnostic(result)}"
                )

        except subprocess.TimeoutExpired:
            # Non-fatal - continue with cleanup
            self.logger.warning(
                f"Timeout while stopping services for {repo_path}, continuing with cleanup"
            )
        except FileNotFoundError:
            # cidx command not found - non-fatal
            self.logger.debug(
                "cidx command not found, skipping service stop",
                extra={"correlation_id": get_correlation_id()},
            )
        except Exception as e:
            # Non-fatal - services might not be running
            self.logger.debug(
                f"Service stop attempted but failed: {str(e)}",
                extra={"correlation_id": get_correlation_id()},
            )

    def sweep_orphan_trash_dirs(self, cap: int = 0) -> int:
        """AC8: Scan the .trash root and purge orphan entries up to `cap`.

        Called at server startup to recover from crashes that left a trash
        directory half-deleted.  Idempotent: missing or empty .trash returns 0.

        Each entry is purged synchronously via the fd-anchored helper.

        Args:
            cap: Maximum number of entries to purge in one call.  0 (default)
                means unlimited — purge all found entries.  Set to a positive
                integer (e.g. 100) at startup to prevent blocking for minutes
                when thousands of orphans accumulate (HIGH #3 fix).  Remaining
                entries are left for the next restart and logged at WARNING so
                operators know more sweeps are needed.

        Returns:
            Count of orphan entries successfully purged.
        """
        trash_root = os.path.join(self.activated_repos_dir, ".trash")
        if not os.path.isdir(trash_root):
            return 0
        try:
            entries = os.listdir(trash_root)
        except OSError as e:
            self.logger.warning(
                "Orphan trash sweep: cannot list trash root",
                extra={"trash_root": trash_root, "error": str(e)},
            )
            return 0

        purged = 0
        for entry_name in entries:
            if cap > 0 and purged >= cap:
                remaining = len(entries) - purged
                self.logger.warning(
                    "Orphan trash sweep: capped at %d entries; %d orphan(s) remain "
                    "in %s — will be picked up on next restart",
                    cap,
                    remaining,
                    trash_root,
                )
                break
            try:
                _safe_purge_trash_entry(trash_root, entry_name)
                purged += 1
            except Exception as e:  # noqa: BLE001 — best-effort startup recovery
                self.logger.warning(
                    "Orphan trash sweep: failed to purge entry",
                    extra={
                        "trash_root": trash_root,
                        "entry_name": entry_name,
                        "error": str(e),
                    },
                )
        if purged > 0:
            self.logger.info(
                "Orphan trash sweep: purged %d orphan trash entries from %s",
                purged,
                trash_root,
            )
        return purged

    def _detect_resource_leaks(self, repo_dir: str, user_alias: str) -> List[str]:
        """
        Detect potential resource leaks before repository cleanup.

        Args:
            repo_dir: Repository directory path
            user_alias: User alias for the repository

        Returns:
            List of potential resource leak descriptions
        """
        leaks: List[str] = []

        if not os.path.exists(repo_dir):
            return leaks

        try:
            # Check for large .git directories that might indicate incomplete cleanup
            git_dir = os.path.join(repo_dir, ".git")
            if os.path.exists(git_dir):
                git_size = 0
                for root, dirs, files in os.walk(git_dir):
                    for file in files:
                        try:
                            git_size += os.path.getsize(os.path.join(root, file))
                        except (OSError, IOError):
                            pass

                # Flag if .git directory is unusually large (>100MB)
                if git_size > 100 * 1024 * 1024:
                    leaks.append(
                        f"Large .git directory ({git_size // 1024 // 1024}MB) - may indicate repository bloat"
                    )

            # Check for lock files that might indicate incomplete operations
            for root, dirs, files in os.walk(repo_dir):
                for file in files:
                    if file.endswith((".lock", ".tmp")) or file.startswith("~"):
                        leaks.append(
                            f"Temporary file detected: {os.path.join(root, file)}"
                        )

            # Check for very large files that might be accidentally committed
            for root, dirs, files in os.walk(repo_dir):
                for file in files:
                    file_path = os.path.join(root, file)
                    try:
                        file_size = os.path.getsize(file_path)
                        # Flag files larger than 50MB
                        if file_size > 50 * 1024 * 1024:
                            leaks.append(
                                f"Large file ({file_size // 1024 // 1024}MB): {file_path}"
                            )
                    except (OSError, IOError):
                        pass

        except Exception as e:
            leaks.append(f"Resource leak detection failed: {str(e)}")

        return leaks

    def _clone_with_copy_on_write(
        self,
        source_path: str,
        dest_path: str,
        cancel_check: Optional[Callable[[], bool]] = None,
        golden_repo_alias: Optional[str] = None,
    ) -> bool:
        """
        Clone repository using copy-on-write to preserve all files including .code-indexer/.

        CRITICAL (Issue #500): Uses cp --reflink=auto instead of git clone --local because:
        - git clone --local skips gitignored directories (.code-indexer/)
        - CoW clone copies EVERYTHING including indexes
        - Ensures search works immediately without manual indexing

        Post-clone workflow (from claude-server CowCloneOperationsService.cs,
        refined by Bug #1343):
        1. cp --reflink=auto -a (CoW clone, mtimes preserved - copies .code-indexer/)
        2. git config core.checkStat minimal (mtime+size only; a reflink copy
           always allocates a new inode/ctime, which git's DEFAULT checkStat
           would treat as stat-dirty and re-hash the whole tree)
        3. git update-index --refresh (O(1) stat pass, not a re-hash, given 1+2)
        4. git status --porcelain sanity check (logs a WARNING, never restores
           -- a byte-identical clone is already clean; blindly running
           `git restore .` would silently discard genuinely different content)
        5. cidx fix-config --force (update paths in cloned config)
        6. Configure git structure (remotes, fetch)

        Args:
            source_path: Source repository path (golden repository)
            dest_path: Destination repository path (activated repository)
            cancel_check: Bug #1342 -- optional zero-arg callable returning
                True when the owning job has been cancelled. Forwarded to
                the clone backend so a cancelled activation kills the CoW
                clone (local `cp` process group or remote CoW daemon job)
                promptly instead of blocking to completion. On cancellation
                the backend raises SubprocessCancelledError, which the
                existing except-Exception handler below treats like any
                other clone failure -- cleaning up the partial dest_path
                before re-raising as ActivatedRepoError.
            golden_repo_alias: Bug #1393 -- bare golden repo alias (no
                "-global" suffix) this clone reads FROM. When provided (both
                real activation call sites always provide it) and the
                manager's golden_repo_manager has a wired
                RefreshScheduler (`_refresh_scheduler`), this clone
                coordinates with concurrent global_repo_refresh cycles on
                the same golden repo:
                  1. Fails fast (ActivatedRepoError) if a refresh is
                     ALREADY in flight for this alias (JobTracker-backed
                     check -- the write lock alone cannot see this, since
                     a running refresh never holds it itself).
                  2. Acquires the WriteLockManager write lock
                     (owner_name="activation_clone") before cloning and
                     releases it in a finally, so any refresh that starts
                     AFTER this point yields via its existing
                     is_write_locked() check -- mirroring
                     golden_repo_manager.change_branch's identical use of
                     the same lock for the same kind of "touch the golden
                     repo source tree" operation.
                When None, or when no RefreshScheduler is wired (CLI/solo
                mode, or legacy/test call sites), coordination is skipped
                entirely -- the pre-#1393 behavior.

        Returns:
            True if cloning succeeded

        Raises:
            ActivatedRepoError: If CoW clone or git setup fails, the write
                lock cannot be acquired, or a refresh is already in flight
                for golden_repo_alias.
            ActivatedRepoCloneNotStartedError:
                If the clone backend refused an
                already-existing DIRECTORY destination
                (CloneDestinationExistsError). dest_path was NEVER touched
                by this call, so it is re-raised as this Bug #1618 subtype
                instead of falling into the generic except-Exception
                cleanup below, which would otherwise shutil.rmtree a
                pre-existing directory this call never created.
        """
        try:
            working_copies = self._working_copies()
        except ActivatedRepoError as e:
            # Misconfigured content seam: refused before any clone call.
            raise ActivatedRepoCloneNotStartedError(str(e)) from e
        scheduler = (
            getattr(self.golden_repo_manager, "_refresh_scheduler", None)
            if golden_repo_alias is not None
            else None
        )
        _lock_acquired = False
        if scheduler is not None:
            # Bug #1393 direction 2: fail fast if a refresh is ALREADY
            # executing for this golden repo. WriteLockManager alone cannot
            # catch this because _execute_refresh() only CHECKS
            # is_write_locked() -- it never holds the lock itself while
            # running.
            try:
                scheduler.check_refresh_not_in_progress(golden_repo_alias)
            except DuplicateJobError as e:
                # Bug #1618: this branch runs BEFORE any clone is attempted --
                # use the distinct subtype so the caller's cleanup handler
                # can skip the Bug #1349 orphan-cleanup grace loop, which is
                # meaningless here (no clone, no possible orphan directory).
                raise ActivatedRepoCloneNotStartedError(
                    f"Cannot activate golden repository '{golden_repo_alias}': "
                    f"a refresh is currently in progress for it ({e}). "
                    "Retry activation once the refresh completes."
                )

            # Bug #1393 direction 1: become a write-lock HOLDER so a refresh
            # that starts AFTER this point yields via its existing
            # is_write_locked() check (refresh_scheduler.py), exactly like
            # golden_repo_manager.change_branch already does for its own
            # "touch the golden repo source tree" operation.
            if not scheduler.acquire_write_lock(
                golden_repo_alias, owner_name="activation_clone"
            ):
                # Bug #1618: this branch also runs BEFORE any clone is
                # attempted -- same distinct subtype/rationale as the
                # DuplicateJobError branch above.
                raise ActivatedRepoCloneNotStartedError(
                    f"Cannot clone golden repository '{golden_repo_alias}': "
                    "write lock is already held by another writer. "
                    "Retry activation once it completes."
                )
            _lock_acquired = True

        clone_created = False
        try:
            # Step 1: Perform CoW clone to copy EVERYTHING including .code-indexer/
            self.logger.info(
                f"CoW cloning repository: {source_path} -> {dest_path}",
                extra={"correlation_id": get_correlation_id()},
            )

            if self._clone_backend is None:
                raise RuntimeError(
                    "ActivatedRepoManager._clone_with_copy_on_write invoked without clone_backend — wiring bug. "
                    "Story #1034 Commit 4 requires clone_backend injection."
                )
            # Bug #1285: a fixed 120s wall-clock kill on the CoW clone
            # subprocess terminated legitimately long clones of large golden
            # repos (e.g. a repo with a populated .code-indexer/ index
            # containing hundreds of thousands of files). Drive the deadline
            # from the same resource_config.cow_clone_timeout knob
            # GoldenRepoManager already uses for its own CoW operations
            # (default 3600s / 1 hour, sized for very large repos e.g.
            # a ~1M-file repository, a 40 GB repository) instead of a fixed low
            # literal.
            clone_timeout = self._clone_timeout()
            # Issue #1511 (second call site): the CoW daemon runs as a
            # different OS user (on a different host) than the process that
            # wrote the golden-repo's index files, which commonly end up at
            # restrictive mode 600 from that writer's ambient umask --
            # causing `cp --reflink=auto -a` to fail with "Permission
            # denied" for every activation clone attempt. The original
            # #1511 fix only wired this preflight into
            # VersionedSnapshotManager._create_clone_backend_snapshot
            # (refresh/snapshot creation); activation calls
            # create_clone_at_path directly and never went through that
            # path, so the failure reproduced live on staging. Gated
            # identically by class name (LocalCloneBackend / OntapCloneBackend
            # are intentionally left untouched).
            if isinstance(working_copies, DelegatedWorkingCopies):
                self._clone_delegated_working_copy(
                    working_copies,
                    source_path,
                    dest_path,
                    timeout=clone_timeout,
                    cancel_check=cancel_check,
                    scheduler=scheduler,
                    golden_repo_alias=golden_repo_alias,
                )
                return True
            if type(self._clone_backend).__name__ == "CowDaemonBackend":
                from code_indexer.server.services.constants import (
                    is_internal_meta_repo,
                )

                _ensure_source_tree_readable_for_clone(
                    source_path,
                    catalog=golden_repo_alias is not None
                    and is_internal_meta_repo(golden_repo_alias),
                )
            self._clone_backend.create_clone_at_path(
                source_path,
                dest_path,
                preserve_attrs=True,
                timeout=clone_timeout,
                cancel_check=cancel_check,
            )
            clone_created = True

            self.logger.info(
                f"CoW clone successful: {source_path} -> {dest_path}",
                extra={"correlation_id": get_correlation_id()},
            )

            # Issue #1546 AC5: ownership-loss checkpoint immediately
            # after the (potentially very long) CoW clone completes --
            # detects the write lock is no longer legitimately held
            # before any further git manipulation continues under it.
            if scheduler is not None:
                scheduler.raise_if_write_lock_ownership_lost(
                    golden_repo_alias, owner_name="activation_clone"
                )

            # Step 2: Detect and convert bare repositories (Story #636)
            # Golden repos are stored as bare, but activated repos need working trees
            # via the git seam. A non-zero rev-parse used to mean
            # is_bare=False; CalledProcessError is caught to keep that (it must
            # NOT reach the enclosing handler, which deletes the clone).
            try:
                is_bare = (
                    self._git_backend.rev_parse(
                        dest_path, "--is-bare-repository", timeout=10
                    )
                    == "true"
                )
            except subprocess.CalledProcessError:
                is_bare = False

            if is_bare:
                self.logger.info(
                    f"Detected bare repository clone, converting to non-bare: {dest_path}"
                )

                # Convert bare to non-bare (via the git seam)
                try:
                    self._git_backend.config_set(
                        dest_path, "core.bare", "false", timeout=30
                    )
                except subprocess.CalledProcessError as e:
                    raise ActivatedRepoError(
                        f"Failed to set core.bare=false: {format_called_process_error_diagnostic(e)}"
                    )

                # Move git internals to .git subdirectory
                git_dir_new = os.path.join(dest_path, ".git")
                os.makedirs(git_dir_new, exist_ok=True)

                # Move all git files/dirs to .git/ except .git itself
                for item in os.listdir(dest_path):
                    if item != ".git":
                        src_item = os.path.join(dest_path, item)
                        dst_item = os.path.join(git_dir_new, item)
                        if os.path.exists(dst_item):
                            if os.path.isdir(dst_item):
                                # Remove a pre-existing git-internal directory
                                # before moving the bare-repo counterpart into
                                # its place.  Path is trusted: dst_item is
                                # entirely within dest_path/.git/, where
                                # dest_path was just created by cp --reflink in
                                # the same call frame and `item` comes from
                                # os.listdir of that freshly-created dir.  No
                                # user-controlled traversal crosses this path.
                                shutil.rmtree(dst_item)
                            else:
                                os.remove(dst_item)
                        shutil.move(src_item, dst_item)

                # Checkout working tree (via the git seam)
                try:
                    self._git_backend.checkout(
                        dest_path, "HEAD", force=True, timeout=60
                    )
                except subprocess.CalledProcessError as e:
                    self.logger.warning(
                        f"git checkout -f HEAD failed (non-fatal): {format_called_process_error_diagnostic(e)}"
                    )

                self.logger.info(
                    f"Successfully converted bare repo to non-bare: {dest_path}"
                )

            # Step 3: Fix git status for CoW cloned files (only if git repo)
            git_dir = os.path.join(dest_path, ".git")
            if os.path.exists(git_dir):
                self._refresh_cloned_git_index(dest_path)

            # Step 3: Fix cidx config paths (only if .code-indexer/ exists)
            code_indexer_dir = os.path.join(dest_path, ".code-indexer")
            if os.path.exists(code_indexer_dir):
                self._fix_cloned_cidx_config(dest_path)

            # Step 4: Configure git structure if this is a git repository
            if os.path.exists(git_dir):
                self._configure_git_structure(source_path, dest_path)

            return True

        except CloneDestinationExistsError as e:
            # The destination
            # already existed as a DIRECTORY before this call ever ran --
            # _reject_existing_directory_destination inside the clone
            # backend raises this BEFORE any `cp`/daemon call is made, so
            # dest_path was never touched by this attempt and must never be
            # deleted. Re-raise as the existing Bug #1618 subtype (rather
            # than falling into the generic `except Exception` below, which
            # would shutil.rmtree it) so the caller's clone-phase handler
            # (_do_activate_repository's `except ActivatedRepoCloneNotStartedError:
            # raise`) also skips the Bug #1349 orphan-cleanup grace loop --
            # neither the rmtree nor the ~12s grace loop apply to a
            # pre-existing directory this call never created.
            raise ActivatedRepoCloneNotStartedError(str(e)) from e
        except subprocess.TimeoutExpired:
            # Bug #1285 follow-up: a timed-out CoW clone must not leak the
            # partial dest_path directory (measured 15-21GB per timed-out
            # activation in production, ~99GB total orphaned). Path is
            # trusted for the same reason as the generic Exception branch
            # below: dest_path is the caller-supplied destination for
            # cp --reflink=auto, computed with no user-controlled traversal,
            # and the clone never completed so no metadata row was
            # committed — the deactivation rename-to-trash pattern does not
            # apply here either.
            self._discard_clone_after_failure(
                working_copies, dest_path, created=clone_created
            )
            raise ActivatedRepoError(
                f"Clone operation timed out: {source_path} -> {dest_path}"
            )
        except Exception as e:
            # Clone failure — remove partial clone directory.  Path is trusted:
            # dest_path is the caller-supplied destination for cp --reflink=auto
            # (activated_repo_path or composite subrepo path), computed from
            # self.activated_repos_dir / username / user_alias in the calling
            # frame with no user-controlled traversal.  The clone never
            # completed so no metadata row was committed; the deactivation
            # rename-to-trash pattern does not apply.
            self._discard_clone_after_failure(
                working_copies, dest_path, created=clone_created
            )
            raise ActivatedRepoError(f"Clone operation failed: {str(e)}")
        finally:
            # Bug #1393: always release a lock we acquired, regardless of
            # success or failure -- mirrors golden_repo_manager.change_branch
            # and every other WriteLockManager holder in this codebase.
            if _lock_acquired and scheduler is not None:
                scheduler.release_write_lock(
                    golden_repo_alias, owner_name="activation_clone"
                )

    def _fix_cloned_cidx_config(self, dest_path: str) -> None:
        """``cidx fix-config --force`` in a fresh copy (non-fatal on failure)."""
        self.logger.info(
            "Running cidx fix-config --force to update cloned config paths"
        )
        result = subprocess.run(
            ["cidx", "fix-config", "--force"],
            cwd=dest_path,
            capture_output=True,
            text=True,
            env=build_cidx_subprocess_env(),
            timeout=60,
        )

        if result.returncode != 0:
            self.logger.warning(
                "cidx fix-config failed (non-fatal): "
                f"{format_completed_process_diagnostic(result)}"
            )

    def _refresh_cloned_git_index(self, dest_path: str) -> None:
        """Post-clone git index refresh of a fresh copy (Bug #1343, #1347)."""
        # Bug #1343: `cp --reflink` ALWAYS allocates a new inode (and
        # ctime) for every copied file, even with preserve_attrs=True
        # (mtime preserved). Git's DEFAULT core.checkStat compares
        # inode/ctime/dev/uid/gid in addition to mtime+size, so the
        # inode change alone stat-invalidates the copied .git/index
        # and forces update-index/status to open+hash every tracked
        # file. core.checkStat=minimal (mtime+size only) is the
        # decisive lever -- set it BEFORE the refresh below AND
        # before _configure_git_structure's `git status` (persisted
        # in dest_path/.git/config, read by both call sites).
        # via the git seam. config_set writes the repo-local
        # config (git's default location), same as the explicit --local.
        try:
            self._git_backend.config_set(
                dest_path, "core.checkStat", "minimal", timeout=30
            )
        except subprocess.CalledProcessError as e:
            self.logger.warning(
                "git config core.checkStat=minimal failed (non-fatal): "
                f"{format_called_process_error_diagnostic(e)}"
            )

        # Step 2a: Run git update-index --refresh to sync index with file timestamps
        self.logger.info(
            "Running git update-index --refresh to fix CoW clone timestamps"
        )
        # via the git seam. update_index_refresh() runs with
        # check=False -- a non-zero exit here is normal and was already
        # non-fatal.
        self._git_backend.update_index_refresh(dest_path, timeout=60)

        # Step 2b (Bug #1343 / AC-6): `git restore .` used to run here
        # unconditionally to "clean up" CoW clone timestamp changes.
        # That was compensating for stat-noise caused by the OLD
        # default core.checkStat flagging inode/ctime churn as a
        # modification even when content was byte-identical. Now that
        # core.checkStat=minimal + preserve_attrs=True make the
        # refresh above a pure stat pass, a byte-identical clone is
        # already clean and there is nothing to restore. Blindly
        # calling `git restore .` unconditionally would SILENTLY
        # DISCARD any genuinely different content -- a real content
        # difference immediately after a CoW clone would be abnormal,
        # so surface it with a WARNING instead of destroying it.
        # via the git seam. A failed status used to skip the
        # check entirely; CalledProcessError is caught to keep that (an
        # empty result yields no tracked lines and therefore no warning).
        try:
            status_output = self._git_backend.status_porcelain(dest_path, timeout=60)
        except subprocess.CalledProcessError:
            status_output = ""

        # Bug #1347: `git status --porcelain` always reports the
        # untracked `.code-indexer/` index directory (`??` lines)
        # after every activation -- that is expected, normal
        # state, not a sign of trouble. `git restore` only ever
        # affects TRACKED files, so an untracked entry was never
        # at risk of being discarded. Filter out untracked (`??`)
        # lines and warn ONLY on genuine tracked-change lines.
        tracked_lines = [
            line
            for line in status_output.splitlines()
            if line.strip() and not line.startswith("??")
        ]
        if tracked_lines:
            self.logger.warning(
                "git status reports unexpected TRACKED changes "
                "after CoW clone refresh; NOT running git "
                "restore (would discard content): " + "; ".join(tracked_lines)
            )

    def _clone_delegated_working_copy(
        self,
        working_copies: DelegatedWorkingCopies,
        source_path: str,
        dest_path: str,
        *,
        timeout: int,
        cancel_check: Optional[Callable[[], bool]],
        scheduler: Any,
        golden_repo_alias: Optional[str],
    ) -> None:
        """The activation clone on a pod without the repository volume.

        Same steps as the local path, each through its seam: content-service
        copies the golden repository's files (never over an existing copy),
        git-service refreshes and wires the copy's git, and the copy's INDEX STATE
        -- which stays on this pod, like a golden repo's -- is seeded from the
        golden repository's index on this pod. *source_path* is the golden
        repo's path on this pod (a snapshot holds index state only); its
        content lives at the base clone content-service serves.
        """
        from code_indexer.server.startup.content_backend_wiring import (
            golden_repo_content_root,
        )

        content_source = str(
            golden_repo_content_root(source_path, consumer="activation clone")
        )
        working_copies.clone(
            content_source, dest_path, timeout=timeout, cancel_check=cancel_check
        )
        self.logger.info(
            f"Working copy created on content-service: {content_source} -> {dest_path}",
            extra={"correlation_id": get_correlation_id()},
        )
        if scheduler is not None:
            scheduler.raise_if_write_lock_ownership_lost(
                golden_repo_alias, owner_name="activation_clone"
            )
        try:
            is_bare = (
                self._git_backend.rev_parse(
                    dest_path, "--is-bare-repository", timeout=10
                )
                == "true"
            )
        except subprocess.CalledProcessError:
            is_bare = False
        if is_bare:
            raise ActivatedRepoError(
                f"Golden repository clone at '{content_source}' is bare; a bare "
                "clone cannot be converted without the repository volume "
                "(content_backend='delegated')."
            )
        is_git_repo = working_copies.is_git_repo(dest_path)
        if is_git_repo:
            self._refresh_cloned_git_index(dest_path)
        self._seed_index_state(
            source_path,
            dest_path,
            timeout,
            cancel_check,
            golden_repo_alias=golden_repo_alias,
        )
        if is_git_repo:
            self._configure_git_structure(content_source, dest_path)

    def _seed_index_state(
        self,
        golden_path: str,
        dest_path: str,
        timeout: int,
        cancel_check: Optional[Callable[[], bool]],
        *,
        golden_repo_alias: Optional[str] = None,
    ) -> None:
        """Give a delegated copy this pod's index state: the golden repo's index.

        Locally the CoW clone copies ``.code-indexer`` with the files. Here the
        files are on content-service. Under a delegated IndexStore the golden
        alias's published version is checked out straight into the copy's
        index root (``_check_out_golden_index``) -- the golden-repos directory
        is never read. Otherwise the golden repository's index on this pod is
        copied pod-locally to the copy's index root. Either way the config is
        then re-pointed (``cidx fix-config``), exactly as the local path does
        after its clone. No index is an error, not an unindexed activation.
        """
        if self._activated_index().is_delegated():
            if not golden_repo_alias:
                raise ActivatedRepoError(
                    "Cannot seed the activated copy's index from the IndexStore: "
                    "no golden repository alias was given"
                )
            if self._check_out_golden_index(golden_repo_alias, dest_path):
                self._fix_cloned_cidx_config(dest_path)
                return
        golden_index = index_root(golden_path)
        if not golden_index.is_dir():
            raise ActivatedRepoError(
                f"The golden repository's index is not on this server "
                f"('{golden_index}') and no published version is recorded for "
                "it; cannot seed the activated copy's index (refresh the golden "
                "repository to publish one)."
            )
        dest_index = index_root(dest_path)
        dest_index.parent.mkdir(parents=True, exist_ok=True)
        # A pod-local copy between two directories of this pod, whatever
        # clone_backend is configured: the local mode's backend, resolved.
        local_clone_backend().create_clone_at_path(
            str(golden_index),
            str(dest_index),
            preserve_attrs=True,
            timeout=timeout,
            cancel_check=cancel_check,
        )
        self._fix_cloned_cidx_config(dest_path)

    def _discard_clone_after_failure(
        self, working_copies: WorkingCopies, dest_path: str, created: bool = False
    ) -> None:
        """Remove a partial clone of THIS attempt (never a pre-existing one)."""
        if isinstance(working_copies, DelegatedWorkingCopies):
            self._discard_delegated_copy(working_copies, dest_path)
            return
        if os.path.exists(dest_path):
            shutil.rmtree(dest_path, ignore_errors=True)
        # ^ security release only a clone create_clone_at_path returned for; a failed create may have hit another row (#2430)
        if created:
            self._release_clones_after_failed_activation([dest_path])

    def _setup_origin_remote_for_local_repo(
        self, source_path: str, dest_path: str
    ) -> None:
        """
        Set up origin remote for local repository clones.

        For local git clones, the origin remote is automatically set to the source path.
        This method ensures it's configured correctly for branch operations.

        Args:
            source_path: Source golden repository path
            dest_path: Destination activated repository path

        Raises:
            ActivatedRepoError: If git remote configuration fails
        """
        try:
            # Verify remote configuration (via the git seam)
            try:
                remotes_output = self._git_backend.remote_list(
                    dest_path, verbose=True, timeout=30
                )
                self.logger.info(
                    f"Git remotes configured for {dest_path}: {remotes_output.strip()}"
                )
            except subprocess.CalledProcessError as e:
                self.logger.warning(
                    f"Could not verify git remotes for {dest_path}: {format_called_process_error_diagnostic(e)}"
                )

            # Fetch from origin to ensure all remote branches are available
            try:
                self._git_backend.fetch(dest_path, "origin", timeout=60)
            except subprocess.CalledProcessError as e:
                self.logger.warning(
                    f"Could not fetch from origin in {dest_path}: {format_called_process_error_diagnostic(e)}"
                )

        except subprocess.TimeoutExpired:
            self.logger.warning(
                "Git remote setup operation timed out",
                extra={"correlation_id": get_correlation_id()},
            )
        except Exception as e:
            self.logger.warning(
                f"Error setting up git remote: {str(e)}",
                extra={"correlation_id": get_correlation_id()},
            )

    def prepare_remote_operation(self, username: str, user_alias: str) -> Optional[str]:
        """Prepare a git network operation on an activated repository.

        Repository credentials are supplied to git at run time and never
        stored in a clone's configuration: the activated clone's stored
        origin URL is rewritten to its credential-free form when it still
        carries credentials (idempotent), and the golden repository's
        registered URL is returned so the caller hands its credentials to
        git at run time. None when the golden repository is not registered.
        Raises GitCommandError, naming what failed or timed out, when the
        stored URLs cannot all be made credential-free: no credentials are
        selected for such a clone. Local git calls only -- call from a
        worker/request thread.

        Raises FileNotFoundError, before any sanitization, when the
        repository has no clone on disk: that is a client error (the
        repository is not activated), not a failed sanitization.
        """
        repo_dir = self._safe_user_scoped_path(username, user_alias)
        # Through the content seam: on a pod without the working copy it is
        # found where it lives (an isdir() here would call every delegated
        # repository missing).
        if not self._working_copy_exists(repo_dir):
            raise FileNotFoundError(
                f"Activated repository '{user_alias}' not found for user '{username}'"
            )
        if self._git_backend.owns_credentials:
            # delegated Git backend supplies its own credential and keeps the
            # clone's configuration; nothing to sanitize or supply from here.
            return None
        # Raises GitCommandError when the stored URLs cannot be sanitized.
        ensure_remote_url_without_credentials(repo_dir)
        repo_data = self._load_metadata(username, user_alias)
        golden_alias = repo_data.get("golden_repo_alias") if repo_data else None
        if not golden_alias:
            return None
        golden_repo = self.golden_repo_manager.get_golden_repo(golden_alias)
        return golden_repo.repo_url if golden_repo is not None else None

    def _add_or_update_remote(self, repo_path: str, remote_name: str, url: str) -> None:
        """
        Add or update a git remote (helper method to eliminate duplication).

        Args:
            repo_path: Path to git repository
            remote_name: Name of remote (e.g., 'origin', 'golden')
            url: URL or path for the remote

        Raises:
            ActivatedRepoError: If remote configuration fails
        """
        # Repository credentials are supplied to git at run time and never
        # stored in a clone's configuration: the stored URL is credential-free.
        url = remote_url_without_credentials(url)
        # Try to add remote (via the git seam; the "already exists"
        # branch is driven off the CalledProcessError's stderr, unchanged)
        try:
            self._git_backend.remote_add(
                repo_path, remote_name, url, timeout=self.GIT_COMMAND_TIMEOUT
            )
        except subprocess.CalledProcessError as add_error:
            add_stderr = add_error.stderr or ""
            # If remote already exists, update it
            if "already exists" in add_stderr:
                try:
                    self._git_backend.remote_set_url(
                        repo_path, remote_name, url, timeout=self.GIT_COMMAND_TIMEOUT
                    )
                except subprocess.CalledProcessError as set_url_error:
                    raise ActivatedRepoError(
                        f"Failed to update {remote_name} remote: {format_called_process_error_diagnostic(set_url_error)}"
                    )
            else:
                raise ActivatedRepoError(
                    f"Failed to add {remote_name} remote: "
                    f"{format_called_process_error_diagnostic(add_error)}"
                )

    def _configure_git_structure(self, source_path: str, dest_path: str) -> None:
        """
        Configure git structure in CoW repository with dual remotes (Story #636).

        Sets up the activated repository to work correctly with git operations by:
        1. Extracting GitHub/GitLab URL from golden repository's origin
        2. Adding 'origin' remote pointing to GitHub/GitLab (for push/pull)
        3. Adding 'golden' remote pointing to local golden repo (for fast sync)
        4. Ensuring proper git configuration
        5. Verifying git operations work

        This enables:
        - Users can push changes to GitHub/GitLab via 'origin'
        - Fast local sync from golden repo via 'golden' remote
        - Backward compatibility with sync_with_golden_repository()

        Args:
            source_path: Source golden repository path
            dest_path: Destination activated repository path

        Raises:
            ActivatedRepoError: If git configuration fails
        """
        try:
            # Step 1: Extract GitHub/GitLab URL from golden repo's origin
            # via the git seam; "no origin" now arrives as
            # CalledProcessError, caught here to keep the local-path fallback.
            try:
                github_url = self._git_backend.remote_get_url(
                    source_path, "origin", timeout=self.GIT_COMMAND_TIMEOUT
                )
                self.logger.info(
                    "Extracted GitHub/GitLab URL from golden repo: "
                    f"{mask_url_credentials(github_url)}"
                )
            except subprocess.CalledProcessError:
                # Fallback: If golden repo has no origin, use local path
                github_url = source_path
                self.logger.warning(
                    f"Golden repo has no origin remote, using local path: {source_path}"
                )

            # Step 2: Set up 'origin' remote pointing to GitHub/GitLab
            self._add_or_update_remote(dest_path, "origin", github_url)

            # Step 3: Set up 'golden' remote pointing to local golden repo path
            self._add_or_update_remote(dest_path, "golden", source_path)

            # Step 4: Fetch from golden (local, fast) to ensure remote branches are available
            # via the git seam.
            try:
                self._git_backend.fetch(
                    dest_path, "golden", timeout=self.GIT_FETCH_TIMEOUT
                )
            except subprocess.CalledProcessError as e:
                raise ActivatedRepoError(
                    f"Failed to fetch from golden remote: {format_called_process_error_diagnostic(e)}"
                )

            # Step 5: Verify git structure is working
            self._verify_git_structure(dest_path)

            self.logger.info(
                f"Dual remote git structure configured successfully for: {dest_path}"
            )
            self.logger.info(
                f"  origin -> {mask_url_credentials(github_url)}",
                extra={"correlation_id": get_correlation_id()},
            )
            self.logger.info(
                f"  golden -> {source_path}",
                extra={"correlation_id": get_correlation_id()},
            )

        except subprocess.TimeoutExpired:
            raise ActivatedRepoError("Git configuration operation timed out")
        except Exception as e:
            raise ActivatedRepoError(f"Failed to configure git structure: {str(e)}")

    def _verify_git_structure(self, dest_path: str) -> None:
        """``git status`` succeeds in the copy, or ActivatedRepoError."""
        if self._working_copies().is_delegated:
            try:
                self._git_backend.status_porcelain(
                    dest_path, timeout=self.GIT_COMMAND_TIMEOUT
                )
            except subprocess.CalledProcessError as e:
                raise ActivatedRepoError(
                    "Git repository structure invalid: "
                    f"{format_called_process_error_diagnostic(e)}"
                )
            return
        result = subprocess.run(
            ["git", "status"],
            cwd=dest_path,
            capture_output=True,
            text=True,
            timeout=self.GIT_COMMAND_TIMEOUT,
        )

        if result.returncode != 0:
            raise ActivatedRepoError(
                "Git repository structure invalid: "
                f"{format_completed_process_diagnostic(result)}"
            )

    def _detect_and_migrate_legacy_remotes(
        self, repo_dir: str, golden_repo_path: str
    ) -> bool:
        """
        Detect and migrate legacy activated repos with single origin remote (Story #636).

        Legacy repos have 'origin' pointing to local golden repo path instead of GitHub/GitLab.
        This method provides just-in-time migration to dual remote setup.

        Migration process:
        1. Check if origin points to local path (starts with /)
        2. If yes: Rename origin -> golden, add new origin -> GitHub URL
        3. If origin is GitHub URL but no golden remote: Add golden remote
        4. If already using dual remotes: Return False (idempotent)

        Args:
            repo_dir: Path to activated repository
            golden_repo_path: Path to golden repository

        Returns:
            True if migration was performed, False if already using dual remotes

        Raises:
            ActivatedRepoError: If migration fails
        """
        try:
            # Check if origin remote exists and get its URL
            # via the git seam; CalledProcessError == the old
            # `returncode != 0` "no origin remote" case.
            try:
                origin_url = self._git_backend.remote_get_url(
                    repo_dir, "origin", timeout=self.GIT_COMMAND_TIMEOUT
                )
            except subprocess.CalledProcessError:
                # No origin remote - nothing to migrate
                return False

            # Check if origin points to local path (legacy setup)
            if origin_url.startswith("/"):
                self.logger.info(
                    f"Detected legacy single-remote setup in {repo_dir}, migrating to dual remotes"
                )

                # Get GitHub URL from golden repo's origin
                # via the git seam (CalledProcessError == no origin).
                try:
                    github_url = self._git_backend.remote_get_url(
                        golden_repo_path, "origin", timeout=self.GIT_COMMAND_TIMEOUT
                    )

                    # Validate GitHub URL is not another local path (Story #636)
                    if github_url.startswith("/"):
                        self.logger.warning(
                            f"Cannot migrate: golden repo origin is local path, not remote URL: {github_url}"
                        )
                        return False
                except subprocess.CalledProcessError:
                    # Fallback: Use golden repo path if it has no origin
                    github_url = golden_repo_path
                    self.logger.warning(
                        f"Golden repo has no origin, using local path: {golden_repo_path}"
                    )

                # Check if golden remote already exists (Bug #639 fix)
                try:
                    existing_golden_url: Optional[str] = (
                        self._git_backend.remote_get_url(
                            repo_dir, "golden", timeout=self.GIT_COMMAND_TIMEOUT
                        )
                    )
                except subprocess.CalledProcessError:
                    existing_golden_url = None

                # If golden exists, remove it first to avoid "already exists" error
                if existing_golden_url is not None:
                    self.logger.info(
                        f"Removing existing golden remote before migration: {existing_golden_url}"
                    )
                    try:
                        self._git_backend.remote_remove(
                            repo_dir, "golden", timeout=self.GIT_COMMAND_TIMEOUT
                        )
                    except subprocess.CalledProcessError as e:
                        raise ActivatedRepoError(
                            f"Failed to remove existing golden remote: {format_called_process_error_diagnostic(e)}"
                        )

                # Rename origin to golden
                try:
                    self._git_backend.remote_rename(
                        repo_dir, "origin", "golden", timeout=self.GIT_COMMAND_TIMEOUT
                    )
                except subprocess.CalledProcessError as e:
                    raise ActivatedRepoError(
                        f"Failed to rename origin to golden: {format_called_process_error_diagnostic(e)}"
                    )

                # Add new origin pointing to GitHub
                self._add_or_update_remote(repo_dir, "origin", github_url)

                self.logger.info(
                    f"Migration complete: origin={mask_url_credentials(github_url)}, "
                    f"golden={golden_repo_path}"
                )
                return True

            # Check if golden remote exists (dual remote setup)
            # via the git seam (CalledProcessError == no golden remote).
            try:
                self._git_backend.remote_get_url(
                    repo_dir, "golden", timeout=self.GIT_COMMAND_TIMEOUT
                )
            except subprocess.CalledProcessError:
                # origin is GitHub URL but no golden remote - add it
                self._add_or_update_remote(repo_dir, "golden", golden_repo_path)
                self.logger.info(
                    f"Added missing golden remote: {golden_repo_path}",
                    extra={"correlation_id": get_correlation_id()},
                )
                return True

            # Already using dual remotes - no migration needed
            return False

        except subprocess.TimeoutExpired:
            raise ActivatedRepoError("Migration operation timed out")
        except Exception as e:
            raise ActivatedRepoError(f"Failed to migrate legacy remotes: {str(e)}")

    def _publishing_owner(self, username: str) -> Dict[str, Any]:
        """``_run_branch_delta_index`` keyword that makes the delta reindex of
        a REGISTERED copy serve the recorded index first and publish after
        (delegated IndexStore). Empty under the local store: today's call."""
        if not self._activated_index().is_delegated():
            return {}
        return {"publish_for": username}

    def _run_branch_delta_index(
        self,
        repo_path: str,
        user_alias: str,
        cancel_check: Optional[Callable[[], bool]] = None,
        publish_for: Optional[str] = None,
    ) -> None:
        """
        Run branch-aware delta semantic reindex on an activated repo (Bug #1203).

        Called after every branch switch, the default branch included (#2412:
        the index was last built for the branch being left), and after
        activation/sync when the target branch differs from the golden repo's
        default branch, in both cases only while the golden repo is
        registered. The CoW clone inherits the default-branch index
        byte-for-byte; this corrects it for files that differ on the checked-out
        branch, embedding only content not already stored.

        Skip conditions (no-op, returns immediately):
        - self._index_manager is None  (not injected — legacy callers)
        - user_alias ends with '-global'  (global repos share the golden index)

        Args:
            repo_path: Filesystem path of the activated repository clone.
            user_alias: User's alias for the repository.
            cancel_check: Bug #1342 -- optional zero-arg callable returning
                True when the owning job has been cancelled. Forwarded to
                the index manager so a cancelled activation/switch/sync
                kills the `cidx index` branch-delta reindex subprocess
                promptly instead of blocking to completion. A cancellation
                surfaces here as a RuntimeError (same as any other reindex
                failure), so the except clause below is unchanged.

        Raises:
            ActivatedRepoError: If indexing fails (correctness-first: the
                caller's operation is considered incomplete/failed).
        """
        if self._index_manager is None:
            return
        if user_alias.endswith("-global"):
            self.logger.info(
                f"Skipping branch-delta reindex for global repo '{user_alias}'"
            )
            return

        self.logger.info(
            f"Running branch-delta reindex for '{user_alias}' at '{repo_path}'",
            extra={"correlation_id": get_correlation_id()},
        )
        from code_indexer.server.services.served_index_cache import (
            pinned_served_index,
        )

        try:
            # Pinned: the served-index cache never evicts it mid-rebuild.
            with pinned_served_index(repo_path):
                if publish_for is not None:
                    self.serve_index_here(publish_for, user_alias)
                self._index_manager.run_branch_delta_index(
                    repo_path, cancel_check=cancel_check
                )
                if publish_for is not None:
                    self.publish_index(publish_for, user_alias)
        except RuntimeError as exc:
            # Bug #1346: a user-initiated cancel (SubprocessCancelledError,
            # a RuntimeError subclass) is NOT a genuine reindex failure --
            # log it at INFO with a "cancelled by user" framing instead of
            # ERROR. Genuine reindex failures keep logging ERROR unchanged.
            if isinstance(exc, SubprocessCancelledError):
                cancel_msg = (
                    f"Branch-delta reindex cancelled by user for '{user_alias}': {exc}"
                )
                self.logger.info(
                    cancel_msg, extra={"correlation_id": get_correlation_id()}
                )
                raise ActivatedRepoError(cancel_msg) from exc
            error_msg = f"Branch-delta reindex failed for '{user_alias}': {exc}"
            self.logger.error(error_msg, extra={"correlation_id": get_correlation_id()})
            raise ActivatedRepoError(error_msg) from exc

        # Bug #1203 cache fix: evict in-memory HNSW and id_index cache entries so
        # the next query reloads the freshly written on-disk index.  The subprocess
        # (`cidx index`) rewrote the collection files but cannot reach the server's
        # in-process RAM caches — invalidation must happen here.
        #
        # Cache key shape (filesystem_vector_store.py:2555/2582):
        #   str(collection_path.resolve())  where collection_path =
        #   <repo_root>/.code-indexer/index/<collection_name>
        #
        # So we must evict by prefix = <repo_root>/.code-indexer/index, which
        # covers all collection entries under that repo's index directory.
        #
        # FTS (TantivyIndexManager) is built fresh per query from the on-disk
        # directory — it has NO in-process cache, so no FTS invalidation is needed.
        #
        # Non-fatal: a cache-eviction failure must never fail an already-successful
        # reindex.
        try:
            index_base = str(Path(repo_path) / ".code-indexer" / "index")
            get_global_cache().invalidate_prefix(index_base)
            get_global_id_index_cache().invalidate_prefix(index_base)
            self.logger.info(
                f"Evicted HNSW+id_index cache entries for '{user_alias}' "
                f"under '{index_base}'",
                extra={"correlation_id": get_correlation_id()},
            )
        except Exception as cache_exc:
            self.logger.warning(
                f"Failed to evict caches after branch-delta reindex "
                f"for '{user_alias}': {cache_exc}",
                extra={"correlation_id": get_correlation_id()},
            )

        self.logger.info(
            f"Branch-delta reindex completed for '{user_alias}'",
            extra={"correlation_id": get_correlation_id()},
        )

    def _ensure_branch_hook_self_heal(self, repo_dir: Union[str, Path]) -> None:
        """
        Bug #1514: self-heal the activated repo's OWN post-checkout git
        hook, in-place, before any `git checkout` runs against it.

        A CoW clone of an activated repository copies
        `.git/hooks/post-checkout` byte-for-byte from the golden repo's
        own clone -- if that hook predates the #1514 dynamic-path fix (or
        was itself inherited from yet another machine), it bakes in a
        stale, install-time absolute path that dereferences to the WRONG
        machine's metadata.json. `GitHookManager.ensure_hook_installed()`
        already implements the self-heal (remove + reinstall with the
        dynamic-path implementation) for the CLI indexing flow
        (`smart_indexer.py`) -- this method reuses that SAME primitive for
        the activation / branch-switch flow, which never gave it a chance
        to run because the stale hook fires on the very FIRST checkout,
        before any indexing has ever touched the activated repo's own
        copy.

        This is a best-effort repair: it must NEVER raise or abort
        activation/branch-switch on failure, mirroring
        `smart_indexer.py`'s own try/except-and-warn pattern around
        `ensure_hook_installed()`.

        Args:
            repo_dir: Path (or path-like string) to the ACTIVATED repo's
                own clone directory -- never the golden repo's path.
        """
        if not repo_dir:
            self.logger.warning("Skipping git hook self-heal: repo_dir is empty/None")
            return
        if self._working_copies().is_delegated:
            # The copy and its .git/hooks are on delegated content backend; cidx installs
            # no hook there (its checkouts run in delegated Git backend).
            return
        try:
            metadata_file = Path(repo_dir) / ".code-indexer" / "metadata.json"
            git_hook_manager = GitHookManager(
                repo_path=Path(repo_dir), metadata_file=metadata_file
            )
            git_hook_manager.ensure_hook_installed()
        except Exception as e:
            self.logger.warning(
                f"Failed to self-heal git hook for activated repo at '{repo_dir}': {e}",
                extra={"correlation_id": get_correlation_id()},
            )

    def _validate_branch_name(self, branch_name: str) -> None:
        """
        Validate branch name for security.

        Args:
            branch_name: Branch name to validate

        Raises:
            GitOperationError: If branch name contains invalid characters
        """
        import re

        if not branch_name or not isinstance(branch_name, str):
            raise GitOperationError("Branch name must be a non-empty string")

        # Allow alphanumeric characters, underscores, hyphens, slashes, and dots
        # This follows git's branch naming conventions and prevents command injection
        if not re.match(r"^[a-zA-Z0-9/_.-]+$", branch_name):
            raise GitOperationError(
                f"Invalid branch name: {branch_name}. Branch names can only contain letters, numbers, underscores, hyphens, slashes, and dots"
            )

        # Prevent branch names that could be problematic
        if (
            branch_name.startswith("-")
            or branch_name.endswith(".lock")
            or ".." in branch_name
        ):
            raise GitOperationError(
                f"Invalid branch name: {branch_name}. Branch names cannot start with '-', end with '.lock', or contain '..'"
            )

    def _should_fetch_from_remote(self, repo_dir: str) -> tuple[bool, str]:
        """
        Determine if we should attempt to fetch from remote origin.

        Analyzes the git repository to decide whether fetching makes sense:
        1. Check if origin remote exists
        2. Check if origin remote is accessible (not file:// or local path)
        3. Return decision and remote info for error messages

        Args:
            repo_dir: Path to the git repository

        Returns:
            Tuple of (should_fetch: bool, remote_info: str)
        """
        try:
            # Check if origin remote exists
            # via the git seam; CalledProcessError == the old
            # `returncode != 0` "no origin remote configured" case.
            try:
                origin_url = self._git_backend.remote_get_url(
                    repo_dir, "origin", timeout=10
                )
            except subprocess.CalledProcessError:
                # No origin remote configured
                return False, "No origin remote configured"

            # Analyze remote URL to determine if fetching makes sense
            if not origin_url:
                return False, "Empty origin URL"

            # Local file paths - fetching not needed for CoW repos
            safe_origin = mask_url_credentials(origin_url)
            if origin_url.startswith("/") or origin_url.startswith("file://"):
                self.logger.debug(
                    f"Origin is local path: {safe_origin}, skipping fetch",
                    extra={"correlation_id": get_correlation_id()},
                )
                return False, f"Local repository: {safe_origin}"

            # Relative paths - also local
            if not origin_url.startswith(("http://", "https://", "git@", "ssh://")):
                self.logger.debug(
                    f"Origin appears to be local path: {safe_origin}, skipping fetch"
                )
                return False, f"Local repository: {safe_origin}"

            # Remote URLs - attempt fetch
            self.logger.debug(
                f"Origin is remote URL: {mask_url_credentials(origin_url)}, "
                "will attempt fetch",
                extra={"correlation_id": get_correlation_id()},
            )
            # Returned into error messages: userinfo redacted.
            return True, f"Remote repository: {mask_url_credentials(origin_url)}"

        except subprocess.TimeoutExpired:
            return False, "Timeout checking remote URL"
        except Exception as e:
            self.logger.warning(
                f"Error checking remote URL: {e}",
                extra={"correlation_id": get_correlation_id()},
            )
            return False, f"Error checking remote: {str(e)}"

    def _switch_to_remote_tracking_branch(
        self, repo_dir: str, branch_name: str, user_alias: str
    ) -> bool:
        """
        Attempt to switch to a remote tracking branch.

        This is used when fetch was successful and we want to create/update
        a local branch that tracks the remote branch.

        Args:
            repo_dir: Path to the git repository
            branch_name: Branch name to switch to
            user_alias: User alias for logging

        Returns:
            True if successful, False if failed (caller should try fallback)
        """
        try:
            # Switch to branch (create tracking branch if needed)
            # via the git seam; CalledProcessError reproduces the old
            # `returncode != 0` DEBUG-and-return-False path.
            try:
                self._git_backend.checkout(
                    repo_dir,
                    branch_name,
                    force_new=True,
                    start_point=f"origin/{branch_name}",
                    timeout=60,
                )
            except subprocess.CalledProcessError as e:
                self.logger.debug(
                    f"Failed to switch to remote tracking branch '{branch_name}': {format_called_process_error_diagnostic(e)}"
                )
                return False

            self.logger.info(
                f"Successfully switched to remote tracking branch '{branch_name}' in repository '{user_alias}'"
            )
            return True

        except subprocess.TimeoutExpired:
            self.logger.warning(
                f"Timeout switching to remote tracking branch '{branch_name}' in repository '{user_alias}'"
            )
            return False
        except Exception as e:
            self.logger.debug(
                f"Exception switching to remote tracking branch '{branch_name}': {e}"
            )
            return False

    def _switch_to_local_branch(
        self, repo_dir: str, branch_name: str, user_alias: str
    ) -> bool:
        """
        Attempt to switch to a local branch.

        This is used as a fallback when remote fetch fails or for purely local repositories.
        It tries different strategies to find and switch to the requested branch.

        Args:
            repo_dir: Path to the git repository
            branch_name: Branch name to switch to
            user_alias: User alias for logging

        Returns:
            True if successful, False if branch doesn't exist locally
        """
        try:
            # Strategy 1: Try direct checkout (branch already exists locally)
            # via the git seam; each CalledProcessError falls through
            # to the next strategy exactly as the old returncode checks did.
            try:
                self._git_backend.checkout(repo_dir, branch_name, timeout=60)
                self.logger.info(
                    f"Successfully switched to local branch '{branch_name}' in repository '{user_alias}'"
                )
                return True
            except subprocess.CalledProcessError:
                pass

            # Strategy 2: Try to create branch from local origin branch (if it exists)
            # show_ref() runs with check=False, so the returncode test is preserved.
            result = self._git_backend.show_ref(
                repo_dir,
                "--verify",
                "--quiet",
                f"refs/remotes/origin/{branch_name}",
                timeout=30,
            )

            if result.returncode == 0:
                # Origin branch exists locally, create tracking branch
                try:
                    self._git_backend.checkout(
                        repo_dir,
                        branch_name,
                        create=True,
                        start_point=f"origin/{branch_name}",
                        timeout=60,
                    )
                    self.logger.info(
                        f"Successfully created local branch '{branch_name}' from origin in repository '{user_alias}'"
                    )
                    return True
                except subprocess.CalledProcessError:
                    pass

            # Strategy 3: Check if branch exists in any form we can switch to
            result = self._git_backend.show_ref(repo_dir, branch_name, timeout=30)

            if result.returncode == 0:
                # Branch exists somewhere, try force checkout
                try:
                    self._git_backend.checkout(
                        repo_dir, branch_name, force_new=True, timeout=60
                    )
                    self.logger.info(
                        f"Successfully force-switched to branch '{branch_name}' in repository '{user_alias}'"
                    )
                    return True
                except subprocess.CalledProcessError:
                    pass

            # All strategies failed
            self.logger.info(
                f"Branch '{branch_name}' not found locally in repository '{user_alias}'"
            )
            return False

        except subprocess.TimeoutExpired:
            self.logger.warning(
                f"Timeout switching to local branch '{branch_name}' in repository '{user_alias}'"
            )
            return False
        except Exception as e:
            self.logger.debug(
                f"Exception switching to local branch '{branch_name}': {e}"
            )
            return False

    def find_by_canonical_url(self, canonical_url: str) -> List[Dict[str, Any]]:
        """
        Find activated repositories by canonical git URL.

        Args:
            canonical_url: Canonical form of git URL (e.g., "github.com/user/repo")

        Returns:
            List of matching activated repository dictionaries
        """
        from ..services.git_url_normalizer import GitUrlNormalizer

        normalizer = GitUrlNormalizer()
        matching_repos: List[Dict[str, Any]] = []

        # Get all users who have activated repositories
        for user_dir_name in self._activated_usernames():
            # List activated repositories for this user
            user_repos = self.list_activated_repositories(user_dir_name)

            for repo_data in user_repos:
                try:
                    golden_repo_alias = repo_data.get("golden_repo_alias")
                    if not golden_repo_alias:
                        continue

                    # Get the golden repository URL from the golden repo manager
                    golden_repo = self.golden_repo_manager.get_golden_repo(
                        golden_repo_alias
                    )
                    if golden_repo is None:
                        continue

                    # local:// is an internal scheme (cidx-meta, langfuse, etc.)
                    # that has no canonical git URL. Skip before normalization to
                    # avoid a spurious WARNING (Bug #1188).
                    if golden_repo.repo_url.startswith("local://"):
                        continue

                    # Normalize the golden repository's URL
                    normalized = normalizer.normalize(golden_repo.repo_url)

                    # Check if it matches the target canonical URL
                    if normalized.canonical_form == canonical_url:
                        # Add canonical URL and branch information
                        repo_dict_any = dict(repo_data)  # Convert to Dict[str, Any]
                        repo_dict_any["canonical_url"] = canonical_url
                        repo_dict_any["git_url"] = golden_repo.repo_url

                        # Get branch information from the activated repository
                        repo_path = self.get_activated_repo_path(
                            user_dir_name, golden_repo_alias
                        )
                        repo_dict_any["branches"] = self._get_repository_branches(
                            repo_path
                        )

                        matching_repos.append(repo_dict_any)

                except Exception as e:
                    self.logger.warning(
                        f"Failed to normalize URL for activated repo {user_dir_name}/{golden_repo_alias}: {str(e)}"
                    )
                    continue

        return matching_repos

    def _get_repository_branches(self, repo_path: str) -> List[str]:
        """
        Get list of branches for a repository.

        Args:
            repo_path: Path to the repository

        Returns:
            List of branch names
        """
        try:
            if not self._working_copy_exists(repo_path):
                return ["main"]  # Default fallback

            # Get all branches (local and remote)
            # via the git seam; list_branches() yields the same
            # stripped, non-empty lines, and CalledProcessError reproduces the
            # old `returncode != 0` -> ["main"] fallback.
            try:
                branch_lines = self._git_backend.list_branches(
                    repo_path, all_refs=True, timeout=10
                )
            except subprocess.CalledProcessError:
                return ["main"]

            branches = []
            for line in branch_lines:
                if line.strip():
                    # Clean up branch name (remove prefixes and current marker)
                    branch = line.strip().replace("*", "").strip()

                    # Skip remote tracking references in favor of clean names
                    if branch.startswith("remotes/origin/"):
                        branch = branch.replace("remotes/origin/", "")

                    if (
                        branch
                        and branch not in ["HEAD", "HEAD -> origin/main"]
                        and not branch.startswith("remotes/")
                    ):
                        if branch not in branches:  # Avoid duplicates
                            branches.append(branch)

            return branches if branches else ["main"]

        except Exception as e:
            self.logger.warning(
                f"Failed to get branches for {repo_path}: {str(e)}",
                extra={"correlation_id": get_correlation_id()},
            )
            return ["main"]

    def _update_composite_config(self, composite_path: Path) -> None:
        """
        Update composite repository config with FilesystemVectorStore and VoyageAI.

        ProxyInitializer creates config.json with proxy_mode settings, but we need
        to add vector_store and embedding_provider settings for Issue #499.

        Args:
            composite_path: Path to the composite repository

        Raises:
            ActivatedRepoError: If config update fails
        """
        try:
            config_file = index_root(composite_path) / "config.json"

            if not config_file.exists():
                raise ActivatedRepoError(
                    f"Config file not found at {config_file}. ProxyInitializer should have created it."
                )

            # Read existing config
            with open(config_file, "r") as f:
                config_data = json.load(f)

            # Add FilesystemVectorStore and VoyageAI settings
            config_data["vector_store"] = {"provider": "filesystem"}
            config_data["embedding_provider"] = "voyage-ai"
            config_data["voyage_ai"] = {"model": "voyage-code-3"}

            # Write updated config
            write_json_atomic(config_file, config_data, indent=2)

            self.logger.info(
                f"Updated composite config with FilesystemVectorStore for {composite_path}"
            )

        except Exception as e:
            raise ActivatedRepoError(
                f"Failed to update composite repository config: {str(e)}"
            )
