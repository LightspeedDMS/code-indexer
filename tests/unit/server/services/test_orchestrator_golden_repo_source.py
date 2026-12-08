from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import MagicMock, patch

import pytest

from cidx_sdk.seams.cli_invoker import RESOLVES_GOLDEN_REPOSITORIES

from code_indexer.global_repos import lifecycle_claude_cli_invoker as lifecycle
from code_indexer.global_repos import refresh_scheduler
from code_indexer.server.repositories import golden_repo_manager
from code_indexer.server.services import cli_invoker_plugin
from code_indexer.server.services import description_refresh_scheduler as drs
from code_indexer.server.services.delegated_refusal import (
    DelegatedRepositoryUnsupportedError,
)
from code_indexer.server.services.intelligence_cli_invoker import InvocationResult
from code_indexer.server.startup import content_backend_wiring, git_backend_wiring
from code_indexer.server.startup.content_backend_wiring import (
    GoldenRepoSourceError,
    golden_repo_source,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


# ── a golden registry and delegated Git backend over a real clone ────────────────────────


@pytest.fixture
def real_clone(tmp_path: Path) -> Path:
    clone = tmp_path / "real" / "my-repo"
    clone.mkdir(parents=True)
    _git(clone, "init", "-q", "-b", "develop")
    (clone / "README.md").write_text("# my-repo\n")
    _git(clone, "add", "-A")
    _git(clone, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "one")
    return clone


@pytest.fixture
def golden_root(tmp_path: Path) -> Path:
    """The pod's golden-repos directory (index state only; no repository)."""
    root = tmp_path / "pod" / "golden-repos"
    return root


class DelegatedGit:
    """git-service's rev_parse, answered from the real clone the pod lacks."""

    def __init__(self, pod_clone: Path, real: Path) -> None:
        self.pod_clone, self.real = str(pod_clone), real
        self.calls: List[Any] = []
        self.fail: Optional[Exception] = None

    def rev_parse(self, repo_path: str, *args: str, timeout: Any = None) -> str:
        self.calls.append((repo_path, args))
        if self.fail is not None:
            raise self.fail
        assert repo_path == self.pod_clone, repo_path
        return _git(self.real, "rev-parse", *args)


class Registry:
    def __init__(self, golden_root: Path, repos: Dict[str, Any]) -> None:
        self.golden_repos_dir = str(golden_root)
        self.repos = repos
        self.lookups: List[str] = []
        self.fail: Optional[Exception] = None

    def get_golden_repo(self, alias: str) -> Any:
        self.lookups.append(alias)
        if self.fail is not None:
            raise self.fail
        return self.repos.get(alias)


@pytest.fixture
def registry(golden_root: Path, monkeypatch: pytest.MonkeyPatch) -> Registry:
    reg = Registry(
        golden_root,
        {
            "my-repo": SimpleNamespace(
                alias="my-repo",
                repo_url="https://user:s3cret@gitlab.example.com/g/my-repo.git",  # trufflehog:ignore placeholder test value
                default_branch="develop",
                clone_path=str(golden_root / "my-repo"),
            ),
            "traces": SimpleNamespace(
                alias="traces",
                repo_url="local://traces",
                default_branch="main",
                clone_path=str(golden_root / "traces"),
            ),
        },
    )
    monkeypatch.setattr(golden_repo_manager, "get_golden_repo_manager", lambda: reg)
    return reg


@pytest.fixture
def delegated_git(
    golden_root: Path, real_clone: Path, monkeypatch: pytest.MonkeyPatch
) -> DelegatedGit:
    seam = DelegatedGit(golden_root / "my-repo", real_clone)
    monkeypatch.setattr(
        git_backend_wiring, "server_delegated_git_backend", lambda: seam
    )
    return seam


def _park(monkeypatch: pytest.MonkeyPatch, *, local: Optional[bool]) -> None:
    backend = None if local is None else SimpleNamespace(is_local=local)
    monkeypatch.setattr(
        content_backend_wiring, "server_content_backend", lambda: backend
    )


@pytest.fixture
def delegated(monkeypatch: pytest.MonkeyPatch) -> None:
    _park(monkeypatch, local=False)


# ── golden_repo_source: registry first, then delegated Git backend ───────────────────────


@pytest.mark.parametrize(
    "relative", ["my-repo", ".versioned/my-repo/v_1700000000"], ids=["base", "snap"]
)
def test_the_repository_is_the_registry_entry_at_the_indexed_commit(
    golden_root: Path,
    registry: Registry,
    delegated_git: DelegatedGit,
    real_clone: Path,
    relative: str,
) -> None:
    source = golden_repo_source(golden_root / relative)
    assert source == {
        "alias": "my-repo",
        "repoUrl": "https://user:s3cret@gitlab.example.com/g/my-repo.git",
        "branch": "develop",
        "commit": _git(real_clone, "rev-parse", "HEAD"),
    }
    assert delegated_git.calls == [(str(golden_root / "my-repo"), ("HEAD",))]
    assert not (golden_root / relative).exists()


@pytest.mark.parametrize(
    "path",
    ["/tmp/scratch-dir", "golden-repos-elsewhere/my-repo", "pod/golden-repos"],
)
def test_a_path_that_is_no_golden_repo_names_no_repository(
    tmp_path: Path, registry: Registry, delegated_git: DelegatedGit, path: str
) -> None:
    target = Path(path) if path.startswith("/") else tmp_path / path
    assert golden_repo_source(target) is None
    assert registry.lookups == [] and delegated_git.calls == []


def test_an_unregistered_golden_repo_fails_loud_before_delegated_git(
    golden_root: Path, registry: Registry, delegated_git: DelegatedGit
) -> None:
    with pytest.raises(GoldenRepoSourceError, match="not a registered golden repo"):
        golden_repo_source(golden_root / "gone")
    assert delegated_git.calls == []


def test_a_registry_failure_fails_loud(
    golden_root: Path, registry: Registry, delegated_git: DelegatedGit
) -> None:
    registry.fail = OSError("db locked")
    with pytest.raises(GoldenRepoSourceError, match="db locked"):
        golden_repo_source(golden_root / "my-repo")
    assert delegated_git.calls == []


def test_a_delegated_git_failure_fails_loud(
    golden_root: Path, registry: Registry, delegated_git: DelegatedGit
) -> None:
    delegated_git.fail = subprocess.CalledProcessError(
        128, ["git-service"], stderr="boom"
    )
    with pytest.raises(GoldenRepoSourceError, match="could not resolve HEAD"):
        golden_repo_source(golden_root / "my-repo")


def test_a_local_git_backend_fails_loud(
    golden_root: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        git_backend_wiring, "server_delegated_git_backend", lambda: None
    )
    with pytest.raises(GoldenRepoSourceError, match="git_backend is 'local'"):
        golden_repo_source(golden_root / "my-repo")


def test_a_pod_local_repository_cannot_be_provisioned_elsewhere(
    golden_root: Path, registry: Registry, delegated_git: DelegatedGit
) -> None:
    with pytest.raises(GoldenRepoSourceError, match="local://traces"):
        golden_repo_source(golden_root / "traces")
    assert delegated_git.calls == []


# ── the gate: analysis runs under delegated with a resolving invoker ────────


@pytest.fixture
def no_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_invoker_plugin._resolver, "find_factory", lambda mode: None)


