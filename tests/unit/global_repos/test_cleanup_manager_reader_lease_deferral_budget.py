"""A snapshot blocked by a live reader lease escalates once its deferral
budget is spent, instead of being re-checked silently every loop tick.

Real CleanupManager, real VersionedSnapshotManager over a LocalCloneBackend,
real snapshot directory and a real live SnapshotReaderLease. No mocks.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator

import pytest

from code_indexer.global_repos.cleanup_manager import CleanupManager
from code_indexer.global_repos.query_tracker import QueryTracker
from code_indexer.global_repos.snapshot_reader_lease import (
    SnapshotReaderLease,
    ensure_primary_lease_directory,
)
from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend
from code_indexer.server.storage.shared.snapshot_manager import (
    VersionedSnapshotManager,
)

_LIVE_LEASE_TTL_SECONDS = 3600.0
_COOL_DOWN_SECONDS = 3600.0


class _CountsCallingBackOnFirstRead(Dict[str, int]):
    def __init__(self, counts: Dict[str, int], callback: Callable[[], None]) -> None:
        super().__init__(counts)
        self._callbacks = [callback]

    def get(self, key: str, default: Any = None) -> Any:
        count = super().get(key, default)
        while self._callbacks:
            self._callbacks.pop()()
        return count


def _manager(mount: Path, lease_root: Path) -> CleanupManager:
    manager = CleanupManager(
        query_tracker=QueryTracker(), min_retention_age_seconds=0.0
    )
    manager.set_snapshot_manager(
        VersionedSnapshotManager(
            versioned_base=str(mount),
            clone_backend=LocalCloneBackend(versioned_base=str(mount)),
        )
    )
    manager.set_lease_root(lease_root)
    return manager


@dataclass
class LeasedSnapshot:
    manager: CleanupManager
    path: Path
    lease: SnapshotReaderLease

    def run_cycles(self, count: int) -> None:
        for _ in range(count):
            self.manager._next_retry_times.pop(str(self.path), None)
            self.manager._process_cleanup_queue()

    def trip_breaker(self) -> None:
        self.manager.schedule_cleanup(str(self.path))
        self.run_cycles(
            CleanupManager.MAX_IN_USE_DEFERRALS + CleanupManager.MAX_FAILURES + 1
        )
        assert self.manager.get_pending_cleanups() == set()
        assert self.path.is_dir()


@pytest.fixture
def leased(tmp_path: Path) -> Iterator[LeasedSnapshot]:
    mount = tmp_path / "cow-storage"
    snapshot = mount / ".versioned" / "example-repo" / "v_1"
    snapshot.mkdir(parents=True)
    lease_root = mount / "cidx-meta"
    lease_root.mkdir()
    ensure_primary_lease_directory(lease_root)
    lease = SnapshotReaderLease(
        str(snapshot), _LIVE_LEASE_TTL_SECONDS, lease_root=lease_root
    )
    lease.acquire()
    yield LeasedSnapshot(_manager(mount, lease_root), snapshot, lease)
    lease.release()


class TestReaderLeaseDeferralBudget:
    def test_exhausted_budget_escalates_to_the_failure_path_at_warning(
        self, leased: LeasedSnapshot, caplog: pytest.LogCaptureFixture
    ) -> None:
        leased.manager.schedule_cleanup(str(leased.path))
        with caplog.at_level(logging.WARNING):
            leased.run_cycles(CleanupManager.MAX_IN_USE_DEFERRALS + 1)

        assert leased.path.is_dir()
        assert leased.manager._get_failure_count(str(leased.path)) == 1
        assert any(
            record.levelno >= logging.WARNING
            and str(leased.path) in record.getMessage()
            for record in caplog.records
        )


class TestTrippedPathIsRetried:
    def test_rescheduled_after_the_lease_is_released_is_deleted(
        self, leased: LeasedSnapshot
    ) -> None:
        leased.trip_breaker()
        leased.lease.release()

        leased.manager.schedule_cleanup(str(leased.path))
        leased.manager._process_cleanup_queue()

        assert not leased.path.exists()

    def test_scheduled_while_the_breaker_trips_stays_queued_with_a_fresh_budget(
        self, leased: LeasedSnapshot, caplog: pytest.LogCaptureFixture
    ) -> None:
        manager, path = leased.manager, str(leased.path)
        manager.schedule_cleanup(path)
        leased.run_cycles(
            CleanupManager.MAX_IN_USE_DEFERRALS + CleanupManager.MAX_FAILURES
        )
        # ^ order the count is read after the pass took its list, before the trip's locked section
        manager._failure_counts = _CountsCallingBackOnFirstRead(
            manager._failure_counts, lambda: manager.schedule_cleanup(path)
        )

        manager._process_cleanup_queue()

        assert manager.get_pending_cleanups() == {path}
        assert manager._get_failure_count(path) == 0
        [critical] = [r for r in caplog.records if r.levelno == logging.CRITICAL]
        assert "staying queued" in critical.getMessage()

        leased.lease.release()
        manager._process_cleanup_queue()
        assert not leased.path.exists()

    def test_retried_by_itself_after_the_cool_down_behind_the_same_lease_gate(
        self, leased: LeasedSnapshot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        leased.trip_breaker()
        leased.run_cycles(1)
        assert leased.manager.get_pending_cleanups() == set()

        real_monotonic = time.monotonic
        monkeypatch.setattr(
            time, "monotonic", lambda: real_monotonic() + _COOL_DOWN_SECONDS
        )
        leased.run_cycles(1)
        assert leased.manager.get_pending_cleanups() == {str(leased.path)}
        assert leased.path.is_dir()

        leased.lease.release()
        leased.run_cycles(1)
        assert not leased.path.exists()
