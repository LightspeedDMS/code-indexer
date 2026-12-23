"""One-shot operator command that moves a 3.9 host to the supported runtime."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Tuple, Union

import pytest

from code_indexer.server.auto_update import python_bridge, python_runtime

SCRIPT = Path(python_bridge.__file__)
ACCOUNT = python_runtime.service_account(str(os.geteuid()))
TIMER = "cidx-auto-update.timer"


@pytest.fixture
def host(tmp_path, monkeypatch, make_interpreter):
    """Two units behind a `systemctl` on PATH, and a `sudo` that only drops its flags."""
    units: Path = tmp_path / "units"
    units.mkdir()
    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "systemctl").write_text(
        "#!/bin/sh\nfor name do :; done\n"
        'case "$*" in\n'
        f'*ActiveState*) cat "{units}/$name.state" 2>/dev/null || echo inactive;;\n'
        f'*) cat "{units}/$name";;\nesac\n'
    )
    (shims / "sudo").write_text(
        '#!/bin/sh\nwhile [ "$1" != "--" ]; do\n'
        '[ "$1" = "-u" ] && export AS_USER="$2"\nshift\ndone\nshift\nexec "$@"\n'
    )
    for shim in shims.iterdir():
        shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shims}:{os.environ['PATH']}")

    def install(
        server: Union[str, Path], updater: Union[str, Path], updater_extra: str = ""
    ) -> Path:
        for name, runtime in (("cidx-server", server), ("cidx-auto-update", updater)):
            python = runtime if isinstance(runtime, Path) else make_interpreter(runtime)
            (units / f"{name}.service").write_text(
                f"LoadState=loaded\nFragmentPath={units}/{name}.service\n"
                f"User={ACCOUNT.pw_name}\n"
                'Environment="PATH=/usr/bin" "CIDX_DATA_DIR=/srv/example data"'
                ' "HOME=/srv/example home"\n'
                f"ExecStart={{ path={python} ; argv[]={python} -m x ; "
                "ignore_errors=no ; pid=0 }\n"
                + (updater_extra if name == "cidx-auto-update" else "")
            )
        return units

    return install


class Operator:
    """What the bridge provisioned, and the runtime its second stage starts on."""

    def __init__(self, directory: Path) -> None:
        self.provisioned: List[Tuple[Path, Path, bool]] = []
        self.log = directory / "heal.log"
        self.outcome = directory / "heal-outcome"
        self.outcome.touch()
        self.python = directory / "new-runtime"
        self.python.write_text(
            '#!/bin/sh\nprintf "%s|%s|%s|%s\\n" "$AS_USER" "$HOME" "$CIDX_DATA_DIR" "$*"'
            f' >> "{self.log}"\n. "{self.outcome}"\n'
        )
        self.python.chmod(0o755)

    @property
    def heals(self) -> List[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def operator(monkeypatch, tmp_path) -> Operator:
    """Root on the target Python; the root-only provisioning is recorded."""
    calls = Operator(tmp_path)

    def provision(repo, venv, pkg_mgr, **kwargs):
        calls.provisioned.append((repo, venv, kwargs["reuse_live"]))
        return str(calls.python)

    monkeypatch.setattr(python_bridge.os, "geteuid", lambda: 0)
    monkeypatch.setattr(python_bridge.sys, "version_info", (3, 11, 9))
    monkeypatch.setattr(python_runtime, "provision_runtime", provision)
    return calls


def test_supported_units_are_a_no_op_even_while_the_timer_runs(host, operator, capsys):
    units = host("3.11.9", "3.10.4")
    (units / f"{TIMER}.state").write_text("active\n")

    assert python_bridge.main([]) == 0

    assert "nothing to do" in capsys.readouterr().out
    assert (operator.provisioned, operator.heals) == ([], [])


def test_an_unfinished_unit_transaction_is_not_a_no_op(host, operator):
    units = host("3.11.9", "3.11.9")
    python_runtime.unit_backup_path(units / "cidx-server.service").touch()

    assert python_bridge.main([]) == 0
    assert len(operator.heals) == 1


@pytest.mark.parametrize(
    "name,state", [(TIMER, "active"), ("cidx-auto-update.service", "activating")]
)
def test_a_running_updater_is_refused_before_provisioning(
    host, operator, capsys, name, state
):
    units = host("3.9.25", "3.9.25")
    (units / f"{name}.state").write_text(f"{state}\n")

    assert python_bridge.main([]) == 1

    assert f"{name} is {state}" in capsys.readouterr().err
    assert (operator.provisioned, operator.heals) == ([], [])


def test_the_heal_runs_on_the_new_runtime_as_the_updater_account(
    host, operator, capsys
):
    host("3.9.25", "3.9.25")

    assert python_bridge.main([]) == 0

    checkout = SCRIPT.resolve().parents[4]
    venv = Path(ACCOUNT.pw_dir) / python_runtime.VENV_RELATIVE_DIR
    assert operator.provisioned == [(checkout, venv, False)]
    # ^ why no name for root; root starts the second stage without sudo
    account = ACCOUNT.pw_name if ACCOUNT.pw_uid else ""
    assert operator.heals == [
        f"{account}|/srv/example home|/srv/example data|{SCRIPT.resolve()} --heal"
    ]
    assert f"systemctl start {TIMER}" in capsys.readouterr().out


@pytest.mark.parametrize("spelling", ["same path", "other name", "linked directory"])
def test_a_venv_a_supported_service_runs_from_is_only_verified(
    host, operator, monkeypatch, make_interpreter, tmp_path, spelling
):
    python = make_interpreter("3.11.9", name="venv")
    venv = python.parent.parent
    monkeypatch.setattr(python_runtime, "VENV_RELATIVE_DIR", venv)
    if spelling == "other name":
        python = python.with_name("python3")
        python.symlink_to("python")
    elif spelling == "linked directory":
        (tmp_path / "linked").symlink_to(venv)
        python = tmp_path / "linked/bin/python"
    host(python, "3.9.25")
    operator.outcome.write_text("exit 1\n")

    assert python_bridge.main([]) == 1

    assert operator.provisioned == [(SCRIPT.resolve().parents[4], venv, True)]


@pytest.mark.parametrize(
    "extra,named",
    [
        ("EnvironmentFiles={file} (ignore_errors=no)\n", "HOME"),
        ("EnvironmentFiles={file} (ignore_errors=no)\n", "CIDX_DATA_DIR"),
        ("UnsetEnvironment=HOME\n", "HOME"),
        ("UnsetEnvironment=CIDX_DATA_DIR\n", "CIDX_DATA_DIR"),
    ],
)
def test_an_updater_environment_the_bridge_cannot_reproduce_is_refused_first(
    host, operator, tmp_path, capsys, extra, named
):
    settings = tmp_path / "updater.env"
    settings.write_text(f"A=1\n{named}=/srv/not-shown\n")
    host("3.9.25", "3.9.25", extra.format(file=settings))

    assert python_bridge.main([]) == 1

    captured = capsys.readouterr()
    assert f"{named} to Environment=" in captured.err or (
        f"remove {named} from UnsetEnvironment=" in captured.err
    )
    assert (str(settings) in captured.err) is ("Files" in extra)
    assert "not-shown" not in captured.out + captured.err
    assert (operator.provisioned, operator.heals) == ([], [])


@pytest.mark.parametrize("denied", ["cidx-server", "cidx-auto-update"])
def test_both_accounts_must_be_able_to_read_the_checkout(
    host, operator, tmp_path, capsys, denied
):
    unit = host("3.9.25", "3.9.25") / f"{denied}.service"
    unit.write_text(
        unit.read_text().replace(f"User={ACCOUNT.pw_name}\n", "User=nobody\n")
    )
    sudo = tmp_path / "shims/sudo"
    sudo.write_text(
        '#!/bin/sh\ncase "$*" in *"-u nobody -- /usr/bin/test "*) exit 1;; esac\n'
        + sudo.read_text()
    )

    assert python_bridge.main([]) == 1

    assert f"nobody, the account of {denied}.service" in capsys.readouterr().err
    assert (operator.provisioned, operator.heals) == ([], [])


@pytest.mark.parametrize("unfinished", [True, False])
def test_a_failed_heal_reports_where_each_unit_stands(
    host, operator, tmp_path, capsys, unfinished
):
    unit = host("3.11.9", "3.9.25") / "cidx-server.service"
    moved = tmp_path / "moved"
    moved.write_text(unit.read_text())
    host("3.9.25", "3.9.25")
    backup = python_runtime.unit_backup_path(unit)
    leave = f'touch "{backup}"\n' if unfinished else ""
    operator.outcome.write_text(f'cp "{moved}" "{unit}"\n{leave}exit 1\n')

    assert python_bridge.main([]) == 1

    captured = capsys.readouterr()
    assert "py3.11.9/bin/python (Python 3.11.9)" in captured.err
    assert "py3.9.25/bin/python (Python 3.9.25)" in captured.err
    assert ("unfinished" in captured.err) is unfinished
    assert "systemctl start" not in captured.out


def test_a_failed_provisioning_exits_non_zero_and_names_what_failed(
    host, operator, monkeypatch, capsys
):
    host("3.9.25", "3.9.25")

    def refuse(*args, **kwargs):
        raise python_runtime.RuntimeProvisionError("pip install failed (rc=1)")

    monkeypatch.setattr(python_runtime, "provision_runtime", refuse)

    assert python_bridge.main([]) == 1

    captured = capsys.readouterr()
    assert "pip install failed" in captured.err
    assert "systemctl start" not in captured.out
    assert operator.heals == []


def test_the_command_starts_on_a_bare_system_python():
    result = subprocess.run(
        ["/usr/bin/python3", "-S", str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "Move both cidx services" in result.stdout


def test_the_command_refuses_an_operator_who_is_not_root(monkeypatch, capsys):
    monkeypatch.setattr(python_bridge.os, "geteuid", lambda: 65534)

    assert python_bridge.main([]) == 1
    assert "run this command as root" in capsys.readouterr().err


def test_heal_stage_runs_the_updaters_heal_under_the_deployment_lock(host, tmp_path):
    units = host("3.11.9", "3.11.9")
    data = tmp_path / "data"
    status = data / "python-runtime-status.json"
    lock = data / "cidx-auto-update.lock"

    def heal() -> "subprocess.CompletedProcess[str]":
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--heal"],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "CIDX_DATA_DIR": str(data),
                "SYSTEMD_UNIT_DIR": str(units),
            },
        )

    unlockable = heal()
    assert unlockable.returncode == 1
    assert f"No such file or directory: '{lock}'" in unlockable.stderr
    assert not data.exists()

    data.mkdir()
    status.write_text(json.dumps({"status": "failed", "failed_at": 9e12}))
    lock.write_text(str(os.getpid()))
    refused = heal()
    assert refused.returncode == 1
    assert "another deployment holds" in refused.stderr

    lock.unlink()
    healed = heal()
    assert healed.returncode == 0, healed.stderr
    assert json.loads(status.read_text()) == {"status": "ok"}
    assert not lock.exists()
