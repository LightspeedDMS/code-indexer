"""Python runtime bridge: the interpreter cidx-server must run on.

One implementation shared by ``scripts/install-cidx-server.sh`` (which runs
this file directly with the system ``python3`` before the package is
installed, so it imports the standard library only) and the auto-updater
(``DeploymentExecutor._ensure_python_runtime`` and its release preflight).
"""

from __future__ import annotations

# ^ invariant 3.9-parseable, standard library only: install-cidx-server.sh runs it with system python3; test:test_existing_installer_checks_with_the_outgoing_helper
import argparse
import importlib.util
import json
import logging
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

# ^ invariant the release after the bridge requires >= BRIDGE_MIN_PYTHON
BRIDGE_MIN_PYTHON: Tuple[int, int] = (3, 10)
TARGET_PYTHON = "3.11"
TARGET_INTERPRETER = f"python{TARGET_PYTHON}"
VENV_RELATIVE_DIR = Path(".cidx-python") / f"venv-{TARGET_PYTHON}"
DEFAULT_UNIT_PATH = "/usr/local/bin:/usr/bin:/usr/local/sbin:/usr/sbin"
VERSION_PROBE = "import platform; print(platform.python_version())"
HNSWLIB_PROBE = (
    "import hnswlib, sys; sys.exit(0 if hasattr(hnswlib.Index, "
    "'check_integrity') and hasattr(hnswlib.Index, 'repair_orphans') else 1)"
)
RUNTIME_PACKAGES: Dict[str, Tuple[str, ...]] = {
    "dnf": (TARGET_INTERPRETER, f"{TARGET_INTERPRETER}-devel"),
    "yum": (TARGET_INTERPRETER, f"{TARGET_INTERPRETER}-devel"),
    "apt": (
        TARGET_INTERPRETER,
        f"{TARGET_INTERPRETER}-venv",
        f"{TARGET_INTERPRETER}-dev",
    ),
}
SYSTEMD_OP_TIMEOUT_SECONDS = 120
PROBE_TIMEOUT_SECONDS = 60
PACKAGE_TIMEOUT_SECONDS = 900
VENV_TIMEOUT_SECONDS = 300

Runner = Callable[[Sequence[str], Optional[float]], "subprocess.CompletedProcess[str]"]
Which = Callable[[str], Optional[str]]

_BARE_COMMAND = re.compile(r"[A-Za-z0-9_-]+(?:[.+-][A-Za-z0-9_-]+)*")
SERVER_UNIT_NAME = "cidx-server.service"
UPDATER_UNIT_NAME = "cidx-auto-update.service"
MANAGED_UNIT_NAMES = (SERVER_UNIT_NAME, UPDATER_UNIT_NAME)

_UNIT_SAFE_PATH = re.compile(r"/[A-Za-z0-9._+/-]*")
_ENV_PREFIX = "Environment="
_PATH_PREFIX = 'Environment="PATH='
_EXEC_PREFIX = "ExecStart="


class RuntimeProvisionError(RuntimeError):
    """The supported interpreter could not be provisioned or verified."""


def run_command(
    cmd: Sequence[str], timeout: Optional[float]
) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def parse_version(text: str) -> Tuple[int, ...]:
    value = text.strip()
    if not re.fullmatch(r"\d+(?:\.\d+)*", value):
        raise ValueError(f"not a version: {text!r}")
    return tuple(int(part) for part in value.split("."))


def format_version(version: Sequence[int]) -> str:
    return ".".join(str(part) for part in version)


def _pip_wheel_command(python: str, project: str, wheel_dir: str) -> List[str]:
    return [
        python,
        "-m",
        "pip",
        "wheel",
        "--no-deps",
        "--quiet",
        "--disable-pip-version-check",
        "--wheel-dir",
        wheel_dir,
        project,
    ]


def require_installable(
    python: str, project: Path, wheel_dir: Path, run: Runner
) -> None:
    """Ask `python`'s own pip whether it can install the project tree.

    pip builds the project's metadata and enforces its Requires-Python, so no
    manifest is parsed here. `pip wheel` is used, not `install --dry-run`: it
    exists on every supported pip and is not blocked by PEP 668. Raises
    RuntimeProvisionError on any refusal or error."""
    # ^ why no timeout: building the metadata uses the same policy as deployment pip
    _run_checked(
        run,
        _pip_wheel_command(python, str(project), str(wheel_dir)),
        None,
        f"{python} cannot install the release",
    )


def is_bridge_ready(version: Sequence[int]) -> bool:
    return tuple(version[:2]) >= BRIDGE_MIN_PYTHON


def _edges(line: str) -> Tuple[str, str]:
    return line[: len(line) - len(line.lstrip())], line[len(line.rstrip("\r\n")) :]


