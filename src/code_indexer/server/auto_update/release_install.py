from __future__ import annotations

# ^ invariant 3.9-parseable, standard library only: install-cidx-server.sh runs it by path before the package is installed; test:test_installer_installs_every_in_repo_package_from_the_checkout
# ^ see docs/server/auto-update.md; release install
import argparse
import hashlib
import json
import re
import sys
from importlib import metadata
from pathlib import Path
from typing import List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

ROOT_EXTRAS: Tuple[str, ...] = ("cluster",)
ROOT_INSTALL_ARGS: Tuple[str, ...] = ("-e", f".[{','.join(ROOT_EXTRAS)}]")
CONSTRAINTS_FILE = Path("constraints/server-py311.txt")
_TABLE_HEADER = re.compile(r"\s*(\[\[?)\s*([^\[\]]+?)\s*\]\]?\s*(#.*)?$")
_KEY_VALUE = re.compile(r"\s*(\"[^\"]*\"|'[^']*'|[A-Za-z0-9_.-]+)\s*=\s*")
_PROJECT_EXTRAS_KEY = re.compile(r"\s*[\"']?optional-dependencies[\"']?\s*[.=]")
_READ_TABLES = ("project", "project.optional-dependencies")
_DIRECT_REFERENCE = re.compile(
    r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*@\s*([^;\s]+)"
)
_HATCH_ROOT_URI = "{root:uri}/"


def in_repo_packages(repo: Path) -> List[Tuple[str, Path]]:
    pyproject = repo / "pyproject.toml"
    requirements = _installed_requirements(pyproject.read_text(encoding="utf-8"))
    if requirements is None:
        raise ValueError(f"no [project] table in {pyproject}")
    root = repo.resolve()
    found: List[Tuple[str, Path]] = []
    for requirement in requirements:
        reference = _DIRECT_REFERENCE.match(requirement)
        if reference is None:
            continue
        name, url = reference.groups()
        directory = _local_directory(url, root)
        if (
            directory is not None
            and root in directory.parents
            and (name, directory) not in found
        ):
            found.append((name, directory))
    if not found:
        raise ValueError(f"no in-repo package in {pyproject}")
    return found


def _installed_requirements(text: str) -> Optional[List[str]]:
    # ^ why a TOML subset, not tomllib; Python 3.9 runs this and lacks tomllib, and one reader keeps 3.9 and 3.11 identical
    # ^ why the installed extras only; another extra's package is never installed by ROOT_INSTALL_ARGS, so verify would demand it
    wanted = {("project", "dependencies")} | {
        ("project.optional-dependencies", extra) for extra in ROOT_EXTRAS
    }
    table: Optional[str] = None
    seen_project = False
    requirements: List[str] = []
    position = 0
    while position < len(text):
        line_end = text.find("\n", position)
        line_end = len(text) if line_end < 0 else line_end
        line = text[position:line_end]
        header = _TABLE_HEADER.match(line)
        key = None if header else _KEY_VALUE.match(line)
        # ^ invariant a [project] shape this subset does not read raises, never skips; a skipped extra ships stale code unverified (#2377); test:test_an_unread_syntax_for_the_project_table_fails_loudly
        if table == "project" and _PROJECT_EXTRAS_KEY.match(line):
            raise ValueError(f"unsupported optional-dependencies syntax: {line}")
        if header:
            opening, name = header.group(1), header.group(2)
            plain = re.sub(r"\s*\.\s*", ".", name).replace('"', "").replace("'", "")
            if plain in _READ_TABLES and plain != name:
                raise ValueError(f"unsupported table header syntax: [{name}]")
            table = name if opening == "[" else f"[[{name}]]"
            seen_project = seen_project or table == "project"
        elif key:
            value = position + key.end()
            if text.startswith("[", value):
                strings, line_end = _array_strings(text, value)
                if (table, key.group(1).strip("\"'")) in wanted:
                    requirements.extend(strings)
            elif text.startswith(('"""', "'''"), value):
                close = text.find(text[value : value + 3], value + 3)
                if close < 0:
                    raise ValueError("unterminated multi-line string")
                line_end = text.find("\n", close + 3)
                line_end = len(text) if line_end < 0 else line_end
        position = line_end + 1
    return requirements if seen_project else None


