"""Tests for DeploymentExecutor Python environment detection (Issue #154)."""

from code_indexer.server.auto_update.deployment_executor import (
    DeploymentExecutor,
    PENDING_REDEPLOY_MARKER,
    AUTO_UPDATE_SERVICE_NAME,
)
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
from unittest.mock import Mock, patch
import pytest
import sys
import os
import subprocess


@pytest.fixture
def executor():
    """Create DeploymentExecutor instance for testing."""
    return DeploymentExecutor(
        repo_path=Path("/test/repo"),
        service_name="cidx-server",
    )


def _shown_unit(python: str, *, args: str = "-m uvicorn app:app") -> str:
    return (
        "LoadState=loaded\nFragmentPath=/etc/systemd/system/cidx-server.service\n"
        f"User={os.geteuid()}\n"
        f"ExecStart={{ path={python} ; argv[]={python} {args} ; ignore_errors=no ; pid=0 }}\n"
    )


class TestGetServerPython:
    @pytest.mark.parametrize(
        "args",
        [
            "-m uvicorn app:app",
            "-m uvicorn code_indexer.server.app:app --host 0.0.0.0 --port 8000 --workers 1",
        ],
    )
    def test_get_server_python_parses_effective_execstart(
        self, executor, make_interpreter, args
    ):
        interpreter = make_interpreter("3.11.9")
        shown = Mock(
            returncode=0, stdout=_shown_unit(str(interpreter), args=args), stderr=""
        )
        with patch(
            "subprocess.run", side_effect=[shown, Mock(returncode=0)]
        ) as mock_run:
            assert executor._get_server_python() == str(interpreter)

        show, check = [call.args[0] for call in mock_run.call_args_list]
        assert show[:2] == ["systemctl", "show"]
        assert check[-1] == str(interpreter)

    @pytest.mark.parametrize(
        "result,reason",
        [
            (Mock(returncode=1, stdout="", stderr="unit missing"), "failed (rc=1)"),
            (
                Mock(
                    returncode=0,
                    stdout="LoadState=loaded\nFragmentPath=/etc/systemd/system/"
                    "cidx-server.service\nExecStart=\n",
                    stderr="",
                ),
                "must have one supported effective ExecStart",
            ),
            (
                Mock(
                    returncode=0, stdout=_shown_unit("/nonexistent/python"), stderr=""
                ),
                "is not executable",
            ),
        ],
    )
    def test_get_server_python_falls_back_when_effective_unit_is_unavailable(
        self, executor, result, reason, caplog
    ):
        with patch(
            "subprocess.run", side_effect=[result, Mock(returncode=1)]
        ) as mock_run:
            assert executor._get_server_python() == sys.executable
        assert mock_run.call_count == (2 if reason == "is not executable" else 1)
        assert reason in caplog.text

    def test_get_server_python_handles_subprocess_timeout(self, executor):
        with patch(
            "subprocess.run", side_effect=subprocess.TimeoutExpired("systemctl", 120)
        ) as mock_run:
            assert executor._get_server_python() == sys.executable
        mock_run.assert_called_once()


