"""The alias / write-mode marker FILES through the content seam.

The pointers themselves live in the registry (content seam step 5a). Their
file representation -- ``golden-repos/aliases/<name>.json`` and
``golden-repos/.write_mode/<name>.json`` -- is still read in three places:
the startup import, alias read-through on a registry miss before that
import has finished, and the ``metadata_read_source=files`` rollback, which
also writes them. :class:`MetadataFiles` does all of that on this pod's disk.

Under ``content_backend='delegated'`` the pod does not mount the golden-repos
volume, so that disk holds nothing: an import would "finish" having imported
nothing, a read-through would answer "no such alias", and a rollback would
write files nobody reads. :class:`SeamMetadataFiles` is the same file
representation where the content service holds it, at the same absolute paths: reads
and listings through the content backend, writes and deletes through the
content writer -- the shared-directory accessor cidx-meta already uses.

Failure rule, as for cidx-meta: a file that is absent is absent (None), and
a directory that is absent lists as empty; a backend that cannot be reached, or is not built yet, RAISES
:class:`MetadataFilesUnavailableError` (an ``OSError``, which the import
already reports and retries). An unreachable the content service is never "no
aliases".
"""

from __future__ import annotations

import os
import logging
from typing import Any, Dict, Iterator, List, NoReturn, Optional

from code_indexer.global_repos.control_plane_metadata import (
    KIND_WRITE_MODE,
    MetadataFiles,
    MetadataFilesNotReadyError,
    MetadataFilesUnavailableError,
    decode_metadata_document,
)
from code_indexer.server.services.cidx_meta_content import (
    CidxMetaConflictError,
    CidxMetaUnavailableError,
    SharedCidxMeta,
    shared_cidx_meta,
)
from code_indexer.server.storage.shared.content_backend import (
    ABSENT_FETCH_ERRORS,
    NOT_FOUND_FETCH_ERRORS,
    UNREADABLE_FETCH_ERRORS,
    is_absent_root_error,
)

from code_indexer.global_repos.write_mode_marker_cleanup import MARKERS_PER_BATCH
from code_indexer.utils.blob_hash import git_blob_hash_bytes

logger = logging.getLogger(__name__)

_SUFFIX = ".json"

__all__ = ["MetadataFilesUnavailableError", "SeamMetadataFiles"]


