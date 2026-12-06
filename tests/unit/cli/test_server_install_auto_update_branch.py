"""
Unit tests for `cidx server install-auto-update --branch`.

The auto-update systemd unit template parameterizes {USER}, {REPO_PATH}, and
{BRANCH} (CIDX_AUTO_UPDATE_BRANCH). The CLI command previously substituted
only {USER}/{REPO_PATH}, silently leaving {BRANCH} unrendered (a literal
"{BRANCH}" in the deployed unit) and giving the operator no way to choose
which branch the auto-updater tracks. `run_once.py` defaults
CIDX_AUTO_UPDATE_BRANCH to "master" when the env var is absent/empty, so an
unrendered "{BRANCH}" env value is also non-empty and would NOT fall back to
"master" -- it would be treated as a literal (bogus) branch name.

These tests mock subprocess.run/check_output so no real sudo/systemctl call
is made; they capture the actual temp-file content written by the command
before it is copied+deleted.
"""

import sys

from click.testing import CliRunner

from code_indexer.cli import cli


class TestServerInstallAutoUpdateBranch:
    """Test suite for the --branch option on `cidx server install-auto-update`."""

    def test_branch_option_substitutes_cidx_auto_update_branch(
        self, tmp_path, auto_update_systemd
    ):
        """--branch staging renders CIDX_AUTO_UPDATE_BRANCH=staging, no placeholder leak."""
        bin_dir = tmp_path / "server runtime"
        bin_dir.mkdir()
        interpreter = bin_dir / "python"
        interpreter.symlink_to(sys.executable)
        auto_update_systemd.interpreter = str(interpreter)
        runner = CliRunner()

        result = runner.invoke(
            cli, ["server", "install-auto-update", "--branch", "staging"]
        )

        assert result.exit_code == 0, (
            f"exit_code={result.exit_code}, output={result.output}, "
            f"exception={result.exception}"
        )
        assert auto_update_systemd.content, (
            "sudo cp of the rendered .service was never observed"
        )
        assert "CIDX_AUTO_UPDATE_BRANCH=staging" in auto_update_systemd.content
        assert "{BRANCH}" not in auto_update_systemd.content
        assert (
            f'ExecStart="{interpreter}" -m code_indexer.server.auto_update.run_once'
            in auto_update_systemd.content
        )

    def test_default_branch_is_master_when_not_specified(self, auto_update_systemd):
        """Omitting --branch preserves existing default behavior: master."""
        runner = CliRunner()

        result = runner.invoke(cli, ["server", "install-auto-update"])

        assert result.exit_code == 0, (
            f"exit_code={result.exit_code}, output={result.output}, "
            f"exception={result.exception}"
        )
        assert auto_update_systemd.content
        assert "CIDX_AUTO_UPDATE_BRANCH=master" in auto_update_systemd.content
        assert "{BRANCH}" not in auto_update_systemd.content
