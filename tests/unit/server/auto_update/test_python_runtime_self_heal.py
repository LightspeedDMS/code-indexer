"""Auto-updater interpreter self-heal and release preflight (bridge release).

Real unit files, real git repositories and real (fake-version) interpreter
executables; only the sudo/systemd seam and the root-only provisioning are
replaced."""

from __future__ import annotations

import ast
import json
import os
import stat
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Union

import pytest

from code_indexer.server.auto_update import python_runtime, run_once
from code_indexer.server.auto_update.deployment_executor import DeploymentExecutor

UNIT = """[Service]
Type=simple
WorkingDirectory=/srv/code-indexer
Environment="PATH=/usr/local/bin:/usr/bin"
ExecStart={python} -m uvicorn code_indexer.server.app:app --host 0.0.0.0 --port 8000
Restart=always
"""
FAKE_VALUE = "example-value-that-must-not-appear"
NO_FORK_HNSWLIB = 'case "$*" in *hnswlib*) exit 1;; esac'


def _unit_with(files: List[str], python: Path) -> str:
    lines = "".join(f"EnvironmentFile={name}\n" for name in files)
    return UNIT.format(python=python).replace("[Service]\n", f"[Service]\n{lines}")


def _provisions(result: Path, calls: List[Path]):
    def provision(repo, venv_dir, pkg_mgr, *, runtime_run, reuse_live):
        calls.append(venv_dir)
        return str(result)

    return provision


def _refuses(repo, venv_dir, pkg_mgr, *, runtime_run, reuse_live):
    raise python_runtime.RuntimeProvisionError("pip install failed")


def _executor(repo: Path, systemd_units, branch: str = "master") -> DeploymentExecutor:
    executor = DeploymentExecutor(repo_path=repo, branch=branch)
    systemd_units.attach(executor)
    if not systemd_units.updater_unit.exists():
        systemd_units.updater_unit.write_text(systemd_units.server_unit.read_text())
    return executor


def test_supported_interpreter_is_left_alone(
    tmp_path, systemd_units, make_interpreter, monkeypatch
):
    original = UNIT.format(python=make_interpreter("3.12.7"))
    systemd_units.server_unit.write_text(original)
    calls: List[Path] = []
    monkeypatch.setattr(
        python_runtime, "provision_runtime", _provisions(Path("/x"), calls)
    )

    assert _executor(tmp_path, systemd_units)._ensure_python_runtime() is True
    assert calls == []
    assert systemd_units.reloads == 0
    assert systemd_units.server_unit.read_text() == original


def test_server_on_3_9_moves_to_the_verified_venv_once(
    tmp_path, systemd_units, make_interpreter, monkeypatch
):
    systemd_units.server_unit.write_text(UNIT.format(python=make_interpreter("3.9.25")))
    new = make_interpreter("3.11.9", name="venv")
    calls: List[Path] = []
    monkeypatch.setattr(python_runtime, "provision_runtime", _provisions(new, calls))
    executor = _executor(tmp_path, systemd_units)

    assert executor._ensure_python_runtime() is True
    content = systemd_units.server_unit.read_text()
    assert python_runtime.exec_start_interpreter(content) == str(new)
    assert f'Environment="PATH={new.parent}:/usr/local/bin:/usr/bin"' in content
    assert systemd_units.reloads == 1
    assert calls == [
        Path(
            python_runtime.service_account(
                systemd_units.unit("cidx-server").user
            ).pw_dir
        )
        / python_runtime.VENV_RELATIVE_DIR
    ]

    assert executor._ensure_python_runtime() is True
    assert systemd_units.reloads == 1
    assert len(calls) == 1


@pytest.mark.parametrize("failure", ["provision", "hnswlib", "write", "reload"])
def test_any_failure_keeps_the_old_unit_and_logs_error(
    tmp_path, systemd_units, make_interpreter, monkeypatch, caplog, failure
):
    original = UNIT.format(python=make_interpreter("3.9.25"))
    systemd_units.server_unit.write_text(original)
    before = NO_FORK_HNSWLIB if failure == "hnswlib" else ""
    new = make_interpreter("3.11.9", name="venv", before=before)
    provision = _refuses if failure == "provision" else _provisions(new, [])
    monkeypatch.setattr(python_runtime, "provision_runtime", provision)
    systemd_units.fail_write = failure == "write"
    systemd_units.fail_reload = failure == "reload"

    with caplog.at_level("ERROR"):
        assert _executor(tmp_path, systemd_units)._ensure_python_runtime() is False

    assert systemd_units.server_unit.read_text() == original
    assert any(
        r.levelname == "ERROR" and "DEPLOY-GENERAL-231" in r.getMessage()
        for r in caplog.records
    )


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


