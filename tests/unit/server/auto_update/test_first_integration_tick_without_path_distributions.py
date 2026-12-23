from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

_CHILD = """
import sys
from importlib.abc import MetaPathFinder
from pathlib import Path


class NoPathDistributions(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0].startswith("cidx_"):
            raise ModuleNotFoundError(f"blocked {fullname}", name=fullname)


sys.meta_path.insert(0, NoPathDistributions())

import pwd
import os

from code_indexer.server.auto_update import run_once
from code_indexer.server.auto_update.deployment_executor import DeploymentExecutor
from code_indexer.server.auto_update.python_runtime import EffectiveUnit

shim, fragment = sys.argv[1], Path(sys.argv[2])


def admitted(self):
    self._release_server_unit = EffectiveUnit(
        executable=shim,
        command=shim,
        path=None,
        user=pwd.getpwuid(os.geteuid()).pw_name,
        fragment=fragment,
        drop_ins=(),
    )
    return True


def done(self, *args, **kwargs):
    return True


DeploymentExecutor._ensure_python_runtime = done
DeploymentExecutor.git_pull = admitted
DeploymentExecutor.git_submodule_update = done
DeploymentExecutor._build_hnswlib_with_fallback = done
DeploymentExecutor._ensure_cli_hnswlib_capability = done
DeploymentExecutor._ensure_cli_dependencies_synced = done

run_once.main()
"""

_SHIM = """#!/bin/sh
printf '%s\\n' "$*" >> "{log}"
case "$*" in
  *" install "*) exit 1 ;;
  "-c import code_indexer"*) echo "{site}/code_indexer/__init__.py" ;;
  *sysconfig*) echo '{{"directory": "{site}", "uid": {uid}}}' ;;
esac
exit 0
"""


def test_pending_deployment_reaches_dependency_install_without_path_distributions(
    tmp_path: Path, sudo_shim: Path
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "code-indexer"\n'
        'dependencies = ["demo-feature @ {root:uri}/packages/demo-feature"]\n'
    )
    site = tmp_path / "site"
    (site / "code_indexer").mkdir(parents=True)
    log = tmp_path / "shim.log"
    shim = tmp_path / "server-python"
    shim.write_text(_SHIM.format(log=log, site=site, uid=os.geteuid()))
    shim.chmod(0o755)
    (data_dir / "auto-update-status.json").write_text(
        json.dumps({"status": "pending_restart"})
    )
    (data_dir / "applied_launch.json").write_text(
        json.dumps({"host": "127.0.0.1", "port": 8090, "workers": 1})
    )
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "CIDX_DATA_DIR": str(data_dir),
        "CIDX_SERVER_REPO_PATH": str(repo),
        "SYSTEMD_UNIT_DIR": str(tmp_path / "units"),
    }

    child = subprocess.run(
        [
            sys.executable,
            "-c",
            _CHILD,
            str(shim),
            str(tmp_path / "cidx-server.service"),
        ],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    recorded = log.read_text().splitlines() if log.exists() else []
    constraints = repo / "constraints" / "server-py311.txt"
    assert (
        f"-m pip install -c {constraints} -e .[cluster] packages/demo-feature"
        in recorded
    ), child.stderr
    assert json.loads((data_dir / "python-runtime-status.json").read_text()) == {
        "status": "ok"
    }
    assert sudo_shim.read_text() == ""
    assert child.returncode == 1, child.stderr
    status = json.loads((data_dir / "auto-update-status.json").read_text())
    assert status["status"] == "failed"
