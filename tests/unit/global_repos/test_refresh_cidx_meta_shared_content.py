"""cidx-meta's refresh on a mount-less pod indexes the SHARED content.

Under a delegated content backend the pod's ``golden-repos/cidx-meta`` holds
index state only; the content -- what every server-side writer and the write
tools put -- is content-service's. So the refresh must:

* decide "changed" from the shared content's manifest mtimes, never a walk of
  the pod's directory;
* spawn ``cidx index`` with ``--content-backend=delegated`` (git stays local:
  cidx-meta is no repository git-service holds);
* accept "No files found to index" only when the shared content is genuinely
  empty -- an unreachable backend fails the refresh;
* refuse the git backup, loudly, every cycle, while still indexing.

Under the local backend every one of these is today's code path.
"""

from __future__ import annotations

import errno
import os
import shutil
from contextlib import AbstractContextManager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List
from unittest.mock import MagicMock, patch

import pytest

from code_indexer.global_repos.cleanup_manager import CleanupManager
from code_indexer.global_repos.local_source_manifest import (
    MANIFEST_RELATIVE_PATH,
    record_source_manifest,
)
from code_indexer.global_repos.query_tracker import QueryTracker
from code_indexer.global_repos.refresh_scheduler import RefreshScheduler
from code_indexer.server.services import cidx_meta_content as cmc
from code_indexer.services.progress_subprocess_runner import IndexingSubprocessError
from code_indexer.utils.parent_death import exit_with_parent_arg
from tests.unit.server.cidx_meta_seam_fakes import (
    MetaWorld,
)


@pytest.fixture
def meta_world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MetaWorld:
    return MetaWorld(tmp_path, monkeypatch)


ALIAS = "cidx-meta-global"
SNAPSHOT_TS = 1_700_000_000


def _scheduler(golden: Path, repo_url: str = "local://cidx-meta") -> RefreshScheduler:
    registry = MagicMock()
    registry.list_global_repos.return_value = []
    registry.get_global_repo.return_value = {
        "alias_name": ALIAS,
        "repo_url": repo_url,
        "enable_temporal": False,
        "enable_scip": False,
    }
    config_source = MagicMock()
    config_source.get_global_refresh_interval.return_value = 3600
    return RefreshScheduler(
        golden_repos_dir=str(golden),
        config_source=config_source,
        query_tracker=MagicMock(spec=QueryTracker),
        cleanup_manager=MagicMock(spec=CleanupManager),
        registry=registry,
    )


def _seed_at(world: MetaWorld, rel: str, mtime: int) -> None:
    world.seed(rel, "content\n")
    for meta in (world.local_meta, world.remote_meta):
        os.utime(meta / rel, (mtime, mtime))


# ── change detection ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "before, after, expected",
    [
        ({}, {}, False),
        ({"old.md": SNAPSHOT_TS}, {"old.md": SNAPSHOT_TS}, False),
        (
            {"old.md": SNAPSHOT_TS},
            {"old.md": SNAPSHOT_TS, "memories/new.md": SNAPSHOT_TS - 10},
            True,
        ),
        ({}, {".hidden/new.md": SNAPSHOT_TS + 10}, False),
        ({"old.md": SNAPSHOT_TS}, {}, True),
    ],
)
def test_local_change_detection_uses_the_published_manifest(
    meta_world: MetaWorld, before: Dict[str, int], after: Dict[str, int], expected: bool
) -> None:
    for rel, mtime in before.items():
        _seed_at(meta_world, rel, mtime)
    scheduler = _scheduler(meta_world.local_golden)
    source = meta_world.local_meta
    manifest = source / MANIFEST_RELATIVE_PATH
    manifest.parent.mkdir(parents=True, exist_ok=True)
    record_source_manifest(str(source), None)
    snapshot = meta_world.local_golden / ".versioned/cidx-meta/v_1700000000"
    published_manifest = snapshot / MANIFEST_RELATIVE_PATH
    published_manifest.parent.mkdir(parents=True)
    shutil.copyfile(manifest, published_manifest)
    scheduler.alias_manager.create_alias(ALIAS, str(snapshot))
    for rel in before.keys() - after.keys():
        (source / rel).unlink()
    for rel, mtime in after.items():
        _seed_at(meta_world, rel, mtime)

    assert scheduler._has_local_changes(str(source), ALIAS) is expected


def _without_local_baseline(
    scheduler: RefreshScheduler, monkeypatch: pytest.MonkeyPatch
) -> RefreshScheduler:
    monkeypatch.setattr(
        scheduler,
        "_published_snapshot",
        MagicMock(
            side_effect=AssertionError("local baseline consulted for shared content")
        ),
    )
    return scheduler


def _publish_fingerprint(world: MetaWorld, scheduler: RefreshScheduler) -> None:
    """What a refresh publishes: the current shared content's fingerprint
    with the alias pointer."""
    shared = cmc.shared_cidx_meta(world.pod_meta)
    assert shared is not None
    scheduler.alias_manager.create_alias(
        ALIAS,
        str(world.pod_meta),
        extra={
            RefreshScheduler.META_FINGERPRINT_FIELD: cmc.content_fingerprint(
                cmc.visible_entries(shared)
            )
        },
    )


