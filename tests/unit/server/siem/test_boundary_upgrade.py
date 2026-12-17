"""Upgrade of a released SIEM store to settled closing intervals."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable, Iterator, List, Tuple

import pytest

from code_indexer.server.services.siem_delivery import db as siem_db
from code_indexer.server.services.siem_delivery import state_store
from tests.utils.live_pg import migration_ddl, private_schema

from .backends import BACKENDS, SiemBackendHarness, require_disposable_pg_dsn
from .test_arming import _cycle
from .test_stats_retention import (
    DEST,
    RETIRED,
    _late,
    _now,
    _refresh_and_state,
    _register,
    _row,
    _set_armed,
)

_RELEASED_SIEM_MIGRATIONS = (
    "054_siem_delivery.sql",
    "055_siem_delivery_credential.sql",
    "056_siem_canary_config_epoch.sql",
    "057_siem_canary_run_seq.sql",
)
Released = Tuple[SiemBackendHarness, Callable[[], None]]


def _released_sqlite(tmp_path: Path) -> Released:
    from code_indexer.server.services.audit_log_service import AuditLogService

    path = tmp_path / "groups.db"
    conn = sqlite3.connect(str(path))
    try:
        for statement in siem_db.SQLITE_SCHEMA:
            conn.execute(statement)
        conn.execute(siem_db.STATE_ROW_INSERT)
        conn.commit()
    finally:
        conn.close()

    def _upgrade() -> None:
        AuditLogService(path)  # its constructor runs ensure_sqlite_schema

    store = siem_db.SiemDb.sqlite(str(path))
    return SiemBackendHarness("sqlite", None, store, path), _upgrade


@contextmanager
def _released_postgres() -> Iterator[Released]:
    from psycopg_pool import ConnectionPool

    from code_indexer.server.storage.postgres.migrations.runner import MigrationRunner

    ddl = migration_ddl(*_RELEASED_SIEM_MIGRATIONS)
    with private_schema(require_disposable_pg_dsn(), "cidx_siem_old_", ddl) as dsn:
        pool = ConnectionPool(dsn, min_size=1, max_size=2, open=True)
        try:
            with MigrationRunner(dsn) as runner:
                runner.ensure_migrations_table()
                names = [path.name for path in runner.discover_migrations()]
            with pool.connection() as conn:
                for name in names:
                    if "siem" not in name or name in _RELEASED_SIEM_MIGRATIONS:
                        conn.execute(
                            "INSERT INTO schema_migrations (filename, checksum) "
                            "VALUES (%s, '')",
                            (name,),
                        )

            def _upgrade() -> None:
                with MigrationRunner(dsn) as runner:
                    runner.run()

            store = siem_db.SiemDb.postgres(pool)
            yield SiemBackendHarness("postgres", None, store, pool=pool), _upgrade
        finally:
            pool.close()


def _upgrade_files() -> List[str]:
    from code_indexer.server.storage.postgres.migrations import runner

    names = sorted(path.name for path in runner._SQL_DIR.glob("*siem*.sql"))
    return [name for name in names if name not in _RELEASED_SIEM_MIGRATIONS]


def _lacks_boundary_period(b: SiemBackendHarness) -> bool:
    tables = {
        "sqlite": "sqlite_master WHERE name",
        "postgres": "pg_tables WHERE schemaname = current_schema() AND tablename",
    }[b.name]
    return b.count(f"SELECT COUNT(*) FROM {tables} = 'siem_boundary_period'") == 0


@pytest.fixture(params=BACKENDS)
def released_backend(request: Any, tmp_path: Path) -> Iterator[Released]:
    """A store with the released SIEM schema, and the real startup upgrade."""
    if request.param == "postgres":
        with _released_postgres() as released:
            assert _lacks_boundary_period(released[0])
            yield released
        return
    from code_indexer.server.storage.database_manager import DatabaseConnectionManager

    released = _released_sqlite(tmp_path)
    assert _lacks_boundary_period(released[0])
    yield released
    DatabaseConnectionManager.get_instance(str(tmp_path / "groups.db")).close_all()


@pytest.mark.parametrize("disabled_before_first_refresh", [False, True])
def test_a_deployment_reporting_false_late_captures_converges_after_upgrade(
    released_backend: Released, disabled_before_first_refresh: bool
) -> None:
    b, upgrade = released_backend
    now = _now(b)
    _register(b, DEST)
    # cleared, re-enabled (that row already pruned), captured, armed again
    _row(b, "abandoned", now - timedelta(hours=40), boundary="clear")
    _row(b, "delivered", now - timedelta(hours=10))
    _set_armed(b, DEST, now - timedelta(hours=5))
    _row(b, "delivered", now - timedelta(hours=1))
    # another destination, never reopened, with a capture before the upgrade
    _row(b, "abandoned", now - timedelta(hours=2), boundary="disable", dest=RETIRED)
    _row(b, "delivered", now - timedelta(hours=1), dest=RETIRED)
    b.raw("UPDATE siem_delivery_state SET boundary_settled_late_total = 5")
    upgrade()
    if disabled_before_first_refresh:
        _row(b, "delivered", _now(b) + timedelta(milliseconds=1))
        assert _cycle(b, 2, enabled=False)["armed_destination_key"] is None
    assert _late(_refresh_and_state(b)) == 0
    stored = state_store.read_state(b.db)["boundary_baseline_at"]
    baseline = b.db.dialect.parse_ts(stored)
    assert baseline is not None and baseline >= now
    # the defect signal still works after the baseline, and over a restart
    _row(b, "delivered", baseline + timedelta(milliseconds=1), dest=RETIRED)
    upgrade()
    state = _refresh_and_state(b)
    assert state["boundary_baseline_at"] == stored
    assert _late(state) == 1


def test_upgrade_without_boundary_rows_sets_no_baseline_and_ignores_old_counts(
    released_backend: Released,
) -> None:
    b, upgrade = released_backend
    b.raw("UPDATE siem_delivery_state SET boundary_settled_late_total = 3")
    upgrade()
    _row(b, "delivered", _now(b), boundary="disable")
    upgrade()  # a restart never sets a baseline
    state = _refresh_and_state(b)
    assert state["boundary_baseline_at"] is None
    assert _late(state) == 0


def test_a_released_worker_keeps_reading_the_state_row_over_the_upgrade() -> None:
    released_read = "SELECT * FROM siem_delivery_state WHERE id = 1"
    with _released_postgres() as (b, upgrade), b.pool.connection() as worker:
        worker.execute(released_read, prepare=True)
        worker.commit()
        upgrade()
        assert worker.execute(released_read, prepare=True).fetchone() is not None


def test_each_upgrade_file_blocks_the_writers_of_one_siem_table_at_most() -> None:
    files = _upgrade_files()
    assert files
    with _released_postgres() as (b, _), b.pool.connection() as conn:
        for name in files:
            existing = conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
            ).fetchall()
            conn.execute(migration_ddl(name))
            blocked = conn.execute(
                "SELECT DISTINCT relation::regclass::text FROM pg_locks "
                "WHERE pid = pg_backend_pid() AND locktype = 'relation' AND mode NOT IN "
                "('AccessShareLock', 'RowShareLock', 'RowExclusiveLock')"
            ).fetchall()
            conn.commit()
            assert len(set(blocked) & set(existing)) <= 1, name


def test_an_upgrade_interrupted_between_its_files_is_finished_by_the_next_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from code_indexer.server.storage.postgres.migrations.runner import MigrationRunner

    apply = MigrationRunner.apply_migration

    def _die_before_the_last_file(self: Any, path: Path) -> None:
        if path.name == _upgrade_files()[-1]:
            raise RuntimeError("killed")
        apply(self, path)

    with _released_postgres() as (b, upgrade):
        armed_at = _now(b) - timedelta(hours=5)
        _register(b, DEST)
        _set_armed(b, DEST, armed_at)
        _row(b, "abandoned", armed_at - timedelta(hours=1), boundary="clear")
        with monkeypatch.context() as patch:
            patch.setattr(MigrationRunner, "apply_migration", _die_before_the_last_file)
            with pytest.raises(RuntimeError, match="killed"):
                upgrade()
        first_file = "SELECT COUNT(captured_destination_key) FROM siem_delivery_queue"
        assert b.count(first_file) == 0
        assert _lacks_boundary_period(b)
        restarted_at = _now(b)
        upgrade()
        assert state_store.read_state(b.db)["boundary_baseline_at"] >= restarted_at
        copied = "SELECT COUNT(*) FROM siem_destinations WHERE last_armed_at = ?"
        assert b.count(copied, (armed_at,)) == 1
