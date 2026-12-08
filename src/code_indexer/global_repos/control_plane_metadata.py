"""Control-plane metadata: golden-repo alias pointers and write-mode markers.

Content seam step 5a (docs/architecture/seams.md). Aliases
(``golden-repos/aliases/<name>.json``) and write-mode markers
(``golden-repos/.write_mode/<name>.json``) are cidx's own control-plane state.
They used to be files on the repository volume that phase 6 unmounts; they now
live in the server's registry (SQLite solo, PostgreSQL cluster).

Every reader and writer goes through ONE component, :class:`ControlPlaneMetadata`,
reached via :func:`metadata_for` -- ``AliasManager`` and ``WriteModeMarkers``
are thin, kind-specific views over it. That component decides where a read
comes from and where a write goes:

* No registry installed (the CLI, unit tests, a process that never ran
  ``service_init``): the files, exactly as before.
* ``metadata_read_source=registry`` (default): both kinds read and write the
  registry. Alias changes also enqueue file replay when dual-write is enabled.
* ``metadata_read_source=files`` (rollback): both kinds read files. Alias
  changes write the file first and then the registry. Write-mode markers
  write only the file.

Startup imports aliases using timestamps and tombstones. Registry misses can
read through to alias files until that import succeeds. The lifespan handles
legacy write-mode files separately: in registry mode it compare-deletes each
one whose owner token does not hold the alias lease and never imports any.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import tempfile
import threading
import time
import weakref
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
    Union,
)

from code_indexer.server.storage.protocols.control_plane_metadata_backend import (
    KIND_ALIAS,
    KIND_WRITE_MODE,
    ControlPlaneMetadataBackend,
    format_updated_at,
)
from code_indexer.utils.file_locking import nfs_safe_fsync

from .write_mode_marker_cleanup import (
    MARKERS_PER_BATCH,
    marker_owner_token,
    remove_marker_if_unchanged,
    scan_directory,
    sweep_leftover_claims,
)

logger = logging.getLogger(__name__)

__all__ = [
    "KIND_ALIAS",
    "KIND_WRITE_MODE",
    "ControlPlaneMetadata",
    "MetadataFiles",
    "MetadataFilesUnavailableError",
    "MetadataSettings",
    "install_control_plane_metadata",
    "installed_control_plane_metadata",
    "metadata_for",
    "pointer_from_document",
    "uninstall_control_plane_metadata",
]

#: Directory (under golden-repos) that held each kind's files.
METADATA_FILE_DIRS: Dict[str, str] = {
    KIND_ALIAS: "aliases",
    KIND_WRITE_MODE: ".write_mode",
}

READ_SOURCE_REGISTRY = "registry"
READ_SOURCE_FILES = "files"

#: The timestamp an undated document imports with: older than any real write,
#: so it fills an empty registry slot and never replaces a stored value.
_UNDATED = "0000-00-00T00:00:00.000000Z"

#: Alias timestamp fields, newest wins.
_ALIAS_TIMESTAMP_FIELDS = ("created_at", "last_refresh", "swapped_at")

#: Seconds to wait before each retry of an import that had failures. The
#: read-through to the files stays on until an attempt has none.
IMPORT_RETRY_DELAYS_SECONDS: Tuple[float, ...] = (5.0, 30.0, 120.0)

PathLike = Union[str, "os.PathLike[str]"]
_ReadT = TypeVar("_ReadT")


class MetadataFilesUnavailableError(OSError):
    """The metadata files could not be read, listed or written: their store
    (the content service, under content_backend='delegated') is unreachable or not
    built yet. Never means "no such file" -- that is None / an empty listing."""


class MetadataFilesNotReadyError(MetadataFilesUnavailableError):
    """The delegated store of the metadata files is not built YET: the startup
    import can start before the server wires its content backend. Expected on
    the first attempt -- the import retries -- so it is not a failure to warn
    about unless it outlasts the last attempt."""


@dataclass(frozen=True)
class MetadataSettings:
    """The two runtime switches this component reads on every call."""

    read_source: str = READ_SOURCE_REGISTRY
    file_dual_write: bool = True


@dataclass(frozen=True)
class MetadataSnapshot:
    document: Optional[Dict[str, Any]] = field(repr=False)
    file_bytes: Optional[bytes] = field(default=None, repr=False)


SettingsProvider = Callable[[], MetadataSettings]


def _default_settings() -> MetadataSettings:
    return MetadataSettings()


def pointer_from_document(
    document: Optional[Dict[str, Any]],
) -> Optional[Tuple[str, Optional[str]]]:
    """``(target_path, previous_path)`` from one alias document, both read
    from the SAME dict. None for a missing document or one with no usable
    target_path (Bug #1567 Gap 1: never two separate reads)."""
    if not isinstance(document, dict):
        return None
    target_path = document.get("target_path")
    if not isinstance(target_path, str) or not target_path:
        return None
    previous_path = document.get("previous_path")
    if not isinstance(previous_path, str) or not previous_path:
        previous_path = None
    return target_path, previous_path


def _alias_timestamp(document: Dict[str, Any]) -> str:
    """The newest date a document carries, in the registry's updated_at
    format; ``_UNDATED`` when it carries none that parses."""
    newest: Optional[str] = None
    for field_name in _ALIAS_TIMESTAMP_FIELDS:
        raw = document.get(field_name)
        if not isinstance(raw, str) or not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        stamp = format_updated_at(parsed)
        if newest is None or stamp > newest:
            newest = stamp
    return newest if newest is not None else _UNDATED


def _normalized(path: PathLike) -> str:
    """A comparable spelling of *path* with no filesystem access."""
    return os.path.normpath(os.path.abspath(os.fspath(path)))


def decode_metadata_document(data: bytes) -> Optional[Dict[str, Any]]:
    try:
        document = json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeError):
        return None
    return document if isinstance(document, dict) else None


