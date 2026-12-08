"""The dependency-map repair (the Web repair route and the scheduled
auto-repair both run ``_repair_execute``) writes cidx-meta only under
catalog admission as the dependency map: under an exclusive holder (write
mode) it refuses before writing anything; with the catalog free it holds the
cidx-meta write lock as the dependency map while it rewrites the map, then
releases it and requests the catalog refresh.

Real components: the real repair executor, health detector and index
regenerator over a real dependency-map directory, the real RefreshScheduler
and its lock (file lock, SQLite and, with TEST_POSTGRES_DSN, PostgreSQL
alias-lock stores). The executor builder is replaced only to skip the
Claude dispatcher and server config it would otherwise wire.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, List, NamedTuple

import pytest

from code_indexer.global_repos.refresh_scheduler import RefreshScheduler
from cidx_depmap.server.dep_map_health_detector import DepMapHealthDetector
from cidx_depmap.server.dep_map_index_regenerator import IndexRegenerator
from cidx_depmap.server.dep_map_repair_executor import DepMapRepairExecutor
from code_indexer.server.services.job_tracker import JobTracker
from code_indexer.server.storage.database_manager import (
    DatabaseSchema,
)
from code_indexer.server.storage.sqlite_backends.dependency_map_tracking_backend import (
    DependencyMapTrackingBackend,
)
from cidx_depmap.server.web import routes as dependency_map_routes
from tests.unit.server.services.test_dep_map_repair_json_backfill import (
    _make_domain_md,
    _make_domains_json,
)
from tests.utils.catalog_lock_schedulers import (
    CATALOG,
    CATALOG_LOCK_KINDS,
    catalog_lock_scheduler,
)
from tests.utils.live_pg import live_pg_dsn

DOMAINS = ["example-domain-a", "example-domain-b"]
REPAIR_JOB_ID = "repair"


def _stub_repair_executor(monkeypatch: pytest.MonkeyPatch) -> IndexRegenerator:
    regenerator = IndexRegenerator()
    executor = DepMapRepairExecutor(
        health_detector=DepMapHealthDetector(), index_regenerator=regenerator
    )
    monkeypatch.setattr(
        dependency_map_routes, "_build_repair_executor", lambda *args: executor
    )
    monkeypatch.setattr(dependency_map_routes, "_get_known_repo_names", lambda: None)
    return regenerator


class _RepairJob(NamedTuple):
    output_dir: Path
    service: SimpleNamespace
    db_path: str
    tracker: JobTracker
    tracking: DependencyMapTrackingBackend
    regenerator: IndexRegenerator

    def execute(self) -> None:
        dependency_map_routes._execute_repair_body(
            REPAIR_JOB_ID,
            self.output_dir,
            self.tracking,
            self.tracker,
            None,
            self.service,
        )


def _repair_job(
    scheduler: RefreshScheduler,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> _RepairJob:
    db_path = str(tmp_path / "status.db")
    DatabaseSchema(db_path).initialize_database()
    tracker = JobTracker(db_path)
    tracker.register_job(
        REPAIR_JOB_ID, "dependency_map_repair", username="system", repo_alias="server"
    )
    regenerator = _stub_repair_executor(monkeypatch)
    return _RepairJob(
        _dependency_map(scheduler),
        SimpleNamespace(_refresh_scheduler=scheduler),
        db_path,
        tracker,
        DependencyMapTrackingBackend(db_path),
        regenerator,
    )


@pytest.fixture(params=CATALOG_LOCK_KINDS)
def scheduler(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[RefreshScheduler]:
    real = catalog_lock_scheduler(str(request.param), tmp_path)
    triggered: List[str] = []

    def _trigger(self: Any, alias: str, *a: Any, **k: Any) -> str:
        triggered.append(alias)
        return "job-1"

    monkeypatch.setattr(RefreshScheduler, "trigger_refresh_for_repo", _trigger)
    real.triggered = triggered  # type: ignore[attr-defined]
    yield real


def _dependency_map(scheduler: RefreshScheduler) -> Path:
    output_dir = Path(scheduler.golden_repos_dir) / CATALOG / "dependency-map"
    output_dir.mkdir(parents=True)
    for name in DOMAINS:
        _make_domain_md(output_dir, name, description=f"About {name}")
    _make_domains_json(output_dir, DOMAINS, with_metadata=True)
    return output_dir


def _repair(scheduler: RefreshScheduler, output_dir: Path) -> bool:
    service = SimpleNamespace(_refresh_scheduler=scheduler, _job_tracker=None)
    success, _ = dependency_map_routes._repair_execute(service, output_dir, None)
    return success


@pytest.fixture
def repair_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_repair_executor(monkeypatch)


@pytest.mark.usefixtures("repair_executor")
def test_repair_under_write_mode_writes_nothing(scheduler: RefreshScheduler) -> None:
    output_dir = _dependency_map(scheduler)
    locks = scheduler.write_lock_manager
    assert locks.acquire(CATALOG, owner_name="mcp_write_mode")
    try:
        assert _repair(scheduler, output_dir) is False
        assert not (output_dir / "_index.md").exists(), "repaired under write mode"
        info = locks.get_lock_info(CATALOG)
        assert info and info["owner"] == "mcp_write_mode"
    finally:
        assert locks.release(CATALOG, owner_name="mcp_write_mode")


@pytest.mark.usefixtures("repair_executor")
def test_repair_holds_the_catalog_lock_as_the_dependency_map(
    scheduler: RefreshScheduler, monkeypatch: pytest.MonkeyPatch
) -> None:
    output_dir = _dependency_map(scheduler)
    holders: List[Any] = []
    real_regenerate = IndexRegenerator.regenerate

    def _observed(self: IndexRegenerator, out: Path) -> Path:
        info = scheduler.write_lock_manager.get_lock_info(CATALOG)
        holders.append(info["owner"] if info else None)
        return real_regenerate(self, out)

    monkeypatch.setattr(IndexRegenerator, "regenerate", _observed)

    assert _repair(scheduler, output_dir) is True

    assert (output_dir / "_index.md").exists()
    assert holders and set(holders) == {"dependency_map_service"}, (
        f"the map was rewritten without the catalog lock: {holders}"
    )
    assert scheduler.write_lock_manager.get_lock_info(CATALOG) is None
    assert scheduler.triggered == ["cidx-meta-global"], "no catalog refresh"  # type: ignore[attr-defined]


@pytest.mark.usefixtures("repair_executor")
def test_repair_under_a_cooperative_holder_writes_nothing(
    scheduler: RefreshScheduler, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    output_dir = _dependency_map(scheduler)
    locks = scheduler.write_lock_manager
    assert locks.acquire(CATALOG, owner_name="refresh_scheduler")
    try:
        with caplog.at_level(logging.ERROR):
            assert _repair(scheduler, output_dir) is False
        assert not (output_dir / "_index.md").exists(), "piggybacked a repair"
        assert "busy" in caplog.text, caplog.text
        assert scheduler.triggered == []  # type: ignore[attr-defined]
        info = locks.get_lock_info(CATALOG)
        assert info and info["owner"] == "refresh_scheduler"
    finally:
        assert locks.release(CATALOG, owner_name="refresh_scheduler")


def test_index_is_put_in_place_whole_at_the_catalog_mode(tmp_path: Path) -> None:
    output_dir = tmp_path / CATALOG / "dependency-map"
    output_dir.mkdir(parents=True)
    for name in DOMAINS:
        _make_domain_md(output_dir, name, description=f"About {name}")
    _make_domains_json(output_dir, DOMAINS, with_metadata=True)
    index = output_dir / "_index.md"
    index.write_text("old index\n")
    reader_view = tmp_path / "reader-view"
    os.link(index, reader_view)
    previous_umask = os.umask(0o077)
    try:
        IndexRegenerator().regenerate(output_dir)
    finally:
        os.umask(previous_umask)

    assert "example-domain-a" in index.read_text()
    assert reader_view.read_text() == "old index\n", "rewritten in place"
    assert stat.S_IMODE(index.stat().st_mode) == 0o644
    assert sorted(p.name for p in output_dir.iterdir() if p.name.startswith(".")) == []


@pytest.mark.parametrize("has_tracking_row", [False, True])
def test_rejected_worker_only_fails_its_own_job(
    scheduler: RefreshScheduler,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    has_tracking_row: bool,
) -> None:
    repair = _repair_job(scheduler, tmp_path, monkeypatch)

    def persisted_tracking() -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(repair.db_path)) as conn:
            return conn.execute(
                "SELECT status, error_message FROM dependency_map_tracking"
            ).fetchall()

    if has_tracking_row:
        repair.tracking.get_tracking()
        repair.tracking.update_tracking(status="running", error_message=None)
    before = persisted_tracking()
    locks = scheduler.write_lock_manager
    assert locks.acquire(CATALOG, owner_name="dependency_map_service")
    try:
        repair.execute()
        assert persisted_tracking() == before
        job = repair.tracker.get_job(REPAIR_JOB_ID)
        assert job is not None and job.status == "failed"
        assert job.error == "Repair failed"
        assert not (repair.output_dir / "_index.md").exists()
    finally:
        assert locks.release(CATALOG, owner_name="dependency_map_service")


@pytest.mark.parametrize("scenario", ["success", "map_failure", "detector_exception"])
def test_repair_keeps_one_terminal_outcome_when_postgres_release_times_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scenario: str,
) -> None:
    dsn = live_pg_dsn()
    import psycopg

    scheduler = catalog_lock_scheduler("postgres", tmp_path)
    repair = _repair_job(scheduler, tmp_path, monkeypatch)
    monkeypatch.setattr(scheduler, "trigger_refresh_for_repo", lambda alias: "refresh")
    regenerate = repair.regenerator.regenerate
    index = repair.output_dir / "_index.md"
    repair_error = OSError("could not detect map health")

    with psycopg.connect(dsn) as blocker:

        def lock_lease() -> None:
            lease = blocker.execute(
                "SELECT operation FROM golden_repo_alias_locks "
                "WHERE lock_key = %s FOR UPDATE",
                (CATALOG,),
            ).fetchone()
            assert lease == ("dependency_map_service",)

        def regenerate_and_lock_lease(out: Path) -> Path:
            lock_lease()
            if scenario == "map_failure":
                index.mkdir()
            return regenerate(out)

        def fail_detection(*args: object, **kwargs: object) -> None:
            lock_lease()
            raise repair_error

        if scenario == "detector_exception":
            monkeypatch.setattr(DepMapHealthDetector, "detect", fail_detection)
        else:
            monkeypatch.setattr(
                repair.regenerator, "regenerate", regenerate_and_lock_lease
            )
        try:
            with caplog.at_level(logging.WARNING):
                repair.execute()

            assert "canceling statement due to lock timeout" in caplog.text
            assert index.is_file() == (scenario == "success")
            assert index.is_dir() == (scenario == "map_failure")
            with closing(sqlite3.connect(repair.db_path)) as conn:
                job = conn.execute(
                    "SELECT status, error FROM background_jobs WHERE job_id = ?",
                    (REPAIR_JOB_ID,),
                ).fetchone()
                shared = conn.execute(
                    "SELECT status, error_message FROM dependency_map_tracking"
                ).fetchone()
            assert job == shared
            assert job == (
                ("completed", None)
                if scenario == "success"
                else ("failed", "Repair failed")
            )
            if scenario == "detector_exception":
                assert str(repair_error) in caplog.text
                assert any(
                    record.name == dependency_map_routes.__name__
                    and record.exc_info is not None
                    and record.exc_info[1] is repair_error
                    for record in caplog.records
                )
        finally:
            blocker.rollback()
            assert scheduler.release_write_lock(CATALOG, "dependency_map_service")
