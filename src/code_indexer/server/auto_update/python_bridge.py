"""Move a host whose services run below the supported Python to a new runtime.

Run once by an operator, as root, from a checkout of the new release that is
separate from the live one:

    sudo python3.11 <new checkout>/src/code_indexer/server/auto_update/python_bridge.py

Procedure: docs/server/auto-update.md, "Python runtime".
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional, Sequence, Tuple

# ^ invariant only the standard library at import: the first stage runs on a system Python; test:test_the_command_starts_on_a_bare_system_python
if TYPE_CHECKING or __package__:
    from code_indexer.server.auto_update import python_runtime
else:
    import python_runtime

UPDATER_TIMER_NAME = "cidx-auto-update.timer"
SOURCE_ROOT = Path(__file__).resolve().parents[3]
CHECKOUT = SOURCE_ROOT.parent

_FAILURES = (
    python_runtime.RuntimeProvisionError,
    ValueError,
    OSError,
    KeyError,
    subprocess.TimeoutExpired,
)

logger = logging.getLogger("python-bridge")


def _require_idle_updater() -> None:
    for name in (UPDATER_TIMER_NAME, python_runtime.UPDATER_UNIT_NAME):
        result = python_runtime.run_command(
            ["systemctl", "show", "--property=ActiveState", "--value", name],
            python_runtime.SYSTEMD_OP_TIMEOUT_SECONDS,
        )
        state = result.stdout.strip()
        if result.returncode != 0 or state not in ("inactive", "failed"):
            raise ValueError(
                f"{name} is {state or 'in an unknown state'}; run 'systemctl stop "
                f"{UPDATER_TIMER_NAME}', wait for {python_runtime.UPDATER_UNIT_NAME} "
                "to finish, then run this command again"
            )


def _run_heal(cmd: Sequence[str]) -> int:
    return subprocess.run(cmd).returncode


def _require_readable_checkout(units: Sequence[python_runtime.EffectiveUnit]) -> None:
    for unit in units:
        readable = python_runtime.run_as_user(unit.user)(
            ["/usr/bin/test", "-r", str(CHECKOUT / "pyproject.toml")],
            python_runtime.PROBE_TIMEOUT_SECONDS,
        )
        if readable.returncode != 0:
            raise ValueError(
                f"{unit.user}, the account of {unit.fragment.name}, cannot read the "
                f"checkout {CHECKOUT}"
            )


def _provision_updater(
    updater: python_runtime.EffectiveUnit, home: str, supported: Sequence[str]
) -> str:
    venv = Path(home) / python_runtime.VENV_RELATIVE_DIR
    return python_runtime.provision_runtime(
        CHECKOUT,
        venv,
        python_runtime.detect_package_manager(),
        runtime_run=python_runtime.run_as_user(updater.user),
        reuse_live=python_runtime.runs_from_venv(
            supported, venv, python_runtime.run_command
        ),
    )


def _version(unit: python_runtime.EffectiveUnit) -> Tuple[int, ...]:
    return python_runtime.probe_interpreter_version(
        unit.executable, python_runtime.run_as_user(unit.user)
    )


def _describe_units() -> str:
    """What the units run now, for an operator whose heal did not succeed."""
    states = []
    pending = False
    try:
        for name in (python_runtime.SERVER_UNIT_NAME, python_runtime.UPDATER_UNIT_NAME):
            unit = python_runtime.read_effective_unit(name)
            version = python_runtime.format_version(_version(unit))
            states.append(f"{name} is set to {unit.executable} (Python {version})")
            pending |= python_runtime.unit_transaction_pending(unit.fragment.parent)
    except _FAILURES as e:
        states.append(f"the units could not be read afterwards: {e}")
    if pending:
        states.append(
            "a unit change is unfinished, and the next run of this command or of the "
            "updater completes or undoes it"
        )
    return "; ".join(states)


def _bridge() -> None:
    if os.geteuid() != 0:
        raise ValueError("run this command as root")
    running = ".".join(str(part) for part in sys.version_info[:2])
    if running != python_runtime.TARGET_PYTHON:
        raise ValueError(
            f"run this command with python{python_runtime.TARGET_PYTHON}, not {running}"
        )
    # ^ security the runtime account must not inherit a private working directory
    os.chdir("/")
    server = python_runtime.read_effective_unit(python_runtime.SERVER_UNIT_NAME)
    updater = python_runtime.read_effective_unit(python_runtime.UPDATER_UNIT_NAME)
    units = [server, updater]
    supported = [
        unit.executable
        for unit in units
        if python_runtime.is_bridge_ready(_version(unit))
    ]
    pending = any(
        python_runtime.unit_transaction_pending(unit.fragment.parent) for unit in units
    )
    if len(supported) == len(units) and not pending:
        print("Both services already run a supported Python: nothing to do.")
        return
    # ^ why refuse; the heal must use the data directory, and so the lock and marker, of the timer's own runs
    python_runtime.require_unit_controls(
        updater, ["HOME", "CIDX_DATA_DIR"], python_runtime.run_command
    )
    _require_readable_checkout(units)
    _require_idle_updater()
    account = python_runtime.service_account(updater.user)
    python = _provision_updater(updater, account.pw_dir, supported)
    data_dir = [f"CIDX_DATA_DIR={updater.data_dir}"] if updater.data_dir else []
    cmd: List[str] = [
        *python_runtime.service_user_prefix(updater.user),
        "/usr/bin/env",
        "-u",
        "CIDX_DATA_DIR",
        f"HOME={updater.home or account.pw_dir}",
        *data_dir,
        python,
        str(Path(__file__).resolve()),
        "--heal",
    ]
    if _run_heal(cmd) != 0:
        raise ValueError(
            f"the heal failed, see its messages above; {_describe_units()}"
        )
    print(
        "Both services are set to the supported Python; the server was not restarted.\n"
        f"Run 'systemctl start {UPDATER_TIMER_NAME}' to deploy the release, and keep "
        f"{CHECKOUT} until that deploy succeeds."
    )


def _heal() -> None:
    """Second stage: the updater's own heal, as its account, on the new runtime."""
    # ^ hazard keeping the script directory in sys.path[0] => its modules import twice, once as top-level names
    sys.path[0] = str(SOURCE_ROOT)
    from code_indexer.server.auto_update import run_once

    if not run_once.heal_python_runtime(CHECKOUT):
        raise ValueError("the Python runtime heal failed")


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="[python-bridge] %(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(
        description="Move both cidx services to the supported Python runtime."
    )
    parser.add_argument("--heal", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.heal:
            _heal()
        else:
            _bridge()
    except _FAILURES as e:
        print(f"python-bridge: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
