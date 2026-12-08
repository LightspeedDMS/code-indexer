"""Control-plane metadata in the registry (content seam step 5a).

Aliases use the registry and mirror to files during rollback. Write-mode
markers use one store at a time. These tests drive the REAL SQLite
registry backend and the REAL filesystem -- no mocked storage -- through the
public views every consumer uses (AliasManager, WriteModeMarkers).
"""

from __future__ import annotations

import errno
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator
from unittest.mock import patch

import pytest

from code_indexer.global_repos.alias_manager import AliasManager
from code_indexer.global_repos.control_plane_metadata import (
    KIND_ALIAS,
    KIND_WRITE_MODE,
    ControlPlaneMetadata,
    MetadataSettings,
    MetadataSnapshot,
    metadata_for,
)
from code_indexer.global_repos.write_mode_marker_cleanup import WRITE_MODE_OWNER
from code_indexer.global_repos.write_mode_markers import WriteModeMarkers
from code_indexer.server.services.alias_lock_store.sqlite_store import (
    SqliteAliasLockStore,
)
from code_indexer.server.storage.protocols.control_plane_metadata_backend import (
    format_updated_at,
    metadata_table,
)
from code_indexer.server.storage.sqlite_backends import (
    ControlPlaneMetadataSqliteBackend,
)
from tests.utils import control_plane_metadata_fixtures as shared_fixtures
from tests.utils.control_plane_metadata_fixtures import scoped_install

ALIAS = "example-repo-global"


class _Switches:
    """Mutable settings the component reads on every call."""

    def __init__(self) -> None:
        self.read_source = "registry"
        self.file_dual_write = True

    def __call__(self) -> MetadataSettings:
        return MetadataSettings(
            read_source=self.read_source, file_dual_write=self.file_dual_write
        )


@pytest.fixture
def golden_repos_dir(tmp_path: Path) -> Path:
    path = tmp_path / "golden-repos"
    path.mkdir()
    return path


schema_template = shared_fixtures.schema_template
backend = shared_fixtures.backend


@pytest.fixture
def switches() -> _Switches:
    return _Switches()


@pytest.fixture
def metadata(
    golden_repos_dir: Path,
    backend: ControlPlaneMetadataSqliteBackend,
    switches: _Switches,
) -> Iterator[ControlPlaneMetadata]:
    component = ControlPlaneMetadata(
        golden_repos_dir, backend=backend, settings=switches
    )
    component.import_files()  # import done: no read-through to the files
    with scoped_install(component):
        yield component


def _alias_file(golden_repos_dir: Path, name: str = ALIAS) -> Path:
    return golden_repos_dir / "aliases" / f"{name}.json"


def _write_file(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document))


# ---------------------------------------------------------------------------
# Registry is the source of truth
# ---------------------------------------------------------------------------


