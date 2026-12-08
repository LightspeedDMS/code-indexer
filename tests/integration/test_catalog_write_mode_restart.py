"""Catalog MCP sessions leave neither a legacy marker nor an outbox replay."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from tests.e2e.server.mcp_helpers import call_mcp_tool, parse_mcp_result
from tests.utils.live_pg import live_pg_dsn


def _tool(
    client: TestClient, tool: str, args: dict[str, Any], headers: dict[str, str]
) -> dict[str, Any]:
    response = call_mcp_tool(client, tool, args, headers)
    assert response.status_code == 200, response.status_code
    result: dict[str, Any] = parse_mcp_result(response.json())
    return result


def _call(client: TestClient, tool: str, headers: dict[str, str]) -> dict[str, Any]:
    result = _tool(client, tool, {"repo_alias": "cidx-meta-global"}, headers)
    assert result["success"], result
    return result


def _login(client: TestClient) -> dict[str, str]:
    login = client.post(
        "/auth/login",
        json={
            "username": "admin",
            "password": "admin",  # betterleaks:allow placeholder test value
        },
    )
    assert login.status_code == 200, login.status_code
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _configure_app(tmp_path, monkeypatch, request, storage_mode: str, node_id: str):
    config: dict[str, Any] = {
        "server_dir": str(tmp_path),
        "storage_mode": storage_mode,
        "host": "127.0.0.1",
        "port": 8000,
        "workers": 1,
        "enabled_features": [],
    }
    if storage_mode == "postgres":
        config.update(postgres_dsn=live_pg_dsn(), cluster={"node_id": node_id})
    monkeypatch.setenv("CIDX_SERVER_DATA_DIR", str(tmp_path))
    (tmp_path / "config.json").write_text(json.dumps(config))

    from code_indexer.server import app as app_module
    from code_indexer.server.utils.primary_instance_lock import (
        release_primary_instance_lock,
    )

    request.addfinalizer(lambda: release_primary_instance_lock(str(tmp_path)))
    monkeypatch.delitem(vars(app_module), "app", raising=False)
    monkeypatch.setattr(app_module, "_initialized", False)
    return app_module


@pytest.mark.parametrize("storage_mode", ["sqlite", "postgres"])
def test_two_catalog_exits_and_restart(tmp_path, monkeypatch, request, storage_mode):
    from code_indexer.global_repos.control_plane_metadata import KIND_WRITE_MODE
    from code_indexer.server.startup import control_plane_metadata_wiring as wiring

    from code_indexer.server.utils.primary_instance_lock import (
        release_primary_instance_lock,
    )

    app_module = _configure_app(
        tmp_path, monkeypatch, request, storage_mode, "write-mode-restart-test"
    )
    app = app_module.app
    with TestClient(app) as client:
        headers = _login(client)
        metadata = app.state.control_plane_metadata
        assert metadata.cluster == (storage_mode == "postgres")
        backend = metadata.backend
        sweeper = app.state.metadata_outbox_sweeper
        sweeper.stop()
        marker_file = metadata.files.path_for(KIND_WRITE_MODE, "cidx-meta")

        _call(client, "enter_write_mode", headers)
        first = backend.get(KIND_WRITE_MODE, "cidx-meta")
        assert first is not None
        sweeper.sweep_once()
        assert not marker_file.exists()
        assert _call(client, "exit_write_mode", headers)["message"].startswith(
            "Refresh complete"
        )
        _call(client, "enter_write_mode", headers)
        second = backend.get(KIND_WRITE_MODE, "cidx-meta")
        assert second is not None and second["owner_token"] != first["owner_token"]
        assert _call(client, "exit_write_mode", headers)["message"].startswith(
            "Refresh complete"
        )
        sweeper.sweep_once()
        assert backend.get(KIND_WRITE_MODE, "cidx-meta") is None
        assert all(row.kind != KIND_WRITE_MODE for row in backend.outbox_rows())
        assert not marker_file.exists()
        assert not app.state.global_lifecycle_manager.refresh_scheduler.is_write_locked(
            "cidx-meta"
        )
        # A previous release could have left the first marker file behind.
        metadata.files.write(KIND_WRITE_MODE, "cidx-meta", first)
        scheduler = app.state.global_lifecycle_manager.refresh_scheduler
        live_token = "legacy-live-session"
        assert scheduler.write_lock_manager.acquire(
            "legacy-live",
            owner_name="mcp_write_mode",
            owner_token=live_token,
            heartbeat=False,
        )
        metadata.files.write(
            KIND_WRITE_MODE,
            "legacy-live",
            {
                "owner_token": live_token,
                "source_path": first["source_path"],
                "entered_at": first["entered_at"],
            },
        )

    done = threading.Event()
    reading = threading.Event()
    allow_read = threading.Event()
    lifespan_threads: list[int] = []
    reader_threads: list[int] = []
    real_reconcile = wiring.reconcile_startup_markers

    async def reconcile(*args: Any) -> None:
        lifespan_threads.append(threading.get_ident())
        await real_reconcile(*args)
        done.set()

    monkeypatch.setattr(wiring, "reconcile_startup_markers", reconcile)
    release_primary_instance_lock(str(tmp_path))
    restarted = app_module.create_app()
    monkeypatch.setattr(app_module, "app", restarted)
    metadata = restarted.state.control_plane_metadata
    real_read = metadata.files.read_bytes

    def blocked_marker_read(kind, name):
        reader_threads.append(threading.get_ident())
        reading.set()
        assert allow_read.wait(10), "app did not become ready during marker I/O"
        return real_read(kind, name)

    monkeypatch.setattr(metadata.files, "read_bytes", blocked_marker_read)
    with TestClient(restarted) as client:
        try:
            assert reading.wait(10)
            assert client.get("/healthz").status_code == 200
        finally:
            allow_read.set()
        assert done.wait(10), "startup marker reconciliation did not finish"
        assert set(reader_threads).isdisjoint(lifespan_threads)
        assert metadata.backend.get(KIND_WRITE_MODE, "cidx-meta") is None
        assert not marker_file.exists()
        assert metadata.backend.get(KIND_WRITE_MODE, "legacy-live") is None
        assert metadata.files.path_for(KIND_WRITE_MODE, "legacy-live").exists()
        scheduler = restarted.state.global_lifecycle_manager.refresh_scheduler
        assert scheduler.is_write_locked("legacy-live")
        assert scheduler.release_write_lock(
            "legacy-live", owner_name="mcp_write_mode", owner_token=live_token
        )


@pytest.mark.parametrize("storage_mode", ["sqlite", "postgres"])
def test_startup_cleanup_keeps_a_session_opened_after_a_live_rollback(
    tmp_path, monkeypatch, request, storage_mode
):
    from code_indexer.global_repos.control_plane_metadata import KIND_WRITE_MODE
    from code_indexer.server.startup import control_plane_metadata_wiring as wiring

    app_module = _configure_app(
        tmp_path, monkeypatch, request, storage_mode, "write-mode-rollback-test"
    )
    scan_started, resume_scan, done = (threading.Event() for _ in range(3))
    real_reconcile = wiring.reconcile_startup_markers

    async def reconcile(*args: Any) -> None:
        await real_reconcile(*args)
        done.set()

    monkeypatch.setattr(wiring, "reconcile_startup_markers", reconcile)
    app = app_module.app
    metadata = app.state.control_plane_metadata
    marker_file = metadata.files.path_for(KIND_WRITE_MODE, "cidx-meta")
    real_scan = metadata.files.scan_marker_names

    def scan_after_rollback():
        scan_started.set()
        assert resume_scan.wait(20), "the rollback did not finish"
        yield from real_scan()

    monkeypatch.setattr(metadata.files, "scan_marker_names", scan_after_rollback)
    alias = {"repo_alias": "cidx-meta-global"}
    with TestClient(app) as client:
        try:
            assert scan_started.wait(15), "startup marker cleanup did not start"
            assert not metadata.reads_files()
            headers = _login(client)
            app.state.config_service.update_setting(
                "control_plane_metadata", "metadata_read_source", "files"
            )
            assert metadata.reads_files()
            entered = _call(client, "enter_write_mode", headers)
            assert marker_file.is_file()
            token = metadata.marker_snapshot("cidx-meta").document["owner_token"]
        finally:
            resume_scan.set()
        assert done.wait(20), "startup marker reconciliation did not finish"
        assert marker_file.is_file(), "startup cleanup removed a live session"
        assert metadata.marker_snapshot("cidx-meta").document["owner_token"] == token
        assert metadata.backend.get(KIND_WRITE_MODE, "cidx-meta") is None
        created = _tool(
            client,
            "create_file",
            {
                "repository_alias": "cidx-meta-global",
                "file_path": "written-after-cleanup.md",
                "content": "synthetic",
            },
            headers,
        )
        assert created.get("success"), created
        assert (Path(entered["source_path"]) / "written-after-cleanup.md").is_file()
        exited = _tool(client, "exit_write_mode", alias, headers)
        assert exited.get("success") and "warning" not in exited, exited
        assert not marker_file.exists()
        scheduler = app.state.global_lifecycle_manager.refresh_scheduler
        assert not scheduler.is_write_locked("cidx-meta")
