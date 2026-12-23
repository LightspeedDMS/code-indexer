"""#2377: every deploy installs the checkout's code of every in-repo package."""

from __future__ import annotations

import ensurepip
import logging
import os
import pwd
import subprocess
import sys
from pathlib import Path
from typing import Callable, List

import pytest

from code_indexer.server.auto_update import release_install
from code_indexer.server.auto_update.deployment_executor import DeploymentExecutor
from code_indexer.server.auto_update.release_install import (
    pip_install_args as _checkout_pip_install_args,
)
from tests.unit.server.auto_update.test_server_constraints import (
    declared_requirements,
)
from tests.unit.server.auto_update.test_updater_release_install_2373 import (
    _run_stale_updater_execute,
)

_REPO = Path(__file__).resolve().parents[4]

_ROOT_PYPROJECT = """[build-system]
requires = ["setuptools>=64"]
build-backend = "setuptools.build_meta"

[project]
name = "code-indexer"
version = "9.9.0"
dependencies = ["demo-feature @ {feature_uri}"]

[project.optional-dependencies]
cluster = []
"""

_FEATURE_PYPROJECT = """[build-system]
requires = ["setuptools>=64"]
build-backend = "setuptools.build_meta"

[project]
name = "demo-feature"
version = "0.1.0"
"""