class SeamMetadataFiles(MetadataFiles):
    """:class:`MetadataFiles` with the content service, not this pod's disk, as the store.

    Paths are unchanged (``dir_for`` / ``path_for``); only where the bytes are
    is different. The backend and writer are resolved on every call -- the
    startup import can run before the server has built them, and must then fail
    (and be retried), never fall back to the local disk.
    """

    @staticmethod
    def _raise_unavailable(kind: str, exc: CidxMetaUnavailableError) -> NoReturn:
        if kind == KIND_WRITE_MODE:
            raise MetadataFilesUnavailableError(
                f"write-mode marker files unavailable ({type(exc).__name__})"
            ) from None
        raise MetadataFilesUnavailableError(str(exc)) from exc

    def _shared(self, kind: str) -> SharedCidxMeta:
        directory = self.dir_for(kind)
        try:
            shared = shared_cidx_meta(directory)
        except CidxMetaUnavailableError as exc:
            self._raise_unavailable(kind, exc)
        if shared is None:
            raise MetadataFilesNotReadyError(
                f"control-plane metadata files under {directory} are delegated "
                "(content_backend='delegated') but no delegated content backend "
                "is available yet; refusing to read this pod's disk"
            )
        return shared

    def _names(self, shared: SharedCidxMeta) -> List[str]:
        """The ``*.json`` names in the directory. A directory not created yet
        (``.write_mode`` exists only after the first write session) lists as
        empty, exactly as :class:`MetadataFiles` lists a missing directory --
        otherwise the startup import could never complete on a fresh pod. Any
        OTHER failure raises: an unreachable the content service is never "empty"."""
        try:
            return shared.list_names("", _SUFFIX)
        except CidxMetaUnavailableError as exc:
            if is_absent_root_error(exc):
                return []
            raise MetadataFilesUnavailableError(str(exc)) from exc

    # ── reads ───────────────────────────────────────────────────────────

    @staticmethod
    def _decode(kind: str, name: str, data: bytes) -> Optional[Dict[str, Any]]:
        document = decode_metadata_document(data)
        if document is None and kind != KIND_WRITE_MODE:
            logger.warning("Unreadable metadata file %s", name)
        return document

    def read(self, kind: str, name: str) -> Optional[Dict[str, Any]]:
        data = self.read_bytes(kind, name)
        return (
            self._decode(kind, f"{name}{_SUFFIX}", data) if data is not None else None
        )

    def read_bytes(self, kind: str, name: str) -> Optional[bytes]:
        shared = self._shared(kind)
        try:
            return shared.read_bytes(f"{name}{_SUFFIX}")
        except FileNotFoundError:
            return None
        except CidxMetaUnavailableError as exc:
            self._raise_unavailable(kind, exc)

    def list_all(
        self, kind: str, prefix: str = "", *, strict: bool = False
    ) -> Dict[str, Dict[str, Any]]:
        """List readable documents whose names start with *prefix*.
        Strict file reads raise MetadataFilesUnavailableError on uncertain results."""
        if kind == KIND_WRITE_MODE:
            return super().list_all(kind, prefix, strict=strict)
        shared = self._shared(kind)
        files = [n for n in self._names(shared) if n.startswith(prefix)]
        documents: Dict[str, Dict[str, Any]] = {}
        if not files:
            return documents
        try:
            fetched = list(shared.backend.fetch(shared.root, files))
        except Exception as exc:
            raise MetadataFilesUnavailableError(
                f"fetching metadata files under {shared.root} failed: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        # ^ why ABSENT_FETCH_ERRORS in strict mode, not NOT_FOUND_FETCH_ERRORS; a denied alias read must defer cleanup
        absent = ABSENT_FETCH_ERRORS if strict else NOT_FOUND_FETCH_ERRORS
        for item in fetched:
            if item.error is not None:
                if item.error in absent:
                    continue
                if item.error in UNREADABLE_FETCH_ERRORS and not strict:
                    logger.warning(
                        "Unreadable metadata file %s/%s: %s",
                        shared.root,
                        item.path,
                        item.error,
                    )
                    continue
                raise MetadataFilesUnavailableError(
                    f"unexpected error fetching {shared.root}/{item.path}: {item.error}"
                )
            document = self._decode(kind, item.path, item.data)
            if document is not None:
                documents[item.path[: -len(_SUFFIX)]] = document
            elif strict:
                raise MetadataFilesUnavailableError(
                    f"Unreadable metadata file {item.path}"
                )
        if strict and {item.path for item in fetched} != set(files):
            raise MetadataFilesUnavailableError("Incomplete metadata file fetch")
        return documents

    def names(self, kind: str) -> List[str]:
        if kind == KIND_WRITE_MODE:
            return super().names(kind)
        return [n[: -len(_SUFFIX)] for n in self._names(self._shared(kind))]

    # ── writes ──────────────────────────────────────────────────────────

    def write(self, kind: str, name: str, document: Dict[str, Any]) -> None:
        try:
            self._shared(kind).put(f"{name}{_SUFFIX}", self.encode(document))
        except CidxMetaUnavailableError as exc:
            self._raise_unavailable(kind, exc)

    def delete(self, kind: str, name: str) -> None:
        try:
            self._shared(kind).delete(f"{name}{_SUFFIX}")
        except CidxMetaUnavailableError as exc:
            self._raise_unavailable(kind, exc)

    def delete_if_unchanged(self, kind: str, name: str, expected: bytes) -> bool:
        try:
            return self._shared(kind).delete(
                f"{name}{_SUFFIX}", expected=git_blob_hash_bytes(expected)
            )
        except CidxMetaConflictError:
            return False
        except CidxMetaUnavailableError as exc:
            self._raise_unavailable(kind, exc)

    def scan_marker_names(self) -> Iterator[Optional[str]]:
        shared = self._shared(KIND_WRITE_MODE)
        cursor: Optional[str] = None
        while True:
            try:
                page = shared.backend.manifest(
                    shared.root, cursor=cursor, page_size=MARKERS_PER_BATCH
                )
            except Exception as exc:
                if is_absent_root_error(exc):
                    return
                raise MetadataFilesUnavailableError(
                    f"write-mode marker listing failed ({type(exc).__name__})"
                ) from None
            for entry in page.entries:
                if (
                    not entry.is_symlink
                    and "/" not in entry.path
                    and entry.path.endswith(_SUFFIX)
                ):
                    yield entry.path.removesuffix(_SUFFIX)
                else:
                    yield None
            if page.next_cursor is None:
                return
            if page.next_cursor == cursor:
                raise MetadataFilesUnavailableError(
                    "write-mode marker manifest cursor did not advance"
                )
            cursor = page.next_cursor

    def sweep_marker_claims(
        self, ttl_seconds: float, claims: Optional[Iterator[os.DirEntry[str]]] = None
    ) -> Optional[Iterator[os.DirEntry[str]]]:
        return None