class TestEnsureAutoUpdaterUsesServerPython:
    @staticmethod
    def _configure(executor, systemd_units, server_python, updater_python):
        systemd_units.server_unit.write_text(
            f"[Service]\nExecStart={server_python} -m uvicorn app:app\n"
        )
        systemd_units.updater_unit.write_text(
            f"[Service]\nExecStart={updater_python} -m code_indexer.server.auto_update.run_once\n"
        )
        systemd_units.attach(executor)

    def test_ensure_auto_updater_no_changes_needed(
        self, executor, systemd_units, make_interpreter
    ):
        python = make_interpreter("3.11.9")
        self._configure(executor, systemd_units, python, python)

        with patch("pathlib.Path.touch") as marker:
            assert executor._ensure_auto_updater_uses_server_python() is True
        marker.assert_not_called()
        assert systemd_units.reloads == 0

    def test_ensure_auto_updater_updates_and_creates_marker(
        self, executor, systemd_units, make_interpreter
    ):
        server = make_interpreter("3.11.9")
        wrong = make_interpreter("3.9.25")
        self._configure(executor, systemd_units, server, wrong)

        with patch("pathlib.Path.touch") as marker:
            assert executor._ensure_auto_updater_uses_server_python() is True

        marker.assert_called_once()
        assert systemd_units.reloads == 1
        assert systemd_units.updater_unit.read_text() == (
            f"[Service]\nExecStart={server} -m code_indexer.server.auto_update.run_once\n"
        )

    def test_ensure_auto_updater_handles_missing_service_file(
        self, executor, systemd_units, make_interpreter
    ):
        python = make_interpreter("3.11.9")
        self._configure(executor, systemd_units, python, python)
        systemd_units.updater_unit.unlink()
        assert executor._ensure_auto_updater_uses_server_python() is False

    @pytest.mark.parametrize("failure", ["write", "reload"])
    def test_ensure_auto_updater_restores_unit_on_failure(
        self, executor, systemd_units, make_interpreter, failure
    ):
        self._configure(
            executor,
            systemd_units,
            make_interpreter("3.11.9"),
            make_interpreter("3.9.25"),
        )
        original = systemd_units.updater_unit.read_bytes()
        systemd_units.fail_write = failure == "write"
        systemd_units.fail_reload = failure == "reload"
        assert executor._ensure_auto_updater_uses_server_python() is False
        assert systemd_units.updater_unit.read_bytes() == original

    def test_ensure_auto_updater_handles_exception(self, executor):
        with patch.object(
            executor, "_runtime_units", side_effect=OSError("systemctl failed")
        ):
            assert executor._ensure_auto_updater_uses_server_python() is False


class TestPipInstallUsesServerPython:
    """Tests for pip_install() using server Python."""

    def test_pip_install_uses_server_python(self, executor):
        """Test that pip_install uses _get_server_python() instead of sys.executable."""
        server_python = "/opt/pipx/venvs/code-indexer/bin/python"

        with patch.object(
            executor, "_get_server_python", return_value=server_python
        ) as mock_get_python:
            with patch("subprocess.run") as mock_run:
                # Bug #1234: pip_install() probes pip --version before installing.
                # Bug #1245: pip_install() now also probes _is_user_install first.
                # Call order:
                #   [0] _is_user_install probe  (import code_indexer; print(__file__))
                #   [1] pip --version probe  (returns pip version to decide flag)
                #   [2] pip install          (the actual install)
                mock_run.return_value = Mock(
                    returncode=0,
                    stdout="pip 23.1 from /usr/local/lib/python3/dist-packages/pip (python 3.9)\n",
                    stderr="",
                )

                result = executor.pip_install()

        assert result is True
        mock_get_python.assert_called_once()

        # _is_user_install probe + pip --version probe + pip install + release check (#2377)
        calls = mock_run.call_args_list
        assert len(calls) == 4
        check_cmd = calls[3][0][0]
        assert check_cmd[0] == server_python
        assert check_cmd[-3:] == ["verify", "--repo", str(executor.repo_path)]

        # [2] is the actual pip install — verify it uses sudo + env TMPDIR + server python
        # Bug #1243: command is now ["sudo", "env", "TMPDIR=<dir>", python, "-m", "pip", ...]
        pip_install_args = calls[2][0][0]
        assert pip_install_args[0] == "sudo"
        assert pip_install_args[1] == "env", (
            "Bug #1243: 'env' must appear at position 1 to pass TMPDIR through sudo"
        )
        assert pip_install_args[2].startswith("TMPDIR="), (
            "Bug #1243: TMPDIR=<path> must appear at position 2"
        )
        assert pip_install_args[3] == server_python, (
            "Server python must appear at position 3 (after sudo env TMPDIR=)"
        )
        assert pip_install_args[4:] == [
            "-m",
            "pip",
            "install",
            "--break-system-packages",
            "-e",
            ".[cluster]",
        ]

    def test_pip_install_falls_back_when_get_server_python_fails(self, executor):
        """Test that pip_install still works when _get_server_python fails."""
        # _get_server_python returns sys.executable on failure
        with patch.object(executor, "_get_server_python", return_value=sys.executable):
            with patch("subprocess.run") as mock_run:
                mock_run.return_value = Mock(
                    returncode=0, stdout="Successfully installed", stderr=""
                )

                result = executor.pip_install()

        assert result is True


