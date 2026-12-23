"""Unit tests for DeploymentExecutor self-restart mechanism.

Tests the bootstrap problem solution where auto-updater detects changes
to its own code and restarts the service to load new code.
"""

from pathlib import Path

import pytest
from unittest.mock import Mock, patch, mock_open
import json

from code_indexer.server.auto_update import python_runtime
from code_indexer.server.auto_update.deployment_executor import DeploymentExecutor
from tests.unit.server.auto_update import test_main_ordering as _main_ordering

_Guard = _main_ordering.TestSmokeTestGuard


def _succeed(cmd, **kwargs):
    asks_owner = python_runtime._PACKAGE_DIRECTORY_PROBE in cmd
    return Mock(returncode=0, stdout=_Guard._OWNER_ANSWER if asks_owner else "Success")


class TestAutoUpdateHashCalculation:
    """Test hash calculation for auto_update directory."""

    def test_calculate_auto_update_hash_returns_consistent_hash(self):
        """Hash calculation should return consistent hash for same files."""
        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        # Create mock files with __lt__ for sorting
        mock_file1 = Mock(spec=Path)
        mock_file1.read_text.return_value = "file1 content"
        mock_file1.__lt__ = Mock(return_value=True)

        mock_file2 = Mock(spec=Path)
        mock_file2.read_text.return_value = "file2 content"
        mock_file2.__lt__ = Mock(return_value=False)

        with patch("pathlib.Path.glob") as mock_glob:
            mock_glob.return_value = [mock_file1, mock_file2]

            hash1 = executor._calculate_auto_update_hash()
            hash2 = executor._calculate_auto_update_hash()

            assert hash1 == hash2
            assert isinstance(hash1, str)
            assert len(hash1) == 64  # SHA256 hex digest length

    def test_calculate_auto_update_hash_changes_when_content_changes(self):
        """Hash calculation should return different hash when file content changes."""
        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch("pathlib.Path.glob") as mock_glob:
            # First call - original content
            mock_file1 = Mock(spec=Path)
            mock_file1.read_text.return_value = "original content"
            mock_glob.return_value = [mock_file1]

            hash1 = executor._calculate_auto_update_hash()

            # Second call - changed content
            mock_file1.read_text.return_value = "changed content"
            hash2 = executor._calculate_auto_update_hash()

            assert hash1 != hash2

    def test_calculate_auto_update_hash_includes_all_py_files(self):
        """Hash calculation should include all .py files in auto_update directory."""
        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch("pathlib.Path.glob") as mock_glob:
            mock_file1 = Mock(spec=Path)
            mock_file1.read_text.return_value = "file1"
            mock_file2 = Mock(spec=Path)
            mock_file2.read_text.return_value = "file2"
            mock_glob.return_value = [mock_file1, mock_file2]

            executor._calculate_auto_update_hash()

            # Should call glob with correct pattern
            mock_glob.assert_called()

    def test_calculate_auto_update_hash_handles_missing_directory(self):
        """Hash calculation should handle missing auto_update directory gracefully."""
        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch("pathlib.Path.glob") as mock_glob:
            mock_glob.return_value = []  # No files found

            hash_result = executor._calculate_auto_update_hash()

            # Should return empty string or specific value for empty directory
            assert isinstance(hash_result, str)


class TestAutoUpdateStatusFile:
    """Test status file read/write operations."""

    def test_write_status_file_creates_json_file(self):
        """_write_status_file should create JSON file with correct structure."""
        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch("builtins.open", mock_open()) as mock_file:
            with patch("json.dump") as mock_json_dump:
                executor._write_status_file("pending_restart", "Testing restart")

                # Note: Using the cidx data dir (~/.cidx-server/ by default) instead of
                # /tmp/ because systemd PrivateTmp=yes isolates /tmp and /var/lib/ is
                # not writable by non-root service users.  Bug #1996: the test session
                # points CIDX_DATA_DIR away from the real home.
                from code_indexer.server.auto_update import deployment_executor

                mock_file.assert_called_once_with(
                    deployment_executor._cidx_data_dir / "auto-update-status.json", "w"
                )
                # Check that json.dump was called with correct structure
                call_args = mock_json_dump.call_args[0]
                status_data = call_args[0]
                assert status_data["status"] == "pending_restart"
                assert status_data["details"] == "Testing restart"
                assert "timestamp" in status_data

    def test_write_status_file_includes_version(self):
        """_write_status_file should include version in status data."""
        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch("builtins.open", mock_open()):
            with patch("json.dump") as mock_json_dump:
                executor._write_status_file("in_progress")

                call_args = mock_json_dump.call_args[0]
                status_data = call_args[0]
                assert "version" in status_data

    def test_write_status_file_handles_io_error_gracefully(self):
        """_write_status_file should handle IO errors without crashing."""
        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch("builtins.open", side_effect=IOError("Disk full")):
            # Should not raise exception
            executor._write_status_file("failed", "Test error")

    def test_read_status_file_returns_dict(self):
        """_read_status_file should return dict with status data."""
        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        status_data = {
            "status": "pending_restart",
            "version": "8.8.0",
            "timestamp": "2026-02-08T10:00:00",
            "details": "Auto-update detected",
        }

        with patch("pathlib.Path.exists", return_value=True):
            with patch("builtins.open", mock_open(read_data=json.dumps(status_data))):
                result = executor._read_status_file()

                assert result is not None
                assert result["status"] == "pending_restart"
                assert result["version"] == "8.8.0"

    def test_read_status_file_returns_none_when_file_missing(self):
        """_read_status_file should return None when file doesn't exist."""
        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch("pathlib.Path.exists", return_value=False):
            result = executor._read_status_file()

            assert result is None

    def test_read_status_file_returns_none_on_json_error(self):
        """_read_status_file should return None on malformed JSON."""
        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch("pathlib.Path.exists", return_value=True):
            with patch("builtins.open", mock_open(read_data="invalid json {")):
                result = executor._read_status_file()

                assert result is None


