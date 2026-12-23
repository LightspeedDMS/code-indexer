"""Unit tests for run_once.py main() ordering fix (Bug #884).

Validates that:
- DeploymentExecutor is constructed BEFORE _resolve_server_url() is called
- _should_retry_on_startup() runs BEFORE _resolve_server_url()
- URL failure inside the retry branch exits cleanly (no crash-loop)
- Healthy path resolves URL once and passes it to the executor
- Smoke test gate in execute() aborts self-restart when new code is broken
- Smoke test gate in execute() allows self-restart when new code is healthy
"""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from code_indexer.server.auto_update import python_runtime


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def normal_executor():
    """Return a fake DeploymentExecutor that reports no pending retry."""
    m = MagicMock()
    m._should_retry_on_startup.return_value = False
    return m


@pytest.fixture()
def _patch_infra():
    """Patch ChangeDetector, DeploymentLock, AutoUpdateService for all tests."""
    with (
        patch("code_indexer.server.auto_update.run_once.ChangeDetector"),
        patch("code_indexer.server.auto_update.run_once.DeploymentLock"),
        patch("code_indexer.server.auto_update.run_once.AutoUpdateService"),
    ):
        yield


# ---------------------------------------------------------------------------
# Tests: retry branch ordering
# ---------------------------------------------------------------------------


class TestMainRetryPathSurvivesUrlFailure:
    """Retry branch must be reachable even when _resolve_server_url() raises."""

    def test_main_retry_path_survives_url_failure(self, _patch_infra):
        """Retry branch must run despite _resolve_server_url raising RuntimeError.

        Bug #884: URL resolution used to be called BEFORE _should_retry_on_startup,
        so any failure would crash-loop the process without ever entering recovery.
        The executor reports pending_restart; URL resolution then fails inside the
        branch; status must be written as 'failed' and process must exit 1.
        """
        write_status_calls = []
        retry_check_called = []
        url_resolve_called = []

        fake_executor = MagicMock()

        def _check_retry() -> bool:
            retry_check_called.append(True)
            return True

        fake_executor._should_retry_on_startup.side_effect = _check_retry
        fake_executor._write_status_file.side_effect = (
            lambda s, d="": write_status_calls.append(s)
        )
        fake_executor.execute.return_value = False

        def fail_url(executor):
            url_resolve_called.append(True)
            raise RuntimeError("no config.json")

        with (
            patch(
                "code_indexer.server.auto_update.run_once.DeploymentExecutor",
                return_value=fake_executor,
            ),
            patch(
                "code_indexer.server.auto_update.run_once._resolve_server_url",
                side_effect=fail_url,
            ),
        ):
            with pytest.raises(SystemExit) as exc_info:
                from code_indexer.server.auto_update import run_once

                run_once.main()

        assert len(retry_check_called) == 1, "_should_retry_on_startup must be called"
        assert len(url_resolve_called) == 1, "_resolve_server_url must be attempted"
        assert "failed" in write_status_calls, "status must be written as 'failed'"
        assert exc_info.value.code == 1

    def test_executor_constructed_before_url_resolution(self, _patch_infra):
        """DeploymentExecutor must be constructed BEFORE _resolve_server_url is called."""
        call_order = []

        def make_executor(**kwargs):
            call_order.append("executor_constructed")
            m = MagicMock()
            m._should_retry_on_startup.return_value = False
            return m

        def track_url(executor):
            call_order.append("url_resolved")
            return "http://localhost:8000"

        with (
            patch(
                "code_indexer.server.auto_update.run_once.DeploymentExecutor",
                side_effect=make_executor,
            ),
            patch(
                "code_indexer.server.auto_update.run_once._resolve_server_url",
                side_effect=track_url,
            ),
        ):
            with pytest.raises(SystemExit):
                from code_indexer.server.auto_update import run_once

                run_once.main()

        assert "executor_constructed" in call_order
        assert "url_resolved" in call_order
        assert call_order.index("executor_constructed") < call_order.index(
            "url_resolved"
        ), "DeploymentExecutor must be constructed before _resolve_server_url"


