"""Persist and use the lock token for MCP catalog write mode."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from code_indexer.global_repos.control_plane_metadata import MetadataSnapshot
from code_indexer.global_repos.write_mode_marker_cleanup import (
    WRITE_MODE_OWNER as WRITE_MODE_OWNER,
    marker_owner_token,
)
from code_indexer.global_repos.write_mode_markers import WriteModeMarkers

logger = logging.getLogger(__name__)


def write_marker(
    golden_repos_dir: Path, alias: str, source_path: str, owner_token: str
) -> None:
    WriteModeMarkers(golden_repos_dir).enter_by_alias(alias, source_path, owner_token)


def renew_write_mode_lease(
    refresh_scheduler: Any, golden_repos_dir: Path, alias: str
) -> bool:
    """Extend the write-mode lock's lease by the token the enter recorded.
    True only when ownership is confirmed; refused, lapsed or taken over is
    False (an abandoned session still lapses); a store error raises
    WriteModeLockUnavailableError (retry, nothing written)."""
    from code_indexer.server.services.alias_lock_store.base import (
        AliasLockOwnershipLostError,
    )
    from code_indexer.server.services.file_crud_service import (
        WriteModeLockUnavailableError,
    )

    try:
        token = marker_owner_token(
            WriteModeMarkers(golden_repos_dir).get_by_alias(alias)
        )
        if token is None:
            logger.warning(
                "Write-mode lease for %s not renewed: marker carries no lock token",
                alias,
            )
            return False
        return bool(
            refresh_scheduler.write_lock_manager.renew(
                alias, owner_name=WRITE_MODE_OWNER, owner_token=token
            )
        )
    except AliasLockOwnershipLostError:
        logger.warning("Write-mode lease for %s not renewed: ownership lost", alias)
        return False
    except Exception as exc:
        logger.warning(
            "Write-mode lease for %s not renewed: store error (%s)",
            alias,
            type(exc).__name__,
        )
        raise WriteModeLockUnavailableError(
            "The write-mode lock store is unavailable; retry. Nothing was written."
        ) from None


def renew_app_write_mode_lease(golden_repos_dir: Path, alias: str) -> bool:
    """FileCRUDService's write-mode renewer: the running app's refresh
    scheduler renews by the marker's token; no scheduler confirms nothing."""
    from ._utils import _get_app_refresh_scheduler

    scheduler = _get_app_refresh_scheduler()
    if scheduler is None:
        logger.warning("Write-mode lease for %s not renewed: no scheduler", alias)
        return False
    return renew_write_mode_lease(scheduler, golden_repos_dir, alias)


def finish_write_mode(
    refresh_scheduler: Any,
    repo_alias: str,
    golden_repos_dir: Path,
    alias: str,
    stop_watch: Callable[[str], None],
    *,
    snapshot: Optional[MetadataSnapshot] = None,
) -> Dict[str, Any]:
    """End write mode: release the lock with the marker's token, then remove
    the marker, stop its auto-watch and refresh. The marker is removed only
    after a confirmed release (a marker without a usable token is dropped),
    and only while it is still the marker this exit read (a newer session's
    marker is kept); a release that fails or is refused, or a failed
    refresh, is an error -- never reported as a completed refresh."""
    markers = WriteModeMarkers(golden_repos_dir)
    if snapshot is None:
        snapshot = markers.snapshot(alias)
    if snapshot is None:
        logger.warning("exit_write_mode: no marker for %r", repo_alias)
        return {
            "success": True,
            "warning": f"Write mode was not active for '{repo_alias}'",
            "message": "not in write mode — nothing to exit",
        }
    document = snapshot.document
    token = marker_owner_token(document)
    if token is None:
        markers.remove_if_unchanged(alias, snapshot)
        reason = (
            "unreadable write-mode marker"
            if document is None
            else "write-mode marker carries no lock token"
        )
        logger.warning("exit_write_mode for %s: %s", repo_alias, reason)
        return {"success": False, "error": f"{reason}; write lock not released"}
    try:
        released = refresh_scheduler.release_write_lock(
            alias, owner_name=WRITE_MODE_OWNER, owner_token=token
        )
    except Exception as exc:
        logger.warning(
            "exit_write_mode for %s: release failed (%s)",
            repo_alias,
            type(exc).__name__,
        )
        return {
            "success": False,
            "error": (
                f"releasing the write lock failed ({type(exc).__name__}); "
                f"write mode is still active, call exit_write_mode again"
            ),
        }
    if not released:
        return {
            "success": False,
            "error": (
                f"write lock for '{alias}' is no longer held by this write mode "
                f"(its lease lapsed and another writer holds it); refresh not run"
            ),
        }
    if markers.remove_if_unchanged(alias, snapshot):
        source_path = document.get("source_path") if document else None
        if isinstance(source_path, str) and source_path:
            stop_watch(source_path)
    result = refresh_scheduler._execute_refresh(repo_alias) or {}
    if not result.get("success"):
        return {
            "success": False,
            "error": result.get("error") or result.get("message") or "refresh failed",
        }
    return {
        "success": True,
        "message": f"Refresh complete, write mode exited for '{repo_alias}'",
    }
