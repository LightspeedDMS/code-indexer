"""X-Ray's calibration provider uses the database selected by the server."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi import FastAPI

from cidx_xray.server.graph_governor.k_calibration_postgres import (
    XrayGraphKCalibrationPostgresBackend,
)
from cidx_xray.server.graph_governor.k_calibration_store import (
    KCalibrationSample,
    SqliteKCalibrationBackend,
    get_xray_k_provider,
)
from code_indexer.server.features.capabilities import (
    CoreStorageCapability,
    build_core_capabilities,
)
from code_indexer.server.features.migrations import run_feature_migrations
from code_indexer.server.features.registry import FeatureRegistry
from code_indexer.server.storage.factory import StorageFactory
from code_indexer.server.storage.postgres.connection_pool import ConnectionPool
from tests.utils.in_tree_features import loaded_in_tree_features
from tests.utils.live_pg import live_pg_dsn, private_schema


@pytest.mark.parametrize("mode", ["sqlite", "postgres"])
def test_xray_lifecycle_calibrates_in_shared_storage(tmp_path: Path, mode: str) -> None:
    if mode == "postgres":
        live_dsn = live_pg_dsn()
        from psycopg.conninfo import make_conninfo

        from code_indexer.server.storage.postgres.migrations.runner import (
            MigrationRunner,
        )

        # ^ external private_schema loses empty authority in socket URIs => use keyword conninfo
        dsn = make_conninfo(live_dsn, application_name="xray_calibration_test")
        with private_schema(dsn, "xray_k_", "") as scoped_dsn:
            with MigrationRunner(scoped_dsn) as runner:
                runner.run()
            _check_calibration(tmp_path, mode, scoped_dsn)
    else:
        _check_calibration(tmp_path, mode, "")


def _check_calibration(data_dir: Path, mode: str, dsn: str) -> None:
    db_path = data_dir / "cidx_server.db"
    backends = StorageFactory.create_backends(
        {"storage_mode": mode, "postgres_dsn": dsn}, data_dir=str(data_dir)
    )
    try:
        (xray,) = [
            feature
            for feature in loaded_in_tree_features()
            if feature.manifest.name == "xray"
        ]
        run_feature_migrations(
            [xray], storage_mode=mode, postgres_dsn=dsn, sqlite_path=str(db_path)
        )
        app = FastAPI()
        capabilities = build_core_capabilities(
            app,
            {
                "backend_registry": backends,
                "storage_mode": mode,
                "db_path_str": str(db_path),
            },
        )
        features = FeatureRegistry(
            [xray], installed=["xray"], capabilities=capabilities, core_version="test"
        )
        app.state.feature_registry = features
        features.start()
        try:
            _assert_calibrated(data_dir, backends.connection_pool)
        finally:
            features.stop()
    finally:
        for pool in (backends.connection_pool, backends.critical_connection_pool):
            if pool is not None:
                pool.close()


def _assert_calibrated(data_dir: Path, pool: object) -> None:
    provider = get_xray_k_provider()
    assert provider is not None
    store = provider._store
    if pool is None:
        assert isinstance(store, SqliteKCalibrationBackend)
    else:
        assert isinstance(pool, ConnectionPool)
        assert isinstance(store, XrayGraphKCalibrationPostgresBackend)
        assert isinstance(store._pool, CoreStorageCapability)
        assert store._pool._pool is pool

    store.record_sample(KCalibrationSample("java", 1000, 1, 1, 1, 19000))
    assert provider.get_k("java", conservative_default=100) == 19.0

    query = "SELECT actual_peak_rss FROM xray_graph_k_calibration_samples"
    if pool is None:
        with closing(sqlite3.connect(data_dir / "cidx_server.db")) as conn:
            assert conn.execute(query).fetchone() == (19000,)
        assert not (data_dir / "xray_k_calibration.db").exists()
    else:
        with pool.connection() as conn:
            assert conn.execute(query).fetchone() == (19000,)
