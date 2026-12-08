from __future__ import annotations

import inspect
from typing import Any, Callable, Dict, List, Optional, cast
from unittest.mock import MagicMock

import pytest

from code_indexer.global_repos import refresh_scheduler as rs
from code_indexer.global_repos.refresh_scheduler import (
    GLOBAL_REPO_REFRESH_OP,
    RefreshScheduler,
    global_repo_refresh_executor,
)
from code_indexer.server.repositories.background_jobs import (
    POD_PULL_OPS,
    BackgroundJobManager,
)
from code_indexer.server.services.index_job_claim_loop import DispatchTable


# ───────────────────────────── op-set membership ─────────────────────────────


def test_refresh_is_a_pod_pull_op() -> None:
    assert GLOBAL_REPO_REFRESH_OP in POD_PULL_OPS


def test_the_op_constant_matches_the_submitted_operation_type() -> None:
    """background_jobs spells the literal; this is the constant. They must agree.

    ``validate_dispatch_covers`` fails startup when the dispatch keys drift from
    POD_PULL_OPS, but nothing catches the op CONSTANT drifting from the string
    actually passed to submit_job -- that would just quietly stop work-stealing.
    """
    src = inspect.getsource(RefreshScheduler._submit_refresh_job)
    assert "GLOBAL_REPO_REFRESH_OP" in src, (
        "_submit_refresh_job should submit under the shared constant, not a "
        "second copy of the literal"
    )


# ──────────────────────────── submit carries metadata ────────────────────────


