from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional

import anyio
import pytest
from cidx_sdk import FeatureLoadError
from fastapi.testclient import TestClient

from code_indexer.server.auth import dependencies
from code_indexer.server.auth.user_manager import UserRole
from code_indexer.server.features.loader import (
    FeatureCandidate,
    discover_installed_features,
)
from code_indexer.server.features.registry import set_active_registry
from code_indexer.server.installer import ServerInstaller
from code_indexer.server.services.config_service import ConfigService
from code_indexer.server.startup.enabled_features_migration import (
    EnabledFeaturesMigrationError,
    record_installed_features_at_startup,
    record_installed_features_if_absent,
)
from code_indexer.server.startup.feature_wiring import (
    build_feature_registry,
    load_configured_features,
    start_features,
    stop_features,
)
from code_indexer.server.utils.config_manager import ServerConfigManager
from tests.unit.server._isolated_app import isolated_app
from tests.unit.server.features.test_xray_removability import (
    ADMIN,
    PASSWORD,
    XRAY_TOOLS,
)

SAMPLE = ("sample", "sample-dependent")
UPGRADED_CONFIG: Dict[str, object] = {"storage_mode": "sqlite"}


def _samples_only() -> Dict[str, FeatureCandidate]:
    return {k: v for k, v in discover_installed_features().items() if k in SAMPLE}


def _never_discover() -> Dict[str, FeatureCandidate]:
    raise AssertionError("discovery must not run for an explicit value")


def _server(root: Path, config: Dict[str, object]) -> Path:
    server = root / "server"
    server.mkdir()
    (server / "config.json").write_text(
        json.dumps({"server_dir": str(server), **config}), encoding="utf-8"
    )
    return server


INSTALL_PORT = 8090


def _installed_server(root: Path) -> Path:
    server = root / "server"
    server.mkdir()
    # ^ why __new__, not ServerInstaller(); __init__ creates ~/.cidx-server, create_server_config reads only config_manager
    installer = ServerInstaller.__new__(ServerInstaller)
    installer.config_manager = ServerConfigManager(str(server))
    installer.create_server_config(port=INSTALL_PORT)
    return server


def _loaded(server: Path) -> List[str]:
    config = ServerConfigManager(str(server)).load_config()
    registry = build_feature_registry(config, discover=_samples_only)
    return sorted(item.manifest.name for item in registry.loaded)