def test_no_published_fingerprint_is_a_change(
    meta_world: MetaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First ever index of shared content: changed, whatever the mtimes
    (one extra index, never a missed change)."""
    _seed_at(meta_world, "a.md", SNAPSHOT_TS - 10**6)
    meta_world.delegated()
    scheduler = _without_local_baseline(_scheduler(meta_world.pod_golden), monkeypatch)
    with meta_world.forbid_local_io():
        assert scheduler._has_local_changes(str(meta_world.pod_meta), ALIAS) is True


def test_change_detection_compares_only_the_published_fingerprint(
    meta_world: MetaWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stray file on the POD (where the old code looked) is not a change,
    nor is an mtime moved either way; edits and deletions are."""
    (meta_world.pod_meta / "stray.md").write_text("pod-local\n")
    _seed_at(meta_world, "a.md", SNAPSHOT_TS - 1)
    _seed_at(meta_world, "b.md", SNAPSHOT_TS - 1)
    meta_world.delegated()
    scheduler = _without_local_baseline(_scheduler(meta_world.pod_golden), monkeypatch)
    _publish_fingerprint(meta_world, scheduler)

    def changed() -> bool:
        with meta_world.forbid_local_io():
            return scheduler._has_local_changes(str(meta_world.pod_meta), ALIAS)

    assert changed() is False
    os.utime(meta_world.remote_meta / "a.md", (SNAPSHOT_TS + 10**6,) * 2)
    assert changed() is False
    (meta_world.remote_meta / "a.md").write_text("new shared content\n")
    assert changed() is True
    _publish_fingerprint(meta_world, scheduler)
    (meta_world.remote_meta / "b.md").unlink()
    assert changed() is True


def test_change_detection_fails_loud_when_the_backend_is_down(
    meta_world: MetaWorld,
) -> None:
    meta_world.delegated()
    meta_world.backend.fail = ConnectionError("content-service down")
    with pytest.raises(cmc.CidxMetaUnavailableError, match="content-service down"):
        _scheduler(meta_world.pod_golden)._has_local_changes(
            str(meta_world.pod_meta), ALIAS
        )


def test_other_repos_never_use_the_seam(meta_world: MetaWorld) -> None:
    """Only cidx-meta's content moved; another local:// repo is still walked
    on this pod even under a delegated backend."""
    notes = meta_world.pod_golden / "notes"
    notes.mkdir()
    (notes / "n.md").write_text("x")
    os.utime(notes / "n.md", (SNAPSHOT_TS + 5,) * 2)
    meta_world.delegated()
    meta_world.backend.fail = AssertionError("seam used for another repo")
    assert (
        _scheduler(meta_world.pod_golden)._has_local_changes(str(notes), "notes-global")
        is True
    )


def test_extension_drift_scans_the_shared_content(
    meta_world: MetaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    drift = SimpleNamespace(added={"yaml"}, removed=set())
    service = SimpleNamespace(sync_repo_extensions_if_drifted=lambda path: drift)
    monkeypatch.setattr(
        "code_indexer.global_repos.refresh_scheduler.get_config_service",
        lambda: service,
    )
    meta_world.delegated()
    scheduler = _scheduler(meta_world.pod_golden)
    with meta_world.forbid_local_io():
        assert (
            scheduler._check_extension_drift(str(meta_world.pod_meta), ALIAS) is False
        )
    meta_world.seed("dependency-map/a.yaml", "x")
    with meta_world.forbid_local_io():
        assert scheduler._check_extension_drift(str(meta_world.pod_meta), ALIAS) is True


# ── indexing ─────────────────────────────────────────────────────────────


NO_FILES = "❌ Indexing failed: No files found to index\n"


def _index(
    scheduler: RefreshScheduler,
    source: Path,
    *,
    error: str = "",
    backends: str = "delegated",
) -> List[List[str]]:
    commands: List[List[str]] = []

    def fake_run(**kwargs: Any) -> None:
        commands.append(kwargs["command"])
        if error:
            raise IndexingSubprocessError(error)

    with (
        patch(
            "code_indexer.server.utils.index_command_layout.configured_content_backend_name",
            return_value=backends,
        ),
        patch(
            "code_indexer.server.utils.index_command_layout.configured_git_backend_name",
            return_value=backends,
        ),
        patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ),
        patch(
            "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
            side_effect=fake_run,
        ),
        patch(
            "code_indexer.global_repos.refresh_scheduler._build_source_trigram_index"
        ),
        patch("code_indexer.global_repos.refresh_scheduler._record_fts_build_commit"),
    ):
        scheduler._index_source(ALIAS, str(source))
    return commands


def test_the_index_child_reads_cidx_meta_through_the_content_backend(
    meta_world: MetaWorld,
) -> None:
    meta_world.seed("a.md", "x")
    meta_world.delegated()
    commands = _index(_scheduler(meta_world.pod_golden), meta_world.pod_meta)
    assert "--content-backend=delegated" in commands[0]
    assert "--git-backend=delegated" not in commands[0]


def test_other_local_repos_still_index_this_pods_disk(meta_world: MetaWorld) -> None:
    notes = meta_world.pod_golden / "notes"
    notes.mkdir()
    meta_world.delegated()
    scheduler = _scheduler(meta_world.pod_golden, repo_url="local://notes")
    commands: List[List[str]] = []
    with (
        patch(
            "code_indexer.server.utils.index_command_layout.configured_content_backend_name",
            return_value="delegated",
        ),
        patch(
            "code_indexer.server.utils.index_command_layout.configured_git_backend_name",
            return_value="delegated",
        ),
        patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ),
        patch(
            "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
            side_effect=lambda **kw: commands.append(kw["command"]),
        ),
        patch(
            "code_indexer.global_repos.refresh_scheduler._build_source_trigram_index"
        ),
        patch("code_indexer.global_repos.refresh_scheduler._record_fts_build_commit"),
    ):
        scheduler._index_source("notes-global", str(notes))
    assert not [
        a for a in commands[0] if a.startswith(("--content-backend", "--git-backend"))
    ]


