"""The admin "generate missing descriptions" backfill writes each
description through catalog admission and the staged writer, like a
repository registration: under an exclusive holder (write mode) nothing is
written into cidx-meta -- the description is parked and the refresh owed;
with the catalog free it is put in place whole, at the catalog-wide mode.

Real components: the real diagnostics callback, the real description hook,
the real RefreshScheduler and its lock (file lock, SQLite and, with
TEST_POSTGRES_DSN, PostgreSQL alias-lock stores). The delegated case
uses a mount-less pod and a fake content service.
"""

from __future__ import annotations

import stat
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Iterator, List

import pytest

from code_indexer.global_repos import meta_description_hook
from code_indexer.global_repos.catalog_pending_changes import (
    apply_pending_catalog_changes,
    pending_operation,
)
from code_indexer.global_repos.refresh_scheduler import RefreshScheduler
from code_indexer.server.routers.diagnostics import _make_description_callback
from cidx_sdk.catalog_lock import DEPENDENCY_MAP_LOCK_OWNER

from tests.unit.server.cidx_meta_seam_fakes import MetaWorld
from tests.utils.catalog_lock_schedulers import (
    CATALOG,
    CATALOG_LOCK_KINDS,
    catalog_lock_scheduler,
)

REPO = "example-repo"
GENERATED = "# example-repo\n\nGenerated description.\n"
OLDER = "# example-repo\n\nOlder description.\n"


class _Debouncer:
    def __init__(self) -> None:
        self.signals = 0

    def signal_dirty(self) -> None:
        self.signals += 1

    def note_direct_write(self) -> int:
        return 1

    def track_submission(self, job_id: str, seq: int) -> None:
        pass


