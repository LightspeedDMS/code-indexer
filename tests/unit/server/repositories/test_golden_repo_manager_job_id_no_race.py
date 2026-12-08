from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any, Protocol, cast
from unittest.mock import Mock, patch

import pytest

from code_indexer.server.repositories.golden_repo_manager import GoldenRepoManager
from code_indexer.server.utils.config_manager import ServerConfig


class _ProgressCallback(Protocol):
    def __call__(
        self, progress: int, phase: str | None = None, detail: str | None = None
    ) -> None: ...


class _GoldenRepoWorker(Protocol):
    def __call__(
        self,
        progress_callback: _ProgressCallback | None = None,
        job_id: str | None = None,
    ) -> dict[str, Any]: ...


class _WorkerCapture(Protocol):
    _captured_workers: list[_GoldenRepoWorker]


def _manager_for_add_golden_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> GoldenRepoManager:
    m = GoldenRepoManager(data_dir=str(tmp_path))
    m._git_backend = Mock()
    m._git_backend.owns_credentials = False
    captured: list[_GoldenRepoWorker] = []

    def _capture(
        operation_type: str,
        func: _GoldenRepoWorker,
        submitter_username: str,
        **kwargs: Any,
    ) -> str:
        captured.append(func)
        return "submitted-job-id"

    m.background_job_manager = Mock()
    m.background_job_manager.submit_job.side_effect = _capture
    cast(_WorkerCapture, m)._captured_workers = captured
    execute_work = Mock(return_value={"success": True})
    monkeypatch.setattr(m, "_validate_git_repository", Mock(return_value=True))
    monkeypatch.setattr(m, "execute_add_golden_repo_work", execute_work)
    return m