def _array_strings(text: str, start: int) -> Tuple[List[str], int]:
    depth = 0
    strings: List[str] = []
    position = start
    while position < len(text):
        char = text[position]
        if char == "#":
            newline = text.find("\n", position)
            position = len(text) if newline < 0 else newline
            continue
        if char in "\"'":
            close = text.find(char, position + 1)
            if close < 0:
                break
            if depth == 1:
                strings.append(text[position + 1 : close])
            position = close + 1
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                newline = text.find("\n", position)
                return strings, len(text) if newline < 0 else newline
        position += 1
    raise ValueError("unterminated array")


def _local_directory(url: str, root: Path) -> Optional[Path]:
    if url.startswith(_HATCH_ROOT_URI):
        return (root / url[len(_HATCH_ROOT_URI) :]).resolve()
    if url.startswith("file:"):
        return Path(unquote(urlparse(url).path)).resolve()
    return None


def constraint_args(repo: Path) -> List[str]:
    # ^ why absolute, not relative to the checkout; the Python runtime heal does not run pip there
    return ["-c", str(repo.resolve() / CONSTRAINTS_FILE)]


def pip_install_args(repo: Path) -> List[str]:
    root = repo.resolve()
    # ^ why name each package directory, not only the root's `name @ file:` reference; pip <= 26.1 installs that reference from a wheel cached by URL, ignoring changed code (#2377)
    # ^ why not --no-cache-dir; it re-downloads every build backend, measured 35-42 s against 25 s
    # ^ why not -e per package; pip refuses an editable next to the root's non-editable reference (ResolutionImpossible)
    return [
        *constraint_args(repo),
        *ROOT_INSTALL_ARGS,
        *(d.relative_to(root).as_posix() for _, d in in_repo_packages(repo)),
    ]


def stale_packages(repo: Path) -> List[str]:
    problems: List[str] = []
    for name, source in in_repo_packages(repo):
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            problems.append(f"{name}: not installed")
            continue
        problems.extend(_differences(name, dist, source))
    return problems


def _differences(name: str, dist: metadata.Distribution, source: Path) -> List[str]:
    direct = json.loads(dist.read_text("direct_url.json") or "{}")
    if direct.get("dir_info", {}).get("editable"):
        target = Path(unquote(urlparse(direct.get("url", "")).path)).resolve()
        if target == source:
            return []
        return [f"{name}: editable install of {target}, not {source}"]
    installed = {}
    for entry in dist.files or ():
        parts = entry.parts
        if (
            not parts
            or parts[0] == ".."
            or parts[0].endswith((".dist-info", ".data"))
            or "__pycache__" in parts
            or entry.suffix == ".pyc"
        ):
            continue
        installed[entry.as_posix()] = Path(str(dist.locate_file(entry)))
    if not installed:
        return [f"{name}: installed without package files"]
    problems = []
    for rel, path in sorted(installed.items()):
        checkout = _checkout_path(source, rel)
        if not checkout.is_file():
            problems.append(f"{name}: {rel} is installed but not in the checkout")
        elif _digest(path) != _digest(checkout):
            problems.append(f"{name}: {rel} differs from the checkout")
    for top in sorted({rel.split("/")[0] for rel in installed}):
        base = _checkout_path(source, top)
        if not base.is_dir():
            continue
        # ^ why modules only, not every checkout-only file; hatchling drops files matching the nearest .gitignore anchored at the package root, gitignore semantics the stdlib cannot match, so a data file would fail deploys falsely
        for module in sorted(base.rglob("*.py")):
            if "__pycache__" in module.parts:
                continue
            rel = f"{top}/{module.relative_to(base).as_posix()}"
            if rel not in installed:
                problems.append(f"{name}: {rel} is in the checkout but not installed")
    return problems


def _checkout_path(source: Path, rel: str) -> Path:
    src_layout = source / "src" / rel
    return src_layout if src_layout.exists() else source / rel


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="release_install")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("pip-args", "verify"):
        commands.add_parser(command).add_argument("--repo", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "pip-args":
            print("\n".join(pip_install_args(args.repo)))
            return 0
        problems = stale_packages(args.repo)
    except (OSError, ValueError) as e:
        print(f"release_install: {e}", file=sys.stderr)
        return 2
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