def _service_lines(lines: List[str]) -> Tuple[int, List[int], List[int]]:
    """([Service] header, its Environment= lines, PATH lines after the last reset).

    An empty `Environment=` resets every earlier assignment. Raises ValueError
    for a line setting PATH in any shape but one `Environment="PATH=..."`:
    which value systemd applies is not something this rewrite decides."""
    header = -1
    environment: List[int] = []
    paths: List[int] = []
    in_service = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("["):
            in_service = stripped == "[Service]"
            header = i if in_service else header
            continue
        if not (in_service and stripped.startswith(_ENV_PREFIX)):
            continue
        environment.append(i)
        keys = [a.split("=", 1)[0] for a in shlex.split(stripped[len(_ENV_PREFIX) :])]
        if not keys:
            paths = []
        elif "PATH" in keys:
            if keys != ["PATH"] or not (
                stripped.startswith(_PATH_PREFIX) and stripped.endswith('"')
            ):
                raise ValueError(f"unsupported PATH assignment: {stripped}")
            paths.append(i)
    return header, environment, paths


def prepend_unit_path(
    unit_text: str,
    segment: str,
    *,
    move_to_front: bool = False,
    default_path: str = DEFAULT_UNIT_PATH,
) -> str:
    """Prepend an absolute segment to the unit's PATH assignment."""
    if not isinstance(unit_text, str) or not isinstance(segment, str):
        raise TypeError("content and local_bin must be str")
    if not _UNIT_SAFE_PATH.fullmatch(segment):
        raise ValueError(f"path not safe to write into a unit: {segment!r}")
    lines = unit_text.splitlines(keepends=True)
    header, environment, paths = _service_lines(lines)
    if header < 0:
        raise ValueError("unit has no [Service] section")
    if paths:
        i = paths[-1]
        value = lines[i].strip()[len(_PATH_PREFIX) : -1]
        if any(c in value for c in '"\\%$'):
            raise ValueError("unsupported escaping or expansion in unit PATH")
        entries = value.split(":")
        if not move_to_front and segment in entries:
            return unit_text
        entries = [segment] + [entry for entry in entries if entry != segment]
        indent, ending = _edges(lines[i])
        lines[i] = f'{indent}{_PATH_PREFIX}{":".join(entries)}"{ending}'
        return "".join(lines)
    anchor = (
        environment[-1]
        if environment
        else next(
            (
                i - 1
                for i in range(header + 1, len(lines))
                if lines[i].lstrip().startswith("[")
            ),
            len(lines) - 1,
        )
    )
    if not lines[anchor].endswith("\n"):
        lines[anchor] += "\n"
    if any(c in default_path for c in '"\\%$\r\n'):
        raise ValueError("unsupported escaping or expansion in default PATH")
    lines.insert(anchor + 1, f'{_PATH_PREFIX}{segment}:{default_path}"\n')
    return "".join(lines)


_COMMAND = re.compile(r'(?:"(/[A-Za-z0-9._+/ -]+)"|([A-Za-z0-9._+/-]+))(?=\s|$)')
_SHOW_EXEC = re.compile(
    r"\{ path=(.+?) ; argv\[\]=(.+?) ; ignore_errors=(?:yes|no) ; .* \}"
)


def render_executable(path: str) -> str:
    if not re.fullmatch(r"/[A-Za-z0-9._+/ -]+", path):
        raise ValueError(f"unsupported systemd executable path: {path!r}")
    return f'"{path}"' if " " in path else path


def _exec_directives(unit_text: str) -> List[Tuple[int, str]]:
    in_service = False
    directives = []
    for i, raw in enumerate(unit_text.splitlines()):
        line = raw.strip()
        if line.startswith("["):
            in_service = line == "[Service]"
        elif in_service and re.match(r"ExecStart[ \t]*=", line):
            directives.append((i, line.split("=", 1)[1].lstrip()))
    return directives


def _single_exec(unit_text: str) -> Tuple[int, str, re.Match[str]]:
    commands = [(i, value) for i, value in _exec_directives(unit_text) if value]
    if len(commands) != 1:
        raise ValueError("unit must have one ExecStart command")
    i, value = commands[0]
    match = _COMMAND.match(value)
    if match is None or value.endswith("\\"):
        raise ValueError("unsupported ExecStart command syntax")
    return i, value, match


def exec_start_interpreter(unit_text: str) -> str:
    _, _, match = _single_exec(unit_text)
    return match.group(1) or match.group(2)


def rewrite_exec_start(unit_text: str, python: str) -> str:
    lines = unit_text.splitlines(keepends=True)
    i, value, match = _single_exec(unit_text)
    indent, ending = _edges(lines[i])
    lines[i] = (
        f"{indent}{_EXEC_PREFIX}{render_executable(python)}{value[match.end() :]}{ending}"
    )
    return "".join(lines)


def rewrite_server_unit(unit_text: str, venv_python: str) -> str:
    moved = rewrite_exec_start(unit_text, venv_python)
    return prepend_unit_path(moved, str(Path(venv_python).parent), move_to_front=True)


@dataclass(frozen=True)
class EffectiveUnit:
    executable: str
    command: str
    path: Optional[str]
    user: str
    fragment: Path
    drop_ins: Tuple[Path, ...]
    # ^ invariant variable names UnsetEnvironment= or PassEnvironment= decide instead of Environment=
    external_names: Tuple[str, ...] = ()
    main_pid: int = 0
    environment_files: Tuple[Tuple[str, bool], ...] = ()
    home: Optional[str] = None
    data_dir: Optional[str] = None


