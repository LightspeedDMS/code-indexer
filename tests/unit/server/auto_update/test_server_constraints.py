from __future__ import annotations

from pathlib import Path
from typing import List, Sequence

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from code_indexer.server.auto_update import release_install

try:
    import tomllib
except ModuleNotFoundError:
    # ^ external pytest installs tomli on Python < 3.11; tomllib = 3.11+
    import tomli as tomllib

_REPO = Path(__file__).resolve().parents[4]
_SERVER_PYTHON = {
    "python_version": "3.11",
    "python_full_version": "3.11.0",
    "sys_platform": "linux",
}


def declared_requirements(project: Path, extras: Sequence[str] = ()) -> List[str]:
    table = tomllib.loads((project / "pyproject.toml").read_text())["project"]
    declared: List[str] = list(table.get("dependencies", []))
    for extra in extras:
        declared.extend(table["optional-dependencies"][extra])
    return declared


def _pins(constraints: Path) -> List[Requirement]:
    lines = [line.strip() for line in constraints.read_text().splitlines()]
    return [Requirement(line) for line in lines if line and not line.startswith("#")]


def _unpinned(constraints: Path) -> List[str]:
    pins = {canonicalize_name(pin.name): pin for pin in _pins(constraints)}
    declared = declared_requirements(_REPO, release_install.ROOT_EXTRAS)
    for _, directory in release_install.in_repo_packages(_REPO):
        declared += declared_requirements(directory)
    problems = []
    for requirement in map(Requirement, declared):
        if requirement.url or (
            requirement.marker and not requirement.marker.evaluate(_SERVER_PYTHON)
        ):
            continue
        pin = pins.get(canonicalize_name(requirement.name))
        versions = [specifier.version for specifier in pin.specifier] if pin else []
        if len(versions) != 1:
            problems.append(f"{requirement}: no exact pin")
        elif not requirement.specifier.contains(versions[0], prereleases=True):
            problems.append(f"{requirement}: pinned at {versions[0]}")
    return problems


def test_every_third_party_requirement_has_a_pin_inside_its_range() -> None:
    assert _unpinned(_REPO / release_install.CONSTRAINTS_FILE) == []


def test_every_pin_is_exact_and_limited_to_the_server_python() -> None:
    pins = _pins(_REPO / release_install.CONSTRAINTS_FILE)

    assert pins
    assert [
        str(pin)
        for pin in pins
        if [specifier.operator for specifier in pin.specifier] != ["=="]
        or "*" in str(pin.specifier)
        or str(pin.marker) != 'python_version == "3.11"'
    ] == []
