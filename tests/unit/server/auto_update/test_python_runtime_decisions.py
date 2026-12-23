"""Shared Python runtime step (installer + auto-updater): version decisions,
unit-file rewrite and provisioning of the supported interpreter."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple, Union

import pytest

from code_indexer.server.auto_update import python_runtime

MODULE_PATH = Path(python_runtime.__file__)

SERVER_UNIT = """[Unit]
Description=CIDX Server

[Service]
User=svc
Environment="PATH=/home/svc/.cargo/bin:/home/svc/.local/bin:/usr/local/bin:/usr/bin"
Environment="PYTHONPATH=/srv/code-indexer/src"
ExecStart=python3 -m uvicorn code_indexer.server.app:app --host 0.0.0.0 --port 8000 --workers 2 --no-server-header
Restart=always
"""
VENV_PYTHON = "/home/svc/.cidx-python/venv-3.11/bin/python"

Response = Union[
    subprocess.CompletedProcess, Callable[[List[str]], subprocess.CompletedProcess]
]


def _done(rc: int = 0, out: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], rc, stdout=out, stderr="")


class RecordingRunner:
    """Answers each command with the first matching rule and records it."""

    def __init__(self, rules: List[Tuple[Callable[[List[str]], bool], Response]]):
        self.rules = rules
        self.calls: List[List[str]] = []

    def __call__(
        self, cmd: Sequence[str], timeout: Optional[float]
    ) -> subprocess.CompletedProcess:
        argv = list(cmd)
        self.calls.append(argv)
        for matches, response in self.rules:
            if matches(argv):
                return response(argv) if callable(response) else response
        raise AssertionError(f"unexpected command: {argv}")


@pytest.mark.parametrize(
    "returncode,stderr",
    [
        (0, ""),
        (
            1,
            "ERROR: Package 'code-indexer' requires a different Python: 3.9.25 not in '<3.13,>=3.10'",
        ),
        (2, "invalid pyproject.toml"),
        (1, "failed to build release metadata"),
        (127, "No module named pip"),
    ],
)
def test_pip_wheel_gate_uses_the_selected_interpreter_and_propagates_refusals(
    tmp_path, returncode, stderr
):
    project = tmp_path / "fetched"
    wheels = tmp_path / "wheels"
    command = [
        VENV_PYTHON,
        "-m",
        "pip",
        "wheel",
        "--no-deps",
        "--quiet",
        "--disable-pip-version-check",
        "--wheel-dir",
        str(wheels),
        str(project),
    ]
    runner = RecordingRunner(
        [
            (
                lambda argv: argv == command,
                subprocess.CompletedProcess(command, returncode, "", stderr),
            )
        ]
    )

    if returncode:
        with pytest.raises(python_runtime.RuntimeProvisionError) as error:
            python_runtime.require_installable(VENV_PYTHON, project, wheels, runner)
        assert stderr in str(error.value)
        assert VENV_PYTHON in str(error.value)
    else:
        python_runtime.require_installable(VENV_PYTHON, project, wheels, runner)
    assert runner.calls == [command]


def test_parse_version_and_bridge_threshold():
    assert python_runtime.parse_version("3.11.9\n") == (3, 11, 9)
    with pytest.raises(ValueError):
        python_runtime.parse_version("Python 3.11")
    assert python_runtime.is_bridge_ready((3, 10, 0))
    assert not python_runtime.is_bridge_ready((3, 9, 25))


def test_rewrite_server_unit_moves_interpreter_and_puts_venv_bin_first():
    rewritten = python_runtime.rewrite_server_unit(SERVER_UNIT, VENV_PYTHON)

    assert python_runtime.exec_start_interpreter(rewritten) == VENV_PYTHON
    assert (
        f"ExecStart={VENV_PYTHON} -m uvicorn code_indexer.server.app:app --host 0.0.0.0 "
        "--port 8000 --workers 2 --no-server-header"
    ) in rewritten
    assert (
        'Environment="PATH=/home/svc/.cidx-python/venv-3.11/bin:/home/svc/.cargo/bin:'
        '/home/svc/.local/bin:/usr/local/bin:/usr/bin"'
    ) in rewritten
    for line in SERVER_UNIT.splitlines():
        if not line.startswith(("ExecStart=", 'Environment="PATH=')):
            assert line in rewritten.splitlines()
    assert python_runtime.rewrite_server_unit(rewritten, VENV_PYTHON) == rewritten


def test_path_segment_is_moved_to_the_front_or_added():
    present = '[Service]\nEnvironment="PATH=/a:/v/bin:/b"\nExecStart=/p -m x\n'
    assert 'Environment="PATH=/v/bin:/a:/b"' in python_runtime.prepend_unit_path(
        present, "/v/bin", move_to_front=True
    )
    absent = '[Service]\nUser=svc\nEnvironment="A=1"\nExecStart=/p -m x\n'
    lines = python_runtime.prepend_unit_path(absent, "/v/bin").splitlines()
    assert lines[lines.index('Environment="A=1"') + 1] == (
        f'Environment="PATH=/v/bin:{python_runtime.DEFAULT_UNIT_PATH}"'
    )


def test_missing_path_is_added_at_the_end_of_service_before_next_section():
    original = "[Service]\nExecStart=/p -m x\n[Install]\nWantedBy=multi-user.target\n"
    assert python_runtime.prepend_unit_path(original, "/v/bin") == (
        "[Service]\nExecStart=/p -m x\n"
        f'Environment="PATH=/v/bin:{python_runtime.DEFAULT_UNIT_PATH}"\n'
        "[Install]\nWantedBy=multi-user.target\n"
    )


def test_unit_without_execstart_is_refused():
    with pytest.raises(ValueError):
        python_runtime.rewrite_server_unit("[Service]\nUser=svc\n", VENV_PYTHON)


def _is_version_probe(argv: List[str]) -> bool:
    return argv[1:] == ["-I", "-c", python_runtime.VERSION_PROBE]


def _make_checkout(tmp_path: Path) -> Path:
    """A checkout whose release_install names its constraints file."""
    repo = tmp_path / "repo"
    source = repo / "src/code_indexer/server/auto_update/release_install.py"
    source.parent.mkdir(parents=True)
    pins = repo / "constraints" / "server-py311.txt"
    pins.parent.mkdir()
    pins.touch()
    source.write_text(
        "def constraint_args(repo):\n"
        "    return ['-c', str(repo / 'constraints' / 'server-py311.txt')]\n"
    )
    return repo


@pytest.fixture
def checkout(tmp_path) -> Path:
    return _make_checkout(tmp_path)


def _provision_rules(make_interpreter, base: str, pip_rc: int = 0, cidx_rc: int = 0):
    def create_venv(argv: List[str]) -> subprocess.CompletedProcess:
        bin_dir = Path(argv[-1]) / "bin"
        bin_dir.mkdir(parents=True)
        made = make_interpreter("3.11.9", name="venv-made")
        (bin_dir / "python").symlink_to(made)
        return _done()

    return [
        (
            lambda a: a[:2] == ["/bin/sh", "-c"],
            lambda a: python_runtime.run_command(a, 10),
        ),
        (_is_version_probe, _done(out="3.11.9\n")),
        (lambda a: a[0] == base and "venv" in a, create_venv),
        (lambda a: a[1:4] == ["-m", "pip", "install"], _done(rc=pip_rc)),
        (
            lambda a: a[1:3] == ["-I", "-c"]
            and a[3:]
            in ([python_runtime.RUNTIME_IMPORTS], [python_runtime.TOKENIZER_PROBE]),
            _done(),
        ),
        (lambda a: a[1:] == ["--version"], _done(rc=cidx_rc, out="cidx 12.103.0")),
    ]


@pytest.mark.parametrize(
    "pkg_mgr,install_cmds",
    [
        ("dnf", [["sudo", "dnf", "install", "-y", "python3.11", "python3.11-devel"]]),
        (
            "apt",
            [
                ["sudo", "apt-get", "update", "-qq"],
                ["sudo", "apt-get", "install", "-y"]
                + ["python3.11", "python3.11-venv", "python3.11-dev"],
            ],
        ),
    ],
)
def test_provision_installs_interpreter_then_builds_and_verifies_venv(
    tmp_path, checkout, make_interpreter, pkg_mgr, install_cmds
):
    base = "/usr/bin/python3.11"
    installed: List[bool] = []

    def which(name: str) -> Optional[str]:
        return base if name == "python3.11" and installed else None

    def install(argv: List[str]) -> subprocess.CompletedProcess:
        if "install" in argv:
            installed.append(True)
        return _done()

    runner = RecordingRunner(
        [(lambda a: a[0] == "sudo", install)] + _provision_rules(make_interpreter, base)
    )
    venv_dir = tmp_path / "venv-3.11"

    result = python_runtime.provision_runtime(
        checkout, venv_dir, pkg_mgr, run=runner, which=which
    )

    venv_python = str(venv_dir / "bin" / "python")
    assert result == venv_python
    assert runner.calls[: len(install_cmds)] == install_cmds
    assert [base, "-m", "venv", "--clear", str(venv_dir)] in runner.calls
    assert [
        venv_python,
        "-m",
        "pip",
        "install",
        "-c",
        str(checkout / "constraints" / "server-py311.txt"),
        "-e",
        f"{checkout}[cluster]",
    ] in (runner.calls)
    assert [venv_python, "-I", "-c", python_runtime.RUNTIME_IMPORTS] in runner.calls
    assert [venv_python, "-I", "-c", python_runtime.TOKENIZER_PROBE] in runner.calls
    assert [str(venv_dir / "bin" / "cidx"), "--version"] in runner.calls


def test_provision_reuses_an_existing_target_venv(tmp_path, checkout, make_interpreter):
    venv_dir = tmp_path / "venv-3.11"
    (venv_dir / "bin").mkdir(parents=True)
    (venv_dir / "bin" / "python").symlink_to(make_interpreter("3.11.9"))
    base = "/usr/bin/python3.11"
    runner = RecordingRunner(
        [(lambda a: a[:2] == ["sudo", "dnf"], _done())]
        + _provision_rules(make_interpreter, base)
    )

    python_runtime.provision_runtime(
        checkout, venv_dir, "dnf", run=runner, which=lambda n: base
    )

    assert not any("venv" in call for call in runner.calls)
    assert runner.calls[0] == [
        "sudo",
        "dnf",
        "install",
        "-y",
        "python3.11",
        "python3.11-devel",
    ]


@pytest.mark.parametrize(
    "pip_rc,cidx_rc,pkg_mgr,base,reason",
    [
        (1, 0, "dnf", "/usr/bin/python3.11", "pip install"),
        (0, 1, "dnf", "/usr/bin/python3.11", "cidx --version"),
        (0, 0, None, None, "no supported package manager"),
    ],
)
def test_provision_failures_raise(
    tmp_path, checkout, make_interpreter, pip_rc, cidx_rc, pkg_mgr, base, reason
):
    runner = RecordingRunner(
        [(lambda a: a[0] == "sudo", _done())]
        + _provision_rules(make_interpreter, base or "", pip_rc=pip_rc, cidx_rc=cidx_rc)
    )
    with pytest.raises(python_runtime.RuntimeProvisionError, match=reason):
        python_runtime.provision_runtime(
            checkout, tmp_path / "v", pkg_mgr, run=runner, which=lambda n: base
        )


def test_failed_package_install_raises_naming_the_package_manager(tmp_path, checkout):
    runner = RecordingRunner([(lambda a: a[0] == "sudo", _done(rc=1))])
    with pytest.raises(python_runtime.RuntimeProvisionError, match="dnf"):
        python_runtime.provision_runtime(
            checkout, tmp_path / "v", "dnf", run=runner, which=lambda n: None
        )


@pytest.mark.parametrize("fault", ["no file", "no function", "no constraints"])
def test_provision_without_readable_constraints_runs_no_command(
    tmp_path, checkout, fault
):
    source = checkout / "src/code_indexer/server/auto_update/release_install.py"
    named = source
    if fault == "no file":
        source.unlink()
    elif fault == "no function":
        source.write_text("")
    else:
        named = checkout / "constraints" / "server-py311.txt"
        named.unlink()
    runner = RecordingRunner([])

    with pytest.raises(python_runtime.RuntimeProvisionError, match=str(named)):
        python_runtime.provision_runtime(
            checkout, tmp_path / "v", "dnf", run=runner, which=lambda n: None
        )
    assert runner.calls == []


WORKING_TOKENIZER = """
from types import SimpleNamespace

