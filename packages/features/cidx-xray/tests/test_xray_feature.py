"""The cidx-xray Feature object, as the SDK contract sees it."""

from __future__ import annotations

import re
import stat
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Sequence, cast
from unittest.mock import Mock

import click
import pytest

from cidx_sdk import Feature, sdk_satisfies
from cidx_sdk.capabilities import CONFIG
from cidx_sdk.feature import DEGRADED, HEALTHY
from cidx_xray import __version__
from cidx_xray.cli import xray_group
from cidx_xray.feature import (
    CAPABILITIES_FOR_HANDLERS,
    XRAY_CONFIG_SECTION,
    XrayFeature,
    make_feature,
    tool_names,
)
from cidx_xray.server import pattern_service, runtime

_PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


class _Section:
    """The ``config`` capability, reduced to the feature's section."""

    def __init__(self, xray_backend: str) -> None:
        self._values = {"xray_backend": xray_backend}

    def section(self) -> Dict[str, object]:
        return dict(self._values)


class _Context:
    """A started feature's context holding only ``config``."""

    def __init__(self, xray_backend: str) -> None:
        self._config = _Section(xray_backend)

    def has_capability(self, name: str) -> bool:
        return name == CONFIG

    def capability(self, name: str) -> object:
        return self._config


@pytest.fixture
def runtime_config_host() -> Iterator[None]:
    """Leave no feature context behind."""
    yield
    runtime.CONTEXT.uninstall()


def _set_backend(xray_backend: Optional[str]) -> None:
    """``xray_backend`` as the started feature's config section reads it;
    None: the feature has not started (the section's default, local)."""
    if xray_backend is None:
        runtime.CONTEXT.uninstall()
    else:
        runtime.CONTEXT.install(cast(Any, _Context(xray_backend)))


def _executable(tmp_path: Path) -> Path:
    binary = tmp_path / "xray-cli"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    return binary


def test_factory_returns_a_feature_named_xray() -> None:
    feature = make_feature()
    assert isinstance(feature, Feature)
    assert isinstance(feature, XrayFeature)
    assert feature.manifest.name == "xray"
    assert feature.manifest.version == __version__
    assert sdk_satisfies(feature.manifest.requires_sdk)


def test_requires_the_capabilities_its_handlers_take() -> None:
    assert make_feature().manifest.required_capabilities == CAPABILITIES_FOR_HANDLERS


def test_entry_point_is_declared_under_the_feature_name() -> None:
    text = _PYPROJECT.read_text(encoding="utf-8")
    group = re.search(
        r'^\[project\.entry-points\."code_indexer\.features"\]\n(.*?)(?:\n\[|\Z)',
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert group is not None, "no code_indexer.features entry-point group"
    assert 'xray = "cidx_xray.feature:make_feature"' in group.group(1)


def test_cli_commands_contribute_the_xray_group() -> None:
    (contribution,) = make_feature().cli_commands()
    assert contribution.name == "xray"
    assert contribution.command is xray_group
    assert isinstance(contribution.command, click.Group)
    assert {"search", "explore"} <= set(xray_group.commands)


def test_config_section_splits_bootstrap_and_runtime_keys() -> None:
    section = make_feature().config_section()
    assert section is XRAY_CONFIG_SECTION
    assert section.name == "xray"
    assert section.bootstrap_keys == frozenset({"xray_backend"})
    assert section.runtime_keys == frozenset(
        {"xray_timeout_seconds", "xray_worker_threads"}
    )


def test_config_section_bounds_the_runtime_keys_for_the_config_screen() -> None:
    by_name = {key.name: key for key in XRAY_CONFIG_SECTION.keys}
    timeout = by_name["xray_timeout_seconds"]
    workers = by_name["xray_worker_threads"]
    assert (timeout.default, timeout.minimum, timeout.maximum) == (120, 10, 600)
    assert (workers.default, workers.minimum, workers.maximum) == (4, 1, 8)
    assert XRAY_CONFIG_SECTION.title == "X-Ray Search"
    assert all(key.label for key in XRAY_CONFIG_SECTION.keys)
    assert not any(key.restart_required for key in XRAY_CONFIG_SECTION.keys)


def test_health_is_healthy_when_the_binary_is_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_config_host: None
) -> None:
    monkeypatch.setenv("CIDX_XRAY_CLI_PATH", str(_executable(tmp_path)))
    _set_backend(None)

    (report,) = make_feature().health()

    assert report.status == HEALTHY
    assert report.detail == {"xray_backend": "local", "xray_cli_found": True}