# ---------------------------------------------------------------------------
# Tests: normal (non-retry) path behavior
# ---------------------------------------------------------------------------


class TestMainHealthyPathPreservesBehavior:
    """Normal path: URL must be resolved and injected before poll_once()."""

    def test_main_healthy_path_preserves_behavior(self, normal_executor, _patch_infra):
        """Normal path must call poll_once() with resolved URL set on executor."""
        resolved_url = "http://0.0.0.0:8080"
        fake_service = MagicMock()

        with (
            patch(
                "code_indexer.server.auto_update.run_once.DeploymentExecutor",
                return_value=normal_executor,
            ),
            patch(
                "code_indexer.server.auto_update.run_once._resolve_server_url",
                return_value=resolved_url,
            ),
            patch(
                "code_indexer.server.auto_update.run_once.AutoUpdateService",
                return_value=fake_service,
            ),
        ):
            with pytest.raises(SystemExit) as exc_info:
                from code_indexer.server.auto_update import run_once

                run_once.main()

        assert exc_info.value.code == 0
        fake_service.poll_once.assert_called_once()
        assert normal_executor.server_url == resolved_url, (
            f"executor.server_url must be '{resolved_url}', got '{normal_executor.server_url}'"
        )

    def test_url_resolved_once_on_normal_path(self, normal_executor, _patch_infra):
        """_resolve_server_url must be called exactly once on the normal poll path."""
        url_calls: list[int] = []

        def _record_url_call(executor) -> str:
            url_calls.append(1)
            return "http://localhost:8000"

        with (
            patch(
                "code_indexer.server.auto_update.run_once.DeploymentExecutor",
                return_value=normal_executor,
            ),
            patch(
                "code_indexer.server.auto_update.run_once._resolve_server_url",
                side_effect=_record_url_call,
            ),
        ):
            with pytest.raises(SystemExit):
                from code_indexer.server.auto_update import run_once

                run_once.main()

        assert sum(url_calls) == 1, (
            f"_resolve_server_url must be called exactly once, was called {sum(url_calls)} times"
        )


# ---------------------------------------------------------------------------
# Tests: smoke-test guard in DeploymentExecutor.execute()
# ---------------------------------------------------------------------------


