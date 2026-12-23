"""Isolated deployment fixtures for Git, systemd and Python interpreters."""

from __future__ import annotations

import os
import shlex
import sys
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import pytest

from code_indexer.server.auto_update import python_runtime
from code_indexer.server.auto_update.deployment_executor import DeploymentExecutor
from tests.fixtures.scratch_global_git_config import bind_scratch_git_home


@pytest.fixture(autouse=True)
def _scratch_global_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "git-home"
    home.mkdir()
    bind_scratch_git_home(home, monkeypatch)


@pytest.fixture
def sudo_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    shim = tmp_path / "sudo"
    trace = tmp_path / "sudo.log"
    trace.touch()
    shim.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(trace))}\nexit 1\n'
    )
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ.get('PATH', '')}")
    return trace


@pytest.fixture
def refuse_host_sudo(sudo_shim: Path) -> None:
    pass


@pytest.fixture(autouse=True)
def _scratch_run_once_redeploy_marker(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bug #2064: run_once's retry branch unlinks PENDING_REDEPLOY_MARKER, a
    constant bound at import time to the developer's real ~/.cidx-server.
    Point it at scratch so no test can consume a real marker."""
    from code_indexer.server.auto_update import run_once

    scratch = tmp_path_factory.mktemp("redeploy-marker") / "pending-redeploy"
    monkeypatch.setattr(run_once, "PENDING_REDEPLOY_MARKER", scratch)


@pytest.fixture(autouse=True)
def _fake_checkouts_install_the_root_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from code_indexer.server.auto_update import release_install

    real = release_install.pip_install_args

    def pip_install_args(repo: Path) -> list:
        if (Path(repo) / "pyproject.toml").is_file():
            return real(repo)
        return list(release_install.ROOT_INSTALL_ARGS)

    # ^ why only checkouts without a pyproject.toml; the package list is covered on real files by test:test_the_release_install_names_every_in_repo_package_of_this_repository
    monkeypatch.setattr(release_install, "pip_install_args", pip_install_args)


@pytest.fixture
def make_interpreter(tmp_path: Path) -> Callable[..., Path]:
    """Factory for a fake interpreter with version and pip wheel responses.

    `before` is shell run first on each call, so a test can change the world
    while a deploy is probing the interpreter."""

    def make(version: str, name: str = "", before: str = "") -> Path:
        directory = tmp_path / "interpreters" / (name or f"py{version}") / "bin"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "python"
        pip_probe = (
            "import re, sys; from pathlib import Path; "
            "from packaging.specifiers import SpecifierSet; "
            "version, project = sys.argv[1:]; "
            'spec = re.search(r\'(?m)^requires-python = "([^"]+)"\', '
            "(Path(project) / 'pyproject.toml').read_text())[1]; "
            "sys.exit(None if version in SpecifierSet(spec) else "
            "f\"ERROR: Package 'code-indexer' requires a different Python: "
            "{version} not in '{spec}'\")"
        )
        path.write_text(
            '#!/bin/sh\necho "$*" >> "$(dirname "$0")/calls.log"\n'
            f"{before}\n"
            'if [ "$1 $2 $3" = "-m pip wheel" ]; then\n'
            "  for project do :; done\n"
            f"  exec {shlex.quote(sys.executable)} -c {shlex.quote(pip_probe)} "
            f'{shlex.quote(version)} "$project"\n'
            f"fi\necho {version}\n"
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return path

    return make


@dataclass
class SystemdUnits:
    directory: Path
    monkeypatch: pytest.MonkeyPatch
    reloads: int = 0
    fail_write: bool = False
    fail_reload: bool = False
    main_pid: int = 0

    @property
    def server_unit(self) -> Path:
        return self.directory / "cidx-server.service"

    @property
    def updater_unit(self) -> Path:
        return self.directory / "cidx-auto-update.service"

    @staticmethod
    def read(path: Path) -> Optional[str]:
        return path.read_text() if path.exists() else None

    def unit(self, name: str) -> python_runtime.EffectiveUnit:
        path = self.directory / f"{name}.service"
        content = path.read_text()
        drop_in = self.directory / f"{name}.service.d" / "override.conf"
        drop_ins = (drop_in,) if drop_in.exists() else ()
        effective = content
        if drop_ins:
            effective = drop_in.read_text()
        command = python_runtime.exec_start_interpreter(effective)
        environment = " ".join(
            line.split("=", 1)[1]
            for line in content.splitlines()
            if line.startswith("Environment=")
        )
        environment_files = "".join(
            f"EnvironmentFiles={value.lstrip('-')} "
            f"(ignore_errors={'yes' if value.startswith('-') else 'no'})\n"
            for value in (
                line.split("=", 1)[1]
                for line in content.splitlines()
                if line.startswith("EnvironmentFile=")
            )
        )
        output = (
            f"LoadState=loaded\nFragmentPath={path}\n"
            f"DropInPaths={' '.join(map(str, drop_ins))}\nUser={os.geteuid()}\n"
            f"ExecStart={{ path={command} ; argv[]={command} -m sample ; ignore_errors=no ; pid=0 }}\n"
            f"Environment={environment}\nMainPID={self.main_pid if name == 'cidx-server' else 0}\n"
            f"{environment_files}"
        )

        def show(cmd, timeout):
            if cmd[:2] == ["systemctl", "show"]:
                return subprocess.CompletedProcess(cmd, 0, output, "")
            return python_runtime.run_command(cmd, timeout)

        return python_runtime.read_effective_unit(path.name, show)

    def operation(
        self, cmd, *, input=None, **kwargs
    ) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == "sudo"
        if self.fail_write and cmd[-1] == "publish":
            return subprocess.CompletedProcess(cmd, 1, "", "unit write failed")
        return subprocess.run(cmd[1:], input=input, capture_output=True, text=True)

    def reload(self) -> bool:
        self.reloads += 1
        return not self.fail_reload or self.reloads > 1

    def attach(self, executor: DeploymentExecutor) -> None:
        self.monkeypatch.setattr(executor, "_read_service_file", self.read)
        self.monkeypatch.setattr(executor, "_effective_python_unit", self.unit)
        self.monkeypatch.setattr(executor, "_run_systemd_op_with_retry", self.operation)
        self.monkeypatch.setattr(executor, "_reload_systemd_daemon", self.reload)


@pytest.fixture
def systemd_units(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SystemdUnits:
    directory = tmp_path / "systemd"
    directory.mkdir()
    monkeypatch.setattr(
        "code_indexer.server.auto_update.deployment_executor.SYSTEMD_UNIT_DIR",
        directory,
    )
    monkeypatch.setattr(
        "code_indexer.server.auto_update.deployment_executor.PENDING_REDEPLOY_MARKER",
        tmp_path / "pending-redeploy",
    )
    monkeypatch.setattr(
        "code_indexer.server.auto_update.deployment_executor.PYTHON_RUNTIME_STATUS_FILE",
        tmp_path / "python-runtime-status.json",
    )
    return SystemdUnits(directory, monkeypatch)