def executable_as(executable: str, run: Runner) -> bool:
    return (
        run(
            ["/bin/sh", "-c", 'test -f "$1" && test -x "$1"', "sh", executable],
            PROBE_TIMEOUT_SECONDS,
        ).returncode
        == 0
    )


def resolve_bare_command(command: str, search_path: str, run: Runner) -> str:
    if not _BARE_COMMAND.fullmatch(command):
        raise ValueError(f"unsupported bare ExecStart command {command!r}")
    if not all(_UNIT_SAFE_PATH.fullmatch(entry) for entry in search_path.split(":")):
        raise ValueError("non-absolute executable search path entry")
    result = run(
        [
            "/usr/bin/python3",
            "-I",
            "-c",
            "import shutil, sys; print(shutil.which(sys.argv[1], path=sys.argv[2]) or '')",
            command,
            search_path,
        ],
        PROBE_TIMEOUT_SECONDS,
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def systemd_search_path(run: Runner = run_command) -> str:
    return _run_checked(
        run,
        ["systemd-path", "search-binaries-default"],
        PROBE_TIMEOUT_SECONDS,
        "read systemd executable search path",
    ).stdout.strip()


def read_effective_unit(service: str, run: Runner = run_command) -> EffectiveUnit:
    properties = (
        "LoadState",
        "ExecStart",
        "Environment",
        "EnvironmentFiles",
        "UnsetEnvironment",
        "PassEnvironment",
        "User",
        "FragmentPath",
        "DropInPaths",
        "ExecSearchPath",
        "MainPID",
    )
    result = _run_checked(
        run,
        [
            "systemctl",
            "show",
            "--full",
            "--no-pager",
            *(f"--property={key}" for key in properties),
            service,
        ],
        SYSTEMD_OP_TIMEOUT_SECONDS,
        f"read effective {service}",
    )
    properties_shown = [
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    ]
    values = {key: value for key, value in properties_shown}
    if values.get("LoadState") != "loaded" or not values.get("FragmentPath"):
        raise ValueError(f"{service} has no loaded unit")
    matches = list(_SHOW_EXEC.finditer(values.get("ExecStart", "")))
    if (
        len(matches) != 1
        or values["ExecStart"].count("{ path=") != 1
        or matches[0].group() != values["ExecStart"].strip()
    ):
        raise ValueError(f"{service} must have one supported effective ExecStart")
    command = matches[0].group(1)
    environment = dict(
        item.split("=", 1)
        for item in shlex.split(values.get("Environment", ""))
        if "=" in item
    )
    path = environment.get("PATH")
    external = {
        item.split("=", 1)[0]
        for item in shlex.split(values.get("UnsetEnvironment", ""))
    }
    external.update(
        name
        for name in values.get("PassEnvironment", "").split()
        if name not in environment
    )
    user = values.get("User") or "root"
    try:
        as_user = run_as_user(user, run)
    except KeyError as e:
        raise ValueError(f"{service} names an unknown user: {user}") from e
    executable = command
    if not command.startswith("/"):
        # ^ external systemd.exec(5): a bare command uses ExecSearchPath= or the compiled default
        search_path = values.get("ExecSearchPath") or systemd_search_path(run)
        try:
            executable = resolve_bare_command(command, search_path, as_user)
        except ValueError as e:
            raise ValueError(f"{service}: {e}") from e
    render_executable(executable)
    if not executable_as(executable, as_user):
        raise ValueError(
            f"{service} interpreter {executable} is not executable as {user}"
        )
    return EffectiveUnit(
        executable,
        command,
        path,
        user,
        Path(values["FragmentPath"]),
        tuple(Path(item) for item in shlex.split(values.get("DropInPaths", ""))),
        tuple(sorted(external)),
        int(values.get("MainPID") or 0),
        # ^ external systemctl show prints one EnvironmentFiles= line per file
        tuple(
            _environment_file(value)
            for key, value in properties_shown
            if key == "EnvironmentFiles" and value
        ),
        environment.get("HOME"),
        environment.get("CIDX_DATA_DIR"),
    )


def _environment_file(shown: str) -> Tuple[str, bool]:
    path, marker, ignore_errors = shown.rpartition(" (ignore_errors=")
    return (path, ignore_errors == "yes)") if marker else (shown, False)


# ^ security the worker prints file names, variable names and reasons only; the files hold API keys; test:test_failed_check_reports_no_worker_output
# ^ external states follow systemd parse_env_file_internal; an escaped newline continues a comment before v254 and ends it since; both readings are checked
_ENVIRONMENT_FILE_WORKER = r"""
import glob
import json
import os
import sys

def assigned(text, names, comment_continues):
    state, key = "line", ""
    for char in text:
        newline = char in "\r\n"
        if state == "line":
            if char in "#;":
                state = "comment"
            elif not char.isspace():
                state, key = "key", char
        elif state == "key":
            if newline:
                state = "line"
            elif char == "=":
                if key.rstrip(" \t") in names:
                    return key.rstrip(" \t")
                state = "before"
            else:
                key += char
        elif state in ("before", "value"):
            if newline:
                state = "line"
            elif char == "\\":
                state = "escape"
            elif state == "before" and char in "\"'":
                state = char
            elif char not in " \t":
                state = "value"
        elif state == "escape":
            state = "value"
        elif state == "comment":
            if newline:
                state = "line"
            elif char == "\\" and comment_continues:
                state = "comment escape"
        elif state == "comment escape":
            state = "comment"
        elif state == "quoted escape":
            state = '"'
        elif char == state:
            state = "before"
        elif state == '"' and char == "\\":
            state = "quoted escape"
    return None

def expand(pattern):
    # ^ hazard glob.glob alone reports an unlistable directory as no match
    if not glob.has_magic(pattern):
        return [pattern]
    parent, name = os.path.split(pattern)
    found = []
    for directory in expand(parent):
        path = os.path.join(directory, name)
        try:
            if glob.has_magic(name):
                os.listdir(directory)
                found += glob.glob(os.path.join(glob.escape(directory), name))
            else:
                os.lstat(path)
                found.append(path)
        except (FileNotFoundError, NotADirectoryError):
            pass
    return sorted(found)

def problem(pattern, optional, names):
    path = pattern
    try:
        paths = expand(pattern)
        if not paths and not optional:
            return pattern, "missing", None
        for path in paths:
            try:
                with open(path, encoding="latin-1", newline="") as stream:
                    text = stream.read()
            except FileNotFoundError:
                if not optional:
                    return path, "missing", None
                continue
            name = assigned(text, names, True) or assigned(text, names, False)
            if name:
                return path, "sets", name
    except OSError as e:
        return e.filename or path, os.strerror(e.errno or 0), None
    return None

files, names = map(json.loads, sys.argv[1:])
found = (problem(*item, names) for item in files)
print(json.dumps(next((item for item in found if item), None)))
"""


def require_unit_controls(
    unit: EffectiveUnit, names: Sequence[str], run: Runner
) -> None:
    """Raise unless the unit's Environment= decides what the service gets for `names`.

    `run` needs the privileges that read the unit's environment files."""
    unit_name = unit.fragment.name
    for name in names:
        if name in unit.external_names:
            raise ValueError(
                f"{unit_name}: {name} can be overridden outside Environment=: remove "
                f"{name} from UnsetEnvironment= and PassEnvironment="
            )
    if not unit.environment_files:
        return
    wanted = " and ".join(names)
    files = ", ".join(path for path, _ in unit.environment_files)
    result = run(
        [
            "/usr/bin/python3",
            "-I",
            "-c",
            _ENVIRONMENT_FILE_WORKER,
            json.dumps(unit.environment_files),
            json.dumps(list(names)),
        ],
        SYSTEMD_OP_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise RuntimeProvisionError(
            f"{unit_name}: cannot check whether environment files set {wanted} "
            f"(rc={result.returncode}): {files}"
        )
    found = json.loads(result.stdout)
    if found is None:
        return
    path, reason, name = found
    if reason == "sets":
        raise ValueError(
            f"{unit_name}: environment file {path} sets {name}, which overrides the "
            f"unit; move {name} to Environment= in the unit or delete it from the file"
        )
    if reason == "missing":
        raise ValueError(
            f"{unit_name}: environment file {path} is missing, so {wanted} cannot be "
            "checked; create it or remove its EnvironmentFile= line"
        )
    raise ValueError(
        f"{unit_name}: cannot read {path} to check whether an environment file sets "
        f"{wanted}: {reason}"
    )


def verify_editable_exec(
    unit: EffectiveUnit, content: str, read: Callable[[Path], Optional[str]]
) -> None:
    if unit.command != exec_start_interpreter(content):
        raise ValueError(
            f"effective ExecStart differs from {unit.fragment}; review systemd drop-ins"
        )
    for path in unit.drop_ins:
        drop_in = read(path)
        if drop_in is None or _exec_directives(drop_in):
            raise ValueError(f"review ExecStart override in {path}")


def service_account(user: str) -> pwd.struct_passwd:
    return pwd.getpwuid(int(user)) if user.isdecimal() else pwd.getpwnam(user)


def service_user_prefix(user: str) -> List[str]:
    account = service_account(user)
    if account.pw_uid == os.geteuid():
        return []
    return ["sudo", "-n", "-H", "-u", account.pw_name, "--"]


def run_as_user(user: str, run: Runner = run_command) -> Runner:
    prefix = service_user_prefix(user)
    if not prefix:
        return run

    def as_user(
        cmd: Sequence[str], timeout: Optional[float]
    ) -> subprocess.CompletedProcess[str]:
        return run([*prefix, *cmd], timeout)

    return as_user


@dataclass(frozen=True)
class PackageOwner:
    directory: str
    uid: int
    name: str


# ^ invariant run without -I; isolated mode hides the user site
_PACKAGE_DIRECTORY_PROBE = """
import json, os, site, sys, sysconfig
from importlib import metadata

if sys.prefix != sys.base_prefix:
    directory = sysconfig.get_path("purelib")
else:
    user_site = [site.getusersitepackages()] if site.ENABLE_USER_SITE else []
    directory = next(
        (
            path
            for path in user_site + site.getsitepackages()
            if any(True for _ in metadata.distributions(name="code-indexer", path=[path]))
        ),
        None,
    )
if directory is None:
    sys.exit("code-indexer is not installed in the user site or the system site-packages")
print(json.dumps({"directory": directory, "uid": os.stat(directory).st_uid}))
"""


def package_owner(python: str, run: Runner) -> PackageOwner:
    """Owner of the directory holding the packages of `python`'s environment.

    `run` runs as the account that uses the environment, so a user install is
    found in that account's home."""
    what = f"cannot tell who owns the environment of {python}"
    result = _run_checked(
        run, [python, "-c", _PACKAGE_DIRECTORY_PROBE], PROBE_TIMEOUT_SECONDS, what
    )
    try:
        found = json.loads(result.stdout)
        uid = int(found["uid"])
        return PackageOwner(str(found["directory"]), uid, pwd.getpwuid(uid).pw_name)
    except (ValueError, KeyError, TypeError) as e:
        raise RuntimeProvisionError(f"{what}: {e}") from e


def require_root_environment(python: str, owner: PackageOwner) -> None:
    """Raise unless root owns both the packages and the interpreter's directory.

    `owner` was reported by a process of another account, which could name any
    directory; a pip run as root must not rest on that answer alone."""
    for directory in (owner.directory, str(Path(python).parent)):
        try:
            uid = os.stat(directory).st_uid
        except OSError as e:
            raise RuntimeProvisionError(
                f"cannot confirm that root owns {directory}, so pip does not run as "
                f"root for {python}: {e.strerror}"
            ) from e
        if uid != 0:
            raise RuntimeProvisionError(
                f"{directory} does not belong to root, so pip does not run as root for "
                f"{python}; give the interpreter and its packages one owner"
            )


# ^ why not any mention of a refusal; warnings, compiler notes and a git remote's publickey refusal do not end an install
_FATAL_PERMISSION_LINE = re.compile(
    r"^\s*(?:ERROR:|error:|PermissionError:).*"
    r"(?:\[Errno 13\]|Permission denied(?! \()).*",
    re.MULTILINE,
)
MAX_REFUSAL_LINES = 5


def is_permission_failure(stderr: str) -> bool:
    return _FATAL_PERMISSION_LINE.search(stderr) is not None


def permission_failure_text(stderr: str) -> str:
    lines = [m.group().strip() for m in _FATAL_PERMISSION_LINE.finditer(stderr)]
    shown = lines[:MAX_REFUSAL_LINES]
    if len(lines) > len(shown):
        shown.append(f"({len(lines) - len(shown)} more like these)")
    return "\n".join(shown)


_UNIT_BACKUP_SUFFIX = ".python-runtime-backup"


def unit_backup_path(path: Path) -> Path:
    return path.with_name(f".{path.name}{_UNIT_BACKUP_SUFFIX}")


def unit_commit_path(unit_dir: Path) -> Path:
    return unit_dir / ".cidx-python-runtime-committed"


def unit_transaction_pending(unit_dir: Path) -> bool:
    return unit_commit_path(unit_dir).exists() or any(
        unit_backup_path(unit_dir / name).exists() for name in MANAGED_UNIT_NAMES
    )


def unit_file_transaction(unit_dir: Path) -> str:
    """Source of the root worker; it acts only on the two managed unit files."""
    allowed = sorted(str(unit_dir / name) for name in MANAGED_UNIT_NAMES)
    return (
        f"BACKUP_SUFFIX = {_UNIT_BACKUP_SUFFIX!r}\nALLOWED = {allowed!r}\n"
        f"COMMITTED = {str(unit_commit_path(unit_dir))!r}\n"
        + _UNIT_FILE_TRANSACTION_BODY
    )


# ^ invariant the privileged worker handles the two unit files only; it does not import the checkout
_UNIT_FILE_TRANSACTION_BODY = r"""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

action = sys.argv[1]
if action not in ("publish", "restore", "commit", "accept"):
    raise ValueError(f"unknown unit file operation: {action}")
payload = json.load(sys.stdin)
if not isinstance(payload, dict) or not payload:
    raise ValueError("expected a map of unit files")
for path, content in payload.items():
    if path not in ALLOWED or not isinstance(content, str):
        raise ValueError(f"refusing unit file outside the managed set: {path!r}")
files = {Path(path): content for path, content in payload.items()}
directories = {path.parent for path in files}
staged = {}
committed = Path(COMMITTED)

def backup(path):
    return path.with_name("." + path.name + BACKUP_SUFFIX)

def sync_directories():
    for directory in directories:
        fd = os.open(directory, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

backups = [backup(Path(path)) for path in ALLOWED]
try:
    if action == "publish":
        if committed.exists() or any(path.exists() for path in backups):
            raise ValueError("a unit transaction is already pending")
        for path, content in files.items():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"expected a regular unit file: {path}")
            fd, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
            staged[path] = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                os.fchown(stream.fileno(), info.st_uid, info.st_gid)
                os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        for path in files:
            os.link(path, backup(path), follow_symlinks=False)
        sync_directories()
        for path, candidate in staged.items():
            candidate.replace(path)
    elif action == "restore" and not committed.exists():
        for path in files:
            previous = backup(path)
            if previous.exists():
                fd, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
                os.close(fd)
                candidate = staged[path] = Path(name)
                candidate.unlink()
                os.link(previous, candidate, follow_symlinks=False)
                candidate.replace(path)
    elif action == "commit":
        with committed.open("xb") as marker:
            os.fsync(marker.fileno())
    elif action == "accept":
        if not committed.exists():
            raise ValueError("unit transaction has not been committed")
        for path in backups:
            path.unlink(missing_ok=True)
        sync_directories()
        committed.unlink()
finally:
    for candidate in staged.values():
        candidate.unlink(missing_ok=True)
    sync_directories()
"""


STDERR_TAIL_CHARS = 500


def _run_checked(
    run: Runner, cmd: List[str], timeout: Optional[float], what: str
) -> "subprocess.CompletedProcess[str]":
    try:
        result = run(cmd, timeout)
    except subprocess.TimeoutExpired as e:
        raw = e.stderr or ""
        text = raw.decode(errors="replace") if isinstance(raw, bytes) else raw
        raise RuntimeProvisionError(
            f"{what} timed out after {timeout}s: {text.strip()[-STDERR_TAIL_CHARS:]}"
        ) from e
    except OSError as e:
        raise RuntimeProvisionError(f"{what} could not run: {e}") from e
    if result.returncode != 0:
        tail = (result.stderr or "").strip()[-STDERR_TAIL_CHARS:]
        raise RuntimeProvisionError(f"{what} failed (rc={result.returncode}): {tail}")
    return result


def same_python_environment(first: str, second: str, run: Runner) -> bool:
    if first == second:
        return True
    # ^ invariant distinct venvs may symlink to the same system Python
    check = """
from pathlib import Path
import sys
first, second = map(Path, sys.argv[1:])
same = first.resolve() == second.resolve() and (
    first.parent.resolve() == second.parent.resolve()
    or not any((p.parent.parent / "pyvenv.cfg").is_file() for p in (first, second))
)
print(int(same))
"""
    return (
        _run_checked(
            run,
            ["/usr/bin/python3", "-I", "-c", check, first, second],
            PROBE_TIMEOUT_SECONDS,
            "compare Python environments",
        ).stdout.strip()
        == "1"
    )


def runs_from_venv(executables: Sequence[str], venv_dir: Path, run: Runner) -> bool:
    """Whether a service on a supported Python runs from `venv_dir`.

    Such a venv is live: verify it (`reuse_live`), never install into it."""
    python = str(venv_dir / "bin/python")
    return any(same_python_environment(item, python, run) for item in executables)


def probe_interpreter_version(python: str, run: Runner) -> Tuple[int, ...]:
    result = _run_checked(
        run,
        [python, "-I", "-c", VERSION_PROBE],
        PROBE_TIMEOUT_SECONDS,
        f"{python} version probe",
    )
    try:
        return parse_version(result.stdout)
    except ValueError as e:
        raise RuntimeProvisionError(f"{python} reported no version: {e}") from e


def running_version(
    unit: EffectiveUnit, run: Runner = run_command
) -> Optional[Tuple[int, ...]]:
    if unit.main_pid <= 0:
        return None
    # ^ why /proc/<pid>/exe: it runs the binary the process started from, even after an upgrade
    # ^ security only the process owner (or root) may open /proc/<pid>/exe; probe as the service user
    return probe_interpreter_version(
        f"/proc/{unit.main_pid}/exe", run_as_user(unit.user, run)
    )


def stale_running_version(
    running: Optional[Tuple[int, ...]], configured: Sequence[int]
) -> Optional[Tuple[int, ...]]:
    # ^ why major.minor: a patch upgrade of the same interpreter needs no restart before deploying
    if running is not None and running[:2] != tuple(configured[:2]):
        return running
    return None


def detect_package_manager(which: Which = shutil.which) -> Optional[str]:
    for name, command in (("dnf", "dnf"), ("yum", "yum"), ("apt", "apt-get")):
        if which(command):
            return name
    return None


def _install_interpreter(pkg_mgr: Optional[str], run: Runner) -> None:
    packages = RUNTIME_PACKAGES.get(pkg_mgr or "")
    if packages is None:
        raise RuntimeProvisionError(
            f"{TARGET_INTERPRETER} prerequisites are required and no supported package manager was "
            f"found (got {pkg_mgr!r})"
        )
    if pkg_mgr == "apt":
        _run_checked(
            run,
            ["sudo", "apt-get", "update", "-qq"],
            PACKAGE_TIMEOUT_SECONDS,
            "apt-get update",
        )
        cmd = ["sudo", "apt-get", "install", "-y", *packages]
    else:
        cmd = ["sudo", str(pkg_mgr), "install", "-y", *packages]
    _run_checked(
        run, cmd, PACKAGE_TIMEOUT_SECONDS, f"{pkg_mgr} install {' '.join(packages)}"
    )


def _is_target_version(version: Sequence[int]) -> bool:
    return format_version(version[:2]) == TARGET_PYTHON


def _is_target_venv(venv_python: Path, run: Runner) -> bool:
    if not executable_as(str(venv_python), run):
        return False
    try:
        version = probe_interpreter_version(str(venv_python), run)
    except RuntimeProvisionError as e:
        logger.warning(f"Existing venv interpreter unusable, rebuilding it: {e}")
        return False
    return _is_target_version(version)


def _distro_executable(command: str) -> Optional[str]:
    return shutil.which(command, path="/usr/bin:/bin")


def _base_interpreter(pkg_mgr: Optional[str], run: Runner, which: Which) -> str:
    _install_interpreter(pkg_mgr, run)
    base = which(TARGET_INTERPRETER)
    if base is None:
        raise RuntimeProvisionError(
            f"{TARGET_INTERPRETER} not found after installing it with {pkg_mgr}"
        )
    return base


RUNTIME_IMPORTS = (
    "import os, tempfile; "
    "scratch = tempfile.TemporaryDirectory(); "
    "os.environ.update(HOME=scratch.name, CIDX_DATA_DIR=scratch.name, CIDX_SERVER_DATA_DIR=scratch.name); "
    "import uvicorn; from code_indexer.server.app import app; "
    "from code_indexer.server.auto_update.run_once import main"
)


def smoke_import(python: str, run: Runner) -> None:
    """Import the server app and the auto-updater entry with `python`."""
    _run_checked(
        run,
        [python, "-I", "-c", RUNTIME_IMPORTS],
        PROBE_TIMEOUT_SECONDS,
        f"{python} import of the server app and auto-updater",
    )


# ^ why seeded files in a scratch HOME; both tokenizers then load offline, and a fallback count cannot equal the seeded one
TOKENIZER_PROBE = r"""
import json, os, sys, tempfile
from importlib import metadata
from pathlib import Path

WORD = "seededtokenizerprobeword"
with tempfile.TemporaryDirectory() as home:
    os.environ.update(HOME=home, HF_HOME=home + "/hf", HF_HUB_OFFLINE="1")
    seeds = (
        "hf/hub/models--voyageai--voyage-code-3/snapshots/seeded",
        ".cache/cidx/tokenizers/cohere-embed-v4.0",
    )
    for seed in seeds:
        path = Path(home, seed, "tokenizer.json")
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({
            "version": "1.0",
            "added_tokens": [],
            "pre_tokenizer": {"type": "Whitespace"},
            "model": {
                "type": "WordLevel",
                "vocab": {"[UNK]": 0, WORD: 1},
                "unk_token": "[UNK]",
            },
        }))
    from code_indexer.services.embedded_cohere_tokenizer import count_tokens
    from code_indexer.services.embedded_voyage_tokenizer import VoyageTokenizer

    texts = [WORD + " " + WORD]
    counters = (
        ("Voyage", lambda: VoyageTokenizer.count_tokens(texts, "voyage-code-3")),
        ("Cohere", lambda: count_tokens(texts, "embed-v4.0")),
    )
    library = "tokenizers " + metadata.version("tokenizers")
    for name, count in counters:
        try:
            found = count()
        except Exception as e:
            sys.exit(f"{library}: {name} cannot use a cached tokenizer: {type(e).__name__}: {e}")
        if found != 2:
            sys.exit(f"{library}: {name} counted {found} tokens where its tokenizer gives 2")
"""


def probe_tokenizers(python: str, run: Runner) -> None:
    """Count tokens with both embedded tokenizers in `python`'s environment."""
    _run_checked(
        run,
        [python, "-I", "-c", TOKENIZER_PROBE],
        PROBE_TIMEOUT_SECONDS,
        f"{python} token counting with its installed tokenizers package",
    )


def verify_runtime(python: str, run: Runner) -> None:
    smoke_import(python, run)
    probe_tokenizers(python, run)
    cli = [str(Path(python).with_name("cidx")), "--version"]
    _run_checked(run, cli, PROBE_TIMEOUT_SECONDS, "cidx --version")
    version = probe_interpreter_version(python, run)
    if not _is_target_version(version):
        raise RuntimeProvisionError(
            f"{python} is Python {format_version(version)}, not {TARGET_PYTHON}"
        )


def _constraint_args(repo: Path) -> List[str]:
    """pip's constraint arguments, from the release_install.py of `repo`."""
    # ^ why load by path from `repo`, not import; install-cidx-server.sh runs this file as a lone copy
    source = repo / "src/code_indexer/server/auto_update/release_install.py"
    try:
        spec = importlib.util.spec_from_file_location("cidx_release_install", source)
        if spec is None or spec.loader is None:
            raise ImportError("no loader for it")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        option, constraints = module.constraint_args(repo)
    except Exception as e:
        raise RuntimeProvisionError(
            f"cannot read the dependency constraints from {source}: {e}"
        ) from e
    if not Path(constraints).is_file():
        raise RuntimeProvisionError(f"constraints file {constraints} is missing")
    return [option, constraints]


def provision_runtime(
    repo: Path,
    venv_dir: Path,
    pkg_mgr: Optional[str],
    run: Runner = run_command,
    which: Which = _distro_executable,
    runtime_run: Optional[Runner] = None,
    reuse_live: bool = False,
) -> str:
    """Build and verify a TARGET_PYTHON venv holding the package from `repo`.

    Returns the venv's python. Idempotent: an existing venv of the target
    version is reused. Raises RuntimeProvisionError on any failure; it never
    touches a unit file."""
    constraints = _constraint_args(repo)
    base = _base_interpreter(pkg_mgr, run, which)
    run = runtime_run or run
    python = str(venv_dir / "bin" / "python")
    if reuse_live:
        verify_runtime(python, run)
        return python
    if not _is_target_venv(venv_dir / "bin" / "python", run):
        create = [base, "-m", "venv", "--clear"]
        _run_checked(
            run, create + [str(venv_dir)], VENV_TIMEOUT_SECONDS, "venv creation"
        )
    # ^ why no timeout: native dependency builds use the same policy as deployment pip
    pip = [python, "-m", "pip", "install", *constraints, "-e", f"{repo}[cluster]"]
    _run_checked(run, pip, None, "pip install")
    verify_runtime(python, run)
    return python


def check_release_archive(archive: Path, units: Sequence[EffectiveUnit]) -> None:
    # ^ security pass the archive on stdin into a private workspace owned by the unit account
    script = """
set -eu
umask 077
scratch=$(mktemp -d /tmp/cidx-wheel-XXXXXXXX)
trap 'rm -rf -- "$scratch"' EXIT
trap 'exit 1' HUP INT TERM
cd "$scratch"
mkdir project wheels
tar -xf - -C project
export TMPDIR="$scratch" PIP_NO_CACHE_DIR=1
"$@" </dev/null
"""
    for user, python in dict.fromkeys((unit.user, unit.executable) for unit in units):
        with archive.open("rb") as stream:

            def run(
                cmd: Sequence[str], timeout: Optional[float]
            ) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    cmd, stdin=stream, capture_output=True, text=True, timeout=timeout
                )

            _run_checked(
                run_as_user(user, run),
                [
                    "/bin/sh",
                    "-c",
                    script,
                    "sh",
                    *_pip_wheel_command(python, "./project", "./wheels"),
                ],
                None,
                f"{python} as {user} cannot install the release",
            )


def require_installable_now(python: str, project: Path, run: Runner) -> None:
    with tempfile.TemporaryDirectory(prefix="cidx-pip-check-") as scratch:
        require_installable(python, project, Path(scratch), run)


def select_interpreter(
    current: str,
    repo: Path,
    venv_dir: Path,
    pkg_mgr: Optional[str],
    run: Runner = run_command,
    which: Which = shutil.which,
) -> str:
    """Absolute path of `current` when it is >= BRIDGE_MIN_PYTHON and its pip
    accepts the repo, else a provisioned TARGET_PYTHON venv (checked the same way)."""
    found = current if "/" in current else which(current)
    if found is not None:
        resolved = str(Path(found).absolute())
        try:
            if is_bridge_ready(probe_interpreter_version(resolved, run)):
                require_installable_now(resolved, repo, run)
                return resolved
        except RuntimeProvisionError as e:
            logger.warning(f"Current interpreter not usable, provisioning: {e}")
    provisioned = provision_runtime(repo, venv_dir, pkg_mgr, run=run)
    require_installable_now(provisioned, repo, run)
    return provisioned


# ^ coupled scripts/install-cidx-server.sh restarts cidx-server on this exit code
RESTART_SERVER_EXIT = 3


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="[python-runtime] %(levelname)s %(message)s",
    )
    parser = argparse.ArgumentParser(description="Select the cidx-server interpreter.")
    commands = parser.add_subparsers(dest="command", required=True)
    select = commands.add_parser("select", help="print the interpreter to run on")
    select.add_argument("--current", required=True)
    select.add_argument("--repo", required=True, type=Path)
    select.add_argument("--venv", type=Path, default=Path.home() / VENV_RELATIVE_DIR)
    select.add_argument("--pkg-mgr", default="")
    check_live = commands.add_parser(
        "check-live",
        help="ask each installed service interpreter's pip about a project tree",
    )
    check_live.add_argument("--archive", required=True, type=Path)
    check_live.add_argument(
        "--publishes",
        action="store_true",
        help="the archive is a new commit: the running server must match its unit",
    )
    render = commands.add_parser(
        "render-executable", help="quote and validate a systemd executable"
    )
    render.add_argument("path")
    args = parser.parse_args(argv)
    try:
        if args.command == "render-executable":
            print(render_executable(args.path))
            return 0
        if args.command == "check-live":
            units = {}
            for service in MANAGED_UNIT_NAMES:
                state = _run_checked(
                    run_command,
                    ["systemctl", "show", "--property=LoadState", "--value", service],
                    PROBE_TIMEOUT_SECONDS,
                    f"check for {service}",
                ).stdout.strip()
                if state == "not-found":
                    continue
                units[service] = read_effective_unit(service)
            check_release_archive(args.archive, list(units.values()))
            server = units.get(SERVER_UNIT_NAME)
            if args.publishes and server is not None:
                configured = probe_interpreter_version(
                    server.executable, run_as_user(server.user)
                )
                stale = stale_running_version(running_version(server), configured)
                if stale is not None:
                    logger.error(
                        f"{SERVER_UNIT_NAME} still runs Python "
                        f"{format_version(stale)}, its unit uses "
                        f"{format_version(configured)}; restart it on the current "
                        "checkout before publishing"
                    )
                    return RESTART_SERVER_EXIT
            return 0
        chosen = select_interpreter(
            args.current, args.repo, args.venv, args.pkg_mgr or None
        )
    except (RuntimeProvisionError, ValueError, OSError, KeyError) as e:
        logger.error(str(e))
        return 1
    print(chosen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