class TestRegistryIsTheSourceOfTruth:
    def test_alias_written_by_alias_manager_is_a_registry_row(
        self, metadata, backend, golden_repos_dir, switches
    ):
        switches.file_dual_write = False
        manager = AliasManager(golden_repos_dir / "aliases")

        manager.create_alias(ALIAS, "/snapshots/v_1")

        assert backend.get(KIND_ALIAS, ALIAS)["target_path"] == "/snapshots/v_1"
        assert not _alias_file(golden_repos_dir).exists()
        assert manager.read_alias(ALIAS) == "/snapshots/v_1"

    def test_registry_read_ignores_a_divergent_file(self, metadata, golden_repos_dir):
        manager = AliasManager(golden_repos_dir / "aliases")
        manager.create_alias(ALIAS, "/snapshots/v_1")
        _write_file(_alias_file(golden_repos_dir), {"target_path": "/stale/file"})

        assert manager.read_alias(ALIAS) == "/snapshots/v_1"

    def test_no_aliases_directory_is_created_when_registry_backed(
        self, metadata, golden_repos_dir, switches
    ):
        switches.file_dual_write = False
        AliasManager(golden_repos_dir / "aliases").create_alias(ALIAS, "/s/v_1")

        assert not (golden_repos_dir / "aliases").exists()

    def test_swap_records_previous_path_in_the_registry(
        self, metadata, backend, golden_repos_dir
    ):
        manager = AliasManager(golden_repos_dir / "aliases")
        manager.create_alias(ALIAS, "/s/v_1")

        manager.swap_alias(ALIAS, "/s/v_2", "/s/v_1")

        assert manager.read_pointer(ALIAS) == ("/s/v_2", "/s/v_1")
        assert backend.get(KIND_ALIAS, ALIAS)["previous_path"] == "/s/v_1"

    def test_swap_with_wrong_old_target_is_refused(self, metadata, golden_repos_dir):
        manager = AliasManager(golden_repos_dir / "aliases")
        manager.create_alias(ALIAS, "/s/v_1")

        with pytest.raises(ValueError):
            manager.swap_alias(ALIAS, "/s/v_2", "/s/not-current")

    def test_list_pointers_filters_by_prefix(self, metadata, golden_repos_dir):
        manager = AliasManager(golden_repos_dir / "aliases")
        manager.create_alias("repo-temporal-a", "/s/a")
        manager.create_alias("repo-temporal-b", "/s/b")
        manager.create_alias("other-global", "/s/o")

        assert manager.list_pointers("repo-temporal-") == {
            "repo-temporal-a": ("/s/a", None),
            "repo-temporal-b": ("/s/b", None),
        }

    def test_prefix_is_literal_not_a_like_pattern(self, metadata, golden_repos_dir):
        """Aliases contain '_' -- a LIKE wildcard. The prefix must match
        literally."""
        manager = AliasManager(golden_repos_dir / "aliases")
        manager.create_alias("a_b-x", "/s/1")
        manager.create_alias("aXb-x", "/s/2")

        assert set(manager.list_pointers("a_b")) == {"a_b-x"}

    def test_delete_removes_the_row(self, metadata, backend, golden_repos_dir):
        manager = AliasManager(golden_repos_dir / "aliases")
        manager.create_alias(ALIAS, "/s/v_1")

        manager.delete_alias(ALIAS)

        assert backend.get(KIND_ALIAS, ALIAS) is None
        assert not manager.alias_exists(ALIAS)

    def test_a_delete_is_remembered_through_a_recreate(
        self, metadata, golden_repos_dir
    ):
        # the registry reconcile reads this to tell a clone a
        # removal left behind from one a crashed add left.
        manager = AliasManager(golden_repos_dir / "aliases")
        assert manager.deleted_at(ALIAS) is None
        manager.create_alias(ALIAS, "/s/v_1")
        manager.delete_alias(ALIAS)
        deleted = manager.deleted_at(ALIAS)

        manager.create_alias(ALIAS, "/s/v_2")

        assert deleted is not None
        assert manager.deleted_at(ALIAS) == deleted
        assert manager.alias_exists(ALIAS)

    def test_no_registry_remembers_no_delete(self, golden_repos_dir):
        files_only = ControlPlaneMetadata(golden_repos_dir)
        assert files_only.deleted_at(KIND_ALIAS, ALIAS) is None


# ---------------------------------------------------------------------------
# metadata_read_source switch
# ---------------------------------------------------------------------------


class TestFilesReadSource:
    def test_reads_come_from_the_file(self, metadata, golden_repos_dir, switches):
        manager = AliasManager(golden_repos_dir / "aliases")
        manager.create_alias(ALIAS, "/s/v_1")
        switches.read_source = "files"
        _write_file(_alias_file(golden_repos_dir), {"target_path": "/from/file"})

        assert manager.read_alias(ALIAS) == "/from/file"

    def test_write_lands_in_file_and_registry(
        self, metadata, backend, golden_repos_dir, switches
    ):
        switches.read_source = "files"
        switches.file_dual_write = False  # files mode writes the file anyway
        manager = AliasManager(golden_repos_dir / "aliases")

        manager.create_alias(ALIAS, "/s/v_1")

        assert json.loads(_alias_file(golden_repos_dir).read_text())["target_path"] == (
            "/s/v_1"
        )
        assert backend.get(KIND_ALIAS, ALIAS)["target_path"] == "/s/v_1"

    def test_file_failure_leaves_the_registry_untouched(
        self, metadata, backend, golden_repos_dir, switches
    ):
        """File FIRST: if the file cannot be written the call fails before the
        registry changes, so the two never disagree in the registry's favour."""
        switches.read_source = "files"
        (golden_repos_dir / "aliases").write_text("not a directory")
        manager = AliasManager.existing(golden_repos_dir / "aliases")
        assert manager is not None

        with pytest.raises(RuntimeError):
            manager.create_alias(ALIAS, "/s/v_1")
        assert backend.get(KIND_ALIAS, ALIAS) is None


# ---------------------------------------------------------------------------
# Startup import
# ---------------------------------------------------------------------------


def _alias_doc(target: str, when: datetime) -> dict:
    stamp = when.isoformat()
    return {"target_path": target, "created_at": stamp, "last_refresh": stamp}


