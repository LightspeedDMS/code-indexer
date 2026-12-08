"""The X-Ray store leaves backup publication to the locked catalog refresh."""

from pathlib import Path
from typing import Iterator

import pytest

from code_indexer.server.storage.sqlite_backends.golden_repo_metadata_backend import (
    GoldenRepoMetadataSqliteBackend,
)
from tests.unit.global_repos.test_catalog_backup_sync_under_publish_lock import (
    LOCK_KINDS,
    _backed_up_catalog,
    _backup_enabled,
    META_ALIAS,
    _git_out,
    _use_lock_store,
    _xray_writer,
)
from tests.utils.golden_repo_metadata_stores import golden_repo_metadata_store
from tests.utils.refresh_fatal_store_harness import RecordingJobManager, build_harness


@pytest.fixture
def catalog_metadata(tmp_path: Path) -> Iterator[GoldenRepoMetadataSqliteBackend]:
    with golden_repo_metadata_store("sqlite", tmp_path) as backend:
        assert isinstance(backend, GoldenRepoMetadataSqliteBackend)
        yield backend


@pytest.mark.slow
@LOCK_KINDS
def test_xray_pattern_store_leaves_the_backup_push_to_the_refresh(
    tmp_path: Path,
    catalog_metadata: GoldenRepoMetadataSqliteBackend,
    monkeypatch: pytest.MonkeyPatch,
    lock_kind: str,
) -> None:
    from code_indexer.global_repos import refresh_scheduler as scheduler_module

    harness = build_harness(tmp_path, catalog_metadata, snapshot_mode="clean")
    _use_lock_store(harness, lock_kind, tmp_path)
    scheduler = harness.scheduler
    origin = tmp_path / "cidx-meta-backup.git"
    meta = _backed_up_catalog(harness, origin)
    origin_before = _git_out(origin, "rev-parse", "HEAD")
    local_before = _git_out(meta, "rev-parse", "HEAD")
    pattern = "xray-patterns/__any__/test-pattern.yaml"
    # records the refresh the store requests instead of running it in process
    jobs = RecordingJobManager()
    monkeypatch.setattr(scheduler, "background_job_manager", jobs)

    with _backup_enabled(tmp_path, origin):
        # the pattern store must see the same (enabled) backup config
        monkeypatch.setattr(
            "code_indexer.server.services.config_service.get_config_service",
            scheduler_module.get_config_service,
        )
        assert _xray_writer(scheduler, meta, tmp_path)() == ""
        assert jobs.submitted == [META_ALIAS]
        assert _git_out(meta, "rev-parse", "HEAD") != local_before
        assert pattern in _git_out(meta, "ls-files").splitlines()
        assert _git_out(origin, "rev-parse", "HEAD") == origin_before, (
            "the pattern store ran a backup push of its own"
        )

        scheduler._execute_refresh(META_ALIAS)

    assert _git_out(origin, "rev-parse", "HEAD") == _git_out(meta, "rev-parse", "HEAD")
    assert pattern in _git_out(origin, "ls-tree", "-r", "--name-only", "HEAD")