def test_local_backend_command_is_unchanged(meta_world: MetaWorld) -> None:
    commands = _index(
        _scheduler(meta_world.local_golden), meta_world.local_meta, backends="local"
    )
    # Story #2118 appends the stats attribution (it names this node); the
    # local backend adds no backend arguments.
    *layout, attribution, parent = commands[0]
    assert layout == [
        "cidx",
        "index",
        "--fts",
        "--progress-json",
        "--new-collection-layout=chunks_db",
        "--ignore-resume-state",
        "--server-managed-provider-settings",
    ]
    assert attribution.startswith("--stats-attribution=")
    assert parent == exit_with_parent_arg(os.getpid())


def test_genuinely_empty_shared_content_is_tolerated(meta_world: MetaWorld) -> None:
    meta_world.seed(".code-indexer/legacy.json", "{}")  # hidden: not content
    meta_world.delegated()
    _index(_scheduler(meta_world.pod_golden), meta_world.pod_meta, error=NO_FILES)


def test_no_files_while_the_shared_content_has_files_fails(
    meta_world: MetaWorld,
) -> None:
    meta_world.seed("a.md", "x")
    meta_world.delegated()
    with pytest.raises(RuntimeError, match="indexing on source failed"):
        _index(_scheduler(meta_world.pod_golden), meta_world.pod_meta, error=NO_FILES)


def test_no_files_with_an_unreachable_backend_fails(meta_world: MetaWorld) -> None:
    """The child's "No files" plus a backend that cannot be listed is never
    "cidx-meta is empty"."""
    meta_world.delegated()
    scheduler = _scheduler(meta_world.pod_golden)
    meta_world.backend.fail = ConnectionError("content-service down")
    with pytest.raises(cmc.CidxMetaUnavailableError):
        _index(scheduler, meta_world.pod_meta, error=NO_FILES)


def test_local_empty_meta_tolerance_is_unchanged(meta_world: MetaWorld) -> None:
    meta_world.seed("a.md", "x")  # local: the child's word is the truth
    _index(
        _scheduler(meta_world.local_golden),
        meta_world.local_meta,
        error=NO_FILES,
        backends="local",
    )


# ── reconciliation ───────────────────────────────────────────────────────


def test_missing_description_is_checked_in_the_shared_content(
    meta_world: MetaWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "code_indexer.global_repos.lifecycle_claude_cli_invoker.invoker_resolves_golden_repositories",
        lambda: False,
    )
    meta_world.seed("present.md", "x")
    meta_world.delegated()
    scheduler = _scheduler(meta_world.pod_golden)
    cli = MagicMock()
    with meta_world.forbid_local_io():
        assert (
            scheduler._queue_missing_description(
                "present-global", Path("/clone/present"), cli
            )
            is False
        )
        # Missing in the shared content, but NOT queued: generating it means an
        # agent reading /clone/absent on this pod, which holds index state only.
        assert (
            scheduler._queue_missing_description(
                "absent-global", Path("/clone/absent"), cli
            )
            is False
        )
    cli.submit_work.assert_not_called()


def test_missing_description_is_queued_locally(meta_world: MetaWorld) -> None:
    meta_world.seed("present.md", "x")
    scheduler = _scheduler(meta_world.local_golden)
    cli = MagicMock()
    assert (
        scheduler._queue_missing_description(
            "present-global", Path("/clone/present"), cli
        )
        is False
    )
    assert (
        scheduler._queue_missing_description(
            "absent-global", Path("/clone/absent"), cli
        )
        is True
    )
    cli.submit_work.assert_called_once()
    assert cli.submit_work.call_args.args[0] == Path("/clone/absent")


# ── backup ───────────────────────────────────────────────────────────────