class MetadataFiles:
    """The file representation: one JSON document per key under golden-repos.

    The ONE implementation of reading, listing, writing and deleting these
    files -- the files-only mode, the rollback read source, dual-write and the
    startup import all use it.
    """

    def __init__(self, golden_repos_dir: PathLike) -> None:
        self.golden_repos_dir = Path(golden_repos_dir)

    def dir_for(self, kind: str) -> Path:
        return self.golden_repos_dir / METADATA_FILE_DIRS[kind]

    def path_for(self, kind: str, name: str) -> Path:
        return self.dir_for(kind) / f"{name}.json"

    @staticmethod
    def encode(document: Dict[str, Any]) -> bytes:
        """The exact bytes a document is written as."""
        return json.dumps(document, indent=2).encode("utf-8")

    @staticmethod
    def _decode_file(path: Path, *, strict: bool = False) -> Optional[Dict[str, Any]]:
        if strict:
            # ^ why lazy import, not module-level import; alias_manager imports ControlPlaneMetadata
            from code_indexer.global_repos.alias_manager import (
                AliasPointerUnusable,
                _load_alias_object,
            )

            try:
                return _load_alias_object(path)
            except AliasPointerUnusable as exc:
                raise MetadataFilesUnavailableError(
                    f"Unreadable metadata file {path}"
                ) from exc
        try:
            with open(path, "r") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            if not isinstance(exc, FileNotFoundError):
                logger.warning("Unreadable metadata file %s: %s", path, exc)
            return None
        return data if isinstance(data, dict) else None

    def read(self, kind: str, name: str) -> Optional[Dict[str, Any]]:
        """The document for *name*, or None if missing or unreadable."""
        if kind == KIND_WRITE_MODE:
            raw = self.read_bytes(kind, name)
            return decode_metadata_document(raw) if raw is not None else None
        return self._decode_file(self.path_for(kind, name))

    def read_bytes(self, kind: str, name: str) -> Optional[bytes]:
        try:
            return self.path_for(kind, name).read_bytes()
        except FileNotFoundError:
            return None

    def delete_if_unchanged(self, kind: str, name: str, expected: bytes) -> bool:
        return remove_marker_if_unchanged(self.path_for(kind, name), expected)

    def sweep_marker_claims(
        self, ttl_seconds: float, claims: Optional[Iterator[os.DirEntry[str]]] = None
    ) -> Optional[Iterator[os.DirEntry[str]]]:
        return sweep_leftover_claims(self.dir_for(KIND_WRITE_MODE), ttl_seconds, claims)

    def scan_marker_names(self) -> Iterator[Optional[str]]:
        for entry in scan_directory(self.dir_for(KIND_WRITE_MODE)):
            yield (
                entry.name.removesuffix(".json")
                if entry.name.endswith(".json")
                else None
            )

    def list_all(
        self, kind: str, prefix: str = "", *, strict: bool = False
    ) -> Dict[str, Dict[str, Any]]:
        """List the documents matching *prefix*; strict reads refuse uncertain files."""
        if kind == KIND_WRITE_MODE:
            return {
                name: document
                for name in self.scan_marker_names()
                if name is not None
                and name.startswith(prefix)
                and (document := self.read(kind, name)) is not None
            }
        documents: Dict[str, Dict[str, Any]] = {}
        for path in sorted(self._json_files(kind)):
            if path.name.startswith(prefix):
                document = self._decode_file(path, strict=strict)
                if document is not None:
                    documents[path.name.removesuffix(".json")] = document
        return documents

    def _json_files(self, kind: str) -> Iterator[Path]:
        for entry in scan_directory(self.dir_for(kind)):
            if entry.name.endswith(".json"):
                yield Path(entry.path)

    def names(self, kind: str) -> List[str]:
        """Every key with a file, readable or not (a corrupt file is still a
        key someone has to clean up)."""
        if kind == KIND_WRITE_MODE:
            return sorted(name for name in self.scan_marker_names() if name is not None)
        return sorted(
            path.name.removesuffix(".json") for path in self._json_files(kind)
        )

    def write(self, kind: str, name: str, document: Dict[str, Any]) -> None:
        """Durably replace the file: temp file, fsync, rename, fsync the dir."""
        self.write_bytes(self.path_for(kind, name), self.encode(document))

    @staticmethod
    def write_bytes(path: Path, data: bytes) -> None:
        """Atomic durable write of *data* to *path* (Story #1457 AC10)."""
        directory = path.parent
        if directory.name == METADATA_FILE_DIRS[KIND_WRITE_MODE]:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if stat.S_IMODE(directory.stat().st_mode) != 0o700:
                directory.chmod(0o700)
        else:
            directory.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=str(directory), prefix=f".{path.stem}_", suffix=".tmp"
        )
        try:
            with os.fdopen(tmp_fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                nfs_safe_fsync(handle.fileno())
            os.replace(tmp_path, str(path))
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        dir_fd = os.open(str(directory), os.O_RDONLY)
        try:
            nfs_safe_fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def delete(self, kind: str, name: str) -> None:
        """Remove the file; a missing file is not an error."""
        self.path_for(kind, name).unlink(missing_ok=True)


class ControlPlaneMetadata:
    """The single reader/writer of alias pointers and write-mode markers.

    Args:
        golden_repos_dir: The golden-repos root the files live under.
        backend: Registry storage; None means files only.
        settings: Zero-argument callable returning the current
            :class:`MetadataSettings` (read on every call, so a Config-screen
            change applies without a restart).
        cluster: True when *backend* is shared by several nodes (PostgreSQL).
        files: Where the file representation lives; defaults to this pod's
            disk. A server whose repositories are delegated passes the content
            seam's so the files are never read from, or written
            to, a volume the pod does not mount.
    """

    def __init__(
        self,
        golden_repos_dir: PathLike,
        *,
        backend: Optional[ControlPlaneMetadataBackend] = None,
        settings: SettingsProvider = _default_settings,
        cluster: bool = False,
        files: Optional[MetadataFiles] = None,
    ) -> None:
        self.files = files if files is not None else MetadataFiles(golden_repos_dir)
        self.backend = backend
        self.cluster = cluster
        self._settings = settings
        self._import_complete = threading.Event()
        # Kinds whose read-through outage was already logged at WARNING.
        self._read_through_warned: Set[str] = set()

    @property
    def golden_repos_dir(self) -> Path:
        return self.files.golden_repos_dir

    @property
    def is_registry_backed(self) -> bool:
        return self.backend is not None

    def current_settings(self) -> MetadataSettings:
        try:
            return self._settings()
        except Exception as exc:
            logger.warning(
                "Control-plane metadata settings unreadable (%s); using defaults "
                "(read_source=registry, dual_write=on)",
                type(exc).__name__,
            )
            return MetadataSettings()

    def reads_files(self) -> bool:
        return (
            self.backend is None
            or self.current_settings().read_source == READ_SOURCE_FILES
        )

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def get(self, kind: str, name: str) -> Optional[Dict[str, Any]]:
        if self.backend is None or self.reads_files():
            return self.files.read(kind, name)
        document = self.backend.get(kind, name)
        if (
            kind != KIND_WRITE_MODE
            and document is None
            and not self._import_complete.is_set()
        ):
            return self._read_through(kind, lambda: self.files.read(kind, name), None)
        return document

    def list_all(
        self, kind: str, prefix: str = "", *, strict: bool = False
    ) -> Dict[str, Dict[str, Any]]:
        if self.backend is None or self.reads_files():
            return self.files.list_all(kind, prefix, strict=strict)
        documents = self.backend.list_all(kind, prefix)
        if kind == KIND_WRITE_MODE or self._import_complete.is_set():
            return documents
        if strict:
            merged = self.files.list_all(kind, prefix, strict=True)
        else:
            merged = self._read_through(
                kind, lambda: self.files.list_all(kind, prefix), {}
            )
        merged.update(documents)
        return merged

    def _read_through(
        self, kind: str, read: Callable[[], _ReadT], registry_answer: _ReadT
    ) -> _ReadT:
        """The read-through to the files while the import is incomplete.

        Best effort on top of the registry, which already answered: when the
        files' store is unreachable (MetadataFilesUnavailableError -- e.g.
        the content service down after start_import gave up), log it and keep the
        registry's answer instead of failing a read the registry can serve.
        In files mode (rollback) the files are authoritative and nothing is
        caught -- see get() / list_all().
        """
        try:
            return read()
        except MetadataFilesUnavailableError as exc:
            log = logger.debug if kind in self._read_through_warned else logger.warning
            self._read_through_warned.add(kind)
            log(
                "Control-plane metadata: read-through to the %s files is "
                "unavailable (%s); answering from the registry",
                kind,
                exc,
            )
            return registry_answer

    def names(self, kind: str) -> List[str]:
        """Every key of *kind* -- including, in files mode, keys whose file is
        unreadable, so cleanup can still remove them."""
        if self.backend is None or self.reads_files():
            return self.files.names(kind)
        return sorted(self.list_all(kind))

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def put(self, kind: str, name: str, document: Dict[str, Any]) -> None:
        if self.backend is None:
            self.files.write(kind, name, document)
            return
        settings = self.current_settings()
        if kind == KIND_WRITE_MODE:
            if settings.read_source == READ_SOURCE_FILES:
                self.files.write(kind, name, document)
            else:
                self.backend.put(kind, name, document)
            return
        if settings.read_source == READ_SOURCE_FILES:
            # File FIRST, registry second, synchronously: a rolled-back server
            # reads its own writes. No outbox row -- the file is already there.
            self.files.write(kind, name, document)
            self.backend.put(kind, name, document)
            return
        # The registry change and its outbox row commit together; the sweeper
        # brings the file in line later.
        self.backend.put(kind, name, document, enqueue=settings.file_dual_write)

    def deleted_at(self, kind: str, name: str) -> Optional[str]:
        """When *name* was last deleted, from the registry's tombstone; None
        when it never was -- or when there is no registry (the files keep no
        record of a delete)."""
        if self.backend is None:
            return None
        return self.backend.deleted_at(kind, name)

    def delete(self, kind: str, name: str) -> None:
        if self.backend is None:
            self.files.delete(kind, name)
            return
        settings = self.current_settings()
        if settings.read_source == READ_SOURCE_FILES:
            self.files.delete(kind, name)
            if kind != KIND_WRITE_MODE:
                self.backend.delete(kind, name)
            return
        self.backend.delete(
            kind, name, enqueue=kind != KIND_WRITE_MODE and settings.file_dual_write
        )

    def marker_snapshot(self, name: str) -> Optional[MetadataSnapshot]:
        kind = KIND_WRITE_MODE
        if self.backend is None or self.reads_files():
            raw = self.files.read_bytes(kind, name)
            if raw is None:
                return None
            return MetadataSnapshot(decode_metadata_document(raw), raw)

        document = self.backend.get(kind, name)
        return MetadataSnapshot(document) if document is not None else None

    def delete_marker_if_unchanged(self, name: str, snapshot: MetadataSnapshot) -> bool:
        if snapshot.file_bytes is not None:
            return self.files.delete_if_unchanged(
                KIND_WRITE_MODE, name, snapshot.file_bytes
            )
        if self.backend is None or snapshot.document is None:
            raise ValueError(
                "a marker snapshot without file bytes needs a registry and a document"
            )
        return self.backend.delete_marker_owned(
            name, marker_owner_token(snapshot.document)
        )

    def scan_marker_names(self) -> Iterator[Optional[str]]:
        if self.backend is None or self.reads_files():
            yield from self.files.scan_marker_names()
            return
        after = ""
        while names := self.backend.marker_names_after(after, MARKERS_PER_BATCH):
            yield from names
            after = names[-1]

    def discard_legacy_marker_batch(
        self,
        names: Iterator[Optional[str]],
        holds_lease: Callable[[str, str], bool],
    ) -> Optional[int]:
        """Compare-delete one batch of legacy marker files in registry mode.

        A file whose own owner token holds the alias lease
        (``holds_lease(name, token)``, exact, writes nothing) is left in place
        and never imported; a later startup examines it again. Return the
        number of failures, or None when the scan is done.
        """
        if self.backend is None or self.reads_files():
            return None
        batch = list(islice(names, MARKERS_PER_BATCH))
        if not batch:
            return None
        failures = 0
        for name in batch:
            if name is None:
                continue
            try:
                raw = self.files.read_bytes(KIND_WRITE_MODE, name)
                if raw is None:
                    continue
                token = marker_owner_token(decode_metadata_document(raw))
                # ^ order read => lease check => compare-delete of the same bytes; test:test_startup_cleanup_keeps_a_session_opened_after_a_live_rollback
                if token is not None and holds_lease(name, token):
                    continue
                if not self.files.delete_if_unchanged(KIND_WRITE_MODE, name, raw):
                    failures += 1
            except Exception as exc:
                logger.warning(
                    "Legacy write-mode marker cleanup failed (%s)", type(exc).__name__
                )
                failures += 1
        return failures

    # ------------------------------------------------------------------
    # Startup import
    # ------------------------------------------------------------------

    def import_files(self, retry_in: Optional[float] = None) -> Dict[str, int]:
        """Copy existing alias files into the registry, idempotently.

        *retry_in*: seconds until the caller tries again (None: this is the
        last attempt). A store that is not built yet
        (:class:`MetadataFilesNotReadyError`) is then logged at INFO with
        "will retry" -- the expected startup race, not a failure; on the last
        attempt, and for every other failure, it is a WARNING.

        A file is stored only when its own newest timestamp is strictly newer
        than the stored row's updated_at and than the key's delete tombstone
        -- so an older file never clobbers a newer registry value, a stale
        file never resurrects a deleted key, and a re-run changes nothing.
        Never deletes: a registry row with no file is kept. Only an import
        with no failures marks this process's import complete and ends the
        read-through fallback to the files.
        """
        report = {"imported": 0, "skipped": 0, "failed": 0}
        if self.backend is None:
            self._import_complete.set()
            return report
        kind = KIND_ALIAS
        try:
            documents = self.files.list_all(kind)
        except OSError as exc:
            if isinstance(exc, MetadataFilesNotReadyError) and retry_in is not None:
                logger.info(
                    "Control-plane metadata import: %s not readable yet (%s); "
                    "will retry in %.0fs",
                    self.files.dir_for(kind),
                    exc,
                    retry_in,
                )
            else:
                logger.warning(
                    "Control-plane metadata import: cannot list %s: %s",
                    self.files.dir_for(kind),
                    exc,
                )
            report["failed"] += 1
            documents = {}
        for name, document in documents.items():
            try:
                stored = self.backend.import_if_newer(
                    kind, name, document, _alias_timestamp(document)
                )
            except Exception as exc:
                logger.warning(
                    "Control-plane metadata import: %s %r failed: %s",
                    kind,
                    name,
                    exc,
                )
                report["failed"] += 1
                continue
            report["imported" if stored else "skipped"] += 1
        if report["failed"] == 0:
            # ^ order verify pointer inventory before marking import_complete; strict alias holds then read the registry alone
            try:
                unusable = sorted(set(self.files.names(kind)) - set(documents))
            except OSError as exc:
                logger.warning(
                    "Control-plane metadata import: cannot list %s: %s",
                    self.files.dir_for(kind),
                    exc,
                )
                report["failed"] += 1
            else:
                for name in unusable:
                    logger.warning(
                        "Control-plane metadata import: %s %r has an unusable file",
                        kind,
                        name,
                    )
                report["failed"] += len(unusable)
        if report["failed"] == 0:
            self._import_complete.set()
        logger.info(
            "Control-plane metadata import finished: imported=%d skipped=%d failed=%d",
            report["imported"],
            report["skipped"],
            report["failed"],
        )
        return report

    @property
    def import_complete(self) -> bool:
        """True once an import ran with no failures (read-through is off)."""
        return self._import_complete.is_set()

    def start_import(
        self, retry_delays: Sequence[float] = IMPORT_RETRY_DELAYS_SECONDS
    ) -> threading.Thread:
        """Run :meth:`import_files` on a daemon thread, off the startup path.

        Reads fall back to the files until an attempt finishes with no
        failures, so nothing waits on it. An attempt that had failures is
        retried after each of *retry_delays*; if every attempt fails, the
        fallback simply stays on for this process.
        """

        def _run() -> None:
            delays = (None, *retry_delays)
            for attempt, delay in enumerate(delays):
                if delay is not None:
                    time.sleep(delay)
                retry_in = (
                    retry_delays[attempt] if attempt < len(retry_delays) else None
                )
                try:
                    self.import_files(retry_in=retry_in)
                except Exception:
                    logger.exception("Control-plane metadata import failed")
                if self._import_complete.is_set():
                    return
            logger.error(
                "Control-plane metadata import still has failures after %d "
                "attempts; registry misses keep reading through to the files "
                "until the next restart",
                len(retry_delays) + 1,
            )

        thread = threading.Thread(
            target=_run, name="control-plane-metadata-import", daemon=True
        )
        thread.start()
        return thread


# ----------------------------------------------------------------------
# Process wiring
# ----------------------------------------------------------------------

_installed: Optional[ControlPlaneMetadata] = None
_installed_lock = threading.Lock()
_metadata_by_directory: weakref.WeakValueDictionary[str, ControlPlaneMetadata] = (
    weakref.WeakValueDictionary()
)


def _directory_key(directory: PathLike) -> str:
    # ^ invariant resolved and symlinked golden-repos paths share a registry key
    return os.path.realpath(_normalized(directory))


def install_control_plane_metadata(metadata: ControlPlaneMetadata) -> None:
    """Make *metadata* the component every AliasManager / WriteModeMarkers for
    its golden-repos directory uses (called once by service_init)."""
    global _installed
    key = _directory_key(metadata.golden_repos_dir)
    with _installed_lock:
        _metadata_by_directory[key] = metadata
        _installed = metadata


def uninstall_control_plane_metadata() -> None:
    """Remove the installed component (tests, shutdown)."""
    global _installed
    current = _installed
    key = _directory_key(current.golden_repos_dir) if current is not None else None
    with _installed_lock:
        if key is not None and _metadata_by_directory.get(key) is current:
            _metadata_by_directory.pop(key, None)
        _installed = None


def installed_control_plane_metadata() -> Optional[ControlPlaneMetadata]:
    return _installed


_unserved_dirs_logged: Set[str] = set()
_unserved_dirs_lock = threading.Lock()


def metadata_for(golden_repos_dir: PathLike) -> ControlPlaneMetadata:
    """The component for *golden_repos_dir*: the installed, registry-backed one
    when it serves that directory, otherwise a files-only one.

    A files-only component asked for while a registry-backed one IS installed
    reads and writes this pod's disk instead of the registry -- a misrouted
    caller, not a configuration. It is logged once per directory, so it is
    seen rather than silently served stale or missing pointers.
    """
    installed = _installed
    if installed is not None and _normalized(installed.golden_repos_dir) == _normalized(
        golden_repos_dir
    ):
        return installed
    key = _directory_key(golden_repos_dir)
    with _installed_lock:
        registered = _metadata_by_directory.get(key)
    if registered is not None:
        return registered
    if installed is not None and installed.is_registry_backed:
        key = _normalized(golden_repos_dir)
        with _unserved_dirs_lock:
            first = key not in _unserved_dirs_logged
            _unserved_dirs_logged.add(key)
        if first:
            logger.warning(
                "Control-plane metadata for %s is files-only: it is not the "
                "registry-backed golden-repos directory %s, so its aliases are "
                "read from this pod's disk",
                golden_repos_dir,
                installed.golden_repos_dir,
            )
    return ControlPlaneMetadata(golden_repos_dir)