def _lease_probe(store: SqliteAliasLockStore) -> Callable[[str, str], bool]:
    return lambda name, token: store.is_held_by(name, WRITE_MODE_OWNER, token)


class TestStartupImport:
    def test_imports_aliases_and_leaves_live_legacy_markers_in_registry_mode(
        self, golden_repos_dir, backend, switches, tmp_path
    ):
        now = datetime.now(timezone.utc)
        marker_file = golden_repos_dir / ".write_mode" / "cidx-meta.json"
        _write_file(_alias_file(golden_repos_dir), _alias_doc("/s/v_1", now))
        _write_file(
            marker_file,
            {
                "source_path": "/live",
                "entered_at": now.isoformat(),
                "owner_token": "legacy-session",
            },
        )
        component = ControlPlaneMetadata(
            golden_repos_dir, backend=backend, settings=switches
        )

        report = component.import_files()

        store = SqliteAliasLockStore(tmp_path / "locks")
        assert store.try_acquire(
            "cidx-meta", WRITE_MODE_OWNER, owner_token="legacy-session"
        )
        assert report == {"imported": 1, "skipped": 0, "failed": 0}
        assert backend.get(KIND_ALIAS, ALIAS)["target_path"] == "/s/v_1"
        assert backend.get(KIND_WRITE_MODE, "cidx-meta") is None

        probe = _lease_probe(store)
        switches.read_source = "files"
        assert (
            component.discard_legacy_marker_batch(
                component.files.scan_marker_names(), probe
            )
            is None
        )
        assert marker_file.exists()

        switches.read_source = "registry"
        names = component.files.scan_marker_names()
        assert component.discard_legacy_marker_batch(names, probe) == 0
        assert marker_file.exists()
        assert component.discard_legacy_marker_batch(names, probe) is None
        assert backend.get(KIND_WRITE_MODE, "cidx-meta") is None
        assert store.is_held("cidx-meta")

        assert (
            store.release_owned(
                "cidx-meta", WRITE_MODE_OWNER, owner_token="legacy-session"
            ).value
            == "released"
        )
        names = component.files.scan_marker_names()
        assert component.discard_legacy_marker_batch(names, probe) == 0
        assert not marker_file.exists()
        assert backend.get(KIND_WRITE_MODE, "cidx-meta") is None

    def test_is_idempotent(self, golden_repos_dir, backend):
        _write_file(
            _alias_file(golden_repos_dir),
            _alias_doc("/s/v_1", datetime.now(timezone.utc)),
        )
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        component.import_files()

        second = component.import_files()

        assert second == {"imported": 0, "skipped": 1, "failed": 0}

    def test_older_file_never_clobbers_newer_registry_value(
        self, golden_repos_dir, backend
    ):
        backend.put(KIND_ALIAS, ALIAS, {"target_path": "/s/registry-newer"})
        an_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
        _write_file(_alias_file(golden_repos_dir), _alias_doc("/s/old", an_hour_ago))

        ControlPlaneMetadata(golden_repos_dir, backend=backend).import_files()

        assert backend.get(KIND_ALIAS, ALIAS)["target_path"] == "/s/registry-newer"

    def test_newer_file_replaces_older_registry_value(self, golden_repos_dir, backend):
        """A file written by a pod still on the old image after the registry
        row was stored is the newer truth."""
        backend.import_if_newer(
            KIND_ALIAS,
            ALIAS,
            {"target_path": "/s/registry-older"},
            format_updated_at(datetime.now(timezone.utc) - timedelta(hours=1)),
        )
        _write_file(
            _alias_file(golden_repos_dir),
            _alias_doc("/s/file-newer", datetime.now(timezone.utc)),
        )

        ControlPlaneMetadata(golden_repos_dir, backend=backend).import_files()

        assert backend.get(KIND_ALIAS, ALIAS)["target_path"] == "/s/file-newer"

    def test_undated_file_fills_an_empty_slot_only(self, golden_repos_dir, backend):
        _write_file(_alias_file(golden_repos_dir), {"target_path": "/s/undated"})
        _write_file(_alias_file(golden_repos_dir, "kept"), {"target_path": "/s/f"})
        backend.put(KIND_ALIAS, "kept", {"target_path": "/s/registry"})

        ControlPlaneMetadata(golden_repos_dir, backend=backend).import_files()

        assert backend.get(KIND_ALIAS, ALIAS)["target_path"] == "/s/undated"
        assert backend.get(KIND_ALIAS, "kept")["target_path"] == "/s/registry"

    def test_unreadable_file_is_skipped_not_fatal(self, golden_repos_dir, backend):
        bad = _alias_file(golden_repos_dir, "broken")
        bad.parent.mkdir(parents=True)
        bad.write_text("{not json")
        _write_file(
            _alias_file(golden_repos_dir),
            _alias_doc("/s/v_1", datetime.now(timezone.utc)),
        )

        report = ControlPlaneMetadata(golden_repos_dir, backend=backend).import_files()

        assert report["imported"] == 1
        assert backend.get(KIND_ALIAS, "broken") is None

    def test_reads_fall_back_to_files_until_import_completes(
        self, golden_repos_dir, backend
    ):
        _write_file(
            _alias_file(golden_repos_dir),
            _alias_doc("/s/v_1", datetime.now(timezone.utc)),
        )
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        manager = AliasManager(golden_repos_dir / "aliases", metadata=component)

        assert manager.read_alias(ALIAS) == "/s/v_1"
        assert manager.list_pointers() == {ALIAS: ("/s/v_1", None)}

        component.import_files()
        backend.delete(KIND_ALIAS, ALIAS)  # registry is now authoritative
        assert manager.read_alias(ALIAS) is None

    def test_background_import_runs_to_completion(self, golden_repos_dir, backend):
        _write_file(
            _alias_file(golden_repos_dir),
            _alias_doc("/s/v_1", datetime.now(timezone.utc)),
        )
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)

        component.start_import().join(timeout=30)

        assert backend.get(KIND_ALIAS, ALIAS)["target_path"] == "/s/v_1"