@contextmanager
def _all_steps_except_auto_updater_python(
    executor: DeploymentExecutor,
) -> Iterator[None]:
    """Mock the execute() steps this file's tests must isolate, except
    _ensure_auto_updater_uses_server_python.

    Shared by both TestExecuteCallsEnsureAutoUpdater tests below to avoid
    duplicating this patch list (mirrors test_rust_toolchain.py's
    _all_steps_except_rust). Includes _build_hnswlib_with_fallback (Bug
    #1651/#1640): with a fake repo_path, its unmocked fallback branch does
    a real `git clone`. Also includes _ensure_cli_dependencies_synced (Bug
    #1715): with a fake repo_path, its unmocked branch does a real
    `pip install -e .`.
    """
    with (
        patch.object(
            executor, "_ensure_git_safe_directory_wildcard", return_value=True
        ),
        patch.object(executor, "ensure_ripgrep", return_value=True),
        patch.object(executor, "_ensure_git_safe_directory", return_value=True),
        patch.object(executor, "_ensure_cidx_repo_root", return_value=True),
        patch.object(executor, "_ensure_launch_config", return_value=None),
        patch.object(executor, "pip_install", return_value=True),
        patch.object(executor, "_ensure_cli_dependencies_synced", return_value=True),
        patch.object(executor, "build_custom_hnswlib", return_value=True),
        patch.object(executor, "_build_hnswlib_with_fallback", return_value=True),
        patch.object(executor, "git_submodule_update", return_value=True),
        patch.object(executor, "_calculate_auto_update_hash", return_value="same_hash"),
        patch.object(executor, "git_pull", return_value=True),
        patch.object(executor, "_ensure_rust_toolchain", return_value=True),
        patch.object(executor, "_ensure_claude_cli_updated", return_value=True),
        patch.object(executor, "_ensure_codex_cli_installed", return_value=True),
        patch.object(executor, "_ensure_pace_maker_installed", return_value=True),
    ):
        yield


