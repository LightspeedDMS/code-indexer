"""pip runs as the owner of the environment; a permission failure waits."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from code_indexer.server.auto_update import python_runtime, run_once
from code_indexer.server.auto_update.deployment_executor import (
    HNSWLIB_BUILD_TIMED_OUT,
    HNSWLIB_BUILD_WORKER,
    PYTHON_HEAL_RETRY_SECONDS,
    DeploymentExecutor,
)

MODULE = "code_indexer.server.auto_update.deployment_executor"
SYSTEM_PYTHON = "/usr/bin/python3"
AS_NOBODY = ["sudo", "-n", "-H", "-u", "nobody", "--"]
ENV_PYTHON = "/srv/example/bin/python3"
CLI_PYTHON = "/srv/example/bin/python3-cli"
ROOT_OWNED = python_runtime.PackageOwner("/srv/example/root-packages", 0, "root")
OTHER_OWNED = python_runtime.PackageOwner("/srv/example/site-packages", 65534, "nobody")
DENIED = "ERROR: Could not install packages: [Errno 13] Permission denied: '/example'"
REFUSED_PATH = f"/srv/example/{'nested-directory/' * 15}bin/cidx"
PIP_REFUSAL = f"""ERROR: Could not install packages due to an OSError: [Errno 13] Permission denied: '{REFUSED_PATH}'
Check the permissions.