class TestSmokeTestGuard:
    """Smoke-test subprocess must gate self-restart in execute()."""

    _UPDATER_COMMAND = [
        "sudo",
        "-n",
        "-H",
        "-u",
        "update-account",
        "--",
        "/example/bridge/bin/python",
    ]
    _OWNER_PROBE = [*_UPDATER_COMMAND, "-c", python_runtime._PACKAGE_DIRECTORY_PROBE]
    _OWNER_ANSWER = json.dumps(
        {"directory": "/example/bridge/site-packages", "uid": 1001}
    )
    _OWNER_ACCOUNT = SimpleNamespace(pw_name="update-account")

    @staticmethod
    def _setup_repo(tmp_path: Path) -> tuple:
        """Create minimal repo layout with real .py file for hash computation.

        Returns (repo_path, target_py, status_file, marker_path).
        """
        repo_path = tmp_path / "repo"
        auto_update_dir = repo_path / "src" / "code_indexer" / "server" / "auto_update"
        auto_update_dir.mkdir(parents=True)
        target_py = auto_update_dir / "run_once.py"
        target_py.write_text("# original content\n")
        return (
            repo_path,
            target_py,
            tmp_path / "auto-update-status.json",
            tmp_path / "pending-redeploy",
        )

    @staticmethod
    def _make_subprocess_router(
        smoke_returncode: int, target_py: Path, pip_returncode: int = 0
    ) -> tuple:
        """Return (router_fn, calls_list) for subprocess.run patching.

        git merge side effect writes new content to target_py (driving hash change).
        The smoke test and release install return their configured exit codes.
        All other calls succeed.
        """
        calls: list = []

        sha = "a" * 40

        def router(cmd, **kwargs):
            calls.append(list(cmd) if isinstance(cmd, list) else cmd)
            result = MagicMock()
            result.returncode = 0
            text_mode = bool(kwargs.get("text"))
            result.stdout = "" if text_mode else b"ok"
            result.stderr = "" if text_mode else b""
            if not isinstance(cmd, list):
                return result
            if TestSmokeTestGuard._is_smoke(cmd):
                result.returncode = smoke_returncode
                result.stderr = "SyntaxError: bad" if smoke_returncode != 0 else ""
                return result
            if TestSmokeTestGuard._is_release_install(cmd):
                result.returncode = pip_returncode
                result.stderr = "ResolutionImpossible" if pip_returncode else ""
                return result
            if cmd == TestSmokeTestGuard._OWNER_PROBE:
                result.stdout = TestSmokeTestGuard._OWNER_ANSWER
            if cmd[:2] == ["git", "rev-parse"]:
                result.stdout = sha
            if cmd[:2] == ["git", "merge"]:
                target_py.write_text("# updated content after merge\n")
            return result

        return router, calls

    @staticmethod
    def _is_smoke(cmd: list) -> bool:
        return cmd == [
            *TestSmokeTestGuard._UPDATER_COMMAND,
            "-c",
            "from code_indexer.server.auto_update.run_once import main",
        ]

    @staticmethod
    def _is_release_install(cmd: list) -> bool:
        return cmd == [
            *TestSmokeTestGuard._UPDATER_COMMAND,
            "-m",
            "pip",
            "install",
            "-e",
            ".[cluster]",
        ]

    @staticmethod
    def _read_status_file(status_file: Path) -> dict:
        """Read and parse status JSON; fail test immediately on decode error."""
        if not status_file.exists():
            return {}
        raw = status_file.read_text()
        try:
            return cast(
                dict, json.loads(raw)
            )  # json.loads returns Any; status files are always objects
        except json.JSONDecodeError as exc:
            pytest.fail(f"status file contained invalid JSON: {exc}\nRaw: {raw!r}")

    @staticmethod
    def _run_execute_with_hash_change(
        smoke_returncode: int, tmp_path: Path, pip_returncode: int = 0
    ) -> dict:
        """Orchestrate execute() with hash-change scenario; return observed effects.

        Patches only true external boundaries: subprocess.run, AUTO_UPDATE_STATUS_FILE,
        PENDING_REDEPLOY_MARKER (both as real Paths in tmp_path). Hash change is
        driven by the git-merge side effect writing new content to real .py files.

        Returns dict with "systemctl_called", "status", "execute_result", "marker_exists".
        """
        from code_indexer.server.auto_update.deployment_executor import (
            DeploymentExecutor,
        )

        repo_path, target_py, status_file, marker_path = TestSmokeTestGuard._setup_repo(
            tmp_path
        )
        router, calls = TestSmokeTestGuard._make_subprocess_router(
            smoke_returncode, target_py, pip_returncode
        )
        executor = DeploymentExecutor(repo_path=repo_path)

        def preflight(sha: str, release: Path, publishes: bool) -> bool:
            assert sha == "a" * 40
            assert release.name == "release.tar"
            executor._release_updater_python = TestSmokeTestGuard._UPDATER_COMMAND[-1]
            executor._release_updater_user = "update-account"
            return True

        def service_prefix(user: str) -> list[str]:
            assert user == "update-account"
            return TestSmokeTestGuard._UPDATER_COMMAND[:-1]

        with (
            patch.object(executor, "_deploy_tmpdir", return_value=str(tmp_path)),
            patch.object(executor, "_release_gate", side_effect=preflight),
            patch(
                "code_indexer.server.auto_update.python_runtime.service_user_prefix",
                side_effect=service_prefix,
            ),
            patch("pwd.getpwuid", return_value=TestSmokeTestGuard._OWNER_ACCOUNT),
            patch("subprocess.run", side_effect=router),
            patch(
                "code_indexer.server.auto_update.deployment_executor"
                ".AUTO_UPDATE_STATUS_FILE",
                status_file,
            ),
            patch(
                "code_indexer.server.auto_update.deployment_executor"
                ".PENDING_REDEPLOY_MARKER",
                marker_path,
            ),
        ):
            execute_result = executor.execute()

        systemctl_called = any(
            isinstance(cmd, list)
            and cmd
            == ["sudo", "systemctl", "--no-block", "restart", "cidx-auto-update"]
            for cmd in calls
        )
        return {
            "systemctl_called": systemctl_called,
            "smoke_called": any(TestSmokeTestGuard._is_smoke(cmd) for cmd in calls),
            "status": TestSmokeTestGuard._read_status_file(status_file).get("status"),
            "execute_result": execute_result,
            "marker_exists": marker_path.exists(),
            "calls": calls,
        }

    def test_release_is_installed_before_the_smoke_test(self, tmp_path):
        # ^ order install before smoke; smoke must import the incoming release through the updater interpreter
        result = self._run_execute_with_hash_change(
            smoke_returncode=0, tmp_path=tmp_path
        )

        calls = [c for c in result["calls"] if isinstance(c, list)]
        installs = [i for i, c in enumerate(calls) if self._is_release_install(c)]
        smokes = [i for i, c in enumerate(calls) if self._is_smoke(c)]
        assert installs and smokes
        assert installs[0] < smokes[0]
        assert result["systemctl_called"]

    def test_failed_release_install_aborts_self_restart(self, tmp_path):
        result = self._run_execute_with_hash_change(
            smoke_returncode=0, tmp_path=tmp_path, pip_returncode=1
        )

        calls = [c for c in result["calls"] if isinstance(c, list)]
        assert not any(self._is_smoke(c) for c in calls)
        assert not result["systemctl_called"]
        assert not result["marker_exists"]
        assert result["status"] == "failed"
        assert result["execute_result"] is False

    def test_smoke_test_failure_aborts_self_restart(self, tmp_path):
        """When smoke test returns non-zero, systemctl restart must NOT be called.

        Bug #884 secondary fix: execute() verifies new auto-updater code imports
        cleanly before self-restarting. On failure: no restart, no marker,
        status written as 'failed'.
        """
        result = self._run_execute_with_hash_change(
            smoke_returncode=1, tmp_path=tmp_path
        )

        assert result["smoke_called"] is True
        assert not result["systemctl_called"], (
            "systemctl restart must NOT be called when smoke test fails"
        )
        assert not result["marker_exists"], (
            "PENDING_REDEPLOY_MARKER must NOT exist when smoke test fails"
        )
        assert result["status"] == "failed", (
            f"status must be 'failed' when smoke test fails, got: {result['status']}"
        )

    def test_smoke_test_pass_allows_self_restart(self, tmp_path):
        """When smoke test returns 0, happy path must not regress.

        Hash change detected -> smoke passes -> pending_restart written ->
        marker created -> systemctl restart called -> execute() returns True.
        """
        result = self._run_execute_with_hash_change(
            smoke_returncode=0, tmp_path=tmp_path
        )

        assert result["smoke_called"] is True
        assert result["systemctl_called"], (
            "systemctl restart must be called when smoke test passes"
        )
        assert result["marker_exists"], (
            "PENDING_REDEPLOY_MARKER must exist when smoke test passes"
        )
        assert result["status"] == "pending_restart", (
            f"status must be 'pending_restart' when smoke test passes, "
            f"got: {result['status']}"
        )
        assert result["execute_result"] is True, (
            "execute() must return True when smoke test passes"
        )
