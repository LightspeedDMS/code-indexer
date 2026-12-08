"""Write-mode markers (Story #231), stored as control-plane metadata.

A marker says "a write session is open on this write-exception repo; reads of
``<alias>-global`` go to the live source, and CRUD is allowed". Markers use
the registry by default or ``golden-repos/.write_mode/<alias>.json`` in files
mode. Both use :func:`metadata_for`.

Every reader and writer -- the MCP enter/exit handlers, FileCRUDService's gate,
AliasManager's read redirection and RefreshScheduler's stale-marker cleanup --
goes through :class:`WriteModeMarkers`.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

from code_indexer.global_repos.control_plane_metadata import (
    KIND_WRITE_MODE,
    ControlPlaneMetadata,
    MetadataSnapshot,
    PathLike,
    metadata_for,
)

logger = logging.getLogger(__name__)

_GLOBAL_SUFFIX = "-global"


def marker_alias(repo_alias: str) -> str:
    """The key a marker is stored under: the alias without ``-global``."""
    return repo_alias.removesuffix(_GLOBAL_SUFFIX)


class WriteModeMarkers:
    """Kind-specific view of control-plane metadata for write-mode markers."""

    def __init__(
        self,
        golden_repos_dir: PathLike,
        *,
        metadata: Optional[ControlPlaneMetadata] = None,
    ) -> None:
        self._metadata = (
            metadata if metadata is not None else metadata_for(golden_repos_dir)
        )

    @property
    def is_shared_across_nodes(self) -> bool:
        """True when markers live in a registry every cluster node reads."""
        return self._metadata.cluster and not self._metadata.reads_files()

    def get(self, repo_alias: str) -> Optional[Dict[str, Any]]:
        return self.get_by_alias(marker_alias(repo_alias))

    def get_by_alias(self, alias: str) -> Optional[Dict[str, Any]]:
        try:
            return self._metadata.get(KIND_WRITE_MODE, alias)
        except Exception as exc:
            raise WriteModeMarkerStoreError(
                f"could not read the write-mode marker ({type(exc).__name__})"
            ) from None

    def exists(self, repo_alias: str) -> bool:
        return self.get(repo_alias) is not None

    def source_path(self, repo_alias: str) -> Optional[str]:
        """The live source path an active session redirects reads to."""
        marker = self.get(repo_alias)
        if marker is None:
            return None
        source = marker.get("source_path")
        return source if isinstance(source, str) and source else None

    def enter(self, repo_alias: str, source_path: str, owner_token: str) -> None:
        alias = marker_alias(repo_alias)
        self.enter_by_alias(alias, source_path, owner_token)

    def enter_by_alias(self, alias: str, source_path: str, owner_token: str) -> None:
        self._metadata.put(
            KIND_WRITE_MODE,
            alias,
            {
                "alias": alias,
                "source_path": source_path,
                "owner_token": owner_token,
                "entered_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    def snapshot(self, alias: str) -> Optional[MetadataSnapshot]:
        try:
            return self._metadata.marker_snapshot(alias)
        except Exception as exc:
            raise WriteModeMarkerStoreError(
                f"could not read the write-mode marker ({type(exc).__name__})"
            ) from None

    def remove_if_unchanged(self, alias: str, snapshot: MetadataSnapshot) -> bool:
        try:
            return self._metadata.delete_marker_if_unchanged(alias, snapshot)
        except Exception as exc:
            raise WriteModeMarkerStoreError(
                f"could not remove the write-mode marker ({type(exc).__name__})"
            ) from None

    @property
    def uses_files(self) -> bool:
        return self._metadata.reads_files()

    def scan_names(self) -> Iterator[Optional[str]]:
        return self._metadata.scan_marker_names()

    def sweep_file_claims(
        self, ttl_seconds: float, claims: Optional[Iterator[os.DirEntry[str]]]
    ) -> Optional[Iterator[os.DirEntry[str]]]:
        if not self.uses_files:
            return None
        try:
            return self._metadata.files.sweep_marker_claims(ttl_seconds, claims)
        except Exception as exc:
            raise WriteModeMarkerStoreError(
                f"could not sweep write-mode marker claims ({type(exc).__name__})"
            ) from None

    def list_all(self) -> Dict[str, Dict[str, Any]]:
        return self._metadata.list_all(KIND_WRITE_MODE)

    def names(self) -> List[str]:
        """Every marker key, including unreadable marker files."""
        return self._metadata.names(KIND_WRITE_MODE)


class WriteModeMarkerStoreError(RuntimeError):
    """A marker-storage diagnostic safe for responses and tracebacks."""


def log_startup_marker_cleanup_failure(exc: BaseException) -> None:
    """The startup marker cleanup failed; startup continues. Only the
    sanitized store error carries a traceback (it holds no marker data)."""
    logger.error(
        "startup cleanup_stale_write_mode_markers failed (%s); continuing",
        type(exc).__name__,
        exc_info=isinstance(exc, WriteModeMarkerStoreError),
    )