def fake_invoker_factory(model: str, timeout: Optional[int]) -> Any:
    raise AssertionError("factory must not run during capability detection")


@pytest.fixture
def resolving_invoker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sys.modules[__name__],
        RESOLVES_GOLDEN_REPOSITORIES,
        True,
        raising=False,
    )
    monkeypatch.setattr(
        cli_invoker_plugin._resolver, "find_factory", lambda mode: fake_invoker_factory
    )


def test_a_declared_invoker_resolves_golden_repositories(
    resolving_invoker: None,
) -> None:
    assert cli_invoker_plugin.invoker_resolves_golden_repositories() is True


def test_the_builtin_cli_and_undeclared_plugins_do_not(
    no_plugin: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert cli_invoker_plugin.invoker_resolves_golden_repositories() is False

    def make_other(model: str, timeout: Optional[int]) -> Any:
        return None

    make_other.__module__ = "json"  # a module that declares nothing
    monkeypatch.setattr(
        cli_invoker_plugin._resolver, "find_factory", lambda mode: make_other
    )
    assert cli_invoker_plugin.invoker_resolves_golden_repositories() is False


def test_local_default_never_consults_the_invoker_plugin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _park(monkeypatch, local=True)
    monkeypatch.setattr(
        cli_invoker_plugin,
        "get_invoker_factory",
        MagicMock(side_effect=AssertionError("plugin consulted locally")),
    )
    assert lifecycle.lifecycle_analysis_refusal() is None
    assert drs._lifecycle_analysis_refusal() is None
    assert refresh_scheduler._description_generation_refusal() is None


def test_delegated_refuses_with_the_builtin_cli(
    delegated: None, no_plugin: None
) -> None:
    for refusal in (
        lifecycle.lifecycle_analysis_refusal(),
        drs._lifecycle_analysis_refusal(),
        refresh_scheduler._description_generation_refusal(),
    ):
        assert (
            refusal is not None
            and "an external CLI invoker plugin (not part of this repository)"
            in refusal
        )


def test_delegated_runs_with_a_resolving_invoker(
    delegated: None, resolving_invoker: None
) -> None:
    assert lifecycle.lifecycle_analysis_refusal() is None
    assert drs._lifecycle_analysis_refusal() is None
    assert refresh_scheduler._description_generation_refusal() is None


@pytest.fixture
def dispatcher() -> Iterator[MagicMock]:
    disp = MagicMock()
    disp.dispatch.return_value = InvocationResult(
        success=True,
        output=json.dumps({"description": "A service.", "lifecycle": {}}),
        error="",
        cli_used="example-provider",
        was_failover=False,
    )
    svc = MagicMock()
    svc.get_config.return_value.lifecycle_analysis_config.outer_timeout_seconds = 9
    with (
        patch.object(lifecycle, "get_config_service", return_value=svc),
        patch.object(lifecycle, "build_dep_map_dispatcher", return_value=disp),
        patch.object(
            lifecycle,
            "_parse_with_optional_section_fallback",
            side_effect=lambda output: output,
        ),
    ):
        yield disp


def test_lifecycle_runs_delegated_without_looking_at_the_pod_path(
    delegated: None,
    resolving_invoker: None,
    dispatcher: MagicMock,
    golden_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pod_path = golden_root / "my-repo"
    for name in ("exists", "is_dir", "stat"):
        original = getattr(Path, name)

        def guarded(self: Path, *a: Any, _o: Any = original, **k: Any) -> Any:
            if str(self).startswith(str(pod_path)):
                raise AssertionError(f"{self} looked at on a delegated pod")
            return _o(self, *a, **k)

        monkeypatch.setattr(Path, name, guarded)
    lifecycle.LifecycleClaudeCliInvoker()("my-repo", pod_path)
    assert dispatcher.dispatch.call_args.kwargs["cwd"] == str(pod_path)


def test_lifecycle_still_refuses_delegated_with_the_builtin_cli(
    delegated: None, no_plugin: None, dispatcher: MagicMock, golden_root: Path
) -> None:
    with pytest.raises(DelegatedRepositoryUnsupportedError):
        lifecycle.LifecycleClaudeCliInvoker()("my-repo", golden_root / "my-repo")
    dispatcher.dispatch.assert_not_called()


def test_lifecycle_local_still_checks_the_clone_exists(
    monkeypatch: pytest.MonkeyPatch, dispatcher: MagicMock, golden_root: Path
) -> None:
    from code_indexer.global_repos.orphaned_repo_error import OrphanedRepoError

    _park(monkeypatch, local=True)
    with pytest.raises(OrphanedRepoError):
        lifecycle.LifecycleClaudeCliInvoker()("my-repo", golden_root / "my-repo")
    dispatcher.dispatch.assert_not_called()


def _scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    config = SimpleNamespace(
        claude_integration_config=SimpleNamespace(
            description_refresh_enabled=True,
            description_refresh_interval_hours=24,
            max_concurrent_claude_cli=1,
        )
    )
    config_manager = MagicMock()
    config_manager.load_config.return_value = config
    scheduler = drs.DescriptionRefreshScheduler(
        db_path=str(tmp_path / "db.sqlite"), config_manager=config_manager
    )
    calls = MagicMock()
    for name in (
        "_migrate_global_suffix_filenames",
        "reconcile_orphan_tracking",
        "_reconcile_stale_next_run_rows",
        "reconcile_broken_lifecycle_metadata",
        "reconcile_terse_descriptions",
        "_run_loop",
    ):
        monkeypatch.setattr(scheduler, name, getattr(calls, name))
    return scheduler, calls


def test_scheduler_backfills_start_delegated_with_a_resolving_invoker(
    tmp_path: Path,
    delegated: None,
    resolving_invoker: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduler, calls = _scheduler(tmp_path, monkeypatch)
    scheduler.start()
    scheduler._thread.join(timeout=5)
    called = {c[0] for c in calls.method_calls}
    assert {
        "reconcile_broken_lifecycle_metadata",
        "reconcile_terse_descriptions",
        "_run_loop",
    } <= called


@pytest.mark.parametrize(
    "resolving", [True, False], ids=["resolving-invoker", "builtin"]
)
def test_refresh_queues_a_missing_description_delegated_with_the_plugin(
    tmp_path: Path,
    delegated: None,
    monkeypatch: pytest.MonkeyPatch,
    resolving: bool,
) -> None:
    monkeypatch.setattr(
        sys.modules[__name__],
        RESOLVES_GOLDEN_REPOSITORIES,
        True,
        raising=False,
    )
    factory = fake_invoker_factory if resolving else None
    monkeypatch.setattr(
        cli_invoker_plugin._resolver, "find_factory", lambda mode: factory
    )
    monkeypatch.setattr(
        refresh_scheduler.cidx_meta_content,
        "shared_cidx_meta",
        lambda d: SimpleNamespace(exists=lambda p: False),
    )
    scheduler = refresh_scheduler.RefreshScheduler.__new__(
        refresh_scheduler.RefreshScheduler
    )
    scheduler.golden_repos_dir = tmp_path / "golden-repos"
    manager = MagicMock()
    queued = scheduler._queue_missing_description(
        "my-repo-global", tmp_path / "golden-repos" / "my-repo", manager
    )
    assert queued is resolving
    assert manager.submit_work.call_count == (1 if resolving else 0)