def _commit_release(seed: Path, spec: str) -> None:
    (seed / "pyproject.toml").write_text(
        f'[project]\nname = "code-indexer"\nrequires-python = "{spec}"\n'
    )
    _git(seed, "add", "pyproject.toml")
    _git(seed, "commit", "-m", f"release {spec}")


@pytest.fixture
def deploy_repo(tmp_path):
    """(deploy clone at release A >=3.9, seed clone that can publish to origin)."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", str(origin), str(seed))
    _git(seed, "checkout", "-b", "master")
    _commit_release(seed, ">=3.9,<3.13")
    _git(seed, "push", "origin", "master")
    repo = tmp_path / "repo"
    _git(tmp_path, "clone", "-b", "master", str(origin), str(repo))
    return repo, seed


def _publish(seed: Path, spec: str) -> None:
    _commit_release(seed, spec)
    _git(seed, "push", "origin", "master")


def test_release_wheel_checks_share_a_path_only_within_the_same_account(
    deploy_repo, systemd_units, make_interpreter, monkeypatch, tmp_path
):
    _, seed = deploy_repo
    _publish(seed, ">=3.10,<3.13")
    checked = tmp_path / "checked"
    python = make_interpreter(
        "3.11.9",
        before=f'printf "%s\\n" "$PWD" >> "{checked}"',
    )
    archive = tmp_path / "release.tar"
    _git(seed, "archive", f"--output={archive}", "HEAD")
    calls: List[str] = []

    def as_user(user, run):
        def check(cmd, timeout):
            assert stat.S_IMODE(archive.stat().st_mode) == 0o600
            calls.append(user)
            return run(cmd, timeout)

        return check

    archive.chmod(0o600)
    monkeypatch.setattr(python_runtime, "run_as_user", as_user)
    server = python_runtime.EffectiveUnit(
        str(python), str(python), None, "svc", systemd_units.server_unit, ()
    )
    updater = python_runtime.EffectiveUnit(
        str(python), str(python), None, "operator", systemd_units.updater_unit, ()
    )
    python_runtime.check_release_archive(archive, (server, updater, server))

    assert calls == ["svc", "operator"]
    workspaces = [Path(line) for line in checked.read_text().splitlines()]
    assert len(set(workspaces)) == len(workspaces) == 2
    assert not any(path.exists() for path in workspaces)


def test_preflight_passes_when_the_server_supports_the_release(
    deploy_repo, systemd_units, make_interpreter, monkeypatch
):
    repo, seed = deploy_repo
    _publish(seed, ">=3.10,<3.13")
    systemd_units.server_unit.write_text(UNIT.format(python=make_interpreter("3.11.9")))
    calls: List[Path] = []
    monkeypatch.setattr(
        python_runtime, "provision_runtime", _provisions(Path("/x"), calls)
    )

    executor = _executor(repo, systemd_units)
    monkeypatch.setattr(executor, "_running_updater_version", lambda: (3, 11, 9))
    assert executor.git_pull() is True
    assert calls == []


def test_preflight_refuses_naming_both_versions_when_heal_fails(
    deploy_repo, systemd_units, make_interpreter, monkeypatch, caplog
):
    repo, seed = deploy_repo
    _publish(seed, ">=3.10,<3.13")
    systemd_units.server_unit.write_text(UNIT.format(python=make_interpreter("3.9.25")))
    monkeypatch.setattr(python_runtime, "provision_runtime", _refuses)

    executor = _executor(repo, systemd_units)
    monkeypatch.setattr(executor, "_running_updater_version", lambda: (3, 9, 25))
    with caplog.at_level("ERROR"):
        assert executor.git_pull() is False

    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any(
        "DEPLOY-GENERAL-232" in m and ">=3.10,<3.13" in m and "3.9.25" in m
        for m in errors
    ), errors


def test_preflight_defers_until_the_running_updater_reaches_the_new_runtime(
    deploy_repo, systemd_units, make_interpreter, monkeypatch
):
    repo, seed = deploy_repo
    old = _git(repo, "rev-parse", "HEAD")
    _publish(seed, ">=3.10,<3.13")
    systemd_units.server_unit.write_text(UNIT.format(python=make_interpreter("3.11.9")))
    systemd_units.updater_unit.write_text(
        UNIT.format(python=make_interpreter("3.9.25"))
    )
    new = make_interpreter("3.11.9", name="venv")
    monkeypatch.setattr(python_runtime, "provision_runtime", _provisions(new, []))
    executor = _executor(repo, systemd_units)
    monkeypatch.setattr(executor, "_running_updater_version", lambda: (3, 9, 25))

    assert executor.git_pull() is False
    assert executor.prepare_python_runtime() is True
    assert python_runtime.exec_start_interpreter(
        systemd_units.updater_unit.read_text()
    ) == str(new)
    assert executor.git_pull() is False
    assert _git(repo, "rev-parse", "HEAD") == old

    monkeypatch.setattr(executor, "_running_updater_version", lambda: (3, 11, 9))
    assert executor.git_pull() is True
    assert _git(repo, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")
    assert executor._release_updater_python == str(new)


def test_execute_never_pulls_a_release_the_server_cannot_run(
    deploy_repo, systemd_units, make_interpreter, monkeypatch
):
    repo, seed = deploy_repo
    head_before = _git(repo, "rev-parse", "HEAD")
    _publish(seed, ">=3.10,<3.13")
    systemd_units.server_unit.write_text(UNIT.format(python=make_interpreter("3.9.25")))
    monkeypatch.setattr(python_runtime, "provision_runtime", _refuses)

    executor = _executor(repo, systemd_units)
    monkeypatch.setattr(executor, "_running_updater_version", lambda: (3, 9, 25))
    assert executor.execute() is False

    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert ">=3.9,<3.13" in (repo / "pyproject.toml").read_text()


def test_git_pull_publishes_the_checked_commit_when_origin_moves(
    deploy_repo, systemd_units, make_interpreter, monkeypatch, caplog
):
    repo, seed = deploy_repo
    _publish(seed, ">=3.9,<3.12")
    checked = _git(seed, "rev-parse", "HEAD")
    _commit_release(seed, ">=3.10,<3.13")
    racing = make_interpreter(
        "3.9.25",
        before=f"git -c core.hooksPath=/dev/null -C {seed} push -q origin master >/dev/null 2>&1",
    )
    systemd_units.server_unit.write_text(UNIT.format(python=racing))
    executor = _executor(repo, systemd_units)

    monkeypatch.setattr(executor, "_running_updater_version", lambda: (3, 9, 25))
    assert executor.git_pull() is True
    assert _git(repo, "rev-parse", "HEAD") == checked
    assert checked != _git(seed, "rev-parse", "HEAD")
    assert ">=3.9,<3.12" in (repo / "pyproject.toml").read_text()
    assert executor.git_pull() is False
    assert _git(repo, "rev-parse", "HEAD") == checked
    assert any("DEPLOY-GENERAL-232" in r.getMessage() for r in caplog.records)


def test_execstart_drop_in_refuses_heal(
    tmp_path, monkeypatch, systemd_units, make_interpreter, caplog
):
    systemd_units.server_unit.write_text(UNIT.format(python=make_interpreter("3.9.25")))
    drop_in = systemd_units.directory / "cidx-server.service.d" / "override.conf"
    drop_in.parent.mkdir()
    drop_in.write_text(systemd_units.server_unit.read_text())
    calls: List[Path] = []
    monkeypatch.setattr(
        python_runtime, "provision_runtime", _provisions(Path("/x"), calls)
    )
    assert _executor(tmp_path, systemd_units).prepare_python_runtime() is False
    assert calls == []
    assert "review ExecStart override" in caplog.text


def test_timer_tick_polls_during_heal_failure_and_backoff(
    deploy_repo, tmp_path, systemd_units, make_interpreter, monkeypatch, caplog
):
    repo, seed = deploy_repo
    revision = _git(repo, "rev-parse", "HEAD")
    assert revision == _git(seed, "rev-parse", "HEAD")
    systemd_units.server_unit.write_text(UNIT.format(python=make_interpreter("3.9.25")))
    executor = _executor(repo, systemd_units)
    new = make_interpreter("3.11.9")
    attempts: List[float] = []
    statuses: List[str] = []
    polls: List[float] = []
    now = 10000.0

    def flaky_provision(*args, **kwargs):
        attempts.append(now)
        if len(attempts) == 1:
            raise python_runtime.RuntimeProvisionError("temporary package failure")
        return str(new)

    monkeypatch.setattr(
        "code_indexer.server.auto_update.deployment_executor.time.time", lambda: now
    )
    monkeypatch.setattr(run_once, "DeploymentExecutor", lambda **kwargs: executor)
    monkeypatch.setattr(run_once, "get_default_lock_path", lambda: tmp_path / "lock")
    monkeypatch.setattr(
        run_once, "_resolve_server_url", lambda executor: "http://localhost:8000"
    )
    monkeypatch.setattr(executor, "_should_retry_on_startup", lambda: False)
    monkeypatch.setattr(
        executor, "_write_status_file", lambda status, text: statuses.append(status)
    )
    monkeypatch.setattr(
        run_once.AutoUpdateService, "poll_once", lambda service: polls.append(now)
    )
    monkeypatch.setattr(python_runtime, "provision_runtime", flaky_provision)

    state = tmp_path / "python-runtime-status.json"
    for now in (10000.0, 13599.0, 13600.0):
        with pytest.raises(SystemExit) as tick:
            run_once.main()
        assert tick.value.code == 0
        expected: Dict[str, Union[str, float]] = (
            {"status": "ok"}
            if now == 13600
            else {"status": "failed", "failed_at": 10000.0}
        )
        assert json.loads(state.read_text()) == expected
        assert systemd_units.reloads == int(now == 13600)

    assert attempts == [10000, 13600]
    assert polls == [10000, 13599, 13600]
    assert statuses == []
    assert "temporary package failure" in caplog.text
    assert systemd_units.unit("cidx-server").executable == str(new)
    assert systemd_units.unit("cidx-auto-update").executable == str(new)
    assert _git(repo, "rev-parse", "HEAD") == revision


HELPER = Path("src/code_indexer/server/auto_update/python_runtime.py")
_INSTALLER_DRIVER = """
info() { :; }
die() { echo "$*" >&2; exit 1; }
clone_or_update_repo
"""


def _run_installer_update(
    repo: Path, tmp_path: Path, live_python: Path
) -> "subprocess.CompletedProcess[str]":
    runtime = Path(python_runtime.__file__)
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        'case "$*" in *--value*) echo loaded; exit 0;; esac\n'
        "cat <<'UNIT'\n"
        "LoadState=loaded\nFragmentPath=/etc/systemd/system/cidx-server.service\n"
        f"User={python_runtime.service_account(str(os.getuid())).pw_name}\n"
        f"ExecStart={{ path={live_python} ; argv[]={live_python} -m uvicorn ; ignore_errors=no ; pid=0 }}\n"
        "UNIT\n"
        f'echo "MainPID=$(cat {tmp_path / "main.pid"} 2>/dev/null || echo 0)"\n'
    )
    sudo = tmp_path / "sudo"
    sudo.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {tmp_path / "sudo.log"}\n')
    git = tmp_path / "git"
    # ^ why: the fixture repository has no hnswlib submodule to initialise
    git.write_text(
        '#!/bin/sh\n[ "$1" = submodule ] && exit 0\n'
        f'exec {shutil.which("git")} -c core.hooksPath=/dev/null "$@"\n'
    )
    for shim in (systemctl, sudo, git):
        shim.chmod(0o755)
    script = (runtime.parents[4] / "scripts/install-cidx-server.sh").read_text()
    start = script.index("RUNTIME_HELPER_PATH=")
    end = script.index("\n}\n", script.index("clone_or_update_repo() {")) + 2
    return subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script[start:end] + _INSTALLER_DRIVER],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "INSTALL_DIR": str(repo),
            "BRANCH": "master",
            "DRY_RUN": "false",
        },
    )


def _publish_after_outgoing_helper(repo: Path, seed: Path) -> str:
    """Check out a bridge commit carrying the helper, then publish a 3.10-floor
    release without it; returns the outgoing (current) commit."""
    source = Path(python_runtime.__file__).read_text()
    ast.parse(source, feature_version=(3, 9))
    (seed / HELPER).parent.mkdir(parents=True)
    (seed / HELPER).write_text(source)
    _git(seed, "add", str(HELPER))
    _publish(seed, ">=3.9,<3.13")
    _git(repo, "pull", "-q", "--ff-only")
    outgoing = _git(repo, "rev-parse", "HEAD")
    _git(seed, "rm", "-q", str(HELPER))
    _publish(seed, ">=3.10,<3.13")
    return outgoing


# ^ why: outlives the test; every test kills its fake servers in finally
FAKE_SERVER_LIFETIME_SECONDS = 120


def _supported_real_interpreter() -> "tuple[str, tuple[int, ...]]":
    """A real interpreter whose actual major.minor is 3.10-3.12 and differs
    from the test interpreter's, with that major.minor."""
    for name in ("python3.12", "python3.11", "python3.10"):
        found = shutil.which(name)
        if found is None:
            continue
        version = python_runtime.probe_interpreter_version(
            found, python_runtime.run_command
        )[:2]
        if (3, 10) <= version <= (3, 12) and version != sys.version_info[:2]:
            return found, version
    raise AssertionError("needs a real Python 3.10-3.12 other than the test's own")


