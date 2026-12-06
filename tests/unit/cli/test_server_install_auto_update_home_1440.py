"""Unit tests for Bug #1440: `cidx server install-auto-update` must also
substitute {HOME} so the rendered unit's PATH= line points at the correct
user's ~/.local/bin.

The auto-update systemd unit template now parameterizes {HOME} (in addition
to the pre-existing {USER}, {REPO_PATH}, {BRANCH}) for its new
Environment="PATH={HOME}/.local/bin:..." line. The CLI command previously
substituted only {USER}/{REPO_PATH}/{BRANCH}, which would silently leave a
literal "{HOME}" in the deployed unit's PATH -- breaking the very PATH fix
this bug introduces.

Mirrors the established test_server_install_auto_update_branch.py pattern
exactly: mocks subprocess.run/check_output so no real sudo/systemctl call is
made, and captures the actual temp-file content written by the command
before it is copied+deleted.
"""

from click.testing import CliRunner

from code_indexer.cli import cli
from code_indexer.server.auto_update import python_runtime


class TestServerInstallAutoUpdateHome:
    """Test suite for the {HOME} substitution on `cidx server install-auto-update`."""

    def test_home_placeholder_substituted_with_actual_home_dir(
        self, auto_update_systemd
    ):
        """Rendered unit must contain the real home dir's .local/bin in
        PATH, with no unrendered {HOME} literal left behind."""
        result = CliRunner().invoke(cli, ["server", "install-auto-update"])
        expected_home = python_runtime.service_account(auto_update_systemd.user).pw_dir

        assert result.exit_code == 0, (
            f"exit_code={result.exit_code}, output={result.output}, "
            f"exception={result.exception}"
        )
        assert auto_update_systemd.content, (
            "sudo cp of the rendered .service was never observed"
        )
        assert f"{expected_home}/.local/bin" in auto_update_systemd.content, (
            f"Expected PATH to include {expected_home}/.local/bin; "
            f"got:\n{auto_update_systemd.content}"
        )
        assert "{HOME}" not in auto_update_systemd.content

    def test_uses_the_server_identity_even_when_the_operator_differs(
        self, auto_update_systemd, monkeypatch
    ):
        nobody = python_runtime.service_account("nobody")
        auto_update_systemd.user = str(nobody.pw_uid)
        monkeypatch.setenv("USER", "root")

        result = CliRunner().invoke(cli, ["server", "install-auto-update"])

        assert result.exit_code == 0, result.output
        assert f"User={nobody.pw_name}\n" in auto_update_systemd.content
        assert f"{nobody.pw_dir}/.local/bin" in auto_update_systemd.content
        assert auto_update_systemd.probes == [
            [
                *python_runtime.service_user_prefix(nobody.pw_name),
                auto_update_systemd.interpreter,
                "-I",
                "-c",
                python_runtime.VERSION_PROBE,
            ]
        ]

    def test_refuses_to_install_when_the_service_user_cannot_run_python(
        self, auto_update_systemd
    ):
        auto_update_systemd.allow_probe = False

        result = CliRunner().invoke(cli, ["server", "install-auto-update"])

        assert result.exit_code == 1
        assert f"as cidx-server user {auto_update_systemd.user}" in " ".join(
            result.output.split()
        )
        assert "Permission denied" in result.output
        assert auto_update_systemd.content == ""