def test_health_is_degraded_without_the_binary_under_local_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_config_host: None
) -> None:
    missing = tmp_path / "absent" / "xray-cli"
    monkeypatch.setenv("CIDX_XRAY_CLI_PATH", str(missing))
    _set_backend("local")

    (report,) = make_feature().health()

    assert report.status == DEGRADED
    assert report.detail["xray_cli_found"] is False
    assert report.reasons
    assert str(missing) not in " ".join(report.reasons), "no paths in health"


def test_health_does_not_need_the_binary_under_delegated_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, runtime_config_host: None
) -> None:
    monkeypatch.setenv("CIDX_XRAY_CLI_PATH", str(tmp_path / "absent"))
    _set_backend("delegated")

    (report,) = make_feature().health()

    assert report.status == HEALTHY
    assert report.detail == {"xray_backend": "delegated", "xray_cli_found": False}


def test_contributes_tools_routes_and_migrations() -> None:
    """Phase 4c: every server piece of X-Ray is a contribution."""
    feature = make_feature()
    assert sorted(tool.name for tool in feature.tools()) == list(tool_names())
    assert len(tool_names()) == 6
    for tool in feature.tools():
        assert tool.doc_markdown.startswith("---\nname: " + tool.name)
    (router,) = feature.routers()
    assert router.prefix == "/api/xray"
    assert [m.version for m in feature.migrations()] == [1]
    assert feature.ui_pages() == ()
    assert feature.background_jobs() == ()


def test_shared_seed_patterns_report_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files: Dict[Path, str] = {}

    class SharedCatalog:
        def exists(self, path: Path) -> bool:
            return path in files

        def put_text(self, path: Path, content: str, *, expected: None) -> None:
            files[path] = content

    monkeypatch.setattr(pattern_service, "_shared_cidx_meta", lambda _: SharedCatalog())
    service = pattern_service.XrayPatternService(tmp_path)

    assert service.ensure_seed_patterns() is True
    assert {path.name for path in files} == {"catch-rethrow.yaml", "deep-nesting.yaml"}


@pytest.fixture
def pattern_git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from code_indexer.utils import git_runner

    monkeypatch.setattr(git_runner, "get_git_invoker", lambda: None)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "initial",
            "--allow-empty",
        ],
        cwd=tmp_path,
        check=True,
    )
    return tmp_path


@pytest.mark.parametrize(
    "previous",
    [None, b"previous contents\n", b"previous contents\r\n", b"\xff\r\n"],
    ids=["new", "lf", "crlf", "invalid-utf8"],
)
@pytest.mark.parametrize("reset_blocked", [False, True])
def test_pattern_commit_failure_rolls_back_and_preserves_commit_error(
    pattern_git_repo: Path, previous: bytes | None, reset_blocked: bool
) -> None:
    root = pattern_git_repo
    target = root / "xray-patterns/example/catch-rethrow.yaml"
    if previous is not None:
        target.parent.mkdir(parents=True)
        target.write_bytes(previous)
        subprocess.run(["git", "add", "--", str(target)], cwd=root, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-qm",
                "previous pattern",
            ],
            cwd=root,
            check=True,
        )

    hook = root / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    index_lock = root / ".git/index.lock"
    if reset_blocked:
        # ^ order acquire the real index lock after git add and commit failure
        from code_indexer.server import feature_platform

        commit = feature_platform.commit_cidx_meta_files

        def fail_then_lock(
            cidx_meta: Path, relative_files: Sequence[str], message: str
        ) -> None:
            try:
                commit(cidx_meta, relative_files, message)
            except subprocess.CalledProcessError:
                index_lock.touch()
                raise

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(feature_platform, "commit_cidx_meta_files", fail_then_lock)
            with pytest.raises(pattern_service.PatternCommitError) as raised:
                _store_example(
                    pattern_service.XrayPatternService(root), previous is not None
                )
        assert isinstance(raised.value.__cause__, subprocess.CalledProcessError)
        assert raised.value.__cause__.cmd[:2] == ["git", "reset"]
        index_lock.unlink()
    else:
        with pytest.raises(pattern_service.PatternCommitError):
            _store_example(
                pattern_service.XrayPatternService(root), previous is not None
            )
        staged = subprocess.check_output(
            ["git", "diff", "--cached", "--name-only"], cwd=root
        )
        assert staged == b""

    if previous is not None:
        assert target.read_bytes() == previous
    else:
        assert not target.exists()


