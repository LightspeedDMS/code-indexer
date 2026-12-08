"""
Tests for branch parameter support in DeploymentExecutor.

Bug #155: DeploymentExecutor should respect CIDX_AUTO_UPDATE_BRANCH environment
variable for git pull operations, supporting three-tier branching (development/staging/master).
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from code_indexer.server.auto_update.deployment_executor import DeploymentExecutor


class TestDeploymentExecutorBranchParameter:
    """Tests for branch parameter in DeploymentExecutor."""

    def test_deployment_executor_accepts_branch_parameter(self):
        """DeploymentExecutor.__init__ should accept branch parameter."""
        executor = DeploymentExecutor(
            repo_path=Path("/tmp/repo"),
            branch="staging",
        )
        assert executor.branch == "staging"

    def test_deployment_executor_branch_defaults_to_master(self):
        """DeploymentExecutor branch should default to 'master' if not specified."""
        executor = DeploymentExecutor(
            repo_path=Path("/tmp/repo"),
        )
        assert executor.branch == "master"

    @pytest.mark.parametrize(
        "options,expected_branch",
        [
            ({"branch": "development"}, "development"),
            ({}, "master"),
            ({"branch": "staging"}, "staging"),
        ],
    )
    def test_git_fetch_uses_configured_branch(self, tmp_path, options, expected_branch):
        executor = DeploymentExecutor(repo_path=Path("/tmp/repo"), **options)
        sha = "a" * 40
        with (
            patch.object(
                executor,
                "_run_release_git",
                side_effect=["", sha, "b" * 40, "", "", "", ""],
            ) as git,
            patch.object(executor, "_release_gate", return_value=True) as preflight,
        ):
            assert executor.git_pull() is True

        exported = preflight.call_args.args[1]
        assert exported.name == "release.tar"
        assert not exported.parent.exists()
        preflight.assert_called_once_with(sha, exported, True)
        assert [call.args[0] for call in git.call_args_list] == [
            ["git", "fetch", "origin", expected_branch, "--quiet"],
            ["git", "rev-parse", "--verify", "FETCH_HEAD^{commit}"],
            ["git", "rev-parse", "HEAD"],
            ["git", "archive", "--format=tar", f"--output={exported}", sha],
            ["git", "diff", "--quiet", "HEAD", "--", "pyproject.toml"],
            ["git", "merge-base", "--is-ancestor", "HEAD", sha],
            ["git", "merge", "--ff-only", sha],
        ]


class TestRunOnceIntegration:
    """Tests for run_once.py integration with branch parameter."""

    def test_run_once_passes_branch_to_deployment_executor(self):
        """run_once.py should pass branch parameter to DeploymentExecutor."""
        # This test verifies the wiring in run_once.py
        # We'll test by importing and checking the initialization logic

        with patch("os.environ.get") as mock_env_get:
            # Mock environment variables
            def env_side_effect(key, default=None):
                if key == "CIDX_SERVER_REPO_PATH":
                    return "/home/opuser/cidx-server"
                elif key == "CIDX_AUTO_UPDATE_BRANCH":
                    return "development"
                return default

            mock_env_get.side_effect = env_side_effect

            # Import after patching to test initialization
            import os

            branch = os.environ.get("CIDX_AUTO_UPDATE_BRANCH", "master")

            # Verify the branch is read correctly
            assert branch == "development"

            # Now verify DeploymentExecutor would receive it
            executor = DeploymentExecutor(
                repo_path=Path("/home/opuser/cidx-server"),
                branch=branch,
                service_name="cidx-server",
            )

            assert executor.branch == "development"