class _Bjm:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def submit_job(
        self,
        operation_type: str,
        func: Callable[[], Dict[str, Any]],
        *,
        submitter_username: str,
        is_admin: bool = False,
        repo_alias: Optional[str] = None,
        actor_username: Optional[str] = None,
        lane: str = "ordinary",
        snapshot_ctx: Optional[Dict[str, Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        self.calls.append({"metadata": metadata})
        return "job-1"


def _scheduler(
    bjm: Optional[_Bjm], monkeypatch: pytest.MonkeyPatch
) -> RefreshScheduler:
    s = RefreshScheduler.__new__(RefreshScheduler)
    s.background_job_manager = None
    if bjm is not None:
        manager = BackgroundJobManager.__new__(BackgroundJobManager)
        monkeypatch.setattr(manager, "submit_job", bjm.submit_job)
        s.background_job_manager = manager
    monkeypatch.setattr(
        s, "_scheduled_local_repo_repair_is_quarantined", lambda _: False
    )
    return s


def test_submit_passes_reconstruction_metadata(monkeypatch):
    """Without metadata= the row is NOT work-stealable and nothing says so.

    submit_job's pod-pull branch requires non-None metadata; otherwise it falls
    straight through to this pod's local pool. The migration would then be a
    silent no-op -- the op is in POD_PULL_OPS, the dispatch entry exists, and
    every refresh still runs where it was submitted.
    """
    bjm = _Bjm()
    _scheduler(bjm, monkeypatch)._submit_refresh_job(
        "alpha", submitter_username="admin"
    )
    (call,) = bjm.calls
    assert call["metadata"] is not None
    assert call["metadata"]["alias_name"] == "alpha"


def test_force_reset_travels_in_the_metadata(monkeypatch):
    """The executing pod cannot see the submitting call's arguments."""
    bjm = _Bjm()
    _scheduler(bjm, monkeypatch)._submit_refresh_job(
        "alpha", submitter_username="admin", force_reset=True
    )
    assert bjm.calls[0]["metadata"]["force_reset"] is True


def test_metadata_records_force_reset_false_explicitly(monkeypatch):
    bjm = _Bjm()
    _scheduler(bjm, monkeypatch)._submit_refresh_job(
        "alpha", submitter_username="admin"
    )
    assert bjm.calls[0]["metadata"]["force_reset"] is False


# ────────────────────────────────── executor ─────────────────────────────────


class _Scheduler:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.seen: Dict[str, Any] = {}

    def execute_refresh_for_claimed_job(self, alias, **kwargs):
        self.seen = {"alias": alias, **kwargs}
        return self.result


def _unexpected_progress_callback(*args: object, **kwargs: object) -> None:
    raise AssertionError("callback must not be invoked")


def test_executor_runs_the_claimed_job_path_not_a_resubmit():
    """Re-entering submission would collide with the caller's own claimed row."""
    sched = _Scheduler({"success": True})
    global_repo_refresh_executor(
        sched, {"alias_name": "alpha"}, _unexpected_progress_callback
    )
    assert sched.seen["alias"] == "alpha"
    assert sched.seen["progress_callback"] is _unexpected_progress_callback


def test_executor_forwards_force_reset():
    sched = _Scheduler({"success": True})
    global_repo_refresh_executor(
        sched, {"alias_name": "alpha", "force_reset": True}, None
    )
    assert sched.seen["force_reset"] is True


def test_executor_defaults_force_reset_off_for_an_old_row():
    """A row enqueued before this change has no force_reset key."""
    sched = _Scheduler({"success": True})
    global_repo_refresh_executor(sched, {"alias_name": "alpha"}, None)
    assert sched.seen["force_reset"] is False


def test_executor_forwards_the_claim_loop_s_job_id():
    """the related change/per-job VoyageAI cost correlation.

    IndexJobClaimLoop injects ``metadata["job_id"]`` for exactly this -- the
    executor signature is (metadata, callback), so a key is how the id travels
    without changing every dispatch target. _execute_refresh threads it into
    _index_source -> build_embedding_stats_child_env, which is what tags each
    EmbeddingCallRecord.

    Dropping it does not fail anything: refreshes still run, and every VoyageAI
    call record for a cluster refresh simply gets a NULL job id. Per-job cost
    attribution stops silently.
    """
    sched = _Scheduler({"success": True})
    global_repo_refresh_executor(
        sched, {"alias_name": "alpha", "job_id": "job-77"}, None
    )
    assert sched.seen["job_id"] == "job-77"


def test_executor_tolerates_a_row_without_a_job_id():
    """Direct _run_tick callers and older rows have no job_id key."""
    sched = _Scheduler({"success": True})
    global_repo_refresh_executor(sched, {"alias_name": "alpha"}, None)
    assert sched.seen["job_id"] is None


def test_executor_returns_the_result_on_success():
    sched = _Scheduler({"success": True, "changes": 3})
    assert global_repo_refresh_executor(sched, {"alias_name": "a"}, None) == {
        "success": True,
        "changes": 3,
    }


def test_executor_raises_on_a_non_raising_failure():
    """IndexJobClaimLoop calls complete_job() on ANY non-raising return.

    _execute_refresh can report a real failure as {"success": False} WITHOUT
    raising (an integrity-gate skip, for one). Returned as-is, the claim loop
    marks the job COMPLETED and the repo silently stops being refreshed.
    DistributedJobWorkerService has guarded this since Story #1586; the pod-pull
    executor must too, or the migration loses the guard.
    """
    sched = _Scheduler({"success": False, "message": "integrity gate refused"})
    with pytest.raises(RuntimeError, match="integrity gate refused"):
        global_repo_refresh_executor(sched, {"alias_name": "alpha"}, None)


def test_the_failure_message_survives_when_only_error_is_set():
    sched = _Scheduler({"success": False, "error": "clone vanished"})
    with pytest.raises(RuntimeError, match="clone vanished"):
        global_repo_refresh_executor(sched, {"alias_name": "alpha"}, None)


def test_a_failure_with_no_detail_still_names_the_repo():
    sched = _Scheduler({"success": False})
    with pytest.raises(RuntimeError, match="alpha"):
        global_repo_refresh_executor(sched, {"alias_name": "alpha"}, None)


def test_a_dict_without_a_success_key_is_not_a_failure():
    """Only an EXPLICIT success=False fails the job -- ``not result["success"]``
    would read a missing key as a failure.

    This is the same ``is False`` test DistributedJobWorkerService uses, and the
    difference is not academic: _execute_refresh's early-return shapes do not all
    carry the key, and raising on one of those would fail a refresh that in fact
    succeeded -- then retry it every cycle.
    """
    sched = _Scheduler({"status": "no changes"})
    assert global_repo_refresh_executor(sched, {"alias_name": "a"}, None) == {
        "status": "no changes"
    }


def test_a_falsy_but_present_success_value_is_not_an_explicit_failure():
    sched = _Scheduler({"success": None})
    assert global_repo_refresh_executor(sched, {"alias_name": "a"}, None) == {
        "success": None
    }


def test_a_non_dict_result_is_not_treated_as_a_failure():
    """Only an explicit success=False is a failure; None/other is passed through."""
    sched = _Scheduler(None)
    assert global_repo_refresh_executor(sched, {"alias_name": "a"}, None) is None


# ──────────────── execute_refresh_for_claimed_job honours force_reset ────────


def test_claimed_job_path_forwards_force_reset(monkeypatch):
    seen: Dict[str, Any] = {}
    s = RefreshScheduler.__new__(RefreshScheduler)
    monkeypatch.setattr(s, "_resolve_global_alias", lambda a: a)
    monkeypatch.setattr(
        s,
        "_execute_refresh",
        lambda alias, **kw: seen.update({"alias": alias, **kw}) or {},
    )

    s.execute_refresh_for_claimed_job("alpha", force_reset=True)
    assert seen["force_reset"] is True
    assert seen["tracked_by_caller"] is True


def test_claimed_job_path_forwards_job_id(monkeypatch):
    seen: Dict[str, Any] = {}
    s = RefreshScheduler.__new__(RefreshScheduler)
    monkeypatch.setattr(s, "_resolve_global_alias", lambda a: a)
    monkeypatch.setattr(
        s,
        "_execute_refresh",
        lambda alias, **kw: seen.update({"alias": alias, **kw}) or {},
    )

    s.execute_refresh_for_claimed_job("alpha", job_id="job-77")
    assert seen["job_id"] == "job-77"


def test_claimed_job_path_still_defaults_to_no_force_reset(monkeypatch):
    seen: Dict[str, Any] = {}
    s = RefreshScheduler.__new__(RefreshScheduler)
    monkeypatch.setattr(s, "_resolve_global_alias", lambda a: a)
    monkeypatch.setattr(
        s,
        "_execute_refresh",
        lambda alias, **kw: seen.update({"alias": alias, **kw}) or {},
    )

    s.execute_refresh_for_claimed_job("alpha")
    assert seen["force_reset"] is False


# ─────────────────────────────── dispatch wiring ─────────────────────────────


_RefreshExecutor = Callable[
    [Dict[str, Any], Optional[Callable[..., Any]], str], Optional[Dict[str, Any]]
]


def _refresh_dispatch(dispatch: DispatchTable) -> _RefreshExecutor:
    # ^ coupled Optional callback with src/code_indexer/global_repos/refresh_scheduler.py:global_repo_refresh_executor
    return cast(_RefreshExecutor, dispatch[rs.GLOBAL_REPO_REFRESH_OP])


def test_the_pod_pull_dispatch_runs_a_claimed_refresh() -> None:
    """validate_dispatch_covers turns drift into a startup RuntimeError.

    That protects the running server but not the test suite. The dispatch
    table lifespan installs is built by ``build_index_dispatch`` (upstream
    v12.89.0 moved it out of lifespan.py), so build the real table: it must
    cover every POD_PULL_OPS op, and its refresh executor must run the claimed
    job on the scheduler it was given -- not merely name the op somewhere.
    """
    from code_indexer.server.services.index_job_claim_loop import (
        validate_dispatch_covers,
    )
    from code_indexer.server.services.pod_pull_dispatch import build_index_dispatch

    scheduler = MagicMock()
    scheduler.execute_refresh_for_claimed_job.return_value = {"success": True}
    dispatch = build_index_dispatch(MagicMock(), refresh_scheduler=scheduler)
    validate_dispatch_covers(dispatch, POD_PULL_OPS)

    result = _refresh_dispatch(dispatch)(
        {"alias_name": "repo-global", "job_id": "job-7"}, None, "job-7"
    )

    assert result == {"success": True}
    kwargs = scheduler.execute_refresh_for_claimed_job.call_args.kwargs
    assert kwargs["job_id"] == "job-7"
    assert kwargs["progress_callback"] is None


def test_a_claimed_refresh_without_a_scheduler_fails_loudly() -> None:
    from code_indexer.server.services.pod_pull_dispatch import build_index_dispatch

    dispatch = build_index_dispatch(MagicMock(), refresh_scheduler=None)
    with pytest.raises(RuntimeError, match="no refresh scheduler wired"):
        _refresh_dispatch(dispatch)({"alias_name": "repo-global"}, None, "j")


def test_leader_worker_still_owns_the_other_refresh_op() -> None:
    """refresh_golden_repo is NOT migrated and must stay on the leader path.

    The leader claims with exclude_types=POD_PULL_OPS, so adding
    global_repo_refresh to that set hands it over automatically -- but the
    sibling op is submitted elsewhere and keeps its existing route. Pinned so a
    later pass does not assume both moved together.
    """
    from code_indexer.server.services import distributed_job_worker as djw

    src = inspect.getsource(djw.DistributedJobWorkerService._execute_retryable_job)
    assert "refresh_golden_repo" in src
