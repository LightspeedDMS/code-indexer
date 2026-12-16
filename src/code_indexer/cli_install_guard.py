# ^ invariant module level = 3.9-parseable stdlib only; cli_fast_entry:main imports it before the version check
from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable, List, Optional, Tuple

# ^ coupled REQUIRES_PYTHON with pyproject.toml requires-python; test:test_python_floor_matches_pyproject_requires_python
REQUIRES_PYTHON = ">=3.10,<3.13"
MIN_PYTHON = tuple(
    int(part) for part in REQUIRES_PYTHON.split(",")[0].lstrip(">=").split(".")
)
INSTALL_DOC = "docs/getting-started/installation.md"
_PACKAGE_DIR = Path(__file__).parent


def unsupported_python_message() -> Optional[str]:
    if tuple(sys.version_info[:2]) >= MIN_PYTHON:
        return None
    running = ".".join(str(part) for part in sys.version_info[:3])
    return (
        f"cidx: Python {running} is not supported; code-indexer requires "
        f"Python {REQUIRES_PYTHON}.\n"
        f"Interpreter: {sys.executable}\n"
        f"Install and run cidx with a supported interpreter; see {INSTALL_DOC}."
    )


def report_missing_in_repo_distribution(
    error: ModuleNotFoundError, package_dir: Path = _PACKAGE_DIR
) -> bool:
    message = _checked(
        lambda: missing_in_repo_distribution_message(error, package_dir), package_dir
    )
    if message is None:
        return False
    print(message, file=sys.stderr)
    return True


def checked_unknown_command_hint(package_dir: Path = _PACKAGE_DIR) -> Optional[str]:
    return _checked(lambda: unknown_command_hint(package_dir), package_dir)


def unknown_command_hint(package_dir: Path = _PACKAGE_DIR) -> Optional[str]:
    from importlib import metadata

    checkout = _checkout_root(package_dir)
    if checkout is None:
        return None
    packages = _checkout_packages(checkout)
    missing = []
    for name, _ in packages:
        try:
            metadata.distribution(name)
        except metadata.PackageNotFoundError:
            missing.append(name)
    if not missing:
        return None
    return (
        "Note: these in-repo distributions are not installed for this "
        f"interpreter: {', '.join(missing)}. If the command comes from one of "
        f"them, reinstall:\n  {_checkout_command(checkout, packages)}"
    )


def missing_in_repo_distribution_message(
    error: ModuleNotFoundError, package_dir: Path = _PACKAGE_DIR
) -> Optional[str]:
    missing = (error.name or "").partition(".")[0]
    checkout = _checkout_root(package_dir)
    if checkout is not None:
        packages = _checkout_packages(checkout)
        names = [name for name, _ in packages]
    else:
        names = _in_repo_requirement_names()
    distribution = next(
        (name for name in names if name.replace("-", "_") == missing), None
    )
    if distribution is None:
        return None
    header = (
        f"cidx: the in-repo distribution '{distribution}' is missing or out of "
        f"date for this interpreter.\nInterpreter: {sys.executable}\n"
    )
    if checkout is not None:
        return (
            f"{header}Reinstall every in-repo package from the checkout:\n"
            f"  {_checkout_command(checkout, packages)}"
        )
    return (
        f"{header}Reinstall this release (see {INSTALL_DOC}):\n  {_release_command()}"
    )


def _checked(compute: Callable[[], Optional[str]], package_dir: Path) -> Optional[str]:
    checkout = _checkout_root(package_dir)
    source = (
        str(checkout / "pyproject.toml")
        if checkout is not None
        else "code-indexer distribution metadata"
    )
    try:
        return compute()
    except Exception as failure:
        # ^ why catch every Exception, not propagate; the caller re-raises its original error; test:test_failed_install_check_keeps_the_original_error
        print(
            f"cidx: install check failed ({source}): "
            f"{type(failure).__name__}: {failure}",
            file=sys.stderr,
        )
        return None


def _checkout_command(checkout: Path, packages: List[Tuple[str, Path]]) -> str:
    import shlex

    directories = " ".join(
        shlex.quote(directory.relative_to(checkout).as_posix())
        for _, directory in packages
    )
    return (
        f"cd {shlex.quote(str(checkout))} && {shlex.quote(sys.executable)} "
        f"-m pip install -e '.[dev]' {directories}"
    )


def _release_command() -> str:
    import shlex

    from . import __version__

    # ^ coupled url with docs/getting-started/installation.md
    url = "git+https://github.com/LightspeedDMS/code-indexer.git"
    return (
        f"{shlex.quote(sys.executable)} -m pip install --force-reinstall "
        f'"code-indexer @ {url}@v{__version__}"'
    )


def _checkout_root(package_dir: Path) -> Optional[Path]:
    root = package_dir.parents[1]
    if (root / "pyproject.toml").is_file() and root / "src" / package_dir.name == (
        package_dir
    ):
        # ^ coupled resolve() with release_install.in_repo_packages resolved dirs; test:test_symlinked_checkout_root_keeps_the_reinstall_command
        return root.resolve()
    return None


def _checkout_packages(checkout: Path) -> List[Tuple[str, Path]]:
    import importlib.util

    # ^ why load release_install by path, not import code_indexer.server.auto_update; its __init__ imports deployment_executor
    path = _PACKAGE_DIR / "server" / "auto_update" / "release_install.py"
    spec = importlib.util.spec_from_file_location("_cidx_release_install", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    packages: List[Tuple[str, Path]] = module.in_repo_packages(checkout)
    return packages


def _in_repo_requirement_names() -> List[str]:
    from importlib import metadata

    try:
        requirements = metadata.requires("code-indexer") or []
    except metadata.PackageNotFoundError:
        return []
    return [
        requirement.split("@", 1)[0].split("[", 1)[0].strip()
        for requirement in requirements
        if "@ file:" in requirement
    ]