def test_pattern_store_overwrites_invalid_utf8(pattern_git_repo: Path) -> None:
    target = pattern_git_repo / "xray-patterns/example/catch-rethrow.yaml"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"\xff\r\n")
    result = _store_example(pattern_service.XrayPatternService(pattern_git_repo), True)
    assert result["success"]
    assert target.read_bytes() == pattern_service._SEED_CATCH_RETHROW.encode("utf-8")
    committed = subprocess.check_output(
        ["git", "show", f"HEAD:{target.relative_to(pattern_git_repo)}"],
        cwd=pattern_git_repo,
    )
    assert committed == target.read_bytes()


def test_pattern_rollback_does_not_mask_keyboard_interrupt(
    pattern_git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from code_indexer.server.feature_platform import ServerPlatform

    hook = pattern_git_repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)

    def interrupt(*args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(ServerPlatform, "rollback_cidx_meta_file", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _store_example(pattern_service.XrayPatternService(pattern_git_repo))


def _store_example(
    service: pattern_service.XrayPatternService, overwrite: bool = False
) -> dict[str, Any]:
    return service._store_pattern(
        "example",
        pattern_service._SEED_CATCH_RETHROW,
        overwrite,
        actor="tester",
        may_replace_global=False,
        facts={},
    )


@pytest.mark.parametrize("operation", ["store", "delete"])
@pytest.mark.parametrize("lock_state", ["released", "piggybacked", "release_failed"])
def test_pattern_changes_schedule_refresh_according_to_lock_outcome(
    pattern_git_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    lock_state: str,
) -> None:
    from cidx_xray.server import pattern_service
    from code_indexer.global_repos import meta_description_hook
    from code_indexer.global_repos.refresh_scheduler import REFRESH_LOCK_OWNER

    debouncer = Mock()
    scheduler = Mock()
    scheduler.trigger_refresh_for_repo.return_value = "refresh-job"
    scheduler.acquire_write_lock.return_value = lock_state != "piggybacked"
    scheduler.release_write_lock.return_value = lock_state == "released"
    scheduler.write_lock_manager.get_lock_info.return_value = {
        "owner": REFRESH_LOCK_OWNER
    }
    monkeypatch.setattr(meta_description_hook, "_debouncer", debouncer)
    monkeypatch.setattr(
        meta_description_hook, "apply_pending_catalog_changes", lambda _: True
    )
    service = pattern_service.XrayPatternService(
        pattern_git_repo, refresh_scheduler=scheduler
    )
    target = pattern_git_repo / "xray-patterns/example/catch-rethrow.yaml"
    if operation == "delete":
        target.parent.mkdir(parents=True)
        target.write_text("previous contents\n")
        subprocess.run(
            ["git", "add", "--", str(target)], cwd=pattern_git_repo, check=True
        )
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-qm",
                "pattern to delete",
            ],
            cwd=pattern_git_repo,
            check=True,
        )
        result = service.delete_pattern("example", "catch-rethrow")
    else:
        result = _store_example(service)

    assert result["success"] is True
    assert target.exists() == (operation == "store")
    if lock_state == "released":
        scheduler.trigger_refresh_for_repo.assert_called_once_with("cidx-meta-global")
        debouncer.signal_dirty.assert_not_called()
    else:
        scheduler.trigger_refresh_for_repo.assert_not_called()
        debouncer.signal_dirty.assert_called_once_with()
