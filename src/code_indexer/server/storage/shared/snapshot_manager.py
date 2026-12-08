"""
Versioned snapshot manager for CIDX golden repositories.

Creates and deletes versioned snapshots of already-indexed base clones using
either ONTAP FlexClone (when an :class:`OntapFlexCloneClient` is supplied) or
filesystem Copy-on-Write via ``cp --reflink=auto`` (standalone / no-ONTAP mode).

Architecture
------------
- FlexClone mode: each snapshot is a zero-cost ONTAP volume clone.  The clone
  is named ``cidx_clone_{alias}_{timestamp}`` and mounted at
  ``{mount_point}/cidx_clone_{alias}_{timestamp}``.
- Filesystem CoW mode: each snapshot is a directory created by
  ``cp --reflink=auto -a {source_path} {versioned_path}``.  The path follows
  the existing convention: ``{versioned_base}/.versioned/{alias}/v_{timestamp}``.

In both modes, :meth:`create_snapshot` returns the filesystem path to the new
snapshot so that callers can swap alias JSON ``target_path`` without knowing
which storage backend was used.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Tuple

# Story #1586 AC5: custom span around golden-repo CoW snapshot creation.
# create_span() no-ops (yields a _NoOpSpan) when OTEL tracing is
# unavailable/uninitialized.
from code_indexer.global_repos.snapshot_deletion_errors import (
    SnapshotDeleteError,
    SnapshotInUseError,
    remove_tree_already_gone_ok,
)
from code_indexer.server.telemetry.spans import create_span

from code_indexer.global_repos.trigram_index_manager import (
    remove_leftover_build_files,
    trigram_index_dir,
)

from .clone_backend import DelegatedCloneBackend, _RETRYABLE_DELETE_ERRNOS
from .snapshot_paths import is_versioned_snapshot as _is_versioned_snapshot
from .snapshot_paths import resolve_versioned_snapshot_root

if TYPE_CHECKING:
    from .clone_backend import CloneBackend  # pragma: no cover
    from .ontap_flexclone_client import OntapFlexCloneClient  # pragma: no cover

#: Matches a ``v_<unix_ts>`` snapshot leaf name and captures the timestamp.
_V_TIMESTAMP_CAPTURE_RE = re.compile(r"^v_(\d+)$")

logger = logging.getLogger(__name__)


_WIDEN_FOR_DAEMON = [
    "-type",
    "d",
    "-exec",
    "chmod",
    "g+rx,o+rx",
    "{}",
    "+",
    "-o",
    "-type",
    "f",
    "-exec",
    "chmod",
    "g+r,o+r",
    "{}",
    "+",
]

_GROUP_ONLY_FOR_DAEMON = [
    "(",
    "-type",
    "d",
    "-exec",
    "chmod",
    "g+rx,o-rwx",
    "{}",
    "+",
    "-o",
    "-type",
    "f",
    "-exec",
    "chmod",
    "g+r,o-rwx",
    "{}",
    "+",
    ")",
]


# ^ security CoW daemon user is in the service user's primary group => group read suffices; doc:cow-storage-setup#service-group
# ^ security catalog=True => catalog private paths are owner + group only; test:test_catalog_memory_gains_group_read_and_no_other_bits
# ^ why chmod g+r, not X; X would set execute on files that already carry an execute bit
def _ensure_source_tree_readable_for_clone(source_path: str, *, catalog: bool) -> None:
    from .catalog_tree_permissions import (
        CatalogPermissionError,
        catalog_private_find_test,
        owned_by_service_user_test,
        printed_entries,
        report_entries_not_owned,
        report_symlinked_private_roots,
        unmanageable_directory_prune,
    )

    # ^ perf one find pass per tree, never a per-entry chmod; #1511
    command = ["find", "."]
    if catalog:
        report_symlinked_private_roots(source_path)
        # ^ invariant private-path branch is evaluated before the widening branch for every entry
        owned = [*catalog_private_find_test(), *_GROUP_ONLY_FOR_DAEMON]
        owned += ["-o", *_WIDEN_FOR_DAEMON]
        # ^ invariant catalog=True => only entries owned by the service user are named to chmod; test:test_not_owned_private_root_is_reported_and_owned_entries_closed
        command += [*unmanageable_directory_prune()]
        command += ["(", *owned_by_service_user_test(), "(", *owned, ")"]
        command += ["-o", "(", "-type", "d", "-o", "-type", "f", ")", "-print0", ")"]
    else:
        command += _WIDEN_FOR_DAEMON

    try:
        result = subprocess.run(command, cwd=source_path, capture_output=True)
    except OSError as exc:
        if catalog:
            raise CatalogPermissionError(
                f"Could not set catalog private modes under '{source_path}': {exc}"
            ) from exc
        logger.warning(
            "Failed to run the CoW-daemon clone readability preflight on '%s'; "
            "continuing: %s",
            source_path,
            exc,
        )
        return
    if catalog:
        report_entries_not_owned(source_path, printed_entries(result.stdout))
    errors = os.fsdecode(result.stderr).strip()
    if result.returncode != 0:
        # ^ invariant catalog=True and modes not established => no copy is made
        if catalog:
            raise CatalogPermissionError(
                f"Could not set catalog private modes under '{source_path}' "
                f"(exit {result.returncode}): {errors}"
            )
        # ^ why log, not raise; the daemon copy fails loudly on any entry it still cannot read
        logger.warning(
            "CoW-daemon clone readability preflight on '%s' reported errors "
            "(exit %d); continuing: %s",
            source_path,
            result.returncode,
            errors,
        )


#: Default timeout in seconds for the filesystem CoW ``cp`` command.
_DEFAULT_COW_TIMEOUT = 600

#: Story #1457 AC9: bounded retry count for collision-checked version-id
#: generation. Two version-creations for the same namespace within the same
#: wall-clock second would otherwise collide on ``v_{timestamp}``; this bound
#: gives a provable termination guarantee for the collision-retry loop.
_MAX_VERSION_ID_COLLISION_RETRIES = 100


class VersionedSnapshotManager:
    """Manages versioned snapshots using FlexClone, filesystem CoW, or a CloneBackend.

    Parameters
    ----------
    flexclone_client:
        Optional :class:`OntapFlexCloneClient` instance.  When supplied (and
        ``clone_backend`` is ``None``), snapshot creation and deletion use
        ONTAP FlexClone volumes.  When ``None``, falls back to
        ``cp --reflink=auto`` (standalone mode).
    mount_point:
        Filesystem path where ONTAP FlexClone volumes are mounted, e.g.
        ``"/mnt/fsx"``.  Only used in FlexClone mode.
    versioned_base:
        Base directory under which filesystem CoW snapshots are stored in the
        ``.versioned/{alias}/v_{timestamp}`` hierarchy.  Only used in CoW mode.
        Defaults to an empty string — callers must supply a value when operating
        in CoW mode.
    cow_timeout:
        Maximum seconds allowed for the ``cp --reflink=auto`` command before a
        :exc:`subprocess.TimeoutExpired` is raised.  Defaults to 600 (10 min).
    clone_backend:
        Optional :class:`CloneBackend` instance (Story #510 AC7).  When
        supplied, ``create_snapshot`` and ``delete_snapshot`` delegate entirely
        to this backend, bypassing both ``flexclone_client`` and the local CoW
        path.  When ``None``, the existing FlexClone / CoW selection logic is
        used unchanged.
    """

    def __init__(
        self,
        flexclone_client: Optional["OntapFlexCloneClient"] = None,
        mount_point: str = "/mnt/fsx",
        versioned_base: str = "",
        cow_timeout: int = _DEFAULT_COW_TIMEOUT,
        clone_backend: Optional["CloneBackend"] = None,
    ) -> None:
        self._flexclone = flexclone_client
        self._mount_point = mount_point.rstrip("/")
        self._versioned_base = versioned_base
        self._cow_timeout = cow_timeout
        self._clone_backend = clone_backend
        # Story #1457 HIGH #8 (2026-07-23 code review): serializes the
        # collision-check-then-create sequence within this process --
        # closes the intra-process TOCTOU window a genuinely concurrent
        # (not just sequential) same-second creation would otherwise hit.
        self._snapshot_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Mode helpers
    # ------------------------------------------------------------------

    @property
    def uses_flexclone(self) -> bool:
        """``True`` when FlexClone is the active storage backend."""
        return self._flexclone is not None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create_snapshot(self, alias: str, source_path: str) -> str:
        """Create a versioned snapshot of *source_path* for *alias*.

        Parameters
        ----------
        alias:
            Repository alias name, e.g. ``"my-repo"``.
        source_path:
            Filesystem path to the already-indexed base clone directory.
            Only used in CoW (filesystem) mode; ignored in FlexClone mode
            because ONTAP clones the parent volume directly.

        Returns
        -------
        str
            Absolute filesystem path to the new snapshot directory/mount.

        Raises
        ------
        subprocess.CalledProcessError
            CoW mode only: ``cp`` exited with a non-zero status.
        subprocess.TimeoutExpired
            CoW mode only: ``cp`` did not complete within :attr:`cow_timeout`.
        RuntimeError
            FlexClone mode only: clone creation did not return a usable path.
        """
        timestamp = int(time.time())

        # Story #1586 AC5 (Finding 1): the span wraps this public dispatch
        # point -- create_snapshot() itself -- rather than any single
        # branch below, so it covers all three real branches (clone_backend,
        # FlexClone, and the CoW fallback) with one instrumentation point.
        # This matters because every real deployment constructs this
        # manager WITH a clone_backend, so create_snapshot() always
        # dispatches through _create_clone_backend_snapshot; a span wired
        # only around _create_cow_snapshot (a fallback branch production
        # never reaches) would be structurally dead in production.
        with create_span(
            "cidx.snapshot_manager.create_cow_snapshot",
            attributes={"alias": alias},
        ):
            self._remove_source_trigram_build_leftovers(source_path)
            self._restrict_catalog_source(alias, source_path)
            if self._clone_backend is not None:
                return self._create_clone_backend_snapshot(
                    alias, source_path, timestamp
                )

            if self._flexclone is not None:
                return self._create_flexclone_snapshot(alias, timestamp)
            return self._create_cow_snapshot(alias, source_path, timestamp)

    def _restrict_catalog_source(self, alias: str, source_path: str) -> None:
        from code_indexer.server.services.constants import is_internal_meta_repo

        if not is_internal_meta_repo(alias):
            return
        # ^ coupled with _ensure_source_tree_readable_for_clone; the CoW-daemon preflight applies the catalog rule
        if type(self._clone_backend).__name__ == "CowDaemonBackend":
            return
        if (
            resolve_versioned_snapshot_root(
                source_path, mount_point=self._backend_mount_point()
            )
            is not None
        ):
            return
        from .catalog_tree_permissions import close_catalog_private_tree

        close_catalog_private_tree(source_path)

    def _remove_source_trigram_build_leftovers(self, source_path: str) -> None:
        """Keep leftover trigram build temps out of the snapshot being created.

        Every backend copies the whole source tree (``cp --reflink=auto -a``
        locally or in the CoW daemon, a volume clone on ONTAP) with no exclude
        support, so the only backend-agnostic way to keep a killed build's
        ``trigrams.*.db.building`` out of ``.versioned/`` is to remove it from
        the base clone before the copy. Only STALE temps are removed (see
        ``remove_leftover_build_files``), so this is safe whether or not the
        caller holds the per-repo write lock: a temp still being written by a
        live build (a refresh, or a lazy build on any node) is left alone.

        A source that is, or lies inside, a versioned snapshot is never
        touched: snapshot contents change only via whole-snapshot deletion.
        A failed removal is logged and the snapshot proceeds -- the leftover
        is garbage, and blocking every publish of this repo over it would be
        worse than copying it as before.
        """
        if (
            resolve_versioned_snapshot_root(
                source_path, mount_point=self._backend_mount_point()
            )
            is not None
        ):
            return
        index_dir = trigram_index_dir(Path(source_path))
        try:
            remove_leftover_build_files(index_dir)
        except OSError as exc:
            logger.warning(
                "Could not remove leftover trigram build files from %s before "
                "snapshotting; they will be copied into the snapshot: %s",
                index_dir,
                exc,
            )

    def _create_clone_backend_snapshot(
        self, alias: str, source_path: str, timestamp: int
    ) -> str:
        """Dispatch to ``self._clone_backend.create_clone`` -- collision-
        checked when the backend is path-based (Story #1457 HIGH #8,
        2026-07-23 code review).

        Prior to this fix, this was the PRODUCTION dispatch path (every
        real deployment constructs VersionedSnapshotManager WITH a
        clone_backend) and had ZERO collision protection at all -- the
        story's own AC9 retry loop only ever protected
        ``_create_cow_snapshot``, a fallback path production never
        reaches. For a path-based backend (``LocalCloneBackend``, which
        uses the SAME ``{versioned_base}/.versioned/{alias}/v_{ts}``
        convention as the CoW fallback -- detected via the
        ``_versioned_base`` attribute, mirroring the existing
        ``_backend_mount_point()`` pattern of reaching into backend
        internals), pre-check the destination and retry with an
        incremented timestamp on collision, exactly like
        ``_create_cow_snapshot`` already does.

        Non-path-based backends (ONTAP, cow-daemon -- remote-resource-
        named, no local filesystem path to pre-check) are dispatched
        unchanged; their own collision handling is Epic #1454 scope, not
        this fix (no live ONTAP/daemon infrastructure available to safely
        verify a fix against here).
        """
        assert self._clone_backend is not None  # caller-guaranteed (create_snapshot)

        # Issue #1511: the CoW daemon runs as a different OS user (on a
        # different host) than the process that wrote the golden-repo's
        # index files, which commonly end up at restrictive mode 600 from
        # that writer's ambient umask -- causing `cp --reflink=auto -a` to
        # fail with "Permission denied" for every clone attempt. Defensively
        # widen the source tree's readability before handing it to the
        # daemon. Gated by class name, mirroring the existing
        # backend-name-based dispatch in list_snapshots(); LocalCloneBackend
        # (same OS user) and OntapCloneBackend (different mechanism
        # entirely) are intentionally left untouched.
        if type(self._clone_backend).__name__ == "CowDaemonBackend":
            from code_indexer.server.services.constants import is_internal_meta_repo

            _ensure_source_tree_readable_for_clone(
                source_path, catalog=is_internal_meta_repo(alias)
            )

        backend_versioned_base = (
            self._versioned_base
            if isinstance(self._clone_backend, DelegatedCloneBackend)
            else getattr(self._clone_backend, "_versioned_base", None)
        )
        if backend_versioned_base is None:
            return self._clone_backend.create_clone(
                source_path, alias, f"v_{timestamp}"
            )

        # Story #1457 HIGH #8: the lock closes the intra-process TOCTOU
        # window between the existence check and the actual create --
        # a genuinely CONCURRENT (not just sequential) same-second
        # creation would otherwise still collide even with the retry
        # loop below (two threads could both observe "not yet taken"
        # before either finishes creating). A coarse lock serializing
        # snapshot creation within this process is the accepted
        # correctness-over-throughput tradeoff this codebase already
        # uses elsewhere for infrequent, correctness-critical operations.
        with self._snapshot_lock:
            namespace_dir = Path(backend_versioned_base) / ".versioned" / alias
            candidate_timestamp = timestamp
            candidate_path = namespace_dir / f"v_{candidate_timestamp}"
            for _attempt in range(_MAX_VERSION_ID_COLLISION_RETRIES):
                if not candidate_path.exists():
                    break
                logger.warning(
                    "Clone backend snapshot collision for alias '%s' at "
                    "'%s'; retrying with incremented version id",
                    alias,
                    candidate_path,
                )
                candidate_timestamp += 1
                candidate_path = namespace_dir / f"v_{candidate_timestamp}"
            else:
                raise RuntimeError(
                    f"Failed to generate a collision-free version id for "
                    f"alias '{alias}' after "
                    f"{_MAX_VERSION_ID_COLLISION_RETRIES} attempts "
                    f"starting at v_{timestamp}"
                )

            return self._clone_backend.create_clone(
                source_path, alias, f"v_{candidate_timestamp}"
            )

    def delete_snapshot(self, alias: str, version_path: str) -> bool:
        """Delete a versioned snapshot.

        Parameters
        ----------
        alias:
            Repository alias name.  Used in FlexClone mode to derive the clone
            name from *version_path*.
        version_path:
            Filesystem path to the snapshot that should be deleted.  In CoW
            mode this is a directory that is removed with ``shutil.rmtree``.
            In FlexClone mode the clone name is derived from the path's
            basename (which equals the clone volume name).

        Returns
        -------
        bool
            ``True`` on success.  In FlexClone mode, ``True`` is also returned
            when the volume is already gone (idempotent).

        Raises
        ------
        RuntimeError
            If deletion fails unexpectedly.
        """
        if self._clone_backend is not None:
            return self._clone_backend.delete_clone(version_path)

        if self._flexclone is not None:
            return self._delete_flexclone_snapshot(version_path)
        return self._delete_cow_snapshot(version_path)

    def get_snapshot_path(self, alias: str, timestamp: str) -> str:
        """Compute the expected filesystem path for a snapshot.

        Parameters
        ----------
        alias:
            Repository alias name.
        timestamp:
            Integer timestamp string used to identify the snapshot version,
            e.g. ``"1700000000"``.

        Returns
        -------
        str
            Expected absolute filesystem path for the snapshot.
        """
        if self._flexclone is not None:
            clone_name = f"cidx_clone_{alias}_{timestamp}"
            return f"{self._mount_point}/{clone_name}"
        # CoW / filesystem mode
        return str(Path(self._versioned_base) / ".versioned" / alias / f"v_{timestamp}")

    # ------------------------------------------------------------------
    # Bug #1084 Phase A: canonical predicate facade + discovery API
    # ------------------------------------------------------------------

    def _backend_mount_point(self) -> Optional[str]:
        """Return the active backend's mount point, if it has one.

        Used so :meth:`is_versioned_snapshot` can recognize the legacy
        cow-daemon / flat-ONTAP transition shapes (which require the mount
        point). LocalCloneBackend and CoW-filesystem mode have no mount point —
        only the canonical ``.versioned`` shape applies there.
        """
        backend = self._clone_backend
        if isinstance(backend, DelegatedCloneBackend):
            return None
        if backend is not None:
            mount = getattr(backend, "_mount_point", None)
            if mount:
                return str(mount)
        if self._flexclone is not None:
            return self._mount_point
        return None

    def is_versioned_snapshot(self, path: str) -> bool:
        """Return ``True`` when *path* is a versioned snapshot (Bug #1084).

        Delegates to the single canonical predicate in :mod:`snapshot_paths`,
        supplying the backend mount point so legacy-shape snapshots are still
        recognized during the transition window.
        """
        return _is_versioned_snapshot(path, mount_point=self._backend_mount_point())

    def list_snapshots(self, alias: str) -> List[Tuple[str, int]]:
        """Return ``[(snapshot_path, unix_ts), ...]`` for *alias*, sorted ascending.

        *alias* may be the global alias (``"repo-global"``) or the bare repo
        name; the ``-global`` suffix is stripped to obtain the namespace.

        Backend behaviour:
        - **cow-daemon:** ``list_clones(sanitized_ns)`` then map each ``v_*``
          clone to its CANONICAL ``{mount}/.versioned/{ns}/v_<ts>`` path — the
          same shape ``create_clone`` writes and alias ``target_path`` /
          ``previous_path`` carry. Pre-migration LEGACY snapshots
          (``{mount}/{ns}/v_<ts>``) are intentionally NOT listed; see
          :meth:`_list_cow_daemon_snapshots` for the transition rationale.
        - **local or delegated CloneBackend / CoW-filesystem mode:** glob
          ``{versioned_base}/.versioned/{ns}/v_*``.
        - **ONTAP / FlexClone:** returns ``[]`` — ``list_clones`` ignores the
          namespace, so per-alias retention is impossible (spec section 6);
          per-swap deletion is unaffected.
        """
        namespace = alias.removesuffix("-global")
        backend = self._clone_backend

        if backend is not None:
            backend_cls = type(backend).__name__
            if backend_cls == "CowDaemonBackend":
                return self._list_cow_daemon_snapshots(backend, namespace)
            if backend_cls == "LocalCloneBackend" or isinstance(
                backend, DelegatedCloneBackend
            ):
                return self._list_local_snapshots(namespace)
            # OntapCloneBackend (and any future namespace-blind backend): disabled.
            return []

        # No CloneBackend wired.
        if self._flexclone is not None:
            # FlexClone mode: list_clones ignores namespace — retention disabled.
            return []
        # CoW filesystem mode: glob versioned_base.
        return self._list_local_snapshots(namespace)

    def latest_snapshot(self, alias: str) -> Optional[str]:
        """Return the path of the newest snapshot for *alias*, or ``None``."""
        snaps = self.list_snapshots(alias)
        if not snaps:
            return None
        return snaps[-1][0]

    def _list_local_snapshots(self, namespace: str) -> List[Tuple[str, int]]:
        """Glob ``{versioned_base}/.versioned/{namespace}/v_*`` for snapshots."""
        if not self._versioned_base:
            return []
        ns_dir = Path(self._versioned_base) / ".versioned" / namespace
        if not ns_dir.exists():
            return []
        result: List[Tuple[str, int]] = []
        for entry in ns_dir.iterdir():
            if not entry.is_dir():
                continue
            match = _V_TIMESTAMP_CAPTURE_RE.match(entry.name)
            if match:
                result.append((str(entry), int(match.group(1))))
        result.sort(key=lambda item: item[1])
        return result

    def _list_cow_daemon_snapshots(
        self, backend: "CloneBackend", namespace: str
    ) -> List[Tuple[str, int]]:
        """List cow-daemon snapshots, mapping daemon clones to CANONICAL CIDX paths.

        The daemon namespace is the dots->underscores sanitized form of the repo
        namespace; a single ``list_clones`` call covers every ``v_*`` clone the
        daemon knows about under that namespace.

        Path shape (Bug #1084 review fix)
        ---------------------------------
        Each clone maps to the CANONICAL snapshot path
        ``{mount}/.versioned/{ns}/v_<ts>`` — the SAME shape that
        :meth:`CowDaemonBackend.create_clone` writes and that alias
        ``target_path`` / ``previous_path`` carry. Emitting the canonical shape is
        what makes the two path-consuming discovery clients correct on cow-daemon:

        * Retention (``RefreshScheduler._enforce_retention``) force-protects the
          current ``target_path`` and the rollback ``previous_path`` by STRING
          equality against this list. Canonical-vs-canonical now matches, so the
          ``previous`` snapshot is never scheduled for deletion (AC10).
        * Defect-E restore (``RefreshScheduler._restore_master_from_versioned``)
          uses :meth:`latest_snapshot` as the reverse-clone ``cp`` source; the
          canonical path actually exists on disk under the NFS mount.

        :meth:`CowDaemonBackend.delete_clone` already strips the leading
        ``.versioned`` segment before deriving ``(namespace, name)``, so scheduled
        deletions of these canonical paths still resolve to the correct daemon
        clone identity.

        Transition (pre-migration legacy snapshots are intentionally NOT listed)
        -----------------------------------------------------------------------
        Snapshots created before this convention live at the LEGACY shape
        ``{mount}/{ns}/v_<ts>`` (no ``.versioned`` segment). They are deliberately
        excluded from discovery here: dual-listing both shapes would double-count
        and make ``(ns, name)`` ambiguous. The legacy backlog is reclaimed by two
        other mechanisms, not by this discovery API:

        * the swap-gate predicate's legacy clause cleans the superseded legacy
          ``current`` on the first post-deploy refresh, and
        * the one-time AC12 post-deploy purge clears the historical legacy backlog.

        Retention therefore governs the CANONICAL era only — exactly the snapshots
        this method now returns.
        """
        sanitize = getattr(backend, "_sanitize_identifier", None)
        sanitized_ns = sanitize(namespace) if callable(sanitize) else namespace
        mount = str(getattr(backend, "_mount_point", "")).rstrip("/")

        try:
            clones = backend.list_clones(sanitized_ns)
        except Exception as exc:  # pragma: no cover - network/daemon failure path
            logger.warning(
                "list_snapshots: cow-daemon list_clones failed for ns '%s': %s",
                sanitized_ns,
                exc,
            )
            return []

        result: List[Tuple[str, int]] = []
        for clone in clones:
            name = clone.get("name", "")
            match = _V_TIMESTAMP_CAPTURE_RE.match(name)
            if not match:
                continue
            clone_ns = clone.get("namespace", sanitized_ns)
            # CANONICAL shape — identical to what CowDaemonBackend.create_clone
            # writes and to the alias target_path/previous_path strings.
            snapshot_path = f"{mount}/.versioned/{clone_ns}/{name}"
            result.append((snapshot_path, int(match.group(1))))
        result.sort(key=lambda item: item[1])
        return result

    # ------------------------------------------------------------------
    # FlexClone implementation
    # ------------------------------------------------------------------

    def _create_flexclone_snapshot(self, alias: str, timestamp: int) -> str:
        """Create a FlexClone volume and return its mount path."""
        assert self._flexclone is not None  # guarded by caller

        clone_name = f"cidx_clone_{alias}_{timestamp}"
        junction_path = f"/{clone_name}"

        logger.info(
            "Creating FlexClone snapshot for alias '%s' as '%s'",
            alias,
            clone_name,
        )

        self._flexclone.create_clone(clone_name, junction_path=junction_path)

        mount_path = f"{self._mount_point}/{clone_name}"
        logger.info("FlexClone snapshot ready at '%s'", mount_path)
        return mount_path

    def _delete_flexclone_snapshot(self, version_path: str) -> bool:
        """Delete a FlexClone volume identified by the basename of *version_path*."""
        assert self._flexclone is not None  # guarded by caller

        # The clone name is the final path component, e.g. "cidx_clone_myrepo_1700000000"
        clone_name = Path(version_path).name
        logger.info(
            "Deleting FlexClone snapshot '%s' (path='%s')",
            clone_name,
            version_path,
        )
        return self._flexclone.delete_clone(clone_name)

    # ------------------------------------------------------------------
    # Filesystem CoW implementation
    # ------------------------------------------------------------------

    def _create_cow_snapshot(self, alias: str, source_path: str, timestamp: int) -> str:
        """Create a CoW directory snapshot using ``cp --reflink=auto``.

        Story #1457 AC9: version-id generation is collision-checked. Two
        version-creations for the SAME namespace within the SAME wall-clock
        second would otherwise collide on the identical ``v_{timestamp}``
        destination -- and ``cp --reflink=auto -a source <existing-dir>``
        copies INSIDE the existing directory (nesting) rather than erroring,
        producing a structurally corrupt snapshot. On collision, retry with
        an incremented timestamp within a bounded iteration count.
        """
        namespace_dir = Path(self._versioned_base) / ".versioned" / alias
        namespace_dir.mkdir(parents=True, exist_ok=True)

        candidate_timestamp = timestamp
        versioned_path = namespace_dir / f"v_{candidate_timestamp}"
        for _attempt in range(_MAX_VERSION_ID_COLLISION_RETRIES):
            if not versioned_path.exists():
                break
            logger.warning(
                "CoW snapshot collision for alias '%s' at '%s'; retrying "
                "with incremented version id",
                alias,
                versioned_path,
            )
            candidate_timestamp += 1
            versioned_path = namespace_dir / f"v_{candidate_timestamp}"
        else:
            raise RuntimeError(
                f"Failed to generate a collision-free version id for alias "
                f"'{alias}' after {_MAX_VERSION_ID_COLLISION_RETRIES} attempts "
                f"starting at v_{timestamp}"
            )

        logger.info(
            "Creating CoW snapshot for alias '%s' at '%s' from '%s'",
            alias,
            versioned_path,
            source_path,
        )

        from code_indexer.server.storage.shared.clone_backend import (
            reflink_copy_into_new_directory,
        )

        reflink_copy_into_new_directory(
            source_path, versioned_path, self._cow_timeout, "VersionedSnapshotManager"
        )

        logger.info("CoW snapshot created at '%s'", versioned_path)
        return str(versioned_path)

    def _delete_cow_snapshot(self, version_path: str) -> bool:
        """Remove a CoW snapshot directory tree.

        Bug #1844: an OSError here is classified exactly as the two
        CloneBackend implementations classify theirs, so all three deletion
        branches hand ``CleanupManager`` the same vocabulary. Leaving this
        one raising a bare OSError would make "still in use" retryable on
        the backend paths and a hard failure on the fallback path.
        """
        import errno  # noqa: PLC0415

        path = Path(version_path)
        if not path.exists():
            logger.info(
                "CoW snapshot '%s' does not exist — treating as already deleted",
                version_path,
            )
            return True

        logger.info("Deleting CoW snapshot at '%s'", version_path)
        try:
            # Already gone (another pod's cleanup won the race) is deleted.
            remove_tree_already_gone_ok(path)
        except OSError as exc:
            errno_name = (
                errno.errorcode.get(exc.errno, str(exc.errno))
                if exc.errno is not None
                else type(exc).__name__
            )
            message = f"Failed to delete CoW snapshot '{version_path}': {exc}"
            if exc.errno in _RETRYABLE_DELETE_ERRNOS:
                raise SnapshotInUseError(
                    message, errno_name=errno_name, detail=str(exc)
                ) from exc
            raise SnapshotDeleteError(
                message, errno_name=errno_name, detail=str(exc)
            ) from exc
        logger.info("CoW snapshot deleted: '%s'", version_path)
        return True


def is_versioned_snapshot_in_running_server(path: str) -> bool:
    """Return ``True`` when *path* is a versioned snapshot in this process.

    Inside a running server, delegates to the snapshot manager wired on
    ``app.state.snapshot_manager`` (:meth:`VersionedSnapshotManager.
    is_versioned_snapshot`), which supplies the clone backend's mount point
    so the flat ONTAP ``{mount}/v_<ts>`` and legacy cow-daemon
    ``{mount}/{ns}/v_<ts>`` shapes are recognised along with the canonical
    ``.versioned/{ns}/v_<ts>`` one. Where no snapshot manager is wired (a
    CLI process, or a server whose manager failed to build) only the
    canonical shape is recognised -- the same rule
    ``GoldenRepoManager._is_versioned_snapshot`` applies.

    The running app is probed without ever constructing it.
    """
    from code_indexer.server.utils.registry_factory import (
        _running_server_app_state,
    )

    app_state = _running_server_app_state()
    manager = getattr(app_state, "snapshot_manager", None)
    if manager is not None:
        return bool(manager.is_versioned_snapshot(path))
    return _is_versioned_snapshot(path)