class TestAutoUpdateSelfRestartDetection:
    """Test self-restart detection in execute() method."""

    @pytest.fixture(autouse=True)
    def successful_checkout(self, monkeypatch):
        monkeypatch.setattr(DeploymentExecutor, "git_pull", lambda self: True)
        monkeypatch.setattr(
            python_runtime.pwd, "getpwuid", lambda uid: _Guard._OWNER_ACCOUNT
        )
        monkeypatch.setattr(
            python_runtime,
            "service_user_prefix",
            lambda user: _Guard._UPDATER_COMMAND[:-1],
        )

    @patch("subprocess.run")
    def test_execute_detects_auto_update_code_change(self, mock_run):
        """execute() should detect when auto_update code itself changes."""
        mock_run.side_effect = _succeed

        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        # Mock hash calculation to simulate change
        with patch.object(executor, "_calculate_auto_update_hash") as mock_hash:
            mock_hash.side_effect = ["hash_before", "hash_after"]  # Different hashes

            with patch.object(executor, "_write_status_file") as mock_write_status:
                with patch.object(
                    executor, "_restart_auto_update_service"
                ) as mock_restart:
                    result = executor.execute()

                    # Should detect change and restart
                    mock_write_status.assert_called()
                    mock_restart.assert_called_once()
                    assert result is True

    @patch("subprocess.run")
    def test_execute_continues_when_auto_update_unchanged(self, mock_run):
        """execute() should continue normal deployment when auto_update unchanged."""
        mock_run.return_value = Mock(returncode=0, stdout="Success")

        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        # Mock hash calculation to simulate no change
        with patch.object(executor, "_calculate_auto_update_hash") as mock_hash:
            mock_hash.return_value = "same_hash"  # Same hash before and after

            with patch.object(executor, "_restart_auto_update_service") as mock_restart:
                with (
                    patch.object(executor, "_ensure_rust_toolchain", return_value=True),
                    patch.object(
                        executor,
                        "_ensure_auto_update_service_has_cli_path",
                        return_value=True,
                    ),
                    # Bug #1726: _ensure_cli_dependencies_synced was only
                    # incidentally safe here because the class-level
                    # @patch("subprocess.run") decorator on this test method
                    # happens to catch its internal _run_pip_install_cmd()
                    # call. It still performs a real shutil.which("cidx")
                    # lookup + real shebang file read as an unguarded side
                    # effect. Guard explicitly instead of relying on the
                    # unrelated blanket subprocess.run mock.
                    patch.object(
                        executor,
                        "_ensure_cli_dependencies_synced",
                        return_value=True,
                    ),
                ):
                    result = executor.execute()

                # Should NOT restart, should continue deployment
                mock_restart.assert_not_called()
                # Should complete full deployment (git pull, pip install, etc.)
                assert result is True

    @patch("subprocess.run")
    def test_execute_writes_pending_restart_status_before_restart(self, mock_run):
        """execute() should write pending_restart status before restarting."""
        mock_run.side_effect = _succeed

        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch.object(executor, "_calculate_auto_update_hash") as mock_hash:
            mock_hash.side_effect = ["hash1", "hash2"]

            with patch.object(executor, "_write_status_file") as mock_write:
                with patch.object(executor, "_restart_auto_update_service"):
                    executor.execute()

                    # Should write pending_restart status
                    mock_write.assert_called()
                    call_args = mock_write.call_args[0]
                    assert call_args[0] == "pending_restart"

    @patch("subprocess.run")
    def test_self_restart_creates_redeploy_marker(self, mock_run):
        """execute() should create PENDING_REDEPLOY_MARKER before self-restart."""
        mock_run.side_effect = _succeed

        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch.object(executor, "_calculate_auto_update_hash") as mock_hash:
            mock_hash.side_effect = ["hash1", "hash2"]  # Different hashes

            with patch(
                "code_indexer.server.auto_update.deployment_executor.PENDING_REDEPLOY_MARKER"
            ) as mock_marker:
                with patch.object(executor, "_write_status_file"):
                    with patch.object(executor, "_restart_auto_update_service"):
                        result = executor.execute()

                        # Should create marker before restart
                        mock_marker.touch.assert_called_once()
                        assert result is True

    @patch("subprocess.run")
    def test_self_restart_handles_marker_creation_failure(self, mock_run):
        """execute() should handle marker creation failure gracefully."""
        mock_run.side_effect = _succeed

        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))

        with patch.object(executor, "_calculate_auto_update_hash") as mock_hash:
            mock_hash.side_effect = ["hash1", "hash2"]

            with patch(
                "code_indexer.server.auto_update.deployment_executor.PENDING_REDEPLOY_MARKER"
            ) as mock_marker:
                mock_marker.touch.side_effect = Exception("Permission denied")

                with patch.object(executor, "_write_status_file"):
                    with patch.object(
                        executor, "_restart_auto_update_service"
                    ) as mock_restart:
                        result = executor.execute()

                        # Should still restart even if marker creation fails
                        mock_restart.assert_called_once()
                        assert result is True


