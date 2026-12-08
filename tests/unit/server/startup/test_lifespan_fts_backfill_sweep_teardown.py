"""The FTS backfill sweep scheduler the lifespan starts is stopped on EVERY
exit path: a normal shutdown, an exception thrown into the lifespan at its
yield, a startup failure after the sweep starts, and cancellation.

Drives the REAL make_lifespan (shared harness with the queue-logging
teardown tests) and records the scheduler instances it started.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Iterator, List, Optional

import anyio
import pytest
from fastapi import FastAPI

from tests.unit.server.startup.test_lifespan_queue_logging_teardown import (
    _fail_while_serving,
    _never_reached,
    _run_lifespan,
    _serve_briefly,
)
from tests.unit.server.startup.test_lifespan_sqlite_handler_leak_bug1060 import (
    _make_minimal_lifespan_deps,
    _write_minimal_config,
)

pytestmark = pytest.mark.real_fts_backfill_sweep

if TYPE_CHECKING:
    from code_indexer.server.services.fts_backfill.scheduler import (
        FtsBackfillSweepScheduler,
    )


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> Iterator[List[Any]]:
    """Every FtsBackfillSweepScheduler the lifespan starts; each is stopped
    after the test whatever the outcome."""
    from code_indexer.server.services.fts_backfill.scheduler import (
        FtsBackfillSweepScheduler,
    )

    instances: List[Any] = []
    real_start = FtsBackfillSweepScheduler.start

    def _recording_start(self: Any) -> None:
        instances.append(self)
        real_start(self)

    monkeypatch.setattr(FtsBackfillSweepScheduler, "start", _recording_start)
    try:
        yield instances
    finally:
        for scheduler in instances:
            scheduler.stop()


def _stopped(scheduler: Any) -> bool:
    thread = scheduler._thread
    return scheduler._stop_event.is_set() and (thread is None or not thread.is_alive())


def test_normal_shutdown_stops_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: List[Any]
) -> None:
    raised, _, _ = _run_lifespan(tmp_path / "server", monkeypatch, {}, _serve_briefly)

    assert raised is None, repr(raised)
    assert len(started) == 1
    assert _stopped(started[0])


def test_exception_at_yield_stops_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: List[Any]
) -> None:
    raised, _, _ = _run_lifespan(
        tmp_path / "server", monkeypatch, {}, _fail_while_serving
    )

    assert isinstance(raised, RuntimeError), repr(raised)
    assert len(started) == 1
    assert _stopped(started[0]), "the lifespan ended by exception, the sweep runs on"


def test_later_startup_failure_stops_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: List[Any]
) -> None:
    from code_indexer.server.startup import feature_wiring

    async def _failing_feature_startup(app: Any) -> None:
        raise RuntimeError("feature startup failed")

    monkeypatch.setattr(feature_wiring, "start_features", _failing_feature_startup)

    raised, _, _ = _run_lifespan(tmp_path / "server", monkeypatch, {}, _never_reached)

    assert isinstance(raised, RuntimeError), repr(raised)
    assert len(started) == 1
    assert _stopped(started[0]), "startup failed after the sweep started; it runs on"


def test_cancelled_serving_scope_stops_the_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: List[Any]
) -> None:
    from code_indexer.server.startup.lifespan import make_lifespan

    monkeypatch.setenv("CIDX_SERVER_DATA_DIR", str(tmp_path))
    _write_minimal_config(str(tmp_path))
    app = FastAPI()
    lifespan = make_lifespan(**_make_minimal_lifespan_deps())

    async def run() -> None:
        with anyio.CancelScope() as scope:
            async with lifespan(app):
                assert started[0]._thread.is_alive()
                scope.cancel()
                await anyio.lowlevel.checkpoint()
        assert scope.cancelled_caught

    anyio.run(run)
    assert _stopped(started[0])
    assert app.state.fts_backfill_sweep_scheduler is None


def test_native_cancellation_with_shared_thread_limiter_busy(
    started: List[Any],
) -> None:
    from code_indexer.server.services.fts_backfill.scheduler import (
        FtsBackfillSweepScheduler,
    )
    from code_indexer.server.startup.lifespan import _stop_fts_backfill_sweep

    scheduler = FtsBackfillSweepScheduler(
        golden_repo_manager=None,
        background_job_manager=None,
        config_service=None,
    )
    scheduler.start()
    app = SimpleNamespace(state=SimpleNamespace(fts_backfill_sweep_scheduler=scheduler))

    async def run() -> None:
        limiter = anyio.to_thread.current_default_thread_limiter()
        limiter.total_tokens = 1
        async with limiter:
            task = asyncio.create_task(_stop_fts_backfill_sweep(app))
            await asyncio.sleep(0)
            task.cancel()
            assert isinstance(await task, asyncio.CancelledError)
            assert _stopped(scheduler)
            assert app.state.fts_backfill_sweep_scheduler is None

    asyncio.run(run())


def test_cancellation_during_sweep_stop_finishes_lifespan_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, started: List[Any]
) -> None:
    from code_indexer.server.services.fts_backfill.scheduler import (
        FtsBackfillSweepScheduler,
    )
    from code_indexer.server.startup import feature_wiring

    serving: Optional[asyncio.Task[Any]] = None
    loop: Optional[asyncio.AbstractEventLoop] = None
    stopping_features = False
    real_stop = FtsBackfillSweepScheduler.stop
    real_stop_features = feature_wiring.stop_features

    async def serve(app: FastAPI) -> None:
        nonlocal serving, loop
        serving = asyncio.current_task()
        loop = asyncio.get_running_loop()

    def stop(scheduler: FtsBackfillSweepScheduler) -> None:
        assert loop is not None and serving is not None
        loop.call_soon_threadsafe(serving.cancel)
        real_stop(scheduler)

    async def stop_features(app: FastAPI) -> None:
        nonlocal stopping_features
        stopping_features = True
        await real_stop_features(app)

    with monkeypatch.context() as patch:
        patch.setattr(FtsBackfillSweepScheduler, "stop", stop)
        patch.setattr(feature_wiring, "stop_features", stop_features)
        raised, leaked, listener = _run_lifespan(tmp_path / "server", patch, {}, serve)

    assert isinstance(raised, asyncio.CancelledError)
    assert _stopped(started[0])
    assert stopping_features
    assert not leaked
    assert listener is None
