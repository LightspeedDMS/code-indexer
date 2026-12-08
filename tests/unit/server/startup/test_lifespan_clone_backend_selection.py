"""An invalid clone mode refuses server startup; an unhealthy valid mode does not.

Runs the REAL startup path (``TestClient(create_app())`` as a context manager)
against an isolated server data dir whose bootstrap ``config.json`` selects the
clone mode. A misspelled ``clone_backend`` must stop startup instead of starting
with no snapshot manager; a valid mode whose service is unreachable keeps the
released non-fatal handling.
"""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def app_with_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> Iterator[Callable[[Dict[str, Any]], FastAPI]]:
    from code_indexer.server.app import create_app
    from code_indexer.server.services.config_service import reset_config_service

    monkeypatch.setenv("CIDX_SERVER_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CIDX_DATA_DIR", str(tmp_path))

    def build(config: Dict[str, Any]) -> FastAPI:
        (tmp_path / "config.json").write_text(
            json.dumps({"enabled_features": [], "auto_watch_enabled": False, **config})
        )
        reset_config_service()
        app: FastAPI = create_app()
        return app

    yield build
    reset_config_service()


@pytest.mark.slow
def test_unknown_clone_backend_refuses_startup(app_with_config) -> None:
    from code_indexer.server.startup.clone_backend_wiring import (
        CloneBackendSelectionError,
    )

    app = app_with_config({"clone_backend": "lcoal"})

    with pytest.raises(CloneBackendSelectionError, match="lcoal"):
        with TestClient(app):
            pass


@pytest.mark.slow
def test_unreachable_cow_daemon_still_starts_without_snapshots(
    app_with_config, tmp_path
) -> None:
    app = app_with_config(
        {
            "clone_backend": "cow-daemon",
            "cow_daemon": {
                "daemon_url": "http://127.0.0.1:9",
                "mount_point": str(tmp_path / "no-such-mount"),
                "daemon_storage_path": str(tmp_path / "no-such-storage"),
            },
        }
    )

    with TestClient(app):
        assert app.state.snapshot_manager is None


@pytest.mark.slow
@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"content_service": ""},
        {"content_service": {}},
        {"content_service": {"endpoint": 123}},
    ],
    ids=["missing", "empty-string", "empty-object", "non-string-endpoint"],
)
def test_delegated_clone_requires_a_content_service(app_with_config, settings) -> None:
    from code_indexer.server.startup.clone_backend_wiring import (
        CloneBackendSelectionError,
    )

    app = app_with_config({"clone_backend": "delegated", **settings})

    with pytest.raises(
        CloneBackendSelectionError, match=r"requires content_service\.endpoint"
    ):
        with TestClient(app):
            pass


@pytest.mark.slow
def test_empty_clone_backend_selects_local(
    app_with_config: Callable[[Dict[str, Any]], FastAPI],
) -> None:
    from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

    app = app_with_config({"clone_backend": ""})
    with TestClient(app):
        assert isinstance(app.state.snapshot_manager._clone_backend, LocalCloneBackend)