class _FailingImports:
    """A registry backend whose first *failures* import_if_newer calls raise."""

    def __init__(self, backend: ControlPlaneMetadataSqliteBackend, failures: int):
        self._backend = backend
        self.failures_left = failures

    def __getattr__(self, attribute: str):
        return getattr(self._backend, attribute)

    def import_if_newer(self, *args, **kwargs) -> bool:
        if self.failures_left > 0:
            self.failures_left -= 1
            raise RuntimeError("registry rejected the row")
        return self._backend.import_if_newer(*args, **kwargs)


class TestImportFailuresKeepTheReadThrough:
    def test_failed_import_keeps_serving_the_file(self, golden_repos_dir, backend):
        _write_file(
            _alias_file(golden_repos_dir),
            _alias_doc("/s/v_1", datetime.now(timezone.utc)),
        )
        component = ControlPlaneMetadata(
            golden_repos_dir, backend=_FailingImports(backend, failures=1)
        )
        manager = AliasManager(golden_repos_dir / "aliases", metadata=component)

        report = component.import_files()

        assert report["failed"] == 1
        assert not component.import_complete
        assert manager.read_alias(ALIAS) == "/s/v_1"
        assert manager.list_pointers() == {ALIAS: ("/s/v_1", None)}

    def test_malformed_pointer_keeps_the_import_incomplete_and_the_hold_strict(
        self, golden_repos_dir, backend
    ):
        from code_indexer.global_repos.control_plane_metadata import (
            MetadataFilesUnavailableError,
        )

        bad = _alias_file(golden_repos_dir, "broken")
        bad.parent.mkdir(parents=True)
        bad.write_text("{")
        _write_file(
            _alias_file(golden_repos_dir),
            _alias_doc("/s/v_1", datetime.now(timezone.utc)),
        )
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        manager = AliasManager(golden_repos_dir / "aliases", metadata=component)

        report = component.import_files()

        assert report["imported"] == 1
        assert report["failed"] == 1
        assert backend.get(KIND_ALIAS, ALIAS)["target_path"] == "/s/v_1"
        assert not component.import_complete
        with pytest.raises(MetadataFilesUnavailableError):
            manager.alias_held_paths()

    def test_permission_loss_during_import_keeps_the_snapshot_held(
        self, golden_repos_dir, backend, monkeypatch
    ):
        from code_indexer.global_repos.cleanup_manager import CleanupManager
        from code_indexer.global_repos.query_tracker import QueryTracker

        snapshot = golden_repos_dir / ".versioned" / "example" / "v_1"
        snapshot.mkdir(parents=True)
        pointer = _alias_file(golden_repos_dir, ".example-global")
        _write_file(pointer, _alias_doc(str(snapshot), datetime.now(timezone.utc)))
        original_pointer = pointer.read_bytes()
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        cleanup = CleanupManager(QueryTracker(), min_retention_age_seconds=0)
        cleanup.set_alias_manager(AliasManager(pointer.parent, metadata=component))
        cleanup.schedule_cleanup(str(snapshot))
        cleanup._process_cleanup_queue()
        assert snapshot.exists()

        scandir = os.scandir
        decode = component.files._decode_file
        permission_lost = False

        def scan(path):
            if permission_lost and Path(path) == pointer.parent:
                raise PermissionError(errno.EACCES, "Permission denied", path)
            return scandir(path)

        def decode_after_permission_loss(path, *, strict: bool = False):
            nonlocal permission_lost
            permission_lost = True
            with patch(
                "builtins.open",
                side_effect=PermissionError(errno.EACCES, "Permission denied", path),
            ):
                return decode(path, strict=strict)

        with monkeypatch.context() as patches:
            patches.setattr(os, "scandir", scan)
            accessor = getattr(pointer.parent, "_accessor", None)
            if accessor is not None:
                patches.setattr(accessor, "scandir", scan)
            patches.setattr(
                component.files, "_decode_file", decode_after_permission_loss
            )
            report = component.import_files()

        assert report == {"imported": 0, "skipped": 0, "failed": 1}
        assert not component.import_complete
        cleanup._process_cleanup_queue()
        assert snapshot.exists()
        assert str(snapshot) in cleanup.get_pending_cleanups()
        assert pointer.read_bytes() == original_pointer

    def test_unlistable_directory_keeps_the_read_through(
        self, golden_repos_dir, backend, monkeypatch
    ):
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)

        def unlistable(kind: str, prefix: str = ""):
            raise OSError("stale NFS handle")

        monkeypatch.setattr(component.files, "list_all", unlistable)

        assert component.import_files()["failed"] == 1
        assert not component.import_complete

    def test_background_import_retries_until_it_succeeds(
        self, golden_repos_dir, backend
    ):
        _write_file(
            _alias_file(golden_repos_dir),
            _alias_doc("/s/v_1", datetime.now(timezone.utc)),
        )
        flaky = _FailingImports(backend, failures=1)
        component = ControlPlaneMetadata(golden_repos_dir, backend=flaky)

        component.start_import(retry_delays=(0.0,)).join(timeout=30)

        assert component.import_complete
        assert backend.get(KIND_ALIAS, ALIAS)["target_path"] == "/s/v_1"

    def test_background_import_gives_up_with_the_read_through_on(
        self, golden_repos_dir, backend
    ):
        _write_file(
            _alias_file(golden_repos_dir),
            _alias_doc("/s/v_1", datetime.now(timezone.utc)),
        )
        component = ControlPlaneMetadata(
            golden_repos_dir, backend=_FailingImports(backend, failures=3)
        )

        component.start_import(retry_delays=(0.0, 0.0)).join(timeout=30)

        assert not component.import_complete
        served = component.get(KIND_ALIAS, ALIAS)
        assert served is not None and served["target_path"] == "/s/v_1"