@pytest.mark.slow
@pytest.mark.usefixtures("sudo_shim")
class TestExecuteCallsEnsureAutoUpdater:
    """Tests for execute() calling _ensure_auto_updater_uses_server_python()."""

    def test_execute_calls_ensure_auto_updater(self, executor):
        """Test that execute() calls _ensure_auto_updater_uses_server_python()."""
        with (
            _all_steps_except_auto_updater_python(executor),
            patch.object(
                executor,
                "_ensure_auto_updater_uses_server_python",
                return_value=True,
            ) as mock_ensure_auto_updater,
        ):
            result = executor.execute()

        assert result is True
        mock_ensure_auto_updater.assert_called_once()

    @pytest.mark.parametrize(
        "layout,separate_cli",
        [
            ("shared", False),
            ("separate", True),
            ("system-alias", False),
            ("separate-venv", True),
        ],
    )
    def test_deploy_syncs_only_a_separate_cli_on_the_unit_path(
        self, executor, systemd_units, make_interpreter, layout, separate_cli, sudo_shim
    ):
        server_python = make_interpreter("3.11.9", "server")
        cli_python = server_python
        if layout == "separate":
            cli_python = make_interpreter("3.11.9", "cli")
        elif layout in ("system-alias", "separate-venv"):
            cli_python = systemd_units.directory / "cli" / "bin" / "python"
            cli_python.parent.mkdir(parents=True)
            cli_python.symlink_to(server_python)
            if layout == "separate-venv":
                for python in (server_python, cli_python):
                    (python.parent.parent / "pyvenv.cfg").touch()
        entrypoint = cli_python.with_name("cidx")
        entrypoint.write_text(f"#!{cli_python}\n")
        entrypoint.chmod(0o755)
        unit = systemd_units.server_unit
        unit.write_text(
            f'[Service]\nEnvironment="PATH={cli_python.parent}"\n'
            f"ExecStart={server_python} -m uvicorn x:app\n"
        )

        def pull() -> bool:
            executor._release_server_unit = systemd_units.unit("cidx-server")
            return True

        sync_dependencies = executor._ensure_cli_dependencies_synced
        with (
            _all_steps_except_auto_updater_python(executor),
            patch.multiple(
                executor,
                **{
                    step: Mock(return_value=True)
                    for step in (
                        "_ensure_sudoers_restart",
                        "_ensure_no_server_header",
                        "_ensure_memory_overcommit",
                        "_ensure_swap_file",
                        "_ensure_data_dir_env_var",
                        "_ensure_auto_update_service_has_cli_path",
                        "_ensure_malloc_arena_max",
                        "_ensure_service_limits",
                        "_ensure_claude_cli_installed",
                        "ensure_nodejs",
                        "ensure_scip_python",
                        "_is_npm_available",
                    )
                },
            ),
            patch.object(executor, "git_pull", side_effect=pull),
            patch.object(executor, "_ensure_systemd_claude_path", return_value=True),
            patch.object(
                executor, "_ensure_auto_updater_uses_server_python", return_value=True
            ),
            patch.object(
                executor,
                "_ensure_cli_dependencies_synced",
                side_effect=sync_dependencies,
            ),
            patch.object(
                executor, "_hnswlib_has_full_capability", return_value=True
            ) as hnswlib,
            patch.object(
                executor, "_deploy_tmpdir", return_value=str(systemd_units.directory)
            ),
            patch.object(
                executor, "_build_pip_install_cmd", return_value=["pip install"]
            ) as dependencies,
            patch.object(
                executor,
                "_run_pip_install_cmd",
                return_value=subprocess.CompletedProcess([], 0, "", ""),
            ),
        ):
            assert executor.execute() is True
        assert sudo_shim.read_text() == ""
        if separate_cli:
            hnswlib.assert_called_once_with(str(cli_python))
            dependencies.assert_called_once_with(
                str(cli_python), str(systemd_units.directory)
            )
        else:
            hnswlib.assert_not_called()
            dependencies.assert_not_called()

    def test_execute_continues_on_ensure_auto_updater_failure(self, executor):
        """Test that execute() continues even if _ensure_auto_updater_uses_server_python fails."""
        with (
            _all_steps_except_auto_updater_python(executor),
            patch.object(
                executor,
                "_ensure_auto_updater_uses_server_python",
                return_value=False,
            ),
        ):
            result = executor.execute()

        # execute() should still return True overall (non-fatal error)
        assert result is True


class TestConstants:
    """Tests for module constants."""

    def test_pending_redeploy_marker_constant(self):
        """Test that PENDING_REDEPLOY_MARKER constant is defined."""
        # Note: Using the cidx data dir (~/.cidx-server/ by default) instead of /tmp/
        # because systemd PrivateTmp=yes isolates /tmp and /var/lib/ is not writable
        # by non-root service users.  Bug #1996: compare with the module's resolved
        # data dir -- the test session points CIDX_DATA_DIR away from the real home.
        from code_indexer.server.auto_update import deployment_executor

        assert (
            PENDING_REDEPLOY_MARKER
            == deployment_executor._cidx_data_dir / "pending-redeploy"
        )

    def test_auto_update_service_name_constant(self):
        """Test that AUTO_UPDATE_SERVICE_NAME constant is defined."""
        assert AUTO_UPDATE_SERVICE_NAME == "cidx-auto-update"