def _refresh_with_backup(
    world: MetaWorld, monkeypatch: pytest.MonkeyPatch, *, changed: bool
) -> MagicMock:
    """Run _execute_refresh for cidx-meta-global with the git backup enabled
    on a delegated pod. Returns the indexing mock."""
    import code_indexer.global_repos.refresh_scheduler as rs

    backup = SimpleNamespace(enabled=True, remote_url="file:///backup.git")
    monkeypatch.setattr(
        rs,
        "get_config_service",
        lambda: SimpleNamespace(
            get_config=lambda: SimpleNamespace(cidx_meta_backup_config=backup),
            sync_repo_extensions_if_drifted=lambda path: None,
        ),
    )
    forbidden = MagicMock(side_effect=AssertionError("backup ran on shared content"))
    monkeypatch.setattr(rs, "CidxMetaBackupSync", forbidden)
    monkeypatch.setattr(rs, "CidxMetaBackupBootstrap", forbidden)
    monkeypatch.setattr(rs, "MetaDirectoryUpdater", forbidden)

    world.delegated()
    scheduler = _scheduler(world.pod_golden)
    monkeypatch.setattr(
        scheduler.alias_manager,
        "read_alias",
        MagicMock(return_value=str(world.pod_meta)),
    )
    scheduler.golden_repo_metadata = _clean_failure_store()
    monkeypatch.setattr(
        scheduler, "_detect_existing_indexes", MagicMock(return_value={})
    )
    monkeypatch.setattr(scheduler, "_reconcile_registry_with_filesystem", MagicMock())
    monkeypatch.setattr(
        scheduler, "_refresh_integrity_quarantine_skip_result", lambda alias: None
    )
    monkeypatch.setattr(
        scheduler, "_has_local_changes", MagicMock(return_value=changed)
    )
    index = MagicMock()
    monkeypatch.setattr(scheduler, "_index_source", index)
    monkeypatch.setattr(
        scheduler,
        "_run_and_publish_integrity_gate",
        MagicMock(return_value=SimpleNamespace(passed=True, failures=[])),
    )
    monkeypatch.setattr(
        scheduler, "_create_snapshot", MagicMock(return_value=str(world.pod_meta))
    )
    monkeypatch.setattr(
        scheduler, "_published_point_counts", MagicMock(return_value={})
    )
    with pytest.raises(RuntimeError, match="git backup is not supported") as exc:
        scheduler._execute_refresh(ALIAS)
    assert "content_backend='delegated'" in str(exc.value)
    forbidden.assert_not_called()
    return index