class _NotReadyFor:
    """``files.list_all`` that is NOT READY (the delegated store is not wired
    yet) for its first *attempts* calls, then lists the real files."""

    def __init__(self, real, attempts: int) -> None:
        self._real = real
        self.not_ready_left = attempts

    def __call__(self, kind: str, prefix: str = ""):
        from code_indexer.global_repos.control_plane_metadata import (
            MetadataFilesNotReadyError,
        )

        if self.not_ready_left > 0:
            self.not_ready_left -= 1
            raise MetadataFilesNotReadyError("no delegated content backend yet")
        return self._real(kind, prefix)


def _warnings(caplog) -> list:
    return [r.getMessage() for r in caplog.records if r.levelno >= 30]


class TestStartupRaceIsNotAWarning:
    """The import can start before the content backend is wired: that first,
    expected attempt logs INFO "will retry"; only a last attempt that still
    cannot list -- or any other failure -- is a WARNING."""

    def test_not_ready_then_ready_logs_no_warning(
        self, golden_repos_dir, backend, monkeypatch, caplog
    ):
        _write_file(
            _alias_file(golden_repos_dir),
            _alias_doc("/s/v_1", datetime.now(timezone.utc)),
        )
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        monkeypatch.setattr(
            component.files, "list_all", _NotReadyFor(component.files.list_all, 1)
        )

        with caplog.at_level("INFO"):
            component.start_import(retry_delays=(0.0,)).join(timeout=30)

        assert component.import_complete
        assert _warnings(caplog) == []
        assert "will retry in 0s" in caplog.text

    def test_not_ready_on_the_last_attempt_is_a_warning(
        self, golden_repos_dir, backend, monkeypatch, caplog
    ):
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        monkeypatch.setattr(
            component.files, "list_all", _NotReadyFor(component.files.list_all, 99)
        )

        with caplog.at_level("INFO"):
            component.start_import(retry_delays=(0.0,)).join(timeout=30)

        assert not component.import_complete
        warnings = _warnings(caplog)
        assert sum("cannot list" in w for w in warnings) == 1  # last attempt
        assert any("still has failures after 2 attempts" in w for w in warnings)
        assert caplog.text.count("will retry") == 1  # first attempt only

    def test_a_real_failure_with_a_retry_ahead_is_still_a_warning(
        self, golden_repos_dir, backend, monkeypatch, caplog
    ):
        from code_indexer.global_repos.control_plane_metadata import (
            MetadataFilesUnavailableError,
        )

        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)

        def unreachable(kind: str, prefix: str = ""):
            raise MetadataFilesUnavailableError("content-service unreachable")

        monkeypatch.setattr(component.files, "list_all", unreachable)

        with caplog.at_level("INFO"):
            component.import_files(retry_in=30.0)

        assert sum("cannot list" in w for w in _warnings(caplog)) == 1
        assert "will retry" not in caplog.text