[notice] A new release of pip available: 22.3.1 -> 26.3.1
[notice] To update, run: /srv/example/bin/python -m pip install --upgrade pip"""


def _unit(python: str, user: str = "") -> python_runtime.EffectiveUnit:
    return python_runtime.EffectiveUnit(
        python,
        python,
        "/usr/bin",
        user or str(os.geteuid()),
        Path("/etc/systemd/system/cidx-server.service"),
        (),
    )


def test_a_venv_is_owned_through_its_purelib():
    purelib = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import sysconfig; print(sysconfig.get_path('purelib'))",
        ],
        text=True,
    ).strip()

    owner = python_runtime.package_owner(sys.executable, python_runtime.run_command)

    assert owner.directory == purelib
    assert owner.uid == os.stat(purelib).st_uid


def test_a_user_install_is_owned_through_the_user_site(tmp_path):
    def as_home(cmd, timeout):
        return python_runtime.run_command(
            [
                "/usr/bin/env",
                *("-u", "PYTHONPATH", "-u", "PYTHONUSERBASE"),
                f"HOME={tmp_path}",
                *cmd,
            ],
            timeout,
        )

    with pytest.raises(python_runtime.RuntimeProvisionError, match=SYSTEM_PYTHON):
        python_runtime.package_owner(SYSTEM_PYTHON, as_home)

    user_site = as_home(
        [SYSTEM_PYTHON, "-c", "import site; print(site.getusersitepackages())"], 60
    ).stdout.strip()
    (Path(user_site) / "code_indexer-1.0.dist-info").mkdir(parents=True)
    (Path(user_site) / "code_indexer-1.0.dist-info" / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: code-indexer\nVersion: 1.0\n"
    )

    owner = python_runtime.package_owner(SYSTEM_PYTHON, as_home)

    assert (owner.directory, owner.uid) == (user_site, os.geteuid())


def _executor_for(
    tmp_path, monkeypatch, owner, caller_uid, uids: Optional[Dict[str, int]] = None
) -> DeploymentExecutor:
    """An updater running as `caller_uid`; every environment belongs to `owner`.

    Root owns the two directories the updater checks itself, except in `uids`."""
    executor = DeploymentExecutor(tmp_path)
    executor._release_server_unit = _unit(ENV_PYTHON, "nobody")
    executor._release_cli_python = CLI_PYTHON
    owners = {ROOT_OWNED.directory: 0, str(Path(ENV_PYTHON).parent): 0, **(uids or {})}
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if str(path) in owners:
            return os.stat_result((0o40755, 0, 0, 1, owners[str(path)], 0, 0, 0, 0, 0))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(python_runtime, "package_owner", lambda python, run: owner)
    monkeypatch.setattr(python_runtime.os, "geteuid", lambda: caller_uid)
    monkeypatch.setattr(python_runtime.os, "stat", stat)
    return executor


@pytest.mark.parametrize("target", ["server", "cli", "updater"])
@pytest.mark.parametrize(
    "caller_uid,owner,prefix,probe_prefix",
    [
        (1, ROOT_OWNED, ["sudo", "env", "TMPDIR=/t"], ["sudo"]),
        (0, ROOT_OWNED, [], []),
        (1, OTHER_OWNED, AS_NOBODY, AS_NOBODY),
        (0, OTHER_OWNED, AS_NOBODY, AS_NOBODY),
        (65534, OTHER_OWNED, [], []),
    ],
)
def test_every_release_install_and_its_flag_probe_run_as_the_environment_owner(
    tmp_path, monkeypatch, target, caller_uid, owner, prefix, probe_prefix
):
    executor = _executor_for(tmp_path, monkeypatch, owner, caller_uid)
    probes: List[List[str]] = []

    def run(cmd, **kwargs):
        probes.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "pip 25.1.1 from /x (python 3)", "")

    monkeypatch.setattr(subprocess, "run", run)
    python = CLI_PYTHON if target == "cli" else ENV_PYTHON
    account = "nobody" if target == "updater" else None

    cmd = executor._build_pip_install_cmd(python, "/t", service_user=account)

    install = [python, "-m", "pip", "install", "--break-system-packages"]
    assert cmd[: len(prefix) + len(install)] == prefix + install
    assert probes == [[*probe_prefix, python, "-m", "pip", "--version"]]


@pytest.mark.parametrize("caller_uid", [0, 1])
@pytest.mark.parametrize(
    "refused", [ROOT_OWNED.directory, str(Path(ENV_PYTHON).parent)]
)
def test_pip_never_runs_as_root_on_the_word_of_another_account(
    tmp_path, monkeypatch, caller_uid, refused
):
    executor = _executor_for(
        tmp_path, monkeypatch, ROOT_OWNED, caller_uid, {refused: 65534}
    )

    with pytest.raises(
        python_runtime.RuntimeProvisionError,
        match=f"^{re.escape(refused)} does not belong to root",
    ):
        executor._build_pip_install_cmd(ENV_PYTHON, "/t", service_user="nobody")


def test_hnswlib_and_pybind11_install_as_the_environment_owner(tmp_path, monkeypatch):
    source = tmp_path / "hnswlib"
    source.mkdir()
    (source / "setup.py").touch()
    executor = _executor_for(tmp_path, monkeypatch, ROOT_OWNED, 1)
    monkeypatch.setattr(executor, "_get_server_python", lambda: ENV_PYTHON)
    monkeypatch.setattr(executor, "_deploy_tmpdir", lambda: "/t")
    monkeypatch.setattr(executor, "_ensure_build_dependencies", lambda: True)
    monkeypatch.setattr(executor, "_get_hnswlib_submodule_commit", lambda: None)
    monkeypatch.setattr(executor, "_get_last_built_hnswlib_commit", lambda: None)
    installs: List[List[str]] = []

    def run(cmd, **kwargs):
        if "install" in cmd:
            installs.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)

    assert executor.build_custom_hnswlib(source) is True
    prefix = ["sudo", "env", "TMPDIR=/t", ENV_PYTHON]
    assert [cmd[: len(prefix)] for cmd in installs] == [prefix, prefix]
    assert installs[0][len(prefix) :] == ["-m", "pip", "install", "pybind11"]
    build = ["-m", "pip", "install", "--force-reinstall", "--no-deps", "."]
    assert installs[1][-len(build) :] == build


FORK_INPUTS = [
    "LICENSE",
    "MANIFEST.in",
    "hnswlib/hnswlib.h",
    "hnswlib/space_l2.h",
    "pyproject.toml",
    "python_bindings/bindings.cpp",
    "setup.py",
]


@pytest.fixture
def fork(tmp_path: Path) -> Path:
    source = tmp_path / "checkout/hnswlib"
    for name in FORK_INPUTS:
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(name)
    (tmp_path / "scratch").mkdir()
    return source


def _build_fork(source: Path, limit: str, build: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-c", HNSWLIB_BUILD_WORKER, limit, "-c", build],
        cwd=source,
        env={**os.environ, "TMPDIR": str(source.parents[1] / "scratch")},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize("outcome", ["installed", "failed", "timed out"])
def test_the_fork_builds_in_a_disposable_copy_of_its_inputs(tmp_path, fork, outcome):
    for leftover in ("build/old.o", "tmp/old.o", "var/lib/example/old.o", "old.so"):
        (fork / leftover).parent.mkdir(parents=True, exist_ok=True)
        (fork / leftover).touch()
    (fork / "dangling").symlink_to("nowhere")
    (fork / "setup.py").chmod(0o444)
    (fork / "hnswlib").chmod(0o555)
    before = sorted(fork.rglob("*"))
    (fork / "var").chmod(0)
    seen = tmp_path / "seen"
    writer = (
        "import time; from pathlib import Path\n"
        "for i in range(20000): Path(f'out{i}').touch(); time.sleep(0.001)"
    )
    build = (
        "import os, subprocess, sys, tempfile, time; from pathlib import Path; "
        f"Path({str(seen)!r}).write_text(os.getcwd() + '\\n' + '\\n'.join("
        "sorted(str(p) for p in Path().rglob('*') if p.is_file()))); "
        "tempfile.mkdtemp(); Path('hnswlib/new.o').touch(); "
        "Path('setup.py').write_text(''); "
        + {
            "installed": "",
            "failed": "sys.exit(3)",
            "timed out": f"subprocess.Popen([sys.executable, '-c', {writer!r}]); "
            "time.sleep(60)",
        }[outcome]
    )

    result = _build_fork(fork, "2" if outcome == "timed out" else "60", build)

    (fork / "var").chmod(0o755)
    (fork / "hnswlib").chmod(0o755)
    expected = {"installed": 0, "failed": 3, "timed out": HNSWLIB_BUILD_TIMED_OUT}
    assert result.returncode == expected[outcome], result.stderr
    cwd, *files = seen.read_text().splitlines()
    assert Path(cwd).is_relative_to(tmp_path / "scratch")
    assert files == FORK_INPUTS
    assert list((tmp_path / "scratch").iterdir()) == []
    assert sorted(fork.rglob("*")) == before


@pytest.mark.parametrize("name", ["pyproject.toml", "hnswlib/space_l2.h"])
@pytest.mark.parametrize("problem", ["missing", "leads outside"])
def test_the_fork_build_needs_every_input_from_its_own_source(
    tmp_path, fork, name, problem
):
    (fork / name).unlink()
    if problem == "leads outside":
        (tmp_path / "private").write_text("not part of the source")
        (fork / name).symlink_to(tmp_path / "private")
    elif name != "pyproject.toml":
        (fork / name).symlink_to("nowhere")

    result = _build_fork(fork, "60", "print('started')")

    assert result.returncode == 1
    assert result.stderr.startswith("error: ")
    assert name in result.stderr and problem in result.stderr
    assert "started" not in result.stdout
    assert list((tmp_path / "scratch").iterdir()) == []


@pytest.fixture
def deploying(tmp_path, monkeypatch, make_interpreter):
    """An executor whose server environment answers the owner probe and fails pip."""

    def build(pip_error: str, probe: str = "") -> DeploymentExecutor:
        answer = probe or json.dumps({"directory": "/opt/example", "uid": os.geteuid()})
        python = make_interpreter(
            "3.11.9",
            before=(
                'case "$1 $2 $3" in "-m pip install") '
                f'echo "{pip_error}" >&2; exit 1;; '
                f"\"-c \"*) echo '{answer}'; exit 0;; esac"
            ),
        )
        monkeypatch.setattr(f"{MODULE}._cidx_data_dir", tmp_path)
        monkeypatch.setattr(f"{MODULE}.AUTO_UPDATE_STATUS_FILE", tmp_path / "status")
        executor = DeploymentExecutor(tmp_path)
        executor._release_server_unit = _unit(str(python))
        return executor

    return build


def test_an_undetermined_owner_fails_the_install_without_running_pip(deploying, caplog):
    executor = deploying(DENIED, probe="no answer")

    assert executor.pip_install() is False

    python = Path(executor._release_server_unit.executable)
    assert f"cannot tell who owns the environment of {python}" in caplog.text
    assert "pip install" not in python.with_name("calls.log").read_text()


def test_permission_failure_is_one_error_and_waits_while_ticks_still_poll(
    deploying, tmp_path, monkeypatch, caplog
):
    executor = deploying(PIP_REFUSAL)
    now = 10000.0
    monkeypatch.setattr(f"{MODULE}.time.time", lambda: now)

    assert executor.pip_install() is False

    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    account = python_runtime.service_account(str(os.geteuid())).pw_name
    assert len(errors) == 1
    assert f"[Errno 13] Permission denied: '{REFUSED_PATH}'" in errors[0]
    assert "/opt/example" in errors[0]
    assert f"belongs to {account}, or at the path pip names" in errors[0]
    assert f"pip ran as {account}" in errors[0]

    executor._write_status_file("failed", "Deployment failed")
    state = json.loads((tmp_path / "status").read_text())
    assert state["retry_after"] == now + PYTHON_HEAL_RETRY_SECONDS

    polls: List[float] = []
    monkeypatch.setattr(run_once, "DeploymentExecutor", lambda **kwargs: executor)
    monkeypatch.setattr(run_once, "get_default_lock_path", lambda: tmp_path / "lock")
    monkeypatch.setattr(run_once, "_resolve_server_url", lambda e: "http://localhost")
    monkeypatch.setattr(executor, "prepare_python_runtime", lambda: True)
    monkeypatch.setattr(
        run_once.AutoUpdateService, "poll_once", lambda service: polls.append(now)
    )
    caplog.clear()
    now += PYTHON_HEAL_RETRY_SECONDS - 1
    with pytest.raises(SystemExit) as tick:
        run_once.main()

    assert tick.value.code == 0
    assert polls == [now]
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
    now += 1
    assert executor._should_retry_on_startup() is True


@pytest.mark.parametrize(
    "stderr,refused",
    [
        (DENIED, True),
        ("  error: could not create 'build/x': Permission denied\n", True),
        ("Traceback:\nPermissionError: [Errno 13] Permission denied: '/x'", True),
        (f"x.c:1: error: expected ';'\n{DENIED}\n", True),
        ("WARNING: cache: [Errno 13] Permission denied\nERROR: No match\n", False),
        ("x.c:1: note: profile: Permission denied\nerror: gcc failed\n", False),
        ("ERROR: git@example.com: Permission denied (publickey).\n", False),
        ("git@example.com: Permission denied (publickey).\nERROR: git\n", False),
    ],
)
def test_only_the_fatal_diagnostic_decides_a_permission_failure(stderr, refused):
    assert python_runtime.is_permission_failure(stderr) is refused


def test_a_refusal_log_caps_lines_not_characters_and_hides_credentials(
    tmp_path, caplog
):
    def refusals(userinfo: str, key: str) -> List[str]:
        return [
            f"ERROR: https://{userinfo}@example.com/{i} BUILD_API_KEY={key} "
            f"[Errno 13] Permission denied: '{REFUSED_PATH}/{i}'"
            for i in range(7)
        ]

    DeploymentExecutor(tmp_path)._log_install_failure(
        "DEPLOY-GENERAL-012",
        "Pip install failed",
        "/x/python",
        ["/x/python"],
        "\n".join(["Collecting example", *refusals("name:word", "example-value")]),
    )

    [record] = caplog.records
    logged = record.getMessage().partition(f"in {PYTHON_HEAL_RETRY_SECONDS}s: ")[2]
    assert logged.splitlines() == [*refusals("***", "***")[:5], "(2 more like these)"]


def test_any_other_install_failure_retries_on_the_next_tick(deploying, tmp_path):
    executor = deploying("ERROR: No matching distribution found")
    executor._log_install_failure(
        "DEPLOY-GENERAL-012", "CLI sync failed", "/x/cli", ["/x/cli"], DENIED
    )

    assert executor.pip_install() is False
    executor._write_status_file("failed", "Deployment failed")

    assert "retry_after" not in json.loads((tmp_path / "status").read_text())
    assert executor._should_retry_on_startup() is True


def test_a_refused_cli_sync_stays_a_warning_and_names_the_environment(
    deploying, monkeypatch, tmp_path, caplog
):
    executor = deploying(DENIED)
    python = executor._release_server_unit.executable
    monkeypatch.setattr(executor, "_get_separate_cli_python", lambda: python)

    assert executor._ensure_cli_dependencies_synced() is False

    account = python_runtime.service_account(str(os.geteuid())).pw_name
    [record] = [r for r in caplog.records if "DEPLOY-GENERAL-211" in r.getMessage()]
    assert record.levelname == "WARNING"
    assert f"/opt/example, which belongs to {account}" in record.getMessage()
    assert f"pip ran as {account}" in record.getMessage()
    executor._write_status_file("failed", "Deployment failed")
    assert "retry_after" not in json.loads((tmp_path / "status").read_text())
