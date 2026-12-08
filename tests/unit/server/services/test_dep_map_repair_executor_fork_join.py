"""
RED-phase unit tests for Story #876 Phase B-2 Deliverable 2.

DepMapRepairExecutor MUST fork the repair run into two independent branches:
  Branch A (dep_map): existing phases 0->5 over HealthReport.anomalies.
  Branch B (lifecycle): LifecycleBatchRunner.run_with_failure_details(aliases, parent_job_id).

Progress is reported per branch (NO unified overall_percent).  The executor
emits at least one progress event whose numeric value is the branch-separated
sentinel (``BRANCH_PROGRESS_SENTINEL``) and whose ``info`` payload is a JSON
object with top-level keys ``dep_map`` and ``lifecycle``.  Lifecycle-branch
failures MUST be captured in ``RepairResult.errors`` without swallowing the
dep_map branch.

MOCK BOUNDARY MAP
-----------------
  REAL   : DepMapRepairExecutor, DepMapHealthDetector, IndexRegenerator,
           HealthReport, RepairResult, filesystem output_dir.
  MOCKED : LifecycleBatchRunner -- patched at the executor's USE-SITE
           (``_RUNNER_PATCH_TARGET`` below), never at its import source.

Test discipline
---------------
  * Each test body <= 30 lines.
  * All setup through helpers in ``_fork_join_fixtures``.
  * No inline magic numbers -- use ``BRANCH_PROGRESS_SENTINEL`` via helpers.
  * No inline executor construction -- use ``_make_skip_executor`` or
    ``_make_wired_executor``.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

from cidx_depmap.server.dep_map_health_detector import Anomaly
from cidx_depmap.server.dep_map_repair_executor import RepairResult
from cidx_depmap.server.dependency_map_service import DependencyMapService
from code_indexer.server.services.job_tracker import JobTracker
from code_indexer.server.storage.database_manager import DatabaseSchema
from code_indexer.server.storage.sqlite_backends.dependency_map_tracking_backend import (
    DependencyMapTrackingBackend,
)

from tests.unit.server.services._fork_join_fixtures import (
    EMPTY_LIFECYCLE,
    MISSING_INDEX_ANOMALY_TYPE,
    MULTI_LIFECYCLE,
    SINGLE_LIFECYCLE,
    _assert_graceful_skip_result,
    _branch_progress_events,
    _capture_progress,
    _make_golden_repos_dir,
    _make_skip_executor,
    _make_wired_executor,
    _setup_lifecycle_context,
)


# Mock-at-USE-SITE target.  LifecycleBatchRunner is imported INTO the
# executor module for its fork/join branch B; patching at the symbol's
# original source would leak the patch across unrelated consumers.
_RUNNER_PATCH_TARGET: str = (
    "cidx_depmap.server.dep_map_repair_executor.LifecycleBatchRunner"
)


# ---------------------------------------------------------------------------
# (a) Combined work: both branches run
# ---------------------------------------------------------------------------


def test_fork_join_spawns_both_branches_when_both_have_work(tmp_path: Path) -> None:
    """Anomalies + lifecycle both non-empty -> both branches execute."""
    output_dir, report = _setup_lifecycle_context(
        tmp_path,
        lifecycle=MULTI_LIFECYCLE,
        anomalies=[Anomaly(type=MISSING_INDEX_ANOMALY_TYPE)],
    )
    golden_repos_dir = _make_golden_repos_dir(tmp_path)

    with patch(_RUNNER_PATCH_TARGET) as mock_runner_cls:
        mock_runner_cls.return_value.run_with_failure_details.return_value = {}
        executor = _make_wired_executor(golden_repos_dir)
        executor.execute(output_dir, report, parent_job_id="job-777")

    mock_runner_cls.assert_called_once()
    runner_instance = mock_runner_cls.return_value
    runner_instance.run_with_failure_details.assert_called_once_with(
        list(MULTI_LIFECYCLE), parent_job_id="job-777"
    )


# ---------------------------------------------------------------------------
# (b) Skip lifecycle when list empty
# ---------------------------------------------------------------------------


def test_fork_join_skips_lifecycle_branch_when_list_empty(tmp_path: Path) -> None:
    """Empty lifecycle list -> runner not invoked AND dep_map completes cleanly."""
    output_dir, report = _setup_lifecycle_context(
        tmp_path,
        lifecycle=EMPTY_LIFECYCLE,
        anomalies=[Anomaly(type=MISSING_INDEX_ANOMALY_TYPE)],
    )
    golden_repos_dir = _make_golden_repos_dir(tmp_path)

    with patch(_RUNNER_PATCH_TARGET) as mock_runner_cls:
        executor = _make_wired_executor(golden_repos_dir)
        result = executor.execute(output_dir, report, parent_job_id="job-1")

    mock_runner_cls.assert_not_called()
    _assert_graceful_skip_result(result)


# ---------------------------------------------------------------------------
# (c) Skip lifecycle when invoker not wired
# ---------------------------------------------------------------------------


def test_fork_join_skips_lifecycle_branch_when_invoker_not_wired(
    tmp_path: Path,
) -> None:
    """lifecycle_invoker=None -> runner not invoked AND graceful RepairResult."""
    output_dir, report = _setup_lifecycle_context(
        tmp_path,
        lifecycle=SINGLE_LIFECYCLE,
        anomalies=[Anomaly(type=MISSING_INDEX_ANOMALY_TYPE)],
    )
    golden_repos_dir = _make_golden_repos_dir(tmp_path)

    with patch(_RUNNER_PATCH_TARGET) as mock_runner_cls:
        executor = _make_skip_executor(golden_repos_dir=golden_repos_dir)
        result = executor.execute(output_dir, report, parent_job_id="job-2")

    mock_runner_cls.assert_not_called()
    _assert_graceful_skip_result(result)


# ---------------------------------------------------------------------------
# (d) Skip lifecycle when golden_repos_dir not wired
# ---------------------------------------------------------------------------


def test_fork_join_skips_lifecycle_when_golden_repos_dir_not_wired(
    tmp_path: Path,
) -> None:
    """golden_repos_dir=None -> runner not invoked AND graceful RepairResult."""
    output_dir, report = _setup_lifecycle_context(
        tmp_path,
        lifecycle=SINGLE_LIFECYCLE,
        anomalies=[Anomaly(type=MISSING_INDEX_ANOMALY_TYPE)],
    )

    with patch(_RUNNER_PATCH_TARGET) as mock_runner_cls:
        executor = _make_skip_executor(golden_repos_dir=None)
        result = executor.execute(output_dir, report, parent_job_id="job-3")

    mock_runner_cls.assert_not_called()
    _assert_graceful_skip_result(result)


# ---------------------------------------------------------------------------
# (e) Branch-separated progress payload
# ---------------------------------------------------------------------------


def test_fork_join_emits_branch_separated_progress_payload(tmp_path: Path) -> None:
    """Both branches active -> at least one sentinel-valued event carries
    JSON info with top-level dep_map and lifecycle keys."""
    output_dir, report = _setup_lifecycle_context(
        tmp_path,
        lifecycle=MULTI_LIFECYCLE,
        anomalies=[Anomaly(type=MISSING_INDEX_ANOMALY_TYPE)],
    )
    golden_repos_dir = _make_golden_repos_dir(tmp_path)
    callback, captured = _capture_progress()

    with patch(_RUNNER_PATCH_TARGET) as mock_runner_cls:
        mock_runner_cls.return_value.run_with_failure_details.return_value = {}
        executor = _make_wired_executor(golden_repos_dir, progress_callback=callback)
        executor.execute(output_dir, report, parent_job_id="job-4")

    branch_events = _branch_progress_events(captured)
    assert branch_events, "expected at least one branch-separated progress event"
    assert any("dep_map" in ev and "lifecycle" in ev for ev in branch_events), (
        f"no event carried both dep_map and lifecycle keys: {branch_events!r}"
    )


# ---------------------------------------------------------------------------
# (f) Lifecycle exception does not swallow dep_map branch
# ---------------------------------------------------------------------------


def test_fork_join_lifecycle_exception_does_not_swallow_dep_map(
    tmp_path: Path,
) -> None:
    """Lifecycle raises -> dep_map branch STILL completes Phase 5 AND error captured."""
    output_dir, report = _setup_lifecycle_context(
        tmp_path,
        lifecycle=MULTI_LIFECYCLE,
        anomalies=[Anomaly(type=MISSING_INDEX_ANOMALY_TYPE)],
    )
    golden_repos_dir = _make_golden_repos_dir(tmp_path)

    with patch(_RUNNER_PATCH_TARGET) as mock_runner_cls:
        mock_runner_cls.return_value.run_with_failure_details.side_effect = (
            RuntimeError("boom")
        )
        executor = _make_wired_executor(golden_repos_dir)
        result = executor.execute(output_dir, report, parent_job_id="job-5")

    assert isinstance(result, RepairResult), (
        f"expected RepairResult, got {type(result)}"
    )
    assert any(
        "lifecycle" in e.lower() and "boom" in e.lower() for e in result.errors
    ), f"expected lifecycle/boom error, got {result.errors!r}"
    assert result.final_health_status not in ("", "unknown"), (
        f"Phase 5 did not run: final_health_status={result.final_health_status!r}"
    )


@pytest.mark.parametrize("scenario", ["lifecycle", "both", "scan_error", "write_error"])
def test_web_repair_runs_lifecycle_without_a_parent_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    from code_indexer.global_repos.cidx_meta_refresh_debouncer import (
        CidxMetaRefreshDebouncer,
    )
    from code_indexer.global_repos.unified_response_parser import UnifiedResult
    from cidx_depmap.server.dep_map_repair_admission import (
        repair_under_catalog_admission,
    )
    from tests.utils.golden_repo_metadata_stores import golden_repo_metadata_store
    from tests.utils.refresh_fatal_store_harness import (
        RecordingJobManager,
        build_harness,
    )

    from cidx_depmap.server.web import routes

    monkeypatch.setitem(sys.modules, "code_indexer.server.app", None)
    with golden_repo_metadata_store("sqlite", tmp_path) as metadata:
        harness = build_harness(
            tmp_path,
            metadata,
            snapshot_mode="clean",
            source_builder=lambda source: source.mkdir(),
        )
        scheduler = harness.scheduler
        monkeypatch.setattr(scheduler, "background_job_manager", RecordingJobManager())
        golden = Path(scheduler.golden_repos_dir)
        db_path = str(golden.parent / "cidx_server.db")
        tracker = JobTracker(db_path)
        tracking = DependencyMapTrackingBackend(db_path)
        debouncer = CidxMetaRefreshDebouncer(scheduler, debounce_seconds=60)

        def describe(alias: str, repo_path: Path, **context: object) -> UnifiedResult:
            assert repo_path == golden / alias
            if scenario == "write_error":
                raise RuntimeError("description failed")
            return UnifiedResult(f"Description for {alias}", {"purpose": "example"})

        golden_manager = SimpleNamespace(
            golden_repos_dir=golden,
            get_actual_repo_path=lambda alias: str(golden / alias),
            list_golden_repos=lambda: [{"alias": alias} for alias in MULTI_LIFECYCLE],
        )
        service = DependencyMapService(
            golden_repos_manager=golden_manager,
            config_manager=None,
            tracking_backend=None,
            analyzer=None,
            refresh_scheduler=scheduler,
            job_tracker=tracker,
            lifecycle_invoker=describe,
            lifecycle_debouncer=debouncer,
        )
        output_dir = golden / "cidx-meta" / "dependency-map"
        output_dir.mkdir(parents=True)
        (output_dir / "_domains.json").write_text('{"domains": []}\n')
        if scenario in ("lifecycle", "write_error"):
            (output_dir / "_index.md").write_text("# Dependency map\n")
        executor = routes._build_repair_executor(service, output_dir, None)
        monkeypatch.setattr(routes, "_get_known_repo_names", lambda: None)
        if scenario == "scan_error":
            corrupt = golden / "cidx-meta" / f"{MULTI_LIFECYCLE[0]}.md"
            corrupt.write_bytes(b"\xff")
        try:
            result = repair_under_catalog_admission(service, executor, output_dir, None)
            if scenario == "scan_error":
                assert result.status == "partial"
                assert result.lifecycle_error is not None
                assert "decode" in result.lifecycle_error
                assert any(
                    "lifecycle:" in error and "decode" in error
                    for error in result.errors
                )
                assert (output_dir / "_index.md").is_file()
                assert corrupt.read_bytes() == b"\xff"
                assert not scheduler.write_lock_manager.get_lock_info("cidx-meta")
                _assert_tracked_failure(
                    routes,
                    service,
                    output_dir,
                    tracker,
                    tracking,
                    "Lifecycle scan failed (UnicodeDecodeError)",
                )
                return
            if scenario == "write_error":
                assert result.status == "failed"
                assert {
                    alias: failure["error_class"]
                    for alias, failure in result.lifecycle_failures.items()
                } == dict.fromkeys(MULTI_LIFECYCLE, "RuntimeError")
                assert (
                    result.to_dict()["lifecycle_failures"] == result.lifecycle_failures
                )
                assert all(
                    any(
                        f"lifecycle: {alias}:" in error
                        and "description failed" in error
                        for error in result.errors
                    )
                    for alias in MULTI_LIFECYCLE
                )
                assert all(
                    not (golden / "cidx-meta" / f"{alias}.md").exists()
                    for alias in MULTI_LIFECYCLE
                )
                _assert_tracked_failure(
                    routes,
                    service,
                    output_dir,
                    tracker,
                    tracking,
                    "Lifecycle repair failed for "
                    + ", ".join(
                        f"{alias} (RuntimeError)" for alias in sorted(MULTI_LIFECYCLE)
                    ),
                )
                return
            assert result.errors == []
            assert (output_dir / "_index.md").is_file()
            assert debouncer._dirty
            for alias in MULTI_LIFECYCLE:
                assert (
                    f"Description for {alias}"
                    in (golden / "cidx-meta" / f"{alias}.md").read_text()
                )
                assert not scheduler.write_lock_manager.get_lock_info(
                    f"lifecycle:{alias}"
                )
            assert not scheduler.write_lock_manager.get_lock_info("cidx-meta")
        finally:
            debouncer.shutdown()


def test_lifecycle_failure_summary_uses_the_structured_exception_class() -> None:
    from cidx_depmap.server.dep_map_repair_admission import (
        lifecycle_failure_summary,
    )

    result = RepairResult(
        status="failed",
        lifecycle_failures={
            "repo-a": {"error_class": "RuntimeError", "message": "unexpected detail"},
            "repo-b": {"error_class": "invalid class", "message": "ValueError: detail"},
        },
    )
    assert lifecycle_failure_summary(result) == (
        "Lifecycle repair failed for repo-a (RuntimeError), repo-b"
    )


def _assert_tracked_failure(
    routes: ModuleType,
    service: object,
    output_dir: Path,
    tracker: JobTracker,
    tracking: DependencyMapTrackingBackend,
    expected: str,
) -> None:
    tracker.register_job(
        "repair", "dependency_map_repair", username="system", repo_alias="server"
    )
    routes._execute_repair_body("repair", output_dir, tracking, tracker, None, service)
    job = tracker.get_job("repair")
    assert job is not None and job.status == "failed"
    assert job.error == expected
    record = tracking.get_tracking()
    assert record["status"] == "failed"
    assert record["error_message"] == expected


@pytest.mark.parametrize("mode", ["full", "delta"])
@pytest.mark.parametrize("description", ["missing", "corrupt"])
def test_started_depmap_analysis_skips_lifecycle_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    description: str,
) -> None:
    from cidx_depmap.server import lifecycle, runtime
    from code_indexer.global_repos.cidx_meta_refresh_debouncer import (
        CidxMetaRefreshDebouncer,
    )
    from code_indexer.global_repos.unified_response_parser import UnifiedResult
    from tests.utils.golden_repo_metadata_stores import golden_repo_metadata_store
    from tests.utils.refresh_fatal_store_harness import (
        RecordingJobManager,
        build_harness,
    )

    monkeypatch.setitem(sys.modules, "code_indexer.server.app", None)
    monkeypatch.setattr(lifecycle, "_dep_map_dir_is_on_this_disk", lambda: True)
    monkeypatch.setattr(
        runtime,
        "settings",
        lambda: {
            "dependency_map_pass_timeout_seconds": 60,
            "dependency_map_enabled": False,
        },
    )
    with golden_repo_metadata_store("sqlite", tmp_path) as metadata:
        harness = build_harness(
            tmp_path,
            metadata,
            snapshot_mode="clean",
            source_builder=lambda source: source.mkdir(),
        )
        scheduler = harness.scheduler
        monkeypatch.setattr(scheduler, "background_job_manager", RecordingJobManager())
        golden = Path(scheduler.golden_repos_dir)
        data = tmp_path / "server" / "data"
        data.mkdir(parents=True)
        db_path = str(data / "cidx_server.db")
        DatabaseSchema(db_path).initialize_database()
        tracker = JobTracker(db_path)
        debouncer = CidxMetaRefreshDebouncer(scheduler, debounce_seconds=60)
        calls: list[str] = []
        alias = SINGLE_LIFECYCLE[0]

        def describe(alias: str, repo_path: Path, **context: object) -> UnifiedResult:
            calls.append(alias)
            return UnifiedResult(f"Description for {alias}", {"purpose": "example"})

        state = SimpleNamespace(
            golden_repo_manager=SimpleNamespace(
                golden_repos_dir=golden,
                get_actual_repo_path=lambda alias: str(golden / alias),
                list_golden_repos=lambda: [{"alias": alias}],
                lifecycle_invoker=describe,
                lifecycle_debouncer=debouncer,
            ),
            golden_repos_dir=golden,
            server_data_dir=data.parent,
            job_tracker=tracker,
            global_lifecycle_manager=SimpleNamespace(refresh_scheduler=scheduler),
            background_job_manager=SimpleNamespace(
                register_cancel_handler=lambda *args: None
            ),
        )
        service = lifecycle._start_service(state)
        try:
            description_path = golden / "cidx-meta" / f"{alias}.md"
            if description == "corrupt":
                description_path.write_bytes(b"\xff")
            monkeypatch.setattr(
                service._config_manager,
                "get_claude_integration_config",
                lambda: SimpleNamespace(dependency_map_enabled=True),
            )
            map_jobs: list[str] = []
            job_id = f"analysis-{mode}"

            def fail_at_map_stage() -> None:
                job = tracker.get_job(job_id)
                assert job is not None
                map_jobs.append(job.status)
                raise RuntimeError("map stage failed")

            entrypoint, stage = (
                (service.run_full_analysis, "_setup_analysis")
                if mode == "full"
                else (service.run_delta_analysis, "detect_changes")
            )
            monkeypatch.setattr(service, stage, fail_at_map_stage)
            with patch.object(
                service,
                "_find_broken_lifecycle_aliases",
                wraps=service._find_broken_lifecycle_aliases,
            ) as scan:
                with pytest.raises(RuntimeError, match="^map stage failed$"):
                    entrypoint(job_id=job_id)
                scan.assert_not_called()

            assert map_jobs == ["running"]
            assert calls == []
            assert not debouncer._dirty
            job = JobTracker(db_path).get_job(job_id)
            assert job is not None and job.status == "failed"
            assert job.error == "map stage failed"
            assert job.result is None
            assert not scheduler.write_lock_manager.get_lock_info("cidx-meta")
            if description == "corrupt":
                assert description_path.read_bytes() == b"\xff"
            else:
                assert not description_path.exists()
        finally:
            service.stop_scheduler()
            debouncer.shutdown()


@pytest.mark.parametrize(
    ("attr", "slot"),
    [
        ("_lifecycle_invoker", "lifecycle_invoker"),
        ("golden_repos_dir", "golden_repos_dir"),
        ("_job_tracker", "job_tracker"),
        ("_refresh_scheduler", "refresh_scheduler"),
        ("_lifecycle_debouncer", "lifecycle_debouncer"),
    ],
)
def test_missing_lifecycle_collaborator_logs_once_at_debug(
    attr: str, slot: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from cidx_depmap.server.dep_map_repair_admission import (
        lifecycle_repair_options,
    )

    manager = SimpleNamespace(golden_repos_dir=tmp_path)
    service = SimpleNamespace(
        _lifecycle_invoker=object(),
        _job_tracker=object(),
        _refresh_scheduler=object(),
        _lifecycle_debouncer=object(),
    )
    setattr(manager if attr == "golden_repos_dir" else service, attr, None)

    with caplog.at_level(logging.DEBUG):
        assert lifecycle_repair_options(service, manager) == {}
    assert caplog.record_tuples == [
        (
            "cidx_depmap.server.dep_map_repair_admission",
            logging.DEBUG,
            f"DepMap lifecycle repair disabled. Missing: {slot}",
        )
    ]