def test_absent_key_records_every_installed_feature_and_loads_them(
    tmp_path: Path,
    installed_sample_features: Dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = _server(tmp_path, UPGRADED_CONFIG)
    caplog.set_level(logging.INFO)

    recorded = record_installed_features_if_absent(
        ServerConfigManager(str(server)), discover=_samples_only
    )

    assert recorded == sorted(SAMPLE)
    on_disk = json.loads((server / "config.json").read_text(encoding="utf-8"))
    assert on_disk == {
        "server_dir": str(server),
        **UPGRADED_CONFIG,
        "enabled_features": sorted(SAMPLE),
    }
    assert _loaded(server) == sorted(SAMPLE)
    lines = [
        r.getMessage() for r in caplog.records if "enabled_features" in r.getMessage()
    ]
    assert len(lines) == 1, lines
    assert "sample, sample-dependent" in lines[0]


def test_install_server_config_takes_the_migration_path(
    tmp_path: Path, installed_sample_features: Dict[str, str]
) -> None:
    server = _installed_server(tmp_path)
    assert "enabled_features" not in json.loads(
        (server / "config.json").read_text(encoding="utf-8")
    )

    recorded = record_installed_features_if_absent(
        ServerConfigManager(str(server)), discover=_samples_only
    )

    assert recorded == sorted(SAMPLE)
    assert _loaded(server) == sorted(SAMPLE)


@pytest.mark.parametrize("explicit", [[], ["sample"]], ids=["empty", "subset"])
def test_explicit_value_is_never_changed(
    tmp_path: Path, installed_sample_features: Dict[str, str], explicit: List[str]
) -> None:
    server = _server(tmp_path, {**UPGRADED_CONFIG, "enabled_features": explicit})
    before = (server / "config.json").read_bytes()
    inode = os.stat(server / "config.json").st_ino

    recorded = record_installed_features_if_absent(
        ServerConfigManager(str(server)), discover=_never_discover
    )

    assert recorded is None
    assert (server / "config.json").read_bytes() == before
    assert os.stat(server / "config.json").st_ino == inode
    assert _loaded(server) == explicit


def test_uninstalled_name_still_stops_startup(
    tmp_path: Path, installed_sample_features: Dict[str, str]
) -> None:
    server = _server(tmp_path, {"enabled_features": ["not-installed"]})

    recorded = record_installed_features_if_absent(
        ServerConfigManager(str(server)), discover=_never_discover
    )

    assert recorded is None
    with pytest.raises(FeatureLoadError, match="not-installed"):
        _loaded(server)


def test_write_failure_fails_loudly(
    tmp_path: Path, installed_sample_features: Dict[str, str]
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root writes into a read-only directory")
    server = _server(tmp_path, UPGRADED_CONFIG)
    before = (server / "config.json").read_bytes()
    server.chmod(0o500)
    try:
        with pytest.raises(EnabledFeaturesMigrationError, match="config.json"):
            record_installed_features_if_absent(
                ServerConfigManager(str(server)), discover=_samples_only
            )
    finally:
        server.chmod(0o700)
    assert (server / "config.json").read_bytes() == before


@pytest.mark.parametrize(
    "content", ['{"storage_mode": ', '["storage_mode"]'], ids=["invalid", "not-object"]
)
def test_unusable_config_names_the_file(tmp_path: Path, content: str) -> None:
    server = tmp_path / "server"
    server.mkdir()
    config_file = server / "config.json"
    config_file.write_text(content, encoding="utf-8")

    with pytest.raises(EnabledFeaturesMigrationError) as raised:
        record_installed_features_if_absent(
            ServerConfigManager(str(server)), discover=_never_discover
        )

    assert str(config_file) in str(raised.value)
    assert config_file.read_text(encoding="utf-8") == content


def test_second_boot_does_not_rewrite(
    tmp_path: Path, installed_sample_features: Dict[str, str]
) -> None:
    server = _server(tmp_path, UPGRADED_CONFIG)
    manager = ServerConfigManager(str(server))
    assert record_installed_features_if_absent(manager, discover=_samples_only)
    after_first = os.stat(server / "config.json")

    assert (
        record_installed_features_if_absent(manager, discover=_never_discover) is None
    )
    after_second = os.stat(server / "config.json")
    assert (after_second.st_ino, after_second.st_mtime_ns) == (
        after_first.st_ino,
        after_first.st_mtime_ns,
    )


def test_no_config_file_is_left_to_the_config_load(tmp_path: Path) -> None:
    server = tmp_path / "server"
    server.mkdir()

    recorded = record_installed_features_if_absent(
        ServerConfigManager(str(server)), discover=_never_discover
    )

    assert recorded is None
    assert not (server / "config.json").exists()


def test_startup_republishes_a_config_loaded_before_the_migration(
    tmp_path: Path, installed_sample_features: Dict[str, str]
) -> None:
    server = _server(tmp_path, UPGRADED_CONFIG)
    service = ConfigService(str(server))
    assert service.get_config().enabled_features == []

    record_installed_features_at_startup(service, discover=_samples_only)

    assert service.get_config().enabled_features == sorted(SAMPLE)


def _start_worker(service: ConfigService, db_path: str) -> None:
    record_installed_features_at_startup(service, discover=_samples_only)
    service.initialize_runtime_db(db_path)


class _PeerWritesAfterFirstRead(ServerConfigManager):
    def __init__(self, server: Path, db_path: str) -> None:
        super().__init__(str(server))
        self._server = server
        self._db_path = db_path
        self._armed = False

    def arm(self) -> None:
        self._armed = True

    def read_config_file(self) -> Optional[Dict[str, Any]]:
        raw = super().read_config_file()
        if self._armed:
            self._armed = False
            _start_worker(ConfigService(str(self._server)), self._db_path)
        return raw


@pytest.mark.parametrize("peer_writes", ["before_first_read", "while_waiting_for_lock"])
def test_worker_losing_the_migration_never_strips_its_stale_config_back(
    tmp_path: Path, installed_sample_features: Dict[str, str], peer_writes: str
) -> None:
    from code_indexer.server.storage.database_manager import DatabaseSchema

    server = _server(tmp_path, UPGRADED_CONFIG)
    db_path = str(server / "data" / "cidx_server.db")
    DatabaseSchema(db_path).initialize_database()
    manager = _PeerWritesAfterFirstRead(server, db_path)
    loser = ConfigService(str(server), config_manager=manager)
    # ^ invariant a config read before the migration (the MemoryGovernor sampler does it) holds []
    assert loser.get_config().enabled_features == []
    if peer_writes == "before_first_read":
        _start_worker(ConfigService(str(server)), db_path)
    else:
        manager.arm()

    record_installed_features_at_startup(loser, discover=_never_discover)
    loser.initialize_runtime_db(db_path)

    assert loser.get_config().enabled_features == sorted(SAMPLE)
    on_disk = json.loads((server / "config.json").read_text(encoding="utf-8"))
    assert on_disk["enabled_features"] == sorted(SAMPLE)


def _bearer(client: TestClient) -> Dict[str, str]:
    jwt = dependencies.jwt_manager
    assert jwt is not None
    token = jwt.create_token({"username": ADMIN, "role": UserRole.ADMIN.value})
    client.cookies.clear()
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module", params=["upgraded", "install-server"])
def booted_app(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[SimpleNamespace]:
    root = tmp_path_factory.mktemp(request.param)
    if request.param == "upgraded":
        server = _server(root, UPGRADED_CONFIG)
    else:
        server = _installed_server(root)
    with isolated_app(root) as app:
        app.state.user_manager.create_user(ADMIN, PASSWORD, UserRole.ADMIN)
        anyio.run(load_configured_features, app, None)
        anyio.run(start_features, app)
        client = TestClient(app)
        try:
            yield SimpleNamespace(server=server, client=client)
        finally:
            client.close()
            anyio.run(stop_features, app)
            set_active_registry(None)


def test_config_without_the_key_serves_xray_and_scip_tools_after_boot(
    booted_app: SimpleNamespace,
) -> None:
    on_disk = json.loads((booted_app.server / "config.json").read_text("utf-8"))
    assert on_disk["enabled_features"] == sorted(discover_installed_features())
    assert {"xray", "scip"} <= set(on_disk["enabled_features"])

    response = booted_app.client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers=_bearer(booted_app.client),
    )
    assert response.status_code == 200, response.text
    tools = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert XRAY_TOOLS | {"scip_definition"} <= tools
