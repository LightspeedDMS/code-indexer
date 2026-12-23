"""The installer installs the release with the same extras as the auto-updater.

Runs the real ``install_python_deps`` (sourced; the script's BASH_SOURCE guard
keeps ``main`` from running) with ``PYTHON`` pointing at a shim that records
its argv, and compares the root install's ``-e`` target with the one the real
``DeploymentExecutor._build_pip_install_cmd`` builds for the same install
directory (the installer cds into ``INSTALL_DIR``; the executor runs pip with
``cwd=repo_path``).
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import List

from code_indexer.server.auto_update import release_install
from code_indexer.server.auto_update.deployment_executor import DeploymentExecutor

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "install-cidx-server.sh"
_HELPER = Path("src/code_indexer/server/auto_update/release_install.py")


def _editable_target(argv: List[str]) -> str:
    return argv[argv.index("-e") + 1]


def _checkout(install_dir: Path) -> None:
    (install_dir / "pyproject.toml").write_text(
        '[project]\nname = "code-indexer"\n'
        'dependencies = ["demo-feature @ {root:uri}/packages/demo-feature"]\n'
    )
    (install_dir / _HELPER).parent.mkdir(parents=True)
    shutil.copy(release_install.__file__, install_dir / _HELPER)


def _installer_pip_calls(install_dir: Path, scratch: Path) -> List[List[str]]:
    return [
        c
        for c in _installer_calls(install_dir, scratch)
        if c[:3] == ["-m", "pip", "install"]
    ]


def _installer_calls(install_dir: Path, scratch: Path) -> List[List[str]]:
    log = scratch / "argv.log"
    shim = scratch / "python"
    q_log = shlex.quote(str(log))
    shim.write_text(f'#!/bin/bash\nprintf "%s\\x1f" "$@" >> {q_log}\necho >> {q_log}\n')
    shim.chmod(0o755)
    snippet = (
        f"set -e\nsource {shlex.quote(str(_SCRIPT))}\nDRY_RUN=false\n"
        f"INSTALL_DIR={shlex.quote(str(install_dir))}\n"
        f"PYTHON={shlex.quote(str(shim))}\ninstall_python_deps\n"
    )
    done = subprocess.run(
        ["bash", "-c", snippet], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    # ^ why split("\n"), not splitlines(); splitlines() also breaks on \x1f
    records = [r for r in log.read_text().split("\n") if r]
    return [r.split("\x1f")[:-1] for r in records]


def test_installer_installs_the_release_with_the_auto_updater_extras(
    tmp_path,
) -> None:
    install_dir = tmp_path / "install"
    scratch = tmp_path / "scratch"
    install_dir.mkdir()
    scratch.mkdir()
    _checkout(install_dir)
    executor_cmd = DeploymentExecutor(repo_path=install_dir)._build_pip_install_cmd(
        sys.executable, str(scratch)
    )

    editable = [c for c in _installer_pip_calls(install_dir, scratch) if "-e" in c]

    assert [_editable_target(c) for c in editable] == [_editable_target(executor_cmd)]


def test_installer_installs_every_in_repo_package_from_the_checkout(
    tmp_path,
) -> None:
    install_dir = tmp_path / "install"
    scratch = tmp_path / "scratch"
    install_dir.mkdir()
    scratch.mkdir()
    _checkout(install_dir)
    executor_cmd = DeploymentExecutor(repo_path=install_dir)._build_pip_install_cmd(
        sys.executable, str(scratch)
    )

    calls = _installer_calls(install_dir, scratch)

    root_installs = [c for c in calls if "-e" in c]
    assert [c[c.index("-c") :] for c in root_installs] == [
        executor_cmd[executor_cmd.index("-c") :]
    ]
    assert executor_cmd[-1] == "packages/demo-feature"
    assert [str(install_dir / _HELPER), "verify", "--repo", str(install_dir)] in calls