class Tokenizer:
    @staticmethod
    def from_file(path):
        return Tokenizer()

    def no_truncation(self):
        pass

    def encode_batch(self, texts):
        return [SimpleNamespace(ids=text.split()) for text in texts]
"""


@pytest.mark.parametrize(
    "library,problem",
    [
        (None, None),
        (WORKING_TOKENIZER, None),
        (WORKING_TOKENIZER.replace("no_truncation", "disable_truncation"), "Voyage"),
        (
            WORKING_TOKENIZER.replace(
                "return Tokenizer()", "return 'cohere' not in path and Tokenizer()"
            ),
            "Cohere",
        ),
    ],
)
def test_tokenizer_probe_rejects_counts_the_seeded_tokenizers_did_not_produce(
    tmp_path, library, problem
):
    if library is not None:
        (tmp_path / "tokenizers.py").write_text(library)
    source = MODULE_PATH.parents[3]

    def with_library(cmd, timeout):
        # ^ why drop -I; isolated mode ignores PYTHONPATH, which carries the stand-in library
        plain = [part for part in cmd if part != "-I"]
        return python_runtime.run_command(
            ["/usr/bin/env", f"PYTHONPATH={tmp_path}:{source}", *plain], timeout
        )

    if problem is None:
        python_runtime.probe_tokenizers(sys.executable, with_library)
    else:
        with pytest.raises(python_runtime.RuntimeProvisionError, match=problem):
            python_runtime.probe_tokenizers(sys.executable, with_library)


def _select(tmp_path: Path, current: Path, pkg_mgr: str, env=None):
    repo = _make_checkout(tmp_path)
    (repo / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.9,<3.13"\n')
    return subprocess.run(
        [sys.executable, str(MODULE_PATH), "select", "--current", str(current)]
        + ["--repo", str(tmp_path / "repo"), "--venv", str(tmp_path / "venv")]
        + ["--pkg-mgr", pkg_mgr],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


def test_select_cli_keeps_a_supported_interpreter(tmp_path, make_interpreter):
    current = make_interpreter("3.11.9")
    result = _select(tmp_path, current, "dnf")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(current)
    assert not (tmp_path / "venv").exists()


def test_select_cli_fails_loudly_when_it_cannot_provision(tmp_path, make_interpreter):
    current = make_interpreter("3.9.25")
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    result = _select(tmp_path, current, "none", env={**os.environ, "PATH": str(empty)})
    assert result.returncode == 1
    assert result.stdout == ""
    assert "no supported package manager" in result.stderr


@pytest.mark.parametrize("explicit_search_path", [False, True])
def test_bare_effective_interpreter_uses_systemd_search_path(
    make_interpreter, monkeypatch, explicit_search_path
):
    unit_path_python = make_interpreter("3.12.7")
    updater_python = make_interpreter("3.11.9")
    systemd_python = make_interpreter("3.9.25")
    monkeypatch.setenv("PATH", str(updater_python.parent))
    output = (
        "LoadState=loaded\nFragmentPath=/etc/systemd/system/cidx-server.service\n"
        "ExecStart={ path=python ; argv[]=python -m uvicorn ; ignore_errors=no ; pid=0 }\n"
        f'Environment="PATH={unit_path_python.parent}"\n'
        f"User={os.geteuid()}\n"
        + (f"ExecSearchPath={systemd_python.parent}\n" if explicit_search_path else "")
    )
    runner = RecordingRunner(
        [
            (lambda a: a[:2] == ["systemctl", "show"], _done(out=output)),
            (
                lambda a: a == ["systemd-path", "search-binaries-default"],
                _done(out=str(systemd_python.parent)),
            ),
            (
                lambda a: a[-2:] == ["python", str(systemd_python.parent)],
                _done(out=str(systemd_python)),
            ),
            (lambda a: a[-1] == str(systemd_python), _done()),
        ]
    )
    unit = python_runtime.read_effective_unit("cidx-server.service", runner)

    assert unit.executable == str(systemd_python)
    assert unit.path == str(unit_path_python.parent)
    assert len(runner.calls) == (3 if explicit_search_path else 4)


def test_path_rewrite_refuses_unrepresentable_existing_assignment():
    original = '[Service]\nEnvironment="PATH=/quote\\"directory:/usr/bin"\n'
    with pytest.raises(ValueError, match="escaping"):
        python_runtime.prepend_unit_path(original, "/opt/venv/bin")


def _with_files(*files: "Tuple[str, bool]") -> python_runtime.EffectiveUnit:
    return python_runtime.EffectiveUnit(
        "/x/python",
        "/x/python",
        "/x",
        "svc",
        Path("/x.service"),
        (),
        environment_files=files,
    )


@pytest.mark.parametrize(
    "content,sets_path",
    [
        ("PATH=/a\n", True),
        ("  PATH = /a", True),
        ("PATH=", True),
        ("A='one\ntwo' \nPATH=/a\n", True),
        ('A="x\\"\ny"\nPATH=/a\n', True),
        # ^ external systemd 252 continues a comment over an escaped newline, 254 ends it; either reading refuses
        ("#a\\\nA='x\nPATH=/x\n'\n", True),
        ("#a\\\nPATH=/x\n", True),
        ("#a\\b\nB=1\n", False),
        ("PATH\nB=1\n", False),
        ("export PATH=/a\n", False),
        ("#PATH=/a\n ;PATH=/a\n", False),
        ("A=1 \\\nPATH=/a\n", False),
        ("A='one\nPATH=/a\n'\n", False),
        ('A="one\nPATH=/a\n"\n', False),
        ("MYPATH=/a\nPATHS=/a\nA=PATH=/a\n", False),
    ],
)
def test_assignment_follows_systemd_environment_file_rules(
    tmp_path, content, sets_path
):
    (tmp_path / "10-server.env").write_text(content)
    unit = _with_files((str(tmp_path / "*.env"), False))

    if sets_path:
        with pytest.raises(ValueError, match="10-server.env sets PATH"):
            python_runtime.require_unit_controls(
                unit, ["PATH"], python_runtime.run_command
            )
    else:
        python_runtime.require_unit_controls(unit, ["PATH"], python_runtime.run_command)


@pytest.mark.parametrize("optional", [True, False])
def test_absent_and_unreadable_environment_files_are_told_apart(tmp_path, optional):
    def check(pattern: Path) -> None:
        python_runtime.require_unit_controls(
            _with_files((str(pattern), optional)), ["PATH"], python_runtime.run_command
        )

    for absent in ("absent.env", "*.env", "absent/*.env", "*/absent.env"):
        if optional:
            check(tmp_path / absent)
        else:
            with pytest.raises(ValueError, match="is missing, so PATH cannot"):
                check(tmp_path / absent)

    # ^ why a directory and a symlink loop, not chmod 000; root reads any mode
    (tmp_path / "loop").symlink_to("loop")
    for pattern, named in ((".", ""), ("loop/*.env", "loop"), ("loop/a.env", "loop")):
        with pytest.raises(ValueError, match=f"cannot read {tmp_path / named}"):
            check(tmp_path / pattern)


def test_failed_check_reports_no_worker_output():
    secret = "example-value-that-must-not-appear"

    def failing(cmd, timeout):
        return subprocess.CompletedProcess(cmd, 1, secret, secret)

    with pytest.raises(python_runtime.RuntimeProvisionError) as error:
        python_runtime.require_unit_controls(
            _with_files(("/x.env", False)), ["PATH"], failing
        )
    assert "/x.env" in str(error.value)
    assert secret not in repr(error.value)
