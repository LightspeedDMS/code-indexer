"""unit tests for the FTS backfill policy + its POD_PULL build executor."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, TypedDict
from unittest.mock import Mock

import pytest

import code_indexer.server.services.fts_backfill.policy as policy_mod
from code_indexer.server.repositories import golden_repo_manager
from code_indexer.server.repositories.background_jobs import DuplicateJobError
from code_indexer.server.services.fts_backfill.policy import (
    FTS_BACKFILL_BUILD_OP,
    FtsBackfillPolicy,
    fts_backfill_build_executor,
)
from code_indexer.server.services.fts_index_builder import (
    FTS_INDEX_DIRNAME,
    FtsBuildOutcome,
    FtsBuildStatus,
)
from tests.utils.golden_repo_metadata_stores import golden_repo_metadata_store


def _repo(tmp_path: Path, *, fts: bool = False, skip: bool = False) -> Path:
    ci = tmp_path / ".code-indexer"
    ci.mkdir(parents=True)
    if fts:
        d = ci / FTS_INDEX_DIRNAME
        d.mkdir()
        (d / "meta.json").write_text("{}")
    if skip:
        (ci / "fts_backfill_no_files.skip").write_text("")
    return tmp_path


class _Submission(TypedDict):
    op: str
    fn: Callable[[], dict[str, Any]]
    repo_alias: str
    metadata: dict[str, Any]
    is_admin: bool
    submitter_username: str


class _BJM:
    def __init__(self, *, raise_dup: bool = False) -> None:
        self.raise_dup = raise_dup
        self.calls: list[_Submission] = []

    def submit_job(
        self,
        op: str,
        fn: Callable[[], dict[str, Any]],
        *,
        repo_alias: str,
        metadata: dict[str, Any],
        is_admin: bool,
        submitter_username: str,
    ) -> str:
        if self.raise_dup:
            raise DuplicateJobError(op, repo_alias, "existing")
        self.calls.append(
            {
                "op": op,
                "fn": fn,
                "repo_alias": repo_alias,
                "metadata": metadata,
                "is_admin": is_admin,
                "submitter_username": submitter_username,
            }
        )
        return "job-1"


def test_is_present_reflects_tantivy_index(tmp_path: Path) -> None:
    built = _repo(tmp_path / "a", fts=True)
    missing = _repo(tmp_path / "b", fts=False)
    p = FtsBackfillPolicy(_BJM())
    assert p.is_present(built) is True
    assert p.is_present(missing) is False


def test_eligibility_skips_no_files_marked_repo(tmp_path: Path) -> None:
    p = FtsBackfillPolicy(_BJM())
    eligible = _repo(tmp_path / "ok", fts=False)
    marked = _repo(tmp_path / "empty", fts=False, skip=True)
    assert p.eligibility(marked) is None  # permanent no-files skip
    meta = p.eligibility(eligible)
    assert meta == {"repo_path": str(eligible), "alias": "ok"}


def test_enqueue_submits_pod_pull_build_job(tmp_path: Path) -> None:
    bjm = _BJM()
    p = FtsBackfillPolicy(bjm)
    repo = tmp_path / "svc-api"
    meta = {"repo_path": str(repo), "alias": "svc-api"}
    p.enqueue("svc-api", repo, meta)
    assert len(bjm.calls) == 1
    call = bjm.calls[0]
    assert call["op"] == FTS_BACKFILL_BUILD_OP
    assert call["repo_alias"] == "svc-api"
    assert call["metadata"] == meta  # pod-pull reconstruction params
    assert call["is_admin"] is True


def test_enqueue_swallows_duplicate_job(tmp_path: Path) -> None:
    p = FtsBackfillPolicy(_BJM(raise_dup=True))
    # a build already pending/running for this repo -> benign, no raise
    p.enqueue("svc-api", tmp_path, {"repo_path": str(tmp_path), "alias": "svc-api"})


def test_executor_reconstructs_build_from_metadata_and_returns_status(
    tmp_path: Path, monkeypatch
) -> None:
    """The pod-pull executor rebuilds one repo purely from the row metadata and maps
    the FtsBuildOutcome to a serializable status dict. Config read is best-effort — a
    failure just leaves timeout unset (None), never blocks the build."""
    captured: dict[str, object] = {}

    class _Outcome:
        status = type("S", (), {"value": "rebuilt"})()
        alias = "svc-api"
        detail = "built"

    def fake_ensure(
        repo_path,
        *,
        alias,
        subprocess_env,
        timeout,
        local_content,
        defer_on_lock_conflict,
    ):
        assert defer_on_lock_conflict is True
        captured.update(
            repo_path=repo_path,
            alias=alias,
            timeout=timeout,
            local_content=local_content,
        )
        return _Outcome()

    monkeypatch.setattr(policy_mod, "ensure_fts_index", fake_ensure)

    result = fts_backfill_build_executor(
        {"repo_path": str(tmp_path / "svc-api"), "alias": "svc-api"}
    )

    assert captured["repo_path"] == Path(tmp_path / "svc-api")
    assert captured["alias"] == "svc-api"
    assert captured["local_content"] is False  # no registry: not local://
    assert result == {"status": "rebuilt", "alias": "svc-api", "detail": "built"}


@pytest.mark.parametrize(
    ("alias", "repo_url", "status", "refresh_expected"),
    [
        ("cidx-meta", None, FtsBuildStatus.REBUILT, True),
        ("notes", "local://notes", FtsBuildStatus.REBUILT, True),
        ("notes", "local://notes", FtsBuildStatus.PRESENT, False),
        ("notes", "local://notes", FtsBuildStatus.SKIPPED, False),
        ("notes", "local://notes", FtsBuildStatus.FAILED, False),
        ("svc-api", "git@example.com:org/svc-api.git", FtsBuildStatus.REBUILT, False),
    ],
)
def test_backfill_requests_refresh_after_build_for_trigger_only_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    alias: str,
    repo_url: str | None,
    status: FtsBuildStatus,
    refresh_expected: bool,
) -> None:
    scheduler = Mock()
    manager = SimpleNamespace(
        get_golden_repo=lambda alias: SimpleNamespace(repo_url=repo_url),
        _refresh_scheduler=scheduler,
    )
    monkeypatch.setattr(golden_repo_manager, "get_golden_repo_manager", lambda: manager)

    def build(*args: Any, **kwargs: Any) -> FtsBuildOutcome:
        scheduler.trigger_refresh_for_repo.assert_not_called()
        return FtsBuildOutcome(status, alias, "test outcome")

    monkeypatch.setattr(policy_mod, "ensure_fts_index", build)

    result = fts_backfill_build_executor(
        {"repo_path": str(tmp_path / alias), "alias": alias}
    )

    assert result["status"] == status.value
    if refresh_expected:
        scheduler.trigger_refresh_for_repo.assert_called_once_with(alias)
    else:
        scheduler.trigger_refresh_for_repo.assert_not_called()


def test_running_refresh_keeps_backfill_publication_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alias = "notes"
    global_alias = "notes-global"
    with golden_repo_metadata_store("sqlite", tmp_path) as metadata:
        submit = Mock(
            side_effect=DuplicateJobError("global_repo_refresh", global_alias, "job-1")
        )
        manager = SimpleNamespace(
            get_golden_repo=lambda alias: SimpleNamespace(repo_url="local://notes"),
            _refresh_scheduler=SimpleNamespace(
                trigger_refresh_for_repo=submit, golden_repo_metadata=metadata
            ),
        )
        monkeypatch.setattr(
            golden_repo_manager, "get_golden_repo_manager", lambda: manager
        )
        monkeypatch.setattr(
            policy_mod,
            "ensure_fts_index",
            lambda *args, **kwargs: FtsBuildOutcome(FtsBuildStatus.REBUILT, alias, ""),
        )

        fts_backfill_build_executor(
            {"repo_path": str(tmp_path / alias), "alias": alias}
        )

        submit.assert_called_once_with(alias)
        state = metadata.get_refresh_failure_backoff_state(global_alias)
        assert state is not None
        assert state["pending_trigger"] is True
        assert state["owed_retry_count"] == 1
        assert state["consecutive_failure_count"] == 0


@pytest.mark.slow
@pytest.mark.parametrize("stage", ["sweep", "dispatch", "cli"])
def test_backfill_defers_held_index_lock_and_builds_on_next_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stage: str,
) -> None:
    import subprocess
    from functools import partial

    from code_indexer.config import Config, ConfigManager
    from code_indexer.server.services.fts_index_builder import ensure_fts_index
    from code_indexer.server.services.fts_backfill.sweep import run_fts_backfill_cycle
    from code_indexer.services.indexing_lock import create_indexing_lock

    golden = tmp_path / "golden"
    repo = _repo(golden / "svc-api")
    ci = repo / ".code-indexer"
    ConfigManager(ci / "config.json").save(Config(codebase_dir=repo))
    (repo / "main.py").write_text("def answer():\n    return 42\n")
    manager = SimpleNamespace(
        golden_repos_dir=golden,
        get_golden_repo=lambda alias: None,
        job_tracker=None,
    )
    monkeypatch.setattr(golden_repo_manager, "get_golden_repo_manager", lambda: manager)
    jobs = _BJM()

    def tick():
        return run_fts_backfill_cycle(
            manager, jobs, batch_size=1, cooldown_seconds=3600
        )

    index_dir = ci / FTS_INDEX_DIRNAME

    def build_index(*args: Any, **kwargs: Any) -> FtsBuildOutcome:
        index_dir.mkdir()
        (index_dir / "meta.json").write_text("{}")
        return FtsBuildOutcome(FtsBuildStatus.REBUILT, "svc-api", "built")

    build = Mock(side_effect=build_index)
    if stage != "cli":
        monkeypatch.setattr(policy_mod, "ensure_fts_index", build)

    if stage == "sweep":
        with create_indexing_lock(ci) as lock:
            lock.acquire(str(repo))
            counts = tick()
            assert counts.errors == counts.enqueued == 0
            assert not jobs.calls

            index_dir.mkdir()
            marker = index_dir / "meta.json"
            marker.write_text("{}")
            with monkeypatch.context() as scoped:
                freshness = Mock(return_value=False)
                scoped.setattr(policy_mod, "build_commit_is_current", freshness)
                assert tick().enqueued == 0
                freshness.assert_called_once_with(repo, index_dir)
            marker.unlink()
            index_dir.rmdir()
    else:
        assert tick().enqueued == 1
        run_queued = jobs.calls.pop()["fn"]
        if stage == "dispatch":
            with create_indexing_lock(ci) as lock:
                lock.acquire(str(repo))
                deferred = run_queued()
        else:

            def launch_after_lock_acquired(cmd, *, empty: bool, **kwargs):
                with create_indexing_lock(ci) as lock:
                    lock.acquire(str(repo))
                    source = repo / "main.py"
                    parked = tmp_path / source.name
                    if empty:
                        source.rename(parked)
                    try:
                        return subprocess.run(cmd, **kwargs)
                    finally:
                        if empty:
                            parked.rename(source)

            with monkeypatch.context() as scoped:
                for empty in (False, True):
                    scoped.setattr(
                        policy_mod,
                        "ensure_fts_index",
                        partial(
                            ensure_fts_index,
                            runner=partial(launch_after_lock_acquired, empty=empty),
                        ),
                    )
                    deferred = run_queued()
                    assert deferred["status"] == "deferred"
        assert deferred["status"] == "deferred"

    build.assert_not_called()
    assert not (ci / "fts_backfill_no_files.skip").exists()
    assert not (ci / FtsBackfillPolicy.attempt_marker).exists()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert tick().enqueued == 1
    outcome = jobs.calls.pop()["fn"]()
    assert outcome["status"] == "rebuilt"
    assert (index_dir / "meta.json").is_file()
    assert tick().enqueued == 0
    if stage != "cli":
        build.assert_called_once()


@pytest.mark.parametrize(
    ("operation", "writer_alias", "pod_pull"),
    [
        ("add_golden_repo", "svc-api", False),
        ("global_repo_refresh", "svc-api-global", True),
        ("add_index_fts_semantic", "svc-api", True),
    ],
)
def test_active_index_writer_defers_sweep_and_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    operation: str,
    writer_alias: str,
    pod_pull: bool,
) -> None:
    from code_indexer.server.services.fts_backfill.sweep import run_fts_backfill_cycle
    from code_indexer.server.services.job_tracker import JobTracker
    from code_indexer.server.services.pod_pull_dispatch import build_index_dispatch
    from code_indexer.server.storage.database_manager import DatabaseSchema
    from code_indexer.server.storage.sqlite_backends.background_jobs_backend import (
        BackgroundJobsSqliteBackend,
    )

    db_path = str(tmp_path / "jobs.db")
    DatabaseSchema(db_path=db_path).initialize_database()
    backend = BackgroundJobsSqliteBackend(db_path)
    caller = JobTracker(db_path, storage_backend=backend)
    other_worker = JobTracker(db_path, storage_backend=backend)
    golden = tmp_path / "golden"
    repo = _repo(golden / "svc-api")
    manager = SimpleNamespace(
        golden_repos_dir=golden,
        get_golden_repo=lambda alias: None,
        job_tracker=caller,
    )
    monkeypatch.setattr(golden_repo_manager, "get_golden_repo_manager", lambda: manager)
    jobs = _BJM()
    build = Mock(
        return_value=FtsBuildOutcome(FtsBuildStatus.REBUILT, "svc-api", "built")
    )
    monkeypatch.setattr(policy_mod, "ensure_fts_index", build)

    def tick():
        return run_fts_backfill_cycle(
            manager, jobs, batch_size=1, cooldown_seconds=3600
        )

    other_worker.register_job_if_no_conflict(
        job_id="unrelated-job",
        operation_type="add_golden_repo",
        username="fixture",
        repo_alias="other-alias",
    )
    other_worker.register_job_if_no_conflict(
        job_id="query-job",
        operation_type="semantic_query",
        username="fixture",
        repo_alias="svc-api",
    )
    assert tick().enqueued == 1
    queued = jobs.calls.pop()
    other_worker.register_job_if_no_conflict(
        job_id="writer-job",
        operation_type=operation,
        username="fixture",
        repo_alias=writer_alias,
    )

    if pod_pull:
        dispatch = build_index_dispatch(manager)[FTS_BACKFILL_BUILD_OP]
        outcome = dispatch(queued["metadata"], Mock(), "fts-job")
    else:
        outcome = queued["fn"]()
    assert outcome == {
        "status": "deferred",
        "alias": "svc-api",
        "detail": "active repository job",
    }
    build.assert_not_called()
    assert not (repo / ".code-indexer" / FtsBackfillPolicy.attempt_marker).exists()
    counts = tick()
    assert counts.enqueued == counts.errors == 0
    writer = caller.get_job("writer-job")
    assert writer is not None and writer.status == "pending"
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]

    other_worker.complete_job("writer-job", result={})
    assert tick().enqueued == 1
    assert jobs.calls.pop()["fn"]()["status"] == "rebuilt"
    build.assert_called_once()


def test_fresh_fleet_does_not_read_active_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from code_indexer.server.services.fts_backfill.sweep import run_fts_backfill_cycle
    from code_indexer.server.services.index_freshness import BUILD_COMMIT_MARKER
    from code_indexer.server.services.job_tracker import JobTracker
    from code_indexer.server.storage.database_manager import DatabaseSchema
    from code_indexer.server.storage.sqlite_backends.background_jobs_backend import (
        BackgroundJobsSqliteBackend,
    )

    db_path = str(tmp_path / "jobs.db")
    DatabaseSchema(db_path=db_path).initialize_database()
    backend = BackgroundJobsSqliteBackend(db_path)
    tracker = JobTracker(db_path, storage_backend=backend)
    tracker_read = Mock(wraps=tracker.has_active_repo_job)
    monkeypatch.setattr(tracker, "has_active_repo_job", tracker_read)
    golden = tmp_path / "golden"
    commit = "a" * 40
    for number in range(900):
        repo = _repo(golden / f"repo-{number}", fts=True)
        git = repo / ".git"
        git.mkdir()
        (git / "HEAD").write_text(commit)
        (repo / ".code-indexer" / FTS_INDEX_DIRNAME / BUILD_COMMIT_MARKER).write_text(
            commit
        )
    manager = SimpleNamespace(golden_repos_dir=golden, job_tracker=tracker)
    jobs = _BJM()

    counts = run_fts_backfill_cycle(manager, jobs, batch_size=2, cooldown_seconds=3600)

    assert counts.scanned == counts.present == 900
    assert counts.errors == 0
    assert counts.enqueued == 0
    assert tracker_read.call_count == 0