def _leave_stale_file(path: Path, document: dict) -> None:
    """What a failed unlink or an old-image pod leaves behind: the key's last
    document, still on disk after the registry delete."""
    _write_file(path, document)


class TestDeletedKeysStayDeleted:
    def test_alias_whose_file_survived_the_delete_is_not_reimported(
        self, metadata, backend, golden_repos_dir
    ):
        manager = AliasManager(golden_repos_dir / "aliases")
        manager.create_alias(ALIAS, "/s/v_1")
        last_document = manager.read_record(ALIAS)
        assert last_document is not None

        manager.delete_alias(ALIAS)
        _leave_stale_file(_alias_file(golden_repos_dir), last_document)

        ControlPlaneMetadata(golden_repos_dir, backend=backend).import_files()

        assert backend.get(KIND_ALIAS, ALIAS) is None

    def test_marker_whose_file_survived_exit_is_discarded(
        self, metadata, backend, golden_repos_dir, tmp_path
    ):
        markers = WriteModeMarkers(golden_repos_dir)
        markers.enter("cidx-meta", "/live", "legacy-session-token")
        last_document = markers.get("cidx-meta")
        assert last_document is not None

        snapshot = markers.snapshot("cidx-meta")
        assert snapshot is not None
        assert markers.remove_if_unchanged("cidx-meta", snapshot)
        _leave_stale_file(
            golden_repos_dir / ".write_mode" / "cidx-meta.json", last_document
        )

        startup = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        startup_markers = WriteModeMarkers(golden_repos_dir, metadata=startup)
        assert not startup_markers.exists("cidx-meta")
        assert startup_markers.names() == []
        probe = _lease_probe(SqliteAliasLockStore(tmp_path / "locks"))
        assert (
            startup.discard_legacy_marker_batch(
                startup.files.scan_marker_names(), probe
            )
            == 0
        )
        assert not (golden_repos_dir / ".write_mode" / "cidx-meta.json").exists()
        assert backend.get(KIND_WRITE_MODE, "cidx-meta") is None

    def test_file_written_after_the_delete_is_imported(self, golden_repos_dir, backend):
        """An old-image pod re-creating the alias after the delete is a newer
        truth than the tombstone."""
        backend.put(KIND_ALIAS, ALIAS, {"target_path": "/s/v_1"})
        backend.delete(KIND_ALIAS, ALIAS)
        later = datetime.now(timezone.utc) + timedelta(seconds=5)
        _write_file(_alias_file(golden_repos_dir), _alias_doc("/s/v_2", later))

        ControlPlaneMetadata(golden_repos_dir, backend=backend).import_files()

        assert backend.get(KIND_ALIAS, ALIAS)["target_path"] == "/s/v_2"

    def test_exited_marker_stays_exited_whatever_its_writer_clock(
        self, backend, golden_repos_dir, tmp_path
    ):
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        component.import_files()
        ahead = datetime.now(timezone.utc) + timedelta(minutes=2)
        document = {
            "alias": "fast-clock",
            "source_path": "/live",
            "owner_token": "fast-clock-session",
            "entered_at": ahead.isoformat(),
        }
        component.put(KIND_WRITE_MODE, "fast-clock", document)
        _leave_stale_file(
            golden_repos_dir / ".write_mode" / "fast-clock.json", document
        )
        markers = WriteModeMarkers(golden_repos_dir, metadata=component)
        snapshot = markers.snapshot("fast-clock")
        assert snapshot is not None
        assert markers.remove_if_unchanged("fast-clock", snapshot)

        restart = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        assert not WriteModeMarkers(golden_repos_dir, metadata=restart).exists(
            "fast-clock"
        )
        probe = _lease_probe(SqliteAliasLockStore(tmp_path / "locks"))
        assert (
            restart.discard_legacy_marker_batch(
                restart.files.scan_marker_names(), probe
            )
            == 0
        )
        assert not (golden_repos_dir / ".write_mode" / "fast-clock.json").exists()
        assert backend.get(KIND_WRITE_MODE, "fast-clock") is None

    def test_live_legacy_marker_is_left_in_place_without_a_registry_row(
        self, backend, golden_repos_dir, tmp_path
    ):
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        component.import_files()
        markers = WriteModeMarkers(golden_repos_dir, metadata=component)
        markers.enter("repo", "/live", "exited-session")
        snapshot = markers.snapshot("repo")
        assert snapshot is not None
        assert markers.remove_if_unchanged("repo", snapshot)
        behind = datetime.now(timezone.utc) - timedelta(minutes=2)
        _write_file(
            golden_repos_dir / ".write_mode" / "repo.json",
            {
                "alias": "repo",
                "source_path": "/live",
                "owner_token": "other-session",
                "entered_at": behind.isoformat(),
            },
        )

        restart = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        assert not WriteModeMarkers(golden_repos_dir, metadata=restart).exists("repo")
        store = SqliteAliasLockStore(tmp_path / "locks")
        assert store.try_acquire("repo", WRITE_MODE_OWNER, owner_token="other-session")
        assert (
            restart.discard_legacy_marker_batch(
                restart.files.scan_marker_names(), _lease_probe(store)
            )
            == 0
        )
        assert (golden_repos_dir / ".write_mode" / "repo.json").exists()
        assert backend.get(KIND_WRITE_MODE, "repo") is None
        assert store.is_held("repo")

    def test_lease_probe_failure_keeps_the_file(self, backend, golden_repos_dir):
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        file = golden_repos_dir / ".write_mode" / "repo.json"
        _write_file(file, {"source_path": "/live", "owner_token": "some-session"})

        def unavailable(name: str, token: str) -> bool:
            raise OSError("lease store unavailable")

        assert (
            component.discard_legacy_marker_batch(
                component.files.scan_marker_names(), unavailable
            )
            == 1
        )
        assert file.exists()
        assert backend.get(KIND_WRITE_MODE, "repo") is None


