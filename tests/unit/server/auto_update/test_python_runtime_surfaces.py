"""Exercise the bridge through the health, installer and updater entry points."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from code_indexer.server.auth import dependencies
from code_indexer.server.routers.inline_misc import register_misc_routes

REPO_ROOT = Path(__file__).resolve().parents[4]
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install-cidx-server.sh"
AUTO_UPDATE_TEMPLATE = (
    REPO_ROOT / "src/code_indexer/server/auto_update/templates/cidx-auto-update.service"
)


def _function_body(script: str, name: str) -> str:
    body = script[script.index(f"{name}() {{") :]
    return body[: body.index("\n}\n")]


def test_node_health_route_reports_the_running_interpreter(tmp_path):
    app = FastAPI()
    register_misc_routes(
        app,
        golden_repo_manager=None,
        activated_repo_manager=None,
        config_service=None,
        server_config=None,
        data_dir=str(tmp_path),
        background_job_manager=None,
        user_manager=None,
    )
    client = TestClient(app)
    app.dependency_overrides[dependencies.get_current_user] = lambda: object()

    response = client.get("/api/system/health")

    assert response.status_code == 200, response.text
    assert response.json()["system"]["python_version"] == platform.python_version()


def test_installer_selects_the_interpreter_before_installing_the_package():
    script = INSTALL_SCRIPT.read_text()
    main_body = _function_body(script, "main")
    clone = main_body.index("clone_or_update_repo")
    select = main_body.index("select_python_runtime")
    deps = main_body.index("install_python_deps")
    assert clone < select < deps

    func = _function_body(script, "select_python_runtime")
    assert 'local selector="${RUNTIME_HELPER}"' in func
    assert (
        'RUNTIME_HELPER_PATH="src/code_indexer/server/auto_update/python_runtime.py"'
        in script
    )
    assert '--pkg-mgr "${PKG_MGR}"' in func
    assert 'PYTHON="${selected}"' in func
    unit = _function_body(script, "create_systemd_service")
    assert 'Environment="PATH=${PYTHON_PATH_PREFIX}${HOME}/.cargo/bin:' in unit


def test_auto_update_unit_is_rendered_with_the_selected_interpreter():
    assert (
        "ExecStart={PYTHON} -m code_indexer.server.auto_update.run_once"
        in AUTO_UPDATE_TEMPLATE.read_text()
    )
    func = _function_body(INSTALL_SCRIPT.read_text(), "install_auto_update_service")
    assert r'unit_content="${unit_content//\{PYTHON\}/${PYTHON_EXEC_START}}"' in func


def test_installer_connectivity_runs_with_selected_python(tmp_path):
    selected = tmp_path / "selected"
    selected.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    (tmp_path / "psycopg.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "class Connection:\n"
        "    def close(self):\n"
        "        Path(os.environ['PROBE']).write_text('closed')\n"
        "def connect(dsn, *, connect_timeout):\n"
        "    assert dsn == 'postgresql://example.invalid/db' and connect_timeout == 10\n"
        "    return Connection()\n"
    )
    selected.chmod(0o755)
    wrong = tmp_path / "python3"
    wrong.write_text("#!/bin/sh\nexit 42\n")
    wrong.chmod(0o755)
    probe = tmp_path / "called"
    function = _function_body(INSTALL_SCRIPT.read_text(), "test_postgres_connectivity")
    result = subprocess.run(
        [
            "bash",
            "-ec",
            function
            + "\n}\ninfo() { :; }; die() { exit 1; }; test_postgres_connectivity",
        ],
        env={
            **os.environ,
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "DRY_RUN": "false",
            "CLUSTER_MODE": "true",
            "POSTGRES_DSN": "postgresql://example.invalid/db",
            "PYTHON": str(selected),
            "PROBE": str(probe),
            "PYTHONPATH": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert probe.read_text() == "closed"