class TestWriteStatusFileVersionFromDisk:
    """Test that _write_status_file reads version from disk, not cached import."""

    def _run_write_status(self, repo_path, tmp_path, status="success", details=""):
        """Helper: run _write_status_file with real disk reads and a captured status file."""
        import json as _json

        status_file = tmp_path / "auto-update-status.json"
        original_open = open

        def selective_open(path, mode="r", **kwargs):
            if mode == "w":
                return original_open(str(status_file), mode, **kwargs)
            return original_open(path, mode, **kwargs)

        executor = DeploymentExecutor(repo_path=repo_path)
        with patch(
            "code_indexer.server.auto_update.deployment_executor.AUTO_UPDATE_STATUS_FILE",
            status_file,
        ):
            with patch("pathlib.Path.mkdir"):
                with patch("builtins.open", side_effect=selective_open):
                    executor._write_status_file(status, details)

        return _json.loads(status_file.read_text())

    def test_write_status_file_reads_version_from_disk_not_cached_import(
        self, tmp_path
    ):
        """After git pull, on-disk version differs from cached import.
        _write_status_file must read from __init__.py on disk, not sys.modules."""
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        init_dir = repo_path / "src" / "code_indexer"
        init_dir.mkdir(parents=True)
        (init_dir / "__init__.py").write_text('__version__ = "99.88.77"\n')

        result = self._run_write_status(repo_path, tmp_path)

        assert result["version"] == "99.88.77", (
            f"Expected version '99.88.77' from disk, got '{result['version']}'"
        )

    def test_write_status_file_falls_back_to_import_when_init_py_missing(
        self, tmp_path
    ):
        """When __init__.py is absent from repo_path, fall back to cached import."""
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        # Do NOT create src/code_indexer/__init__.py

        result = self._run_write_status(repo_path, tmp_path)

        # Should not crash; version falls back to import value (not empty string)
        assert "version" in result
        assert result["version"] != ""

    def test_write_status_file_falls_back_when_version_line_absent(self, tmp_path):
        """When __init__.py exists but has no __version__ line, fall back to import."""
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        init_dir = repo_path / "src" / "code_indexer"
        init_dir.mkdir(parents=True)
        (init_dir / "__init__.py").write_text("# no version here\n")

        result = self._run_write_status(repo_path, tmp_path)

        assert "version" in result


class TestAutoUpdateServiceRestart:
    """Test _restart_auto_update_service method."""

    @patch("subprocess.run")
    def test_restart_auto_update_service_executes_systemctl(self, mock_run):
        """_restart_auto_update_service should execute systemctl restart command."""
        mock_run.return_value = Mock(returncode=0)

        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))
        result = executor._restart_auto_update_service()

        assert result is True
        mock_run.assert_called_once()
        args = mock_run.call_args[0][0]
        assert args == [
            "sudo",
            "systemctl",
            "--no-block",
            "restart",
            "cidx-auto-update",
        ]

    @patch("subprocess.run")
    def test_restart_auto_update_service_returns_false_on_failure(self, mock_run):
        """_restart_auto_update_service should return False when command fails."""
        mock_run.return_value = Mock(returncode=1, stderr="Service not found")

        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))
        result = executor._restart_auto_update_service()

        assert result is False

    @patch("subprocess.run")
    def test_restart_auto_update_service_handles_exception(self, mock_run):
        """_restart_auto_update_service should handle exceptions gracefully."""
        mock_run.side_effect = Exception("Unexpected error")

        executor = DeploymentExecutor(repo_path=Path("/tmp/test-repo"))
        result = executor._restart_auto_update_service()

        assert result is False