# ---------------------------------------------------------------------------
# Write-mode markers
# ---------------------------------------------------------------------------


class TestWriteModeMarkersInRegistry:
    def test_enter_read_redirect_and_exit(self, metadata, backend, golden_repos_dir):
        markers = WriteModeMarkers(golden_repos_dir)
        manager = AliasManager(golden_repos_dir / "aliases")
        manager.create_alias("cidx-meta-global", "/s/meta/v_1")

        markers.enter("cidx-meta-global", "/live/cidx-meta", "write-mode-token")

        assert backend.get(KIND_WRITE_MODE, "cidx-meta")["source_path"] == (
            "/live/cidx-meta"
        )
        assert markers.exists("cidx-meta")
        assert manager.read_alias("cidx-meta-global") == "/live/cidx-meta"
        # read_pointer is never redirected (Bug #1567 Gap 1 hole B)
        assert manager.read_pointer("cidx-meta-global") == ("/s/meta/v_1", None)

        snapshot = markers.snapshot("cidx-meta")
        assert snapshot is not None
        assert markers.remove_if_unchanged("cidx-meta", snapshot)
        assert not markers.exists("cidx-meta-global")
        assert manager.read_alias("cidx-meta-global") == "/s/meta/v_1"

    def test_legacy_file_cannot_replace_the_registry_marker(
        self, backend, golden_repos_dir, tmp_path
    ):
        marker_file = golden_repos_dir / ".write_mode" / "catalog.json"
        _write_file(
            marker_file,
            {
                "alias": "catalog",
                "source_path": "/live",
                "owner_token": "legacy-session",
                "entered_at": "2099-01-01T00:00:00+00:00",
            },
        )
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        markers = WriteModeMarkers(golden_repos_dir, metadata=component)
        assert markers.snapshot("catalog") is None
        markers.enter("catalog", "/live-registry", "registry-session")
        store = SqliteAliasLockStore(tmp_path / "locks")
        assert store.try_acquire(
            "catalog", WRITE_MODE_OWNER, owner_token="legacy-session"
        )

        assert (
            component.discard_legacy_marker_batch(
                component.files.scan_marker_names(), _lease_probe(store)
            )
            == 0
        )
        assert marker_file.exists()
        snapshot = markers.snapshot("catalog")
        assert snapshot is not None and snapshot.document is not None
        assert snapshot.document["owner_token"] == "registry-session"

    def test_legacy_file_is_discarded_with_an_unrelated_lease(
        self, backend, golden_repos_dir, tmp_path
    ):
        component = ControlPlaneMetadata(golden_repos_dir, backend=backend)
        file = golden_repos_dir / ".write_mode" / "catalog.json"
        _write_file(file, {"source_path": "/live", "owner_token": "other-owner"})
        store = SqliteAliasLockStore(tmp_path / "locks")
        assert store.try_acquire(
            "catalog", WRITE_MODE_OWNER, owner_token="actual-owner"
        )

        assert (
            component.discard_legacy_marker_batch(
                component.files.scan_marker_names(), _lease_probe(store)
            )
            == 0
        )
        assert not file.exists()
        assert component.marker_snapshot("catalog") is None

    @pytest.mark.parametrize("source", ["registry", "files"])
    def test_exit_keeps_marker_replaced_after_read(
        self, backend, golden_repos_dir, source
    ):
        component = ControlPlaneMetadata(
            golden_repos_dir,
            backend=backend,
            settings=lambda: MetadataSettings(read_source=source),
        )
        markers = WriteModeMarkers(golden_repos_dir, metadata=component)
        alias = "repo-global"
        markers.enter(alias, "/live", "exiting-session")
        snapshot = markers.snapshot("repo")
        assert snapshot is not None and snapshot.document is not None
        component.put(
            KIND_WRITE_MODE,
            "repo",
            {**snapshot.document, "owner_token": "next-session"},
        )

        assert not markers.remove_if_unchanged("repo", snapshot)

        current = markers.get(alias)
        assert current is not None and current["owner_token"] == "next-session"
        assert backend.deleted_at(KIND_WRITE_MODE, "repo") is None


