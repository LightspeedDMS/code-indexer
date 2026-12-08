from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from code_indexer.server.services import catalog_sync_scheduling as scheduling
from code_indexer.server.services import golden_catalog_sync as sync

from tests.unit.server.services.test_golden_catalog_sync import Recorder, deps


@pytest.mark.asyncio
async def test_catalog_scheduler_starts_with_the_catalog_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(sync.MODE_ENV, raising=False)
    tasks = scheduling.start(SimpleNamespace())
    try:
        assert len(tasks) == 1
        await asyncio.sleep(0)
        assert not tasks[0].done()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_run_once_all_plans_catalog_sync_with_workspace_registration_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(sync, "deps_from_manager", lambda manager: deps(recorder))
    result = scheduling.run_once(SimpleNamespace(), scope="all", dry_run=True)

    assert set(result) == {"catalog"}
    assert result["catalog"]["plan"]["adds"]
    assert recorder.calls == []


def test_run_once_refuses_an_explicit_workspace_request() -> None:
    with pytest.raises(ValueError, match="Workspace registration is unavailable"):
        scheduling.run_once(SimpleNamespace(), scope="workspaces", dry_run=True)
