import asyncio
import sqlite3
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Awaitable, Callable, List, Optional
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from starlette.datastructures import State

from code_indexer.server.models.api_models import HealthCheckResponse, HealthStatus
from code_indexer.server.services.database_health_service import (
    CheckResult,
    DatabaseHealthService,
)
from code_indexer.server.services.health_service import HealthCheckService
from code_indexer.server.storage.database_manager import DatabaseConnectionManager
from tests.unit.server.routers.test_healthz_background_refresh import (
    HEALTH_SERVICE_PATCH_TARGET,
    WAIT_BOUND_SECONDS,
    _refresher_alive,
    _response,
    _wait_until,
)
from tests.unit.server.startup.test_lifespan_queue_logging_teardown import _run_lifespan

TEST_STORAGE_DEADLINE_SECONDS = 1.0
TEST_SHUTDOWN_JOIN_SECONDS = 2 * TEST_STORAGE_DEADLINE_SECONDS


def _in_frame(thread_ident: int, function_name: str) -> bool:
    frame = sys._current_frames().get(thread_ident)
    while frame is not None:
        if frame.f_code.co_name == function_name:
            return True
        frame = frame.f_back
    return False


def _health_rows(db_path: Path) -> List[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE name = '_health_check'"
        ).fetchall()
    finally:
        conn.close()
    return [row[0] for row in rows]


class _ContendedWriteHealthService:
    def __init__(
        self, db_path: Path, writer_at_begin: Optional[threading.Event] = None
    ) -> None:
        self.db_path = str(db_path)
        self.writer_at_begin = writer_at_begin
        self.entered = threading.Event()
        self.thread_ident = 0
        self.results: List[CheckResult] = []

    def get_system_health(self) -> HealthCheckResponse:
        self.thread_ident = threading.get_ident()
        self.entered.set()
        if self.writer_at_begin is not None:
            assert self.writer_at_begin.wait(WAIT_BOUND_SECONDS)
        self.results.append(DatabaseHealthService._check_write(self.db_path))
        return _response(HealthStatus.HEALTHY)


def _run_lifespan_with_held_write(
    inline_misc: ModuleType,
    server_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: _ContendedWriteHealthService,
    serve: Callable[[FastAPI], Awaitable[None]],
) -> bool:
    blocker = sqlite3.connect(fake.db_path, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        with patch(HEALTH_SERVICE_PATCH_TARGET, fake):
            raised, _, _ = _run_lifespan(server_dir, monkeypatch, {}, serve)
        alive_at_exit = _refresher_alive(inline_misc)
        blocker.execute("ROLLBACK")
    finally:
        blocker.close()
        _wait_until(lambda: not _refresher_alive(inline_misc), "refresher did not stop")

    assert raised is None, repr(raised)
    return alive_at_exit


def test_contended_health_write_commits_nothing_after_lifespan_exit(
    inline_misc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monitored = tmp_path / "monitored.db"
    fake = _ContendedWriteHealthService(monitored)
    monkeypatch.setattr(
        inline_misc,
        "_HEALTHZ_STORAGE_DEADLINE_SECONDS",
        TEST_STORAGE_DEADLINE_SECONDS,
        raising=False,
    )

    async def serve(_app: FastAPI) -> None:
        assert await asyncio.to_thread(fake.entered.wait, WAIT_BOUND_SECONDS)
        await asyncio.to_thread(
            _wait_until,
            lambda: _in_frame(fake.thread_ident, "execute_atomic"),
            "the health write never waited for the held lock",
        )

    _run_lifespan_with_held_write(
        inline_misc, tmp_path / "server", monkeypatch, fake, serve
    )
    assert _health_rows(monitored) == []
    assert [result.passed for result in fake.results] == [False]


def test_health_write_waiting_for_manager_lock_skips_after_lifespan_exit(
    inline_misc: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monitored = tmp_path / "monitored.db"
    writer_at_begin = threading.Event()
    fake = _ContendedWriteHealthService(monitored, writer_at_begin)
    monkeypatch.setattr(
        inline_misc, "_HEALTHZ_STORAGE_DEADLINE_SECONDS", TEST_STORAGE_DEADLINE_SECONDS
    )
    monkeypatch.setattr(
        inline_misc, "HEALTHZ_SHUTDOWN_JOIN_SECONDS", TEST_SHUTDOWN_JOIN_SECONDS
    )

    def competing_write() -> None:
        manager = DatabaseConnectionManager.get_instance(str(monitored))
        conn = manager.get_connection()

        def trace(statement: str) -> None:
            if statement == "BEGIN EXCLUSIVE":
                writer_at_begin.set()

        conn.set_trace_callback(trace)
        try:
            manager.execute_atomic(
                lambda transaction: transaction.execute("CREATE TABLE competing (id)")
            )
        finally:
            conn.set_trace_callback(None)

    with ThreadPoolExecutor(max_workers=1) as executor:
        writer: Optional[Future[None]] = None

        async def serve(_app: FastAPI) -> None:
            nonlocal writer
            writer = executor.submit(competing_write)
            await asyncio.to_thread(
                _wait_until,
                lambda: writer_at_begin.is_set()
                and _in_frame(fake.thread_ident, "guarded_connection"),
                "the health write never waited for the manager lock",
            )

        alive_at_exit = _run_lifespan_with_held_write(
            inline_misc, tmp_path / "server", monkeypatch, fake, serve
        )
        assert writer is not None
        writer.result(timeout=WAIT_BOUND_SECONDS)

    assert alive_at_exit
    assert _health_rows(monitored) == []
    (result,) = fake.results
    assert not result.passed
    assert result.error_message == "Write skipped: shutdown in progress"


class _StopBetweenStagesHealthService:
    def __init__(self, module: ModuleType, first: Path, second: Path) -> None:
        self.module = module
        self.first = str(first)
        self.second = str(second)
        self.done = threading.Event()
        self.results: List[CheckResult] = []

    def get_system_health(self) -> HealthCheckResponse:
        self.results.append(DatabaseHealthService._check_write(self.first))
        self.module.stop_healthz_refresher()
        self.results.append(DatabaseHealthService._check_write(self.second))
        HealthCheckService._reconcile_fleet_migration_quarantine_state(
            object.__new__(HealthCheckService)
        )
        self.done.set()
        return _response(HealthStatus.HEALTHY)


def test_stop_between_write_stages_skips_the_later_stages(
    inline_misc, tmp_path: Path
) -> None:
    first, second = tmp_path / "first.db", tmp_path / "second.db"
    for db_path in (first, second):
        sqlite3.connect(str(db_path)).close()
    backend = Mock()
    state = State()
    state.golden_repo_manager = Mock(spec=["_sqlite_backend"], _sqlite_backend=backend)
    fake = _StopBetweenStagesHealthService(inline_misc, first, second)

    with patch(HEALTH_SERVICE_PATCH_TARGET, fake):
        inline_misc.start_healthz_refresher(state)
        assert fake.done.wait(WAIT_BOUND_SECONDS)
        _wait_until(lambda: not _refresher_alive(inline_misc), "refresher did not stop")

    first_write, second_write = fake.results
    assert first_write.passed, first_write.error_message
    assert not second_write.passed
    assert "shutdown" in (second_write.error_message or "")
    assert _health_rows(first) == ["_health_check"]
    assert _health_rows(second) == []
    assert backend.mock_calls == []