def test_backup_is_refused_but_changed_content_is_still_indexed(
    meta_world: MetaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _refresh_with_backup(meta_world, monkeypatch, changed=True)
    index.assert_called_once()


def test_backup_refusal_is_loud_even_without_changes(
    meta_world: MetaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    index = _refresh_with_backup(meta_world, monkeypatch, changed=False)
    index.assert_not_called()


# ── fingerprint change detection (no clock skew) ─────────────────────────


def _clean_failure_store() -> MagicMock:
    """A golden_repos_metadata store with no failure state: no backoff and no
    integrity strikes, so a cycle may take the "No changes detected"
    shortcut (Bug #2022 re-gates a cycle that has either)."""
    store = MagicMock()
    store.get_refresh_failure_backoff_state.return_value = None
    store.get_refresh_integrity_failure_state.return_value = None
    return store


def _refresh_once(
    world: MetaWorld, monkeypatch: pytest.MonkeyPatch, scheduler: RefreshScheduler
) -> MagicMock:
    """One full _execute_refresh of cidx-meta-global on a delegated pod (no
    backup), with real change detection. Returns the indexing mock."""
    index = MagicMock()
    _refresh_once_with(world, monkeypatch, scheduler, index=index)
    return index


def _refresh_once_with(
    world: MetaWorld,
    monkeypatch: pytest.MonkeyPatch,
    scheduler: RefreshScheduler,
    *,
    index: Any,
    current_target: Path | None = None,
) -> None:
    """_refresh_once with *index* as the indexing step (None: the class's)."""
    import code_indexer.global_repos.refresh_scheduler as rs

    monkeypatch.setattr(
        rs,
        "get_config_service",
        lambda: SimpleNamespace(
            get_config=lambda: SimpleNamespace(cidx_meta_backup_config=None),
            sync_repo_extensions_if_drifted=lambda path: None,
        ),
    )
    monkeypatch.setattr(
        scheduler.alias_manager,
        "read_alias",
        MagicMock(return_value=str(current_target or world.pod_meta)),
    )
    scheduler.golden_repo_metadata = _clean_failure_store()
    monkeypatch.setattr(
        scheduler, "_detect_existing_indexes", MagicMock(return_value={})
    )
    monkeypatch.setattr(scheduler, "_reconcile_registry_with_filesystem", MagicMock())
    monkeypatch.setattr(
        scheduler, "_refresh_integrity_quarantine_skip_result", lambda alias: None
    )
    if index is not None:
        monkeypatch.setattr(scheduler, "_index_source", index)
    monkeypatch.setattr(
        scheduler,
        "_run_and_publish_integrity_gate",
        MagicMock(return_value=SimpleNamespace(passed=True, failures=[])),
    )
    monkeypatch.setattr(
        scheduler, "_create_snapshot", MagicMock(return_value=str(world.pod_meta))
    )
    monkeypatch.setattr(
        scheduler, "_published_point_counts", MagicMock(return_value={})
    )
    scheduler._execute_refresh(ALIAS)


def test_local_refresh_reconciles_against_the_published_listing(
    meta_world: MetaWorld,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = meta_world.local_meta
    (source / ".code-indexer").mkdir()
    (source / ".code-indexer/config.json").write_text("{}")
    _seed_at(meta_world, "removed.md", SNAPSHOT_TS)
    record_source_manifest(str(source), None)
    published = meta_world.local_golden / ".versioned/cidx-meta/v_1700000000"
    shutil.copytree(source, published)
    (source / "removed.md").unlink()
    _seed_at(meta_world, "added.md", SNAPSHOT_TS - 100)
    scheduler = _scheduler(meta_world.local_golden)
    index = MagicMock()
    _refresh_once_with(
        meta_world, monkeypatch, scheduler, index=index, current_target=published
    )
    index.assert_called_once()
    assert index.call_args.kwargs["force_reconcile"] is True


def test_published_fingerprint_survives_a_pod_restart_without_clocks(
    meta_world: MetaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """content-service's clock is far AHEAD of the pods: every mtime is newer
    than every snapshot timestamp. The fingerprint published with the alias
    pointer decides: a FRESH scheduler (a restarted or different pod) sees
    unchanged content as unchanged, and edits and deletions as changes --
    without ever consulting a clock."""
    future = SNAPSHOT_TS + 10**6
    _seed_at(meta_world, "a.md", future)
    _seed_at(meta_world, "b.md", future)
    meta_world.delegated()

    def pod() -> RefreshScheduler:
        return _without_local_baseline(_scheduler(meta_world.pod_golden), monkeypatch)

    assert _refresh_once(meta_world, monkeypatch, pod()).call_count == 1
    assert _refresh_once(meta_world, monkeypatch, pod()).call_count == 0

    (meta_world.remote_meta / "a.md").write_text("edited\n")
    os.utime(meta_world.remote_meta / "a.md", (SNAPSHOT_TS - 99,) * 2)  # clock behind
    assert _refresh_once(meta_world, monkeypatch, pod()).call_count == 1
    assert _refresh_once(meta_world, monkeypatch, pod()).call_count == 0

    (meta_world.remote_meta / "b.md").unlink()
    assert _refresh_once(meta_world, monkeypatch, pod()).call_count == 1
    record = pod().alias_manager.read_record(ALIAS)
    assert record is not None, "expected a published catalog alias record"
    assert record[RefreshScheduler.META_FINGERPRINT_FIELD]
    assert record["target_path"] == str(meta_world.pod_meta)


def test_a_failed_refresh_does_not_publish_the_fingerprint(
    meta_world: MetaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a published index records the fingerprint: after a failed
    refresh the same content is still a change."""
    _seed_at(meta_world, "a.md", SNAPSHOT_TS + 5)
    meta_world.delegated()
    scheduler = _without_local_baseline(_scheduler(meta_world.pod_golden), monkeypatch)
    original_index = RefreshScheduler._index_source

    def failing_index(self, *args, **kwargs):
        raise RuntimeError("index failed")

    monkeypatch.setattr(RefreshScheduler, "_index_source", failing_index)
    with pytest.raises(RuntimeError):
        _refresh_once_with(meta_world, monkeypatch, scheduler, index=None)
    assert scheduler.alias_manager.read_record(ALIAS) is None
    monkeypatch.setattr(RefreshScheduler, "_index_source", original_index)
    assert (
        _refresh_once(
            meta_world,
            monkeypatch,
            _without_local_baseline(_scheduler(meta_world.pod_golden), monkeypatch),
        ).call_count
        == 1
    )


def test_local_swap_publishes_no_fingerprint(meta_world: MetaWorld) -> None:
    """Under the local backend the alias document is exactly today's."""
    scheduler = _scheduler(meta_world.local_golden)
    assert scheduler._published_meta_fingerprint(ALIAS) == {}


def test_alias_extra_is_published_with_the_pointer(tmp_path: Path) -> None:
    from code_indexer.global_repos.alias_manager import AliasManager

    aliases = AliasManager(str(tmp_path / "aliases"))
    aliases.swap_alias("x-global", "/v1", "/none", extra={"content_fingerprint": "f1"})
    first = aliases.read_record("x-global")
    assert first is not None, "expected x-global after its first swap"
    assert first["target_path"] == "/v1" and first["content_fingerprint"] == "f1"

    aliases.swap_alias("x-global", "/v2", "/v1")  # no extra: fields kept
    second = aliases.read_record("x-global")
    assert second is not None, "expected x-global after its second swap"
    assert second["target_path"] == "/v2" and second["content_fingerprint"] == "f1"

    aliases.swap_alias("x-global", "/v3", "/v2", extra={"content_fingerprint": "f2"})
    third = aliases.read_record("x-global")
    assert third is not None, "expected x-global after its third swap"
    assert third["target_path"] == "/v3" and third["content_fingerprint"] == "f2"
    assert third["previous_path"] == "/v2"

    aliases.create_alias("y-global", "/y")
    created = aliases.read_record("y-global")
    assert created is not None, "expected y-global after alias creation"
    assert "content_fingerprint" not in created


@pytest.mark.parametrize(
    "listing", ["retained", "unavailable", "no-hash-option", "empty"]
)
def test_collapsed_catalog_index_requires_an_empty_authoritative_manifest(
    meta_world: MetaWorld, monkeypatch: pytest.MonkeyPatch, listing: str
) -> None:
    from code_indexer.config import Config, ConfigManager
    from code_indexer.server.services import cidx_meta_content
    from tests.unit.global_repos.test_refresh_integrity_gate_1506 import (
        _empty,
        _make_chunks_db_collection,
        _real_records,
    )

    if listing == "retained":
        meta_world.seed("retained.md", "# Retained\n")
    meta_world.delegated()
    shared = cidx_meta_content.shared_cidx_meta(meta_world.pod_meta)
    assert shared is not None
    if listing == "retained":
        assert [entry.path for entry in cidx_meta_content.visible_entries(shared)] == [
            "retained.md"
        ]
        assert not (meta_world.pod_meta / "retained.md").exists()
    if listing == "unavailable":
        meta_world.backend.fail = OSError("manifest unavailable")
    if listing != "no-hash-option":
        monkeypatch.setattr(
            meta_world.backend, "manifest_options", {"hash"}, raising=False
        )
    manifest_calls = meta_world.backend.manifest_calls
    index = meta_world.pod_meta / ".code-indexer" / "index"
    db = _make_chunks_db_collection(index / "voyage-code-3", _real_records(20))
    ConfigManager(index.parent / "config.json").save(
        Config(codebase_dir=meta_world.pod_meta)
    )
    _empty(db)
    result = _scheduler(meta_world.pod_golden)._run_and_publish_integrity_gate(
        alias_name=ALIAS,
        source_path=str(meta_world.pod_meta),
        current_target=None,
        previous_points={"voyage-code-3": 20},
    )

    assert result.passed is (listing == "empty")
    assert meta_world.backend.manifest_calls - manifest_calls == (
        0 if listing == "no-hash-option" else 1
    )


@pytest.mark.parametrize(
    "scenario", ["base-protocol", "missing-config", "config-loop", "excluded-archive"]
)
def test_unverified_collapse_backs_off_and_can_publish_after_recovery(
    meta_world: MetaWorld, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    from cidx_sdk.seams.content import ContentPage
    from code_indexer.config import Config, ConfigManager
    from code_indexer.global_repos.refresh_integrity_gate import count_collection_points
    from code_indexer.indexing.file_finder import FileFinder, attach_delegated_manifest
    from code_indexer.server.storage.database_manager import DatabaseSchema
    from code_indexer.server.storage.sqlite_backends.golden_repo_metadata_backend import (
        GoldenRepoMetadataSqliteBackend,
    )
    from tests.unit.global_repos.test_refresh_integrity_gate_1506 import (
        _empty,
        _make_chunks_db_collection,
        _real_records,
    )

    source = meta_world.pod_meta
    golden = meta_world.pod_golden
    index = source / ".code-indexer" / "index"
    published = golden / ".versioned" / "cidx-meta" / "v_1700000000"
    published_index = published / ".code-indexer" / "index"
    _make_chunks_db_collection(published_index / "coll", _real_records(20))
    _empty(_make_chunks_db_collection(index / "coll", _real_records(20)))
    before = count_collection_points(published_index)
    config_path = index.parent / "config.json"
    config = Config(codebase_dir=source)
    ConfigManager(config_path).save(config)
    if scenario != "config-loop":
        meta_world.delegated()
        monkeypatch.setattr(
            meta_world.backend, "manifest_options", {"hash"}, raising=False
        )
        meta_world.seed(".code-indexer/index/state.bin", b"index state")
    if scenario == "excluded-archive":
        meta_world.seed("assets/archive.zip", b"archive")

    manifest = meta_world.backend.manifest

    def base_manifest(
        path: str | Path, *, cursor: str | None = None, page_size: int = 1000
    ) -> ContentPage:
        return manifest(path, cursor=cursor, page_size=page_size)

    db = str(golden / "golden-registry.db")
    DatabaseSchema(db_path=db).initialize_database()
    metadata = GoldenRepoMetadataSqliteBackend(db)
    metadata.ensure_table_exists()
    scheduler = _scheduler(golden)
    scheduler.golden_repo_metadata = metadata

    with monkeypatch.context() as scoped:
        if scenario == "base-protocol":
            scoped.setattr(meta_world.backend, "manifest_options", set())
            scoped.setattr(meta_world.backend, "manifest", base_manifest)
        if scenario in {"base-protocol", "excluded-archive"}:
            finder = FileFinder(config)
            attach_delegated_manifest(finder, meta_world.backend)
            assert list(finder.find_files()) == []
        if scenario in {"missing-config", "config-loop"}:
            config_path.unlink()
        if scenario == "config-loop":
            config_path.symlink_to(config_path.name)
            with pytest.raises(OSError) as exc_info:
                config_path.stat()
            assert exc_info.value.errno == errno.ELOOP

        for attempt in range(1, 4):
            result = scheduler._run_and_publish_integrity_gate(
                alias_name=ALIAS,
                source_path=str(source),
                current_target=str(published),
                previous_points=before,
            )
            assert not result.passed
            assert not result.failures
            assert "coll" in result.collapse_refusals
            assert count_collection_points(index) == {"coll": 0}
            assert count_collection_points(published_index) == {"coll": 20}
            assert metadata.get_refresh_integrity_failure_state(ALIAS) is None
            backoff = metadata.get_refresh_failure_backoff_state(ALIAS)
            assert backoff is not None
            assert backoff["consecutive_failure_count"] == attempt
            assert "collapsed from 20 points to 0" in backoff["last_detail"]
            assert scheduler._refresh_integrity_quarantine_skip_result(ALIAS) is None

    if scenario == "excluded-archive":
        (meta_world.remote_meta / "assets/archive.zip").unlink()
    if scenario == "config-loop":
        config_path.unlink()
    ConfigManager(config_path).save(config)
    result = scheduler._run_and_publish_integrity_gate(
        alias_name=ALIAS,
        source_path=str(source),
        current_target=str(published),
        previous_points=before,
    )
    assert result.passed
    assert scheduler._refresh_integrity_quarantine_skip_result(ALIAS) is None


@pytest.mark.parametrize("listing", ["source", "stalled", "cyclic", "failed", "empty"])
def test_collapsed_collections_share_one_streamed_manifest(
    meta_world: MetaWorld, monkeypatch: pytest.MonkeyPatch, listing: str
) -> None:
    from cidx_sdk.seams.content import ContentPage
    from code_indexer.config import Config, ConfigManager
    from code_indexer.global_repos.refresh_integrity_gate import count_collection_points
    from tests.unit.global_repos.test_refresh_integrity_gate_1506 import (
        _empty,
        _make_chunks_db_collection,
        _real_records,
    )

    meta_world.seed(".code-indexer/index/path_index.bin", b"index state")
    meta_world.seed(".git/config", b"git metadata")
    if listing == "source":
        meta_world.seed("retained.md", "# Retained\n")
        meta_world.seed("second.md", "# Second\n")
    meta_world.delegated()
    index = meta_world.pod_meta / ".code-indexer" / "index"
    ConfigManager(index.parent / "config.json").save(
        Config(codebase_dir=meta_world.pod_meta)
    )
    collections = ("voyage-code-3", "second-model")
    databases = [
        _make_chunks_db_collection(index / name, _real_records(20))
        for name in collections
    ]
    before = count_collection_points(index)
    for db in databases:
        _empty(db)

    manifest = meta_world.backend.manifest
    calls: list[tuple[str | None, int, tuple[str, ...], bool]] = []

    def paged_manifest(
        path: str | Path,
        *,
        cursor: str | None,
        page_size: int,
        prune_dirs: tuple[str, ...] = (),
        hash: bool = True,
    ) -> ContentPage:
        calls.append((cursor, page_size, tuple(prune_dirs), hash))
        if listing == "cyclic" and len(calls) <= 3:
            return ContentPage((), ("cursor", "next", "cursor")[len(calls) - 1])
        if listing == "stalled" and len(calls) <= 2:
            return ContentPage((), "cursor")
        if listing == "failed" and cursor is None:
            return ContentPage((), "cursor")
        if listing == "failed":
            raise RuntimeError("manifest backend interrupted")
        if listing in {"stalled", "cyclic"}:
            raise OSError("manifest interrupted")
        return manifest(
            path, cursor=cursor, page_size=page_size, prune_dirs=prune_dirs, hash=hash
        )

    monkeypatch.setattr(meta_world.backend, "manifest", paged_manifest)
    monkeypatch.setattr(
        meta_world.backend, "manifest_options_supported", True, raising=False
    )
    result = _scheduler(meta_world.pod_golden)._run_and_publish_integrity_gate(
        alias_name=ALIAS,
        source_path=str(meta_world.pod_meta),
        current_target=None,
        previous_points=before,
    )

    assert result.passed is (listing == "empty")
    assert not result.failures
    assert set(result.collapse_refusals) == (
        set() if listing == "empty" else set(collections)
    )
    expected_cursors = {
        "stalled": [None, "cursor"],
        "cyclic": [None, "cursor", "next"],
        "failed": [None, "cursor"],
        "source": [None, ".code-indexer/index/path_index.bin"],
        "empty": [None, ".code-indexer/index/path_index.bin"],
    }
    assert calls == [
        (cursor, 64 if cursor == ".code-indexer/index/path_index.bin" else 1, (), False)
        for cursor in expected_cursors[listing]
    ]


@pytest.mark.parametrize(
    "listing",
    ["nested", "large", "root-metadata", "partial", "metadata-prefix", "legacy-empty"],
)
def test_delegated_collapse_checks_only_first_source_entry(
    meta_world: MetaWorld, monkeypatch: pytest.MonkeyPatch, listing: str
) -> None:
    from cidx_sdk.seams.content import ContentEntry, ContentPage
    from code_indexer.config import Config, ConfigManager
    from code_indexer.indexing.file_finder import FileFinder
    from code_indexer.indexing.repo_manifest import RepoManifest
    from code_indexer.server.storage.database_manager import DatabaseSchema
    from code_indexer.server.storage.shared.content_backend import LocalContentBackend
    from code_indexer.server.storage.sqlite_backends.golden_repo_metadata_backend import (
        GoldenRepoMetadataSqliteBackend,
    )
    from tests.unit.global_repos.test_refresh_integrity_gate_1506 import (
        _empty,
        _make_chunks_db_collection,
        _real_records,
    )

    pod = meta_world.pod_golden / "example"
    remote = meta_world.remote_meta.parent / "example"
    index = pod / ".code-indexer" / "index"
    backend = meta_world.backend
    monkeypatch.setattr(backend, "pod_root", pod)
    monkeypatch.setattr(backend, "remote_root", remote)
    meta_world.delegated()

    sources = {
        "nested": ["examples/.code-indexer/retained.md"],
        "large": [f"file-{i:04}.md" for i in range(1050)],
        "root-metadata": [".code-indexer/retained.md"],
        "partial": ["src/retained.md"],
        "metadata-prefix": [
            *(f".code-indexer/index/state-{i:04}.bin" for i in range(1050)),
            "retained.md",
        ],
        "legacy-empty": [f".code-indexer/index/state-{i:04}.bin" for i in range(17)],
    }[listing]
    for rel in sources:
        path = remote / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Retained\n")

    config = Config(codebase_dir=pod)
    if listing not in {"metadata-prefix", "legacy-empty"}:
        config.exclude_dirs.remove(".code-indexer")
    previous_points = {"coll": 20, "second-model": 20}
    for name, count in previous_points.items():
        _empty(_make_chunks_db_collection(index / name, _real_records(count)))
    ConfigManager(index.parent / "config.json").save(config)

    reference = LocalContentBackend()
    if listing in {"nested", "root-metadata", "partial"}:
        manifest = RepoManifest(
            pod,
            {entry.path: entry for entry in reference.manifest(remote).entries},
            backend_is_local=False,
        )
        finder = FileFinder(config)
        finder.set_manifest(manifest, backend)
        assert list(finder.find_files()) == [pod / sources[0]]

    requests: list[tuple[str | None, int, bool]] = []
    described: list[str] = []
    describe = reference._describe

    def record_description(
        root: Path, rel: str, *, with_hash: bool = True
    ) -> ContentEntry:
        described.append(rel)
        return describe(root, rel, with_hash=with_hash)

    def manifest_page(
        path: str | Path,
        *,
        cursor: str | None = None,
        page_size: int = 1000,
        prune_dirs: tuple[str, ...] = (),
        hash: bool = True,
    ) -> ContentPage:
        assert Path(path) == pod
        requests.append((cursor, page_size, hash))
        return reference.manifest(
            remote, cursor=cursor, page_size=page_size, prune_dirs=prune_dirs, hash=hash
        )

    monkeypatch.setattr(reference, "_describe", record_description)
    monkeypatch.setattr(backend, "manifest", manifest_page)
    monkeypatch.setattr(backend, "manifest_options", {"hash"}, raising=False)
    if listing == "partial":
        scan = os.scandir

        def denied(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
            if path == remote / "src":
                raise PermissionError(errno.EACCES, "Permission denied", path)
            return scan(path)

        monkeypatch.setattr(os, "scandir", denied)

    alias = "example-global"
    scheduler = _scheduler(meta_world.pod_golden)
    metadata = None
    if listing in {"metadata-prefix", "legacy-empty"}:
        store_path = str(meta_world.pod_golden / "golden-registry.db")
        DatabaseSchema(db_path=store_path).initialize_database()
        metadata = GoldenRepoMetadataSqliteBackend(store_path)
        metadata.ensure_table_exists()
        scheduler.golden_repo_metadata = metadata
    result = scheduler._run_and_publish_integrity_gate(
        alias_name=alias,
        source_path=str(pod),
        current_target=None,
        previous_points=previous_points,
    )

    assert result.passed is (listing == "legacy-empty")
    assert not result.failures
    assert set(result.collapse_refusals) == set(
        () if listing == "legacy-empty" else previous_points
    )
    if listing == "metadata-prefix":
        assert metadata is not None
        assert metadata.get_refresh_integrity_failure_state(alias) is None
        backoff = metadata.get_refresh_failure_backoff_state(alias)
        assert backoff is not None
        assert backoff["consecutive_failure_count"] == 1
        assert "manifest page budget exhausted" in backoff["last_detail"]
        assert len(requests) == 16
        assert [size for _, size, _ in requests] == [1] + [64] * 15
        assert described == sources[:961]
        assert not any(want_hash for _, _, want_hash in requests)
    elif listing == "legacy-empty":
        assert metadata is not None
        assert requests == [(None, 1, False), (sources[0], 64, False)]
        assert described == sources
        assert metadata.get_refresh_integrity_failure_state(alias) is None
        assert metadata.get_refresh_failure_backoff_state(alias) is None
    elif listing == "partial":
        assert requests == [(None, 1, False)]
        assert not described
        assert all(
            "source discovery failed" in detail
            for detail in result.collapse_refusals.values()
        )
    else:
        assert (requests, len(described)) == ([(None, 1, False)], 1)
        assert described == sources[:1]