class _World:
    def __init__(self, tmp_path: Path) -> None:
        self.repo = tmp_path / "checkout"
        self.feature = self.repo / "packages" / "demo-feature"
        (self.repo / "src" / "code_indexer").mkdir(parents=True)
        (self.feature / "src" / "demo_feature").mkdir(parents=True)
        (self.repo / "src" / "code_indexer" / "__init__.py").write_text(
            '__version__ = "9.9.0"\n'
        )
        (self.repo / "pyproject.toml").write_text(
            _ROOT_PYPROJECT.format(feature_uri=self.feature.as_uri())
        )
        (self.feature / "pyproject.toml").write_text(_FEATURE_PYPROJECT)
        constraints = self.repo / release_install.CONSTRAINTS_FILE
        constraints.parent.mkdir(parents=True, exist_ok=True)
        constraints.write_text("")
        self.write_feature("v1")
        self.wheels = tmp_path / "wheels"
        self.tmpdir = tmp_path / "pip-tmp"
        self.tmpdir.mkdir()
        venv = tmp_path / "venv"
        subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
        self.python = str(venv / "bin" / "python")
        self.user = pwd.getpwuid(os.geteuid()).pw_name

    def write_feature(self, mark: str) -> None:
        init = self.feature / "src" / "demo_feature" / "__init__.py"
        init.write_text(f"MARK = {mark!r}\n")

    def installed_mark(self) -> str:
        probe = subprocess.run(
            [self.python, "-c", "import demo_feature; print(demo_feature.MARK)"],
            capture_output=True,
            text=True,
            check=True,
        )
        return probe.stdout.strip()

    def pip_cmd(self, *args: str) -> List[str]:
        return [self.python, "-m", "pip", *args]

    def wheel_of_feature(self) -> Path:
        subprocess.run(
            self.pip_cmd(
                "wheel", "--no-deps", "-w", str(self.wheels), str(self.feature)
            ),
            check=True,
            capture_output=True,
        )
        return next(self.wheels.glob("demo_feature-*.whl"))

    def install_stale_feature(self) -> None:
        # ^ why a wheel of the old code; pip <= 26.1 installs exactly that from its wheel cache for an unchanged version
        stale = self.wheel_of_feature()
        self.write_feature("v2")
        subprocess.run(
            self.pip_cmd("install", "--no-deps", "--force-reinstall", str(stale)),
            check=True,
            capture_output=True,
        )
        assert self.installed_mark() == "v1"

    def executor(self, monkeypatch: pytest.MonkeyPatch) -> DeploymentExecutor:
        executor = DeploymentExecutor(repo_path=self.repo)
        monkeypatch.setattr(executor, "_deploy_tmpdir", lambda: str(self.tmpdir))
        executor._release_updater_python = self.python
        executor._release_updater_user = self.user
        return executor

    def deploy_install(self, executor: DeploymentExecutor) -> bool:
        return executor._pip_install_into(self.python, service_user=self.user)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    bundled = Path(ensurepip.__file__).parent / "_bundled"
    assert list(bundled.glob("setuptools-*.whl")), f"no setuptools wheel in {bundled}"
    # ^ why offline find-links, not an index; build isolation installs setuptools from the bundled wheel
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", str(bundled))
    monkeypatch.setenv("PIP_CACHE_DIR", str(tmp_path / "pip-cache"))
    monkeypatch.setenv("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    return _World(tmp_path)


@pytest.mark.slow
def test_deploy_install_runs_the_checkout_code_of_a_changed_unversioned_package(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor = world.executor(monkeypatch)
    assert world.deploy_install(executor)

    world.write_feature("v2")

    assert world.deploy_install(executor)
    assert world.installed_mark() == "v2"


@pytest.mark.slow
def test_deploy_install_repairs_package_code_a_stale_wheel_left_behind(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor = world.executor(monkeypatch)
    assert world.deploy_install(executor)
    world.install_stale_feature()

    assert world.deploy_install(executor)
    assert world.installed_mark() == "v2"


@pytest.mark.slow
def test_install_that_leaves_stale_package_code_fails_the_deploy(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    executor = world.executor(monkeypatch)
    assert world.deploy_install(executor)
    stale = world.wheel_of_feature()
    world.write_feature("v2")
    # ^ why a real reinstall of the old wheel stands in for pip; pip <= 26.1 does exactly that from its wheel cache
    monkeypatch.setattr(
        executor,
        "_build_pip_install_cmd",
        lambda *args, **kwargs: world.pip_cmd(
            "install", "--no-deps", "--force-reinstall", str(stale)
        ),
    )

    with caplog.at_level(logging.ERROR):
        assert world.deploy_install(executor) is False

    assert "DEPLOY-GENERAL-237" in caplog.text
    assert "demo_feature/__init__.py" in caplog.text


@pytest.mark.slow
def test_updater_with_stale_package_code_lacks_the_release(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor = world.executor(monkeypatch)
    assert world.deploy_install(executor)
    assert executor._updater_lacks_release() is False

    world.install_stale_feature()

    assert executor._updater_lacks_release() is True


@pytest.mark.slow
def test_a_module_missing_from_the_install_is_reported(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor = world.executor(monkeypatch)
    assert world.deploy_install(executor)
    added = world.feature / "src" / "demo_feature" / "added.py"
    added.write_text("VALUE = 1\n")

    probe = subprocess.run(
        [world.python, release_install.__file__, "verify", "--repo", str(world.repo)],
        capture_output=True,
        text=True,
    )

    assert probe.returncode == 1
    assert "demo_feature/added.py" in probe.stderr


def test_the_release_install_names_every_in_repo_package_of_this_repository() -> None:
    declared = declared_requirements(_REPO, release_install.ROOT_EXTRAS)
    path_dependencies = sorted(
        d.split(" @ ")[0] for d in declared if " @ {root:uri}/" in d
    )

    packages = release_install.in_repo_packages(_REPO)

    assert sorted(name for name, _ in packages) == path_dependencies
    assert all((directory / "pyproject.toml").is_file() for _, directory in packages)
    assert release_install.pip_install_args(_REPO) == [
        "-c",
        str(_REPO / "constraints" / "server-py311.txt"),
        "-e",
        ".[cluster]",
        *(directory.relative_to(_REPO).as_posix() for _, directory in packages),
    ]


def _package_names(tmp_path: Path, pyproject: str) -> List[str]:
    (tmp_path / "pyproject.toml").write_text(pyproject)
    return [name for name, _ in release_install.in_repo_packages(tmp_path)]


def test_a_later_table_dependencies_array_is_not_the_project_one(
    tmp_path: Path,
) -> None:
    pyproject = """[project]
name = "root"
description = '''
[tool.fake]
'''
matrix = [
  ["a", "b"]
]
dependencies = []

[project.optional-dependencies]
cluster = ["kept @ {root:uri}/packages/kept"]

[[tool.matrix]]
dependencies = ["ignored-aot @ {root:uri}/packages/ignored-aot"]
cluster = ["ignored-aot2 @ {root:uri}/packages/ignored-aot2"]

[tool.hatch.envs.default]
dependencies = ["ignored @ {root:uri}/packages/ignored"]
"""

    assert _package_names(tmp_path, pyproject) == ["kept"]


def test_path_references_of_the_installed_extras_are_in_repo_packages(
    tmp_path: Path,
) -> None:
    pyproject = """[project]
name = "root"
dependencies = [
    "psycopg[binary]>=3.1.0",  # a ] in a string or comment ends nothing
    "core @ {root:uri}/packages/core", "dup @ {root:uri}/packages/dup"]

[project.optional-dependencies]
dev = ["dev-only @ {root:uri}/packages/dev-only"]
"cluster" = [
    "psycopg-pool>=3.1.0",
    'extra-feature[x] @ {root:uri}/packages/extra-feature ; python_version >= "3.9"',
    "dup @ {root:uri}/packages/dup",
]
"""

    assert _package_names(tmp_path, pyproject) == ["core", "dup", "extra-feature"]
    assert release_install.pip_install_args(tmp_path)[4:] == [
        "packages/core",
        "packages/dup",
        "packages/extra-feature",
    ]


_EXTRA = '["extra @ {root:uri}/packages/extra"]'


@pytest.mark.parametrize(
    "extras",
    [
        pytest.param(f"optional-dependencies.cluster = {_EXTRA}", id="dotted-key"),
        pytest.param(
            f"optional-dependencies = {{ cluster = {_EXTRA} }}", id="inline-table"
        ),
        pytest.param(
            f'[project."optional-dependencies"]\ncluster = {_EXTRA}', id="quoted-header"
        ),
        pytest.param(
            f"[ project . optional-dependencies ]\ncluster = {_EXTRA}",
            id="spaced-header",
        ),
        pytest.param(
            f'["project".optional-dependencies]\ncluster = {_EXTRA}',
            id="quoted-project-header",
        ),
    ],
)
def test_an_unread_syntax_for_the_project_table_fails_loudly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extras: str
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "root"\n'
        'dependencies = ["core @ {root:uri}/packages/core"]\n' + extras + "\n"
    )

    for command in ("pip-args", "verify"):
        assert release_install.main([command, "--repo", str(tmp_path)]) == 2
        assert "unsupported" in capsys.readouterr().err


@pytest.mark.parametrize(
    "break_pyproject",
    [
        pytest.param(lambda p: None, id="missing"),
        pytest.param(lambda p: p.mkdir(), id="unreadable"),
        pytest.param(lambda p: p.write_text("[tool.x]\n"), id="no-project-table"),
    ],
)
def test_a_broken_pyproject_fails_the_install_and_never_restarts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    break_pyproject: Callable[[Path], None],
) -> None:
    monkeypatch.setattr(release_install, "pip_install_args", _checkout_pip_install_args)
    executor = DeploymentExecutor(repo_path=tmp_path)
    break_pyproject(tmp_path / "pyproject.toml")
    ran: List[list] = []
    monkeypatch.setattr(executor, "_deploy_tmpdir", lambda: str(tmp_path))
    monkeypatch.setattr(executor, "_run_pip_install_cmd", ran.append)
    monkeypatch.setattr(executor, "_is_user_install", lambda python_path: True)
    monkeypatch.setattr(
        executor,
        "_pip_supports_break_system_packages",
        lambda python_path, use_sudo=False: True,
    )

    assert executor._pip_install_into("/example/bin/python") is False
    assert ran == []

    result = _run_stale_updater_execute(
        tmp_path / "deploy", ("9.8.0", "9.9.0"), prepare_repo=break_pyproject
    )

    assert not result["restarted"] and not result["marker_exists"]
    assert result["status"] == "failed" and result["execute_result"] is False