class TestAddGoldenRepoJobIdReachesExecuteWorkWithoutHolder:
    def test_closure_declares_job_id_directly_not_via_holder(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        """Regression guard for the racy pattern itself: the closure must
        accept job_id as a normal parameter (so BackgroundJobManager's
        inspect.signature()-based injection finds it), not read it from a
        mutable holder populated after submit_job() returns."""
        m = _manager_for_add_golden_repo(tmp_path, monkeypatch)
        workers = cast(_WorkerCapture, m)._captured_workers

        m.add_golden_repo(
            submitter_username="admin",
            repo_url="https://example.com/repo.git",
            alias="race-fix-1",
        )

        assert len(workers) == 1
        worker = workers[0]
        assert "job_id" in inspect.signature(worker).parameters

    def test_closure_forwards_explicit_job_id_to_execute_work(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        m = _manager_for_add_golden_repo(tmp_path, monkeypatch)
        workers = cast(_WorkerCapture, m)._captured_workers
        execute_work = cast(Mock, m.execute_add_golden_repo_work)

        m.add_golden_repo(
            submitter_username="admin",
            repo_url="https://example.com/repo.git",
            alias="race-fix-2",
        )

        worker = workers[0]
        # Simulate BackgroundJobManager._execute_job's auto-injection: the
        # real job_id arrives as a kwarg on the SAME call that runs the
        # closure -- not via a separately-populated mutable holder.
        worker(progress_callback=None, job_id="race-test-job-77")

        assert execute_work.call_args.kwargs["job_id"] == "race-test-job-77"

    def test_closure_forwards_none_when_no_job_id_injected(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        """CLI/solo-mode-like invocation with no job_id kwarg at all must not
        raise -- job_id stays optional."""
        m = _manager_for_add_golden_repo(tmp_path, monkeypatch)
        workers = cast(_WorkerCapture, m)._captured_workers
        execute_work = cast(Mock, m.execute_add_golden_repo_work)

        m.add_golden_repo(
            submitter_username="admin",
            repo_url="https://example.com/repo.git",
            alias="race-fix-3",
        )

        worker = workers[0]
        worker()

        assert execute_work.call_args.kwargs["job_id"] is None


def _make_add_indexes_manager(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    temporal_options: dict[str, Any] | None = None,
) -> tuple[GoldenRepoManager, Path]:
    """Build a minimal GoldenRepoManager with a real repo_path on disk.

    Mirrors test_golden_repo_manager_add_indexes_temporal_pg_env_wiring_1313.py's
    construction style.
    """
    manager = GoldenRepoManager.__new__(GoldenRepoManager)

    repo_path = tmp_path / "golden-repos" / "test-repo"
    (repo_path / ".code-indexer" / "index").mkdir(parents=True, exist_ok=True)

    manager.data_dir = str(tmp_path)
    manager.golden_repos_dir = str(tmp_path / "golden-repos")

    golden_repo = Mock()
    golden_repo.alias = "test-repo"
    golden_repo.clone_path = str(repo_path)
    golden_repo.temporal_options = temporal_options or {}
    golden_repo.enable_temporal = False

    manager.golden_repos = {"test-repo": golden_repo}
    monkeypatch.setattr(
        manager, "get_actual_repo_path", Mock(return_value=str(repo_path))
    )
    manager._sqlite_backend = Mock()
    manager._sqlite_backend.update_enable_temporal = Mock(return_value=True)
    manager._sqlite_backend.get_repo = Mock(
        return_value={
            "alias": golden_repo.alias,
            "repo_url": "https://example.com/test-repo.git",
            "default_branch": "main",
            "clone_path": golden_repo.clone_path,
            "created_at": "2026-01-01T00:00:00+00:00",
            "enable_temporal": golden_repo.enable_temporal,
            "temporal_options": golden_repo.temporal_options,
            "category_id": None,
            "category_auto_assigned": False,
        }
    )
    # ^ invariant partial GoldenRepoManager = storage backend uninitialized
    monkeypatch.setattr(manager, "_global_repos_backend", Mock(), raising=False)

    captured_workers: list[_GoldenRepoWorker] = []

    def capture_worker(
        operation_type: str,
        func: _GoldenRepoWorker,
        submitter_username: str,
        **kwargs: Any,
    ) -> str:
        captured_workers.append(func)
        return "job-add-indexes-test"

    manager.background_job_manager = Mock()
    manager.background_job_manager.submit_job.side_effect = capture_worker
    cast(_WorkerCapture, manager)._captured_workers = captured_workers
    manager._refresh_scheduler = None

    return manager, repo_path


def _mock_subprocess_run(command, **kwargs):
    return Mock(returncode=0, stdout="", stderr="")


class TestAddIndexesToGoldenRepoJobIdReachesEmbedStatsEnvWithoutHolder:
    def test_closure_declares_job_id_directly_not_via_holder(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        manager, _ = _make_add_indexes_manager(tmp_path, monkeypatch)
        workers = cast(_WorkerCapture, manager)._captured_workers

        manager.add_indexes_to_golden_repo(
            submitter_username="admin", alias="test-repo", index_types=["semantic"]
        )

        assert len(workers) == 1
        worker = workers[0]
        assert "job_id" in inspect.signature(worker).parameters

    def test_explicit_job_id_reaches_embedding_stats_child_env(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        from code_indexer.server.storage.postgres.embedding_stats_child_wiring import (
            EMBEDDING_STATS_JOB_ID_ENV,
        )

        manager, _ = _make_add_indexes_manager(tmp_path, monkeypatch)
        workers = cast(_WorkerCapture, manager)._captured_workers
        server_config = ServerConfig(
            server_dir="/opt/cidx-server", storage_mode="sqlite"
        )

        calls: list = []

        def _fake_run_with_popen_progress(*, command, phase_name, env=None, **kwargs):
            calls.append({"phase_name": phase_name, "env": env})
            return 100

        with (
            patch(
                "code_indexer.server.repositories.golden_repo_manager.subprocess.run",
                side_effect=_mock_subprocess_run,
            ),
            patch(
                "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                side_effect=_fake_run_with_popen_progress,
            ),
            patch(
                "code_indexer.server.services.config_service.get_config_service"
            ) as mock_get_cfg_svc,
        ):
            mock_get_cfg_svc.return_value.get_config.return_value = server_config

            manager.add_indexes_to_golden_repo(
                submitter_username="admin", alias="test-repo", index_types=["semantic"]
            )
            assert len(workers) == 1
            # Simulate BackgroundJobManager._execute_job's auto-injection.
            workers[0](progress_callback=None, job_id="race-test-job-99")

        by_phase = {c["phase_name"]: c["env"] for c in calls}
        semantic_env = by_phase["semantic"]
        assert semantic_env is not None
        assert semantic_env[EMBEDDING_STATS_JOB_ID_ENV] == "race-test-job-99", (
            "the related change review fix regression: job_id passed to the closure "
            "must reach the child cidx index subprocess env for embed-stats "
            "correlation -- this is exactly what the removed racy "
            "_job_id_holder pattern was trying (unsafely) to achieve"
        )
