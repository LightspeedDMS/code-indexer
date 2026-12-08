"""Leftover marker claim files are swept once older than the marker TTL.

A cleanup claims a marker by renaming it to ``.<name>.cleanup-<hex>``; a crash
between the rename and the unlink leaves that file behind, outside the
``*.json`` sweep. Real RefreshScheduler, real files, no mocks of the sweep.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from code_indexer.global_repos import control_plane_metadata
from code_indexer.global_repos.cleanup_manager import CleanupManager
from code_indexer.global_repos.query_tracker import QueryTracker
from code_indexer.global_repos.refresh_scheduler import (
    WRITE_MODE_MARKER_TTL_SECONDS,
    RefreshScheduler,
)
from code_indexer.server.startup.control_plane_metadata_wiring import (
    reconcile_startup_markers,
)
from tests.fixtures.refresh_scheduler_stores import real_metadata_store


def _scheduler(tmp_path: Path) -> RefreshScheduler:
    config = Mock()
    config.get_global_refresh_interval.return_value = 3600
    registry = Mock()
    registry.list_global_repos.return_value = []
    return RefreshScheduler(
        golden_repos_dir=str(tmp_path / "golden-repos"),
        config_source=config,
        query_tracker=Mock(spec=QueryTracker),
        cleanup_manager=Mock(spec=CleanupManager),
        registry=registry,
        golden_repo_metadata_backend=real_metadata_store(tmp_path / "server-data"),
    )


class TestLeftoverClaimSweep:
    def test_aged_claim_is_removed_and_fresh_claim_is_kept(
        self, tmp_path: Path
    ) -> None:
        scheduler = _scheduler(tmp_path)
        write_mode_dir = tmp_path / "golden-repos" / ".write_mode"
        write_mode_dir.mkdir(parents=True)
        aged = write_mode_dir / ".example-repo.json.cleanup-0a1b2c"
        fresh = write_mode_dir / ".example-repo.json.cleanup-3d4e5f"
        aged.write_text("{}")
        fresh.write_text("{}")
        old = time.time() - 2 * WRITE_MODE_MARKER_TTL_SECONDS
        os.utime(aged, (old, old))

        scheduler.cleanup_stale_write_mode_markers()

        assert not aged.exists()
        assert fresh.exists()


class TestClaimAgeCountsFromTheClaim:
    def test_sweep_during_a_claim_keeps_the_marker_to_restore(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from code_indexer.global_repos import write_mode_marker_cleanup as cleanup

        write_mode_dir = tmp_path / ".write_mode"
        write_mode_dir.mkdir()
        marker = write_mode_dir / "example-repo.json"
        marker.write_text('{"owner_token": "newer-session"}')
        old = time.time() - 2 * WRITE_MODE_MARKER_TTL_SECONDS
        os.utime(marker, (old, old))
        real_link = os.link

        def sweep_then_link(src: Any, dst: Any) -> None:
            # ^ why a sweep in another process lands between the claim and the restore
            cleanup.sweep_leftover_claims(write_mode_dir, WRITE_MODE_MARKER_TTL_SECONDS)
            real_link(src, dst)

        monkeypatch.setattr(cleanup.os, "link", sweep_then_link)

        removed = cleanup.remove_marker_if_unchanged(
            marker, '{"owner_token": "evaluated"}'
        )

        assert removed is False
        assert marker.read_text() == '{"owner_token": "newer-session"}'


#: Far more leftover claims than one sweep pass may handle.
_MANY_CLAIMS = 1000
#: Upper bound on how long the scheduler thread may take to run its first sweep.
_SCHEDULER_SWEEP_WAIT_SECONDS = 10


def _aged_claims(write_mode_dir: Path, count: int) -> None:
    write_mode_dir.mkdir(parents=True, exist_ok=True)
    old = time.time() - 2 * WRITE_MODE_MARKER_TTL_SECONDS
    for index in range(count):
        claim = write_mode_dir / f".repo-{index}.json.cleanup-{index:06x}"
        claim.write_text("{}")
        os.utime(claim, (old, old))


def _claims_left(write_mode_dir: Path) -> int:
    return len(list(write_mode_dir.glob(".*.json.cleanup-*")))


class TestClaimSweepIsOffTheStartupPathAndBounded:
    def test_start_leaves_the_claim_sweep_to_the_scheduler_thread(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        from code_indexer.global_repos import control_plane_metadata

        scheduler = _scheduler(tmp_path)
        scheduler.registry.list_due_repos.return_value = []  # the loop iterates it
        write_mode_dir = tmp_path / "golden-repos" / ".write_mode"
        _aged_claims(write_mode_dir, 1)
        real_sweep = control_plane_metadata.sweep_leftover_claims
        sweeping_threads: list = []
        swept = threading.Event()

        def recording_sweep(*args: Any, **kwargs: Any) -> None:
            sweeping_threads.append(threading.current_thread())
            real_sweep(*args, **kwargs)
            swept.set()

        monkeypatch.setattr(
            control_plane_metadata, "sweep_leftover_claims", recording_sweep
        )
        starter = threading.current_thread()
        scheduler.start()
        try:
            assert swept.wait(timeout=_SCHEDULER_SWEEP_WAIT_SECONDS)
        finally:
            scheduler.stop()

        assert starter not in sweeping_threads
        assert _claims_left(write_mode_dir) == 0

    def test_one_pass_removes_a_bounded_batch_and_passes_converge(
        self, tmp_path: Path
    ) -> None:
        from code_indexer.global_repos import write_mode_marker_cleanup as cleanup

        write_mode_dir = tmp_path / ".write_mode"
        _aged_claims(write_mode_dir, _MANY_CLAIMS)

        left_after_one_pass = None
        for _ in range(_MANY_CLAIMS):
            cleanup.sweep_leftover_claims(write_mode_dir, WRITE_MODE_MARKER_TTL_SECONDS)
            if left_after_one_pass is None:
                left_after_one_pass = _claims_left(write_mode_dir)
            if not _claims_left(write_mode_dir):
                break

        assert left_after_one_pass is not None
        assert 0 < left_after_one_pass < _MANY_CLAIMS
        assert _claims_left(write_mode_dir) == 0


def test_claim_scan_advances_past_fresh_and_denied_claims(
    tmp_path, monkeypatch, caplog
):
    scheduler = _scheduler(tmp_path)
    directory = scheduler.golden_repos_dir / ".write_mode"
    _aged_claims(directory, 102)
    with os.scandir(directory) as entries:
        claims = [Path(entry.path) for entry in entries]
    now = time.time()
    for claim in claims[:99]:
        os.utime(claim, (now, now))
    denied = claims[99]
    unlink = Path.unlink

    def reject_one(path, *args, **kwargs):
        if path == denied:
            raise PermissionError("simulated failure")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", reject_one)
    scheduler.cleanup_stale_write_mode_markers()
    assert all(claim.exists() for claim in claims)
    scheduler.cleanup_stale_write_mode_markers()

    assert all(claim.exists() for claim in claims[:100])
    assert not any(claim.exists() for claim in claims[100:])
    assert "Permission denied cleaning" in caplog.text


def test_startup_without_a_registry_resolves_no_path_on_the_event_loop(
    tmp_path: Path,
) -> None:
    scheduler = _scheduler(tmp_path)
    realpath = control_plane_metadata.os.path.realpath
    loop_calls: list[str] = []

    def observe(path: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            loop_calls.append(os.fspath(path))
        return realpath(path, *args, **kwargs)

    assert control_plane_metadata.installed_control_plane_metadata() is None
    with patch.object(control_plane_metadata.os.path, "realpath", observe):
        asyncio.run(reconcile_startup_markers(scheduler, None))

    assert loop_calls == []