# ---------------------------------------------------------------------------
# Wiring, path matching, kinds
# ---------------------------------------------------------------------------


class TestWiring:
    def test_metadata_for_another_directory_is_files_only(self, metadata, tmp_path):
        assert metadata_for(metadata.golden_repos_dir) is metadata
        assert not metadata_for(tmp_path / "elsewhere").is_registry_backed

    def test_two_app_directories_keep_their_registry(self, metadata, tmp_path, backend):
        other = ControlPlaneMetadata(
            tmp_path / "other" / "golden-repos", backend=backend
        )
        with scoped_install(other):
            assert metadata_for(other.golden_repos_dir) is other
            assert metadata_for(metadata.golden_repos_dir) is metadata

    def test_metadata_for_matches_unnormalized_spelling(self, metadata):
        spelled = Path(str(metadata.golden_repos_dir) + "/./aliases/..")
        assert metadata_for(spelled) is metadata

    def test_existing_never_creates_the_directory_without_a_registry(self, tmp_path):
        assert AliasManager.existing(tmp_path / "nope" / "aliases") is None
        assert not (tmp_path / "nope").exists()

    def test_existing_is_available_with_registry_and_no_directory(
        self, metadata, golden_repos_dir
    ):
        assert AliasManager.existing(golden_repos_dir / "aliases") is not None

    def test_files_only_mode_is_the_old_behaviour(self, tmp_path):
        manager = AliasManager(tmp_path / "aliases")
        manager.create_alias(ALIAS, "/s/v_1")

        on_disk = json.loads((tmp_path / "aliases" / f"{ALIAS}.json").read_text())
        assert on_disk["target_path"] == "/s/v_1"

    def test_unknown_kind_is_refused(self):
        with pytest.raises(ValueError):
            metadata_table("not-a-kind")

    def test_unreadable_settings_fall_back_to_defaults(self, golden_repos_dir, backend):
        def broken() -> MetadataSettings:
            raise RuntimeError("config unavailable")

        component = ControlPlaneMetadata(
            golden_repos_dir, backend=backend, settings=broken
        )
        assert component.current_settings() == MetadataSettings()


class TestMarkerDeletePrecondition:
    def test_registry_delete_without_a_registry_is_refused_explicitly(
        self, golden_repos_dir
    ):
        files_only = ControlPlaneMetadata(golden_repos_dir)
        snapshot = MetadataSnapshot({"owner_token": "example-token"})

        with pytest.raises(ValueError):
            files_only.delete_marker_if_unchanged("example-repo", snapshot)
