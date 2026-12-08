"""#2375: every uvicorn worker runs the enabled_features startup migration;
only one may write config.json, the others must see the key present, and
every worker must serve the recorded features."""

from __future__ import annotations

import json
import logging
import multiprocessing
import os
import traceback
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from multiprocessing.sharedctypes import Synchronized
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from code_indexer.server.features.loader import (
    FeatureCandidate,
    discover_installed_features,
)
from code_indexer.server.startup.enabled_features_migration import (
    record_installed_features_if_absent,
)
from code_indexer.server.utils.config_manager import ServerConfigManager

# ^ why: bound on each cross-process wait, never a fixed sleep
_WAIT_SECONDS = 30
# ^ why: the two workers' bounded waits can run one after the other
_JOIN_SECONDS = _WAIT_SECONDS * 2
# ^ why: a spawned worker imports the server and runs the whole create_app()
_BOOT_SECONDS = 120
_CTX = multiprocessing.get_context("fork")
# ^ why spawn, not fork; a forked worker inherits this process's config singleton and server modules
_SPAWN = multiprocessing.get_context("spawn")
_MIGRATION_LOGGER = "code_indexer.server.startup.enabled_features_migration"


class _SignallingConfigManager(ServerConfigManager):
    def __init__(self, server: str, after_read: Event) -> None:
        super().__init__(server)
        self._after_read = after_read

    def read_config_file(self) -> Optional[Dict[str, Any]]:
        raw = super().read_config_file()
        self._after_read.set()
        return raw


def _worker(
    server: str, first: bool, second_read: Event, discoveries: Synchronized[int]
) -> None:
    manager = (
        ServerConfigManager(server)
        if first
        else _SignallingConfigManager(server, second_read)
    )

    def discover() -> Dict[str, FeatureCandidate]:
        with discoveries.get_lock():
            discoveries.value += 1
        if first and not second_read.wait(_WAIT_SECONDS):
            raise TimeoutError("the second worker never read config.json")
        return {}

    record_installed_features_if_absent(manager, discover=discover)


def _reap(workers: Sequence[BaseProcess]) -> None:
    for worker in workers:
        if worker.is_alive():
            worker.terminate()
            worker.join(_WAIT_SECONDS)
        if worker.is_alive():
            worker.kill()
            worker.join(_WAIT_SECONDS)
        if worker.exitcode is not None:
            worker.close()


def _run_two_workers(server: Path, discoveries: Synchronized[int]) -> List[Any]:
    second_read = _CTX.Event()
    workers = [
        _CTX.Process(
            target=_worker, args=(str(server), first, second_read, discoveries)
        )
        for first in (True, False)
    ]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(_JOIN_SECONDS)
        return [worker.exitcode for worker in workers]
    finally:
        _reap(workers)


def test_only_one_of_two_workers_records_enabled_features(tmp_path: Path) -> None:
    # ^ invariant second worker reads config.json before the first writes; unlocked => 2 discoveries
    server = tmp_path / "server"
    server.mkdir()
    config = server / "config.json"
    config.write_text(json.dumps({"server_dir": str(server)}), encoding="utf-8")
    discoveries: Synchronized[int] = _CTX.Value("i", 0)

    assert _run_two_workers(server, discoveries) == [0, 0]
    assert discoveries.value == 1
    assert json.loads(config.read_text(encoding="utf-8"))["enabled_features"] == []


class _MigrationLines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.count = 0

    def emit(self, record: logging.LogRecord) -> None:
        if "had no enabled_features" in record.getMessage():
            self.count += 1


def _boot_worker(
    home: str, writer: bool, late_cached: Event, writer_booted: Event, out: Connection
) -> None:
    os.environ["HOME"] = home
    os.environ["CIDX_SERVER_DATA_DIR"] = str(Path(home) / ".cidx-server")
    lines = _MigrationLines()
    migration_logger = logging.getLogger(_MIGRATION_LOGGER)
    migration_logger.setLevel(logging.INFO)
    migration_logger.addHandler(lines)
    try:
        from code_indexer.server.services.config_service import get_config_service

        if writer:
            if not late_cached.wait(_BOOT_SECONDS):
                raise TimeoutError("the late worker never cached its config")
        else:
            # ^ invariant late worker caches the pre-migration config first, as its MemoryGovernor sampler does
            get_config_service().get_config()
            late_cached.set()
            if not writer_booted.wait(_BOOT_SECONDS):
                raise TimeoutError("the writing worker never finished booting")
        from code_indexer.server import app as app_module

        loaded = app_module.app.state.feature_registry.loaded
        out.send(("ok", sorted(item.manifest.name for item in loaded), lines.count))
    except BaseException:
        out.send(("error", traceback.format_exc(), lines.count))
    finally:
        if writer:
            writer_booted.set()
        out.close()


def _boot_two_workers(home: Path) -> List[Tuple[str, Any, int]]:
    late_cached, writer_booted = _SPAWN.Event(), _SPAWN.Event()
    pipes = [_SPAWN.Pipe(duplex=False) for _ in range(2)]
    workers = [
        _SPAWN.Process(
            target=_boot_worker,
            args=(str(home), writer, late_cached, writer_booted, sender),
        )
        for writer, (_, sender) in zip((True, False), pipes)
    ]
    try:
        for worker in workers:
            worker.start()
        results = []
        for receiver, _ in pipes:
            if not receiver.poll(_BOOT_SECONDS * 2):
                raise TimeoutError("a worker never reported its features")
            results.append(receiver.recv())
        return results
    finally:
        _reap(workers)
        for receiver, sender in pipes:
            receiver.close()
            sender.close()


@pytest.mark.slow
@pytest.mark.timeout(_BOOT_SECONDS * 3)
def test_every_worker_serves_the_recorded_features(tmp_path: Path) -> None:
    home = tmp_path / "home"
    server = home / ".cidx-server"
    server.mkdir(parents=True)
    config = server / "config.json"
    config.write_text(json.dumps({"server_dir": str(server)}), encoding="utf-8")
    installed = sorted(discover_installed_features())
    assert installed, "no feature add-on is installed in this environment"

    results = _boot_two_workers(home)

    assert [(status, names) for status, names, _ in results] == [
        ("ok", installed),
        ("ok", installed),
    ], results
    assert sum(count for _, _, count in results) == 1
    assert json.loads(config.read_text(encoding="utf-8"))["enabled_features"] == (
        installed
    )