def _sleeper(python: str) -> "subprocess.Popen[bytes]":
    code = f"import time; time.sleep({FAKE_SERVER_LIFETIME_SECONDS})"
    return subprocess.Popen([python, "-c", code])


@pytest.mark.parametrize("live", ["3.9.25", "3.11.9"])
def test_existing_installer_checks_with_the_outgoing_helper(
    deploy_repo, tmp_path, make_interpreter, live
):
    repo, seed = deploy_repo
    outgoing = _publish_after_outgoing_helper(repo, seed)

    result = _run_installer_update(repo, tmp_path, make_interpreter(live))

    refused = "requires a different Python: 3.9.25 not in '>=3.10,<3.13'"
    if live == "3.9.25":
        assert result.returncode != 0
        assert refused in result.stderr
        assert _git(repo, "rev-parse", "HEAD") == outgoing
    else:
        assert result.returncode == 0, result.stderr
        assert _git(repo, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")


def test_existing_installer_restarts_a_stale_server_before_publishing(
    deploy_repo, tmp_path, make_interpreter
):
    repo, seed = deploy_repo
    outgoing = _publish_after_outgoing_helper(repo, seed)
    supported, (major, minor) = _supported_real_interpreter()
    unit_python = make_interpreter(f"{major}.{minor}.0")
    old_server = _sleeper(sys.executable)
    new_server = None
    try:
        # ^ why: the unit already names the supported minor, the live PID still runs another
        (tmp_path / "main.pid").write_text(str(old_server.pid))
        refused = _run_installer_update(repo, tmp_path, unit_python)

        assert refused.returncode != 0
        assert "re-run the installer" in refused.stderr
        assert (tmp_path / "sudo.log").read_text() == "systemctl restart cidx-server\n"
        assert _git(repo, "rev-parse", "HEAD") == outgoing

        old_server.kill()
        new_server = _sleeper(supported)
        (tmp_path / "main.pid").write_text(str(new_server.pid))
        (tmp_path / "sudo.log").write_text("")
        admitted = _run_installer_update(repo, tmp_path, unit_python)

        assert admitted.returncode == 0, admitted.stderr
        assert (tmp_path / "sudo.log").read_text() == ""
        assert _git(repo, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")
    finally:
        for process in (old_server, new_server):
            if process is not None:
                process.kill()
                process.wait()


def test_installer_refuses_a_checkout_without_the_helper(
    deploy_repo, tmp_path, make_interpreter
):
    repo, seed = deploy_repo
    original = _git(repo, "rev-parse", "HEAD")
    _publish(seed, ">=3.10,<3.13")

    result = _run_installer_update(repo, tmp_path, make_interpreter("3.11.9"))

    assert result.returncode != 0
    assert "predates the Python bridge" in result.stderr
    assert _git(repo, "rev-parse", "HEAD") == original


def test_tick_restores_unfinished_unit_transaction_before_retrying(
    tmp_path, monkeypatch, systemd_units, make_interpreter
):
    old = UNIT.format(python=make_interpreter("3.9.25"))
    new = make_interpreter("3.11.9")
    systemd_units.server_unit.write_text(old)
    executor = _executor(tmp_path, systemd_units)
    executor._unit_file_operation(
        "publish",
        {
            str(systemd_units.server_unit): python_runtime.rewrite_server_unit(
                old, str(new)
            )
        },
    )
    backup = python_runtime.unit_backup_path(systemd_units.server_unit)
    assert backup.read_text() == old
    assert systemd_units.server_unit.read_text() != old

    monkeypatch.setattr(python_runtime, "provision_runtime", _refuses)
    monkeypatch.setattr(executor, "_write_status_file", lambda *args: None)
    assert executor.prepare_python_runtime() is False
    assert systemd_units.server_unit.read_text() == old
    assert systemd_units.reloads == 1
    assert not backup.exists()


def test_supported_server_moves_bare_cli_to_its_runtime(
    tmp_path, systemd_units, make_interpreter, monkeypatch
):
    server = make_interpreter("3.11.9", "server")
    legacy = make_interpreter("3.9.25", "legacy")
    for interpreter in (server, legacy):
        entrypoint = interpreter.with_name("cidx")
        entrypoint.write_text(f"#!{interpreter}\n")
        entrypoint.chmod(0o755)
    systemd_units.server_unit.write_text(
        UNIT.format(python=server).replace(
            "/usr/local/bin:/usr/bin", f"{legacy.parent}:{server.parent}:/usr/bin"
        )
    )
    monkeypatch.setattr(python_runtime, "provision_runtime", _refuses)
    executor = _executor(tmp_path, systemd_units)

    def run_cli() -> str:
        path = systemd_units.unit("cidx-server").path
        return subprocess.check_output(
            ["cidx", "--version"], text=True, env={**os.environ, "PATH": path or ""}
        ).strip()

    assert run_cli() == "3.9.25"
    assert executor.prepare_python_runtime() is True
    assert run_cli() == "3.11.9"
    assert systemd_units.reloads == 1
    assert executor.prepare_python_runtime() is True
    assert systemd_units.reloads == 1


def test_cleanup_failure_leaves_verified_units_active_on_next_tick(
    tmp_path, systemd_units, make_interpreter, monkeypatch, caplog
):
    old = make_interpreter("3.9.25")
    healed = make_interpreter("3.11.9")
    systemd_units.server_unit.write_text(UNIT.format(python=old))
    executor = _executor(tmp_path, systemd_units)
    calls: List[Path] = []
    monkeypatch.setattr(python_runtime, "provision_runtime", _provisions(healed, calls))
    operate = executor._unit_file_operation

    def fail_cleanup_once(action, files):
        if action == "accept" and not systemd_units.fail_write:
            systemd_units.fail_write = True
            raise python_runtime.RuntimeProvisionError("injected cleanup failure")
        operate(action, files)

    monkeypatch.setattr(executor, "_unit_file_operation", fail_cleanup_once)
    assert executor.prepare_python_runtime() is True
    assert "injected cleanup failure" in caplog.text
    assert executor.prepare_python_runtime() is True

    assert len(calls) == 1
    assert systemd_units.reloads == 1
    for unit in (systemd_units.server_unit, systemd_units.updater_unit):
        assert python_runtime.exec_start_interpreter(unit.read_text()) == str(healed)
        assert not python_runtime.unit_backup_path(unit).exists()


@pytest.mark.parametrize(
    "method",
    [
        "_ensure_systemd_claude_path",
        "_ensure_systemd_rust_path",
        "_ensure_systemd_node_path",
    ],
)
def test_tool_path_heals_report_unsupported_assignments(
    method, tmp_path, systemd_units, make_interpreter, caplog
):
    original = UNIT.format(python=make_interpreter("3.11.9")).replace(
        'Environment="PATH=/usr/local/bin:/usr/bin"',
        'Environment="PATH=/usr/local/bin:/usr/bin" "SECOND=value"',
    )
    systemd_units.server_unit.write_text(original)
    executor = _executor(tmp_path, systemd_units)

    assert getattr(executor, method)() is False
    assert "unsupported PATH assignment" in caplog.text
    assert systemd_units.server_unit.read_text() == original


def test_preflight_restarts_running_server_on_current_source_before_publication(
    deploy_repo, systemd_units, make_interpreter, monkeypatch
):
    repo, seed = deploy_repo
    old = _git(repo, "rev-parse", "HEAD")
    _publish(seed, ">=3.10,<3.13")
    version = (3, 11, 10) if sys.version_info[:3] == (3, 11, 9) else (3, 11, 9)
    systemd_units.server_unit.write_text(
        UNIT.format(python=make_interpreter(python_runtime.format_version(version)))
    )
    systemd_units.main_pid = os.getpid()
    executor = _executor(repo, systemd_units)
    monkeypatch.setattr(executor, "_running_updater_version", lambda: version)
    restarted: List[str] = []

    def restart() -> bool:
        restarted.append(_git(repo, "rev-parse", "HEAD"))
        return True

    monkeypatch.setattr(executor, "restart_server", restart)
    assert executor.git_pull() is False
    assert restarted == [old]
    assert _git(repo, "rev-parse", "HEAD") == old

    monkeypatch.setattr(executor, "_running_server_version", lambda unit: version)
    assert executor.git_pull() is True
    assert _git(repo, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")


def test_worker_refuses_an_unmanaged_unit_without_writing_any_targets(
    systemd_units, make_interpreter
):
    original = UNIT.format(python=make_interpreter("3.9.25"))
    managed = systemd_units.server_unit
    unmanaged = systemd_units.directory / "another.service"
    for path in (managed, unmanaged):
        path.write_text(original)
    updated = UNIT.format(python=make_interpreter("3.11.9"))
    executor = DeploymentExecutor(systemd_units.directory)
    systemd_units.attach(executor)

    with pytest.raises(
        python_runtime.RuntimeProvisionError, match="outside the managed set"
    ):
        executor._unit_file_operation(
            "publish", {str(managed): updated, str(unmanaged): updated}
        )

    assert set(systemd_units.directory.iterdir()) == {managed, unmanaged}
    assert managed.read_text() == original
    assert unmanaged.read_text() == original


def test_running_server_probe_uses_the_service_account_and_minor_version(
    deploy_repo, systemd_units, make_interpreter, monkeypatch
):
    repo, seed = deploy_repo
    _publish(seed, ">=3.9,<3.12")
    major, minor, micro = sys.version_info[:3]
    unit_version = f"{major}.{minor}.{micro + 1}"
    systemd_units.server_unit.write_text(
        UNIT.format(python=make_interpreter(unit_version))
    )
    systemd_units.main_pid = os.getpid()
    executor = _executor(repo, systemd_units)
    monkeypatch.setattr(executor, "_running_updater_version", lambda: (major, minor, 0))
    restarts: List[str] = []

    def restart() -> bool:
        restarts.append("x")
        return True

    monkeypatch.setattr(executor, "restart_server", restart)
    probes: List[tuple] = []
    as_user = python_runtime.run_as_user

    def recording(user, run=python_runtime.run_command):
        inner = as_user(user, run)

        def probe(cmd, timeout):
            probes.append((user, cmd[0]))
            return inner(cmd, timeout)

        return probe

    monkeypatch.setattr(python_runtime, "run_as_user", recording)
    assert executor.git_pull() is True

    user = systemd_units.unit("cidx-server").user
    assert (user, f"/proc/{os.getpid()}/exe") in probes
    assert restarts == []
    assert _git(repo, "rev-parse", "HEAD") == _git(seed, "rev-parse", "HEAD")


def test_cli_path_update_honours_heal_backoff(
    tmp_path, systemd_units, make_interpreter, monkeypatch
):
    server = make_interpreter("3.11.9", "server")
    legacy = make_interpreter("3.9.25", "legacy")
    for interpreter in (server, legacy):
        entrypoint = interpreter.with_name("cidx")
        entrypoint.write_text(f"#!{interpreter}\n")
        entrypoint.chmod(0o755)
    original = UNIT.format(python=server).replace(
        "/usr/local/bin:/usr/bin", f"{legacy.parent}:{server.parent}:/usr/bin"
    )
    systemd_units.server_unit.write_text(original)
    executor = _executor(tmp_path, systemd_units)

    assert executor._ensure_python_runtime(allow_provision=False) is False
    assert systemd_units.server_unit.read_text() == original
    assert systemd_units.reloads == 0

    assert executor._ensure_python_runtime(allow_provision=True) is True
    assert systemd_units.unit("cidx-server").path.startswith(f"{server.parent}:")
    assert systemd_units.reloads == 1


@pytest.mark.parametrize("lost", ["timeout", "error"])
def test_a_lost_commit_response_does_not_undo_or_deny_the_publication(
    tmp_path, systemd_units, make_interpreter, monkeypatch, lost
):
    systemd_units.server_unit.write_text(UNIT.format(python=make_interpreter("3.9.25")))
    new = make_interpreter("3.11.9", name="venv")
    monkeypatch.setattr(python_runtime, "provision_runtime", _provisions(new, []))
    executor = _executor(tmp_path, systemd_units)

    def operation(cmd, **kwargs):
        result = systemd_units.operation(cmd, **kwargs)
        if cmd[-1] != "commit":
            return result
        assert result.returncode == 0
        if lost == "timeout":
            raise subprocess.TimeoutExpired(cmd, 120)
        return subprocess.CompletedProcess(cmd, 1, "", "connection lost")

    monkeypatch.setattr(executor, "_run_systemd_op_with_retry", operation)

    assert executor._ensure_python_runtime() is True
    assert systemd_units.unit("cidx-server").executable == str(new)
    assert not python_runtime.unit_transaction_pending(systemd_units.directory)


def test_heal_proceeds_when_no_environment_file_sets_path(
    tmp_path, systemd_units, make_interpreter, monkeypatch
):
    settings = tmp_path / "cidx-server.env"
    settings.write_text(f"VOYAGE_API_KEY={FAKE_VALUE}\n")
    files = [f"-{settings}", f"-{tmp_path / 'absent.env'}"]
    systemd_units.server_unit.write_text(_unit_with(files, make_interpreter("3.9.25")))
    new = make_interpreter("3.11.9", name="venv")
    monkeypatch.setattr(python_runtime, "provision_runtime", _provisions(new, []))
    executor = _executor(tmp_path, systemd_units)

    assert executor._ensure_python_runtime() is True
    assert systemd_units.unit("cidx-server").executable == str(new)


def test_heal_names_the_first_of_two_files_that_sets_path_and_no_value(
    tmp_path, systemd_units, make_interpreter, monkeypatch, caplog
):
    setting = tmp_path / "first.env"
    setting.write_text(f"API_KEY={FAKE_VALUE}\nPATH=/{FAKE_VALUE}\n")
    other = tmp_path / "second.env"
    other.write_text("A=1\n")
    original = _unit_with([str(setting), str(other)], make_interpreter("3.9.25"))
    systemd_units.server_unit.write_text(original)
    monkeypatch.setattr(python_runtime, "provision_runtime", _refuses)

    with caplog.at_level("DEBUG"):
        assert _executor(tmp_path, systemd_units)._ensure_python_runtime() is False

    assert f"{setting} sets PATH" in caplog.text
    assert "move PATH to Environment=" in caplog.text
    assert FAKE_VALUE not in caplog.text
    assert systemd_units.server_unit.read_text() == original


def test_publication_restores_units_when_a_file_starts_setting_path(
    tmp_path, systemd_units, make_interpreter, monkeypatch, caplog
):
    setting = tmp_path / "server.env"
    setting.write_text("A=1\n")
    original = _unit_with([str(setting)], make_interpreter("3.9.25"))
    systemd_units.server_unit.write_text(original)
    new = make_interpreter("3.11.9", name="venv")

    def provision(*args, **kwargs):
        setting.write_text("PATH=/other\n")
        return str(new)

    monkeypatch.setattr(python_runtime, "provision_runtime", provision)

    assert _executor(tmp_path, systemd_units)._ensure_python_runtime() is False
    assert f"{setting} sets PATH" in caplog.text
    assert systemd_units.server_unit.read_text() == original


def test_cli_path_update_refuses_a_file_that_sets_path(
    tmp_path, systemd_units, make_interpreter, caplog
):
    server = make_interpreter("3.11.9", "server")
    legacy = make_interpreter("3.9.25", "legacy")
    for interpreter in (server, legacy):
        entrypoint = interpreter.with_name("cidx")
        entrypoint.write_text(f"#!{interpreter}\n")
        entrypoint.chmod(0o755)
    setting = tmp_path / "server.env"
    setting.write_text("PATH=/other\n")
    original = _unit_with([str(setting)], server).replace(
        "/usr/local/bin:/usr/bin", f"{legacy.parent}:{server.parent}:/usr/bin"
    )
    systemd_units.server_unit.write_text(original)

    assert _executor(tmp_path, systemd_units)._ensure_python_runtime() is False
    assert f"{setting} sets PATH" in caplog.text
    assert systemd_units.server_unit.read_text() == original
