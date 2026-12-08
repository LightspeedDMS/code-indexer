"""Story #1787 AC16: live-PostgreSQL round-trip tests for
XrayGraphKCalibrationPostgresBackend.

Mirrors test_cleanup_pending_deletion_state_live_pg_1567.py's exact
pattern: gated by TEST_POSTGRES_DSN, skips cleanly when no PostgreSQL is
available (this project's existing posture -- these tests are not run
in CI, only locally against a real instance). X-Ray's feature migration
creates the calibration table in an isolated schema.

Per the project's "faithful DB mocks" lesson, this exercises a REAL
psycopg v3 connection -- not a mock -- so a silent no-op write cannot be
mistaken for a passing test.
"""

from contextlib import contextmanager

import pytest

from tests.utils.live_pg import live_pg_dsn, private_schema

HAS_PSYCOPG_FOR_LIVE_PG = False
try:
    from code_indexer.server.storage.postgres.connection_pool import ConnectionPool
    from cidx_xray.server.graph_governor.k_calibration_postgres import (
        XrayGraphKCalibrationPostgresBackend,
    )
    from cidx_xray.server.graph_governor.k_calibration_store import (
        KCalibrationSample,
    )

    HAS_PSYCOPG_FOR_LIVE_PG = True
except ImportError:
    pass


@contextmanager
def _backend(dsn: str, name: str):
    """Open a fresh ConnectionPool + XrayGraphKCalibrationPostgresBackend
    against *dsn*, closing the pool afterward. A FRESH pool/backend per
    call (never shared across writer/reader in a test) proves state is
    genuinely persisted server-side, not cached in-process."""
    pool = ConnectionPool(dsn, name=name)
    try:
        yield XrayGraphKCalibrationPostgresBackend(pool)
    finally:
        pool.close()


@pytest.fixture()
def k_calibration_table():
    from cidx_xray.server.migrations import XRAY_MIGRATIONS
    from code_indexer.server.storage.postgres.migrations.runner import MigrationRunner

    with private_schema(live_pg_dsn(), "xray_calibration_", "") as dsn:
        with MigrationRunner(dsn) as runner:
            assert runner.run_feature_migrations([("xray", XRAY_MIGRATIONS)]) == {
                "xray": 1
            }
        yield dsn


pytestmark = pytest.mark.skipif(
    not HAS_PSYCOPG_FOR_LIVE_PG, reason="psycopg not available"
)


def _sample(actual_peak_rss: int) -> "KCalibrationSample":
    return KCalibrationSample(
        language="java",
        source_bytes=1000,
        decls=1,
        call_sites=1,
        candidate_edges=1,
        actual_peak_rss=actual_peak_rss,
    )


def test_record_sample_then_get_k_round_trips_through_a_new_instance_live(
    k_calibration_table,
):
    dsn = k_calibration_table

    with _backend(dsn, "story1787-live-write") as write_backend:
        write_backend.record_sample(_sample(19000))

    with _backend(dsn, "story1787-live-read") as read_backend:
        assert read_backend.get_k("java") == 19.0


def test_multiple_samples_return_the_max_not_the_average_live(k_calibration_table):
    dsn = k_calibration_table

    with _backend(dsn, "story1787-live-multi") as backend:
        backend.record_sample(_sample(10500))
        backend.record_sample(_sample(19000))
        assert backend.get_k("java") == 19.0


def test_get_k_returns_none_for_a_language_with_no_recorded_samples_live(
    k_calibration_table,
):
    dsn = k_calibration_table

    with _backend(dsn, "story1787-live-miss") as backend:
        assert backend.get_k("cobol") is None
