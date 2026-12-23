"""#2373: the auto-updater unit's own interpreter must carry the checkout's
release even when the auto_update code itself did not change."""

from pathlib import Path
from typing import Callable, Optional
from unittest.mock import MagicMock, patch

from code_indexer.server.auto_update import python_runtime
from tests.unit.server.auto_update import test_main_ordering as _main_ordering

_Guard = _main_ordering.TestSmokeTestGuard

_CHECKOUT_VERSION = "9.9.0"
_UPDATER_VERSION_PROBE = [
    *_Guard._UPDATER_COMMAND,
    "-c",
    "import importlib.metadata as m; print(m.version('code-indexer'))",
]
_UPDATER_RESTART = ["sudo", "systemctl", "--no-block", "restart", "cidx-auto-update"]
_MODULE = "code_indexer.server.auto_update.deployment_executor"
_SEPARATE_SERVER_PYTHON = "/example/server/bin/python"


def _run_stale_updater_execute(
    tmp_path: Path,
    versions: tuple[str, str],
    *,
    server_python: str = _SEPARATE_SERVER_PYTHON,
    prepare_repo: Optional[Callable[[Path], None]] = None,
) -> dict:
    """versions: the updater's installed release before / after the install."""
    from code_indexer.server.auto_update.deployment_executor import (
        DeploymentExecutor,
    )

    repo_path, _, status_file, marker_path = _Guard._setup_repo(tmp_path)
    (repo_path / "src" / "code_indexer" / "__init__.py").write_text(
        f'__version__ = "{_CHECKOUT_VERSION}"\n'
    )
    if prepare_repo is not None:
        prepare_repo(repo_path / "pyproject.toml")
    calls: list = []

    def router(cmd, **kwargs):
        calls.append(list(cmd))
        result = MagicMock(returncode=0, stdout="", stderr="")
        if cmd == _UPDATER_VERSION_PROBE:
            installed = any(_Guard._is_release_install(c) for c in calls)
            result.stdout = versions[installed]
        elif cmd == _Guard._OWNER_PROBE:
            result.stdout = _Guard._OWNER_ANSWER
        elif cmd[:2] == ["git", "rev-parse"]:
            result.stdout = "a" * 40
        return result

    executor = DeploymentExecutor(repo_path=repo_path)

    def preflight(sha: str, release: Path, publishes: bool) -> bool:
        executor._release_server_unit = python_runtime.EffectiveUnit(
            executable=server_python,
            command=server_python,
            path=None,
            user="server-account",
            fragment=Path("/etc/systemd/system/cidx-server.service"),
            drop_ins=(),
        )
        executor._release_updater_python = _Guard._UPDATER_COMMAND[-1]
        executor._release_updater_user = "update-account"
        return True

    with (
        patch.object(executor, "_deploy_tmpdir", return_value=str(tmp_path)),
        patch.object(executor, "_release_gate", side_effect=preflight),
        patch.object(
            executor, "_build_hnswlib_with_fallback", return_value=False
        ) as normal_path,
        patch(
            "code_indexer.server.auto_update.python_runtime.service_user_prefix",
            return_value=_Guard._UPDATER_COMMAND[:-1],
        ),
        patch("pwd.getpwuid", return_value=_Guard._OWNER_ACCOUNT),
        patch("subprocess.run", side_effect=router),
        patch(f"{_MODULE}.AUTO_UPDATE_STATUS_FILE", status_file),
        patch(f"{_MODULE}.PENDING_REDEPLOY_MARKER", marker_path),
    ):
        execute_result = executor.execute()

    return {
        "calls": calls,
        "execute_result": execute_result,
        "marker_exists": marker_path.exists(),
        "status": _Guard._read_status_file(status_file).get("status"),
        "normal_path_reached": normal_path.called,
        "restarted": _UPDATER_RESTART in calls,
    }


def test_stale_updater_gets_the_release_then_restarts(tmp_path: Path) -> None:
    result = _run_stale_updater_execute(tmp_path, ("9.8.0", _CHECKOUT_VERSION))

    calls = result["calls"]
    installs = [i for i, c in enumerate(calls) if _Guard._is_release_install(c)]
    smokes = [i for i, c in enumerate(calls) if _Guard._is_smoke(c)]
    assert len(installs) == 1 and smokes and installs[0] < smokes[0]
    assert result["restarted"] and result["marker_exists"]
    assert result["status"] == "pending_restart"
    assert result["execute_result"] is True
    assert not result["normal_path_reached"]


def test_install_leaving_the_updater_stale_never_restarts(tmp_path: Path) -> None:
    result = _run_stale_updater_execute(tmp_path, ("9.8.0", "9.8.0"))

    assert not any(_Guard._is_smoke(c) for c in result["calls"])
    assert not result["restarted"] and not result["marker_exists"]
    assert result["status"] == "failed"
    assert result["execute_result"] is False


def test_updater_on_the_release_takes_the_normal_path(tmp_path: Path) -> None:
    result = _run_stale_updater_execute(
        tmp_path, (_CHECKOUT_VERSION, _CHECKOUT_VERSION)
    )

    assert result["normal_path_reached"]
    assert not any(_Guard._is_release_install(c) for c in result["calls"])
    assert not result["restarted"]


def test_stale_updater_sharing_the_server_interpreter_takes_the_normal_path(
    tmp_path: Path,
) -> None:
    result = _run_stale_updater_execute(
        tmp_path, ("9.8.0", "9.8.0"), server_python=_Guard._UPDATER_COMMAND[-1]
    )

    assert result["normal_path_reached"]
    assert not any(_Guard._is_release_install(c) for c in result["calls"])
    assert _UPDATER_VERSION_PROBE not in result["calls"]
    assert not result["restarted"] and not result["marker_exists"]