@pytest.fixture(params=CATALOG_LOCK_KINDS)
def scheduler(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[RefreshScheduler]:
    real = catalog_lock_scheduler(str(request.param), tmp_path)
    monkeypatch.setattr(
        RefreshScheduler, "trigger_refresh_for_repo", lambda self, *a, **k: "job-1"
    )
    meta_description_hook.set_refresh_scheduler(real)
    try:
        yield real
    finally:
        meta_description_hook.set_refresh_scheduler(None)
        meta_description_hook.set_debouncer(None)


def _backfill(scheduler: RefreshScheduler, content: str = GENERATED) -> Path:
    md_path = Path(scheduler.golden_repos_dir) / CATALOG / f"{REPO}.md"
    callback = _make_description_callback(
        REPO,
        md_path,
        "https://example.com/example-repo.git",
        "/nonexistent",
        lambda *args: content,
    )
    callback(True, "ok")
    return md_path


def test_backfill_parks_the_description_under_write_mode(
    scheduler: RefreshScheduler,
) -> None:
    debouncer = _Debouncer()
    meta_description_hook.set_debouncer(debouncer)  # type: ignore[arg-type]
    locks = scheduler.write_lock_manager
    assert locks.acquire(CATALOG, owner_name="mcp_write_mode")
    try:
        md_path = _backfill(scheduler)
        assert not md_path.exists(), "written into cidx-meta under write mode"
        assert pending_operation(scheduler.golden_repos_dir, REPO) == "add"
        assert debouncer.signals >= 1, "the refresh was not owed"
    finally:
        assert locks.release(CATALOG, owner_name="mcp_write_mode")


def test_backfill_puts_the_description_in_place_when_free(
    scheduler: RefreshScheduler, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta_description_hook.set_debouncer(_Debouncer())  # type: ignore[arg-type]
    holders: List[Any] = []
    real_write = meta_description_hook._write_staged

    def _observed(*args: Any, **kwargs: Any) -> bool:
        info = scheduler.write_lock_manager.get_lock_info(CATALOG)
        holders.append(info["owner"] if info else None)
        return bool(real_write(*args, **kwargs))

    monkeypatch.setattr(meta_description_hook, "_write_staged", _observed)

    md_path = _backfill(scheduler)

    assert md_path.read_text() == GENERATED
    assert holders == ["lifecycle_writer"], "written without the catalog lock"
    assert stat.S_IMODE(md_path.stat().st_mode) == 0o644
    assert scheduler.write_lock_manager.get_lock_info(CATALOG) is None


def test_delegated_backfill_applies_the_parked_description_to_shared_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = MetaWorld(tmp_path, monkeypatch)
    scheduler = catalog_lock_scheduler("file", tmp_path / "pod")
    monkeypatch.setattr(meta_description_hook, "_refresh_scheduler", scheduler)
    world.delegated()

    locks = scheduler.write_lock_manager
    with world.forbid_local_io():
        assert locks.acquire(CATALOG, owner_name="mcp_write_mode")
        try:
            _backfill(scheduler)
            assert world.remote_tree() == {}
            assert pending_operation(world.pod_golden, REPO) == "add"
        finally:
            assert locks.release(CATALOG, owner_name="mcp_write_mode")

        assert apply_pending_catalog_changes(scheduler)
        assert world.remote_tree() == {f"{REPO}.md": GENERATED.encode("utf-8")}
        assert pending_operation(world.pod_golden, REPO) is None


def test_cooperative_backfill_supersedes_an_older_parked_description(
    scheduler: RefreshScheduler,
) -> None:
    locks = scheduler.write_lock_manager
    assert locks.acquire(CATALOG, owner_name="mcp_write_mode")
    try:
        _backfill(scheduler, OLDER)
    finally:
        assert locks.release(CATALOG, owner_name="mcp_write_mode")
    assert locks.acquire(CATALOG, owner_name=DEPENDENCY_MAP_LOCK_OWNER)
    try:
        md_path = _backfill(scheduler)
        assert md_path.read_text() == GENERATED
        assert pending_operation(scheduler.golden_repos_dir, REPO) is None
    finally:
        assert locks.release(CATALOG, owner_name=DEPENDENCY_MAP_LOCK_OWNER)

    assert apply_pending_catalog_changes(scheduler)
    assert md_path.read_text() == GENERATED


def test_delegated_cooperative_backfill_supersedes_an_older_parked_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = MetaWorld(tmp_path, monkeypatch)
    scheduler = catalog_lock_scheduler("file", tmp_path / "pod")
    monkeypatch.setattr(meta_description_hook, "_refresh_scheduler", scheduler)
    world.delegated()

    locks = scheduler.write_lock_manager
    with world.forbid_local_io():
        assert locks.acquire(CATALOG, owner_name="mcp_write_mode")
        try:
            _backfill(scheduler, OLDER)
        finally:
            assert locks.release(CATALOG, owner_name="mcp_write_mode")
        assert locks.acquire(CATALOG, owner_name=DEPENDENCY_MAP_LOCK_OWNER)
        try:
            _backfill(scheduler)
            assert world.remote_tree() == {f"{REPO}.md": GENERATED.encode("utf-8")}
            assert pending_operation(world.pod_golden, REPO) is None
        finally:
            assert locks.release(CATALOG, owner_name=DEPENDENCY_MAP_LOCK_OWNER)

        assert apply_pending_catalog_changes(scheduler)
        assert world.remote_tree() == {f"{REPO}.md": GENERATED.encode("utf-8")}


@pytest.mark.parametrize("delegated", [False, True], ids=["local", "delegated"])
@pytest.mark.parametrize("already_parked", [False, True], ids=["empty", "parked"])
def test_cooperative_backfill_preserves_a_newer_description_parked_at_handoff(
    scheduler: RefreshScheduler,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delegated: bool,
    already_parked: bool,
) -> None:
    world = MetaWorld(tmp_path, monkeypatch) if delegated else None
    if world is not None:
        scheduler.golden_repos_dir = world.pod_golden
        world.delegated()

    root = Path(scheduler.golden_repos_dir)
    target = root / CATALOG / f"{REPO}.md"
    locks = scheduler.write_lock_manager
    exclusive = "mcp_write_mode"
    newer = "# example-repo\n\nNewer description.\n"
    write = meta_description_hook._write_staged
    holder = DEPENDENCY_MAP_LOCK_OWNER

    def publish_then_park(path: Path, text: str) -> bool:
        nonlocal holder
        durable = write(path, text)
        assert locks.release(CATALOG, owner_name=holder)
        assert locks.acquire(CATALOG, owner_name=exclusive)
        holder = exclusive
        _backfill(scheduler, newer)
        assert pending_operation(root, REPO) == "add"
        return durable

    def published() -> str:
        if world is not None:
            return world.remote_tree()[target.name].decode("utf-8")
        return target.read_text(encoding="utf-8")

    with world.forbid_local_io() if world is not None else nullcontext():
        if already_parked:
            assert locks.acquire(CATALOG, owner_name=exclusive)
            try:
                _backfill(scheduler, OLDER)
                assert pending_operation(root, REPO) == "add"
            finally:
                assert locks.release(CATALOG, owner_name=exclusive)

        assert locks.acquire(CATALOG, owner_name=holder)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(meta_description_hook, "_write_staged", publish_then_park)
                _backfill(scheduler)
            assert holder == exclusive
            assert published() == GENERATED
            pending_after_publish = pending_operation(root, REPO)
        finally:
            assert locks.release(CATALOG, owner_name=holder)

        assert apply_pending_catalog_changes(scheduler)
        assert (pending_after_publish, published()) == ("add", newer)
        assert pending_operation(root, REPO) is None
