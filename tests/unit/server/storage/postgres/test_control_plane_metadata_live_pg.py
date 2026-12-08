"""Live-PostgreSQL tests for ControlPlaneMetadataPostgresBackend (step 5a).

Runs the real migration 081 DDL in a private schema and drives the backend
over a real psycopg pool -- the cluster twin of the SQLite tests in
tests/unit/global_repos/test_control_plane_metadata.py. Skips without
TEST_POSTGRES_DSN; guarded against non-disposable databases.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterator

import pytest

from code_indexer.global_repos.control_plane_metadata import ControlPlaneMetadata
from code_indexer.global_repos.write_mode_marker_cleanup import WRITE_MODE_OWNER
from code_indexer.global_repos.write_mode_markers import WriteModeMarkers
from code_indexer.server.services.alias_lock_store.postgres_store import (
    PostgresAliasLockStore,
)
from code_indexer.server.services.alias_lock_store.sqlite_store import (
    SqliteAliasLockStore,
)

from code_indexer.server.storage.protocols.control_plane_metadata_backend import (
    KIND_ALIAS,
    KIND_WRITE_MODE,
    format_updated_at,
)
from tests.utils.live_pg import live_pg_dsn, migration_ddl, private_schema


@pytest.fixture
def backend() -> Iterator[object]:
    from code_indexer.server.storage.postgres.connection_pool import ConnectionPool
    from code_indexer.server.storage.postgres.control_plane_metadata_backend import (
        ControlPlaneMetadataPostgresBackend,
    )

    dsn = live_pg_dsn()
    with private_schema(
        dsn,
        "cidx_cpm_",
        migration_ddl(
            "081_control_plane_metadata.sql",
            "082_metadata_outbox.sql",
        ),
    ) as scoped:
        pool = ConnectionPool(scoped, min_size=0, max_size=4, name="test")
        try:
            yield ControlPlaneMetadataPostgresBackend(pool)
        finally:
            pool.close()


def test_put_get_list_delete(backend):
    backend.put(KIND_ALIAS, "a_b-global", {"target_path": "/s/1"})
    backend.put(KIND_ALIAS, "aXb-global", {"target_path": "/s/2"})
    backend.put(KIND_WRITE_MODE, "a_b", {"source_path": "/live"})

    assert backend.get(KIND_ALIAS, "a_b-global") == {"target_path": "/s/1"}
    assert set(backend.list_all(KIND_ALIAS, "a_b")) == {"a_b-global"}
    assert backend.list_all(KIND_WRITE_MODE) == {"a_b": {"source_path": "/live"}}

    backend.delete(KIND_ALIAS, "a_b-global")
    assert backend.get(KIND_ALIAS, "a_b-global") is None


def test_deleted_at_is_the_tombstone_and_survives_a_put(backend):
    assert backend.deleted_at(KIND_ALIAS, "gone-global") is None
    backend.put(KIND_ALIAS, "gone-global", {"target_path": "/s/1"})
    backend.delete(KIND_ALIAS, "gone-global")
    deleted = backend.deleted_at(KIND_ALIAS, "gone-global")

    backend.put(KIND_ALIAS, "gone-global", {"target_path": "/s/2"})

    assert deleted is not None
    assert backend.deleted_at(KIND_ALIAS, "gone-global") == deleted


def test_import_if_newer_never_older_over_newer(backend):
    now = datetime.now(timezone.utc)
    backend.put(KIND_ALIAS, "repo-global", {"target_path": "/s/registry"})

    stored_old = backend.import_if_newer(
        KIND_ALIAS,
        "repo-global",
        {"target_path": "/s/old-file"},
        format_updated_at(now - timedelta(hours=1)),
    )
    stored_new = backend.import_if_newer(
        KIND_ALIAS,
        "repo-global",
        {"target_path": "/s/new-file"},
        format_updated_at(now + timedelta(hours=1)),
    )
    stored_missing = backend.import_if_newer(
        KIND_ALIAS, "fresh-global", {"target_path": "/s/f"}, format_updated_at(now)
    )

    assert (stored_old, stored_new, stored_missing) == (False, True, True)
    assert backend.get(KIND_ALIAS, "repo-global") == {"target_path": "/s/new-file"}


def test_alias_import_never_resurrects_a_deleted_key(backend):
    """The delete's tombstone outranks any file dated before it; a file dated
    after it (an old-image pod re-creating the key) still imports."""
    now = datetime.now(timezone.utc)
    backend.put(KIND_ALIAS, "repo", {"target_path": "/live"})
    backend.delete(KIND_ALIAS, "repo")

    stale = backend.import_if_newer(
        KIND_ALIAS,
        "repo",
        {"target_path": "/live"},
        format_updated_at(now - timedelta(hours=1)),
    )
    assert stale is False
    assert backend.get(KIND_ALIAS, "repo") is None

    recreated = backend.import_if_newer(
        KIND_ALIAS,
        "repo",
        {"target_path": "/again"},
        format_updated_at(now + timedelta(hours=1)),
    )
    assert recreated is True
    assert backend.get(KIND_ALIAS, "repo") == {"target_path": "/again"}


def test_marker_compare_delete_fences_a_new_session_and_discards_legacy_file(
    backend, tmp_path
):
    component = ControlPlaneMetadata(tmp_path, backend=backend, cluster=True)
    markers = WriteModeMarkers(tmp_path, metadata=component)
    markers.enter("repo-global", "/live", "old-session")
    old = markers.snapshot("repo")
    assert old is not None and old.document is not None
    component.put(
        KIND_WRITE_MODE, "repo", {**old.document, "owner_token": "new-session"}
    )

    assert not markers.remove_if_unchanged("repo", old)
    assert backend.deleted_at(KIND_WRITE_MODE, "repo") is None
    assert backend.outbox_depth() == 0

    new = markers.snapshot("repo")
    assert new is not None and new.document is not None
    assert new.document["owner_token"] == "new-session"
    component.files.write(KIND_WRITE_MODE, "repo", new.document)
    assert markers.remove_if_unchanged("repo", new)
    assert backend.outbox_depth() == 0
    assert not markers.exists("repo")
    locks = SqliteAliasLockStore(tmp_path / "locks")
    assert (
        component.discard_legacy_marker_batch(
            component.files.scan_marker_names(),
            lambda name, token: locks.is_held_by(name, WRITE_MODE_OWNER, token),
        )
        == 0
    )
    assert not component.files.path_for(KIND_WRITE_MODE, "repo").exists()
    assert backend.get(KIND_WRITE_MODE, "repo") is None
    assert backend.deleted_at(KIND_WRITE_MODE, "repo") is None


@pytest.mark.parametrize("existing_row", [True, False], ids=["renewal", "acquisition"])
def test_marker_discard_retries_while_lease_write_is_in_flight(
    backend, tmp_path, existing_row: bool
) -> None:
    import psycopg

    dsn = live_pg_dsn()
    with private_schema(
        dsn,
        "cidx_alias_",
        migration_ddl(
            "043_golden_repo_alias_locks.sql", "077_golden_repo_alias_locks_lease.sql"
        ),
    ) as scoped:
        alias, token = "example-repo", "session"
        component = ControlPlaneMetadata(tmp_path, backend=backend, cluster=True)
        component.files.write(KIND_WRITE_MODE, alias, {"owner_token": token})
        marker = component.files.path_for(KIND_WRITE_MODE, alias)
        original = marker.read_bytes()
        locks = PostgresAliasLockStore(scoped)

        def holds_lease(name: str, owner_token: str) -> bool:
            return locks.is_held_by(name, WRITE_MODE_OWNER, owner_token)

        with psycopg.connect(scoped, autocommit=True) as writer:
            if existing_row:
                writer.execute(
                    "INSERT INTO golden_repo_alias_locks "
                    "(lock_key, owner_token, operation, ttl_seconds, last_renewed_at) "
                    "VALUES (%s, %s, %s, 60, CURRENT_TIMESTAMP - INTERVAL '1 hour')",
                    (alias, token, WRITE_MODE_OWNER),
                )
                assert not holds_lease(alias, token)
            with writer.transaction():
                writer.execute(
                    "INSERT INTO golden_repo_alias_locks "
                    "(lock_key, owner_token, operation, ttl_seconds) "
                    "VALUES (%s, %s, %s, 60) ON CONFLICT (lock_key) DO UPDATE "
                    "SET last_renewed_at = CURRENT_TIMESTAMP",
                    (alias, token, WRITE_MODE_OWNER),
                )
                with pytest.raises(psycopg.errors.LockNotAvailable):
                    holds_lease(alias, token)
                assert (
                    component.discard_legacy_marker_batch(
                        component.files.scan_marker_names(), holds_lease
                    )
                    == 1
                )
                assert marker.read_bytes() == original
            assert holds_lease(alias, token)
            assert backend.get(KIND_WRITE_MODE, alias) is None
