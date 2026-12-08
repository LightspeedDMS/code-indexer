"""The source a static guard scans: several distributions, one import closure.

A guard asks "what can the server REACH?": the first-party import closure of
some seed modules. Once seams move into their own distributions
(``cidx_sdk``, ``cidx_backend_*``) that closure crosses distribution
boundaries -- the server reaches ``LocalContentBackend`` through the content
seam even though it lives in ``cidx_backend_workspace`` -- so a guard that only
walked ``code_indexer`` would silently stop checking every implementation that
moved out. :class:`SourceTree` follows imports into every package it is given.

Keys: a module of the PRIMARY package is named by its path relative to that
package (``server/app.py``), exactly as the guards' committed data files have
always named it; a module of any other package is ``<package>/<path>``
(``cidx_backend_workspace/content.py``).
"""

from __future__ import annotations

import ast
import gc
from collections import deque
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from functools import cache, cached_property, lru_cache
from pathlib import Path
from typing import (
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)


@contextmanager
def gc_paused() -> Iterator[None]:
    # ^ perf gc paused while trees are built and walked; collections rescan every cached tree => ~5 s per cold closure
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


@lru_cache(maxsize=2048)
def _cached_parse_source(source: str) -> ast.Module:
    # ^ inv only internal read-only scans may borrow this tree; public callers get their own copy
    with gc_paused():
        return ast.parse(source)


def parse_source(source: str) -> ast.Module:
    """Return a caller-owned copy of the syntax tree for *source*."""
    with gc_paused():
        return deepcopy(_cached_parse_source(source))


def parse_file(path: Path) -> ast.Module:
    """Return a caller-owned syntax tree for the current contents of *path*."""
    return parse_source(path.read_text(encoding="utf-8"))


def _cached_parse_file(path: Path) -> ast.Module:
    return _cached_parse_source(path.read_text(encoding="utf-8"))


def walk_nodes(root: ast.AST, *, skip_expressions: bool = False) -> Iterator[ast.AST]:
    """Yield syntax in breadth-first order. Imports never occur in expressions."""
    pending = deque([root])
    while pending:
        node = pending.popleft()
        if skip_expressions and isinstance(node, ast.expr):
            continue
        yield node
        for field_name in node._fields:
            value = getattr(node, field_name, None)
            if isinstance(value, ast.AST):
                pending.append(value)
            elif isinstance(value, list):
                for child in value:
                    if isinstance(child, ast.AST):
                        pending.append(child)


@dataclass(frozen=True)
class SourceTree:
    """Top-level import packages and the directories that hold them.

    ``primary`` must be a key of ``packages``.
    """

    primary: str
    packages: Mapping[str, Path]
    _cache: Dict[Tuple[str, ...], Tuple[Path, ...]] = field(
        default_factory=dict, compare=False, repr=False
    )

    @property
    def primary_root(self) -> Path:
        return self.packages[self.primary]

    @cached_property
    def _resolved_roots(self) -> Tuple[Tuple[str, Path, Path], ...]:
        return tuple(
            (name, root, root.resolve()) for name, root in self.packages.items()
        )

    def _location(self, path: Path) -> Tuple[str, Path, Path]:
        resolved = path.resolve()
        for name, root, resolved_root in self._resolved_roots:
            try:
                relative = resolved.relative_to(resolved_root)
            except ValueError:
                continue
            return name, root, relative
        raise ValueError(f"{path} is in none of {sorted(self.packages)}")

    def package_of(self, path: Path) -> Tuple[str, Path]:
        """The (package name, package directory) holding *path*."""
        name, root, _ = self._location(path)
        return name, root

    def key(self, path: Path) -> str:
        """The guard key of *path* (see the module docstring)."""
        name, _, relative = self._location(path)
        rel = relative.as_posix()
        return rel if name == self.primary else f"{name}/{rel}"

    def path_for(self, key: str) -> Path:
        """The file a guard key names."""
        head, _, rest = key.partition("/")
        if head in self.packages and head != self.primary and rest:
            return self.packages[head] / rest
        return self.primary_root / key

    def module_path(self, package: str, dotted: str) -> Optional[Path]:
        """The file of module *dotted* inside *package* ("" for the package)."""
        root = self.packages.get(package)
        if root is None:
            return None
        base = root.joinpath(*dotted.split(".")) if dotted else root
        if dotted and base.with_suffix(".py").is_file():
            return base.with_suffix(".py")
        if (base / "__init__.py").is_file():
            return base / "__init__.py"
        return None

    def first_party_imports(
        self,
        path: Path,
        *,
        relative: bool = True,
        imported_names: bool = True,
        parsed: Optional[ast.Module] = None,
    ) -> Set[Tuple[str, str]]:
        """``(package, dotted module)`` for every first-party import in *path*,
        at any depth (functions and ``TYPE_CHECKING`` blocks included).

        ``relative`` follows ``from . import x`` too; ``imported_names`` adds
        ``module.name`` for each ``from module import name`` (it may be a
        submodule)."""
        tree = parsed if parsed is not None else _cached_parse_file(path)
        own, _, relative_path = self._location(path)
        package_parts = relative_path.parent.parts
        found: Set[Tuple[str, str]] = set()
        for node in walk_nodes(tree, skip_expressions=True):
            if isinstance(node, ast.ImportFrom):
                if node.level and not relative:
                    continue
                if node.level:
                    keep = len(package_parts) - (node.level - 1)
                    base = package_parts[: max(keep, 0)]
                    tail = tuple(node.module.split(".")) if node.module else ()
                    target = (own, ".".join(base + tail))
                elif node.module and node.module.split(".")[0] in self.packages:
                    head, _, rest = node.module.partition(".")
                    target = (head, rest)
                else:
                    continue
                found.add(target)
                if not imported_names:
                    continue
                for alias in node.names:
                    found.add(
                        (target[0], ".".join(p for p in (target[1], alias.name) if p))
                    )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    head, _, rest = alias.name.partition(".")
                    if head in self.packages:
                        found.add((head, rest))
        return found

    def closure(
        self,
        seeds: Sequence[str],
        exempt: Sequence[str] = (),
        *,
        relative: bool = True,
        imported_names: bool = True,
        ancestors: bool = True,
        visit: Optional[Callable[[str, ast.Module], None]] = None,
    ) -> Tuple[Path, ...]:
        """Every module reachable from *seeds* (keys of the primary package; a
        directory is taken whole), sorted by key. With ``ancestors``, importing
        ``a.b.c`` runs every ancestor ``__init__`` too, so those are in the
        closure with whatever they import. A module whose key starts with an
        *exempt* prefix is not followed (nor scanned). ``relative`` and
        ``imported_names`` are passed to :meth:`first_party_imports`; a guard
        keeps the reachability rules it was written with. A visitor receives
        each reachable module with its own copy of the syntax tree."""

        def visit_copy(key: str, parsed: ast.Module) -> None:
            if visit is not None:
                visit(key, deepcopy(parsed))

        return self._scan_closure(
            seeds,
            exempt,
            relative=relative,
            imported_names=imported_names,
            ancestors=ancestors,
            visit=visit_copy if visit is not None else None,
        )

    def _scan_closure(
        self,
        seeds: Sequence[str],
        exempt: Sequence[str] = (),
        *,
        relative: bool = True,
        imported_names: bool = True,
        ancestors: bool = True,
        visit: Optional[Callable[[str, ast.Module], None]] = None,
    ) -> Tuple[Path, ...]:
        with gc_paused():
            return self._closure(
                seeds, exempt, relative, imported_names, ancestors, visit
            )

    def _closure(
        self,
        seeds: Sequence[str],
        exempt: Sequence[str],
        relative: bool,
        imported_names: bool,
        ancestors: bool,
        visit: Optional[Callable[[str, ast.Module], None]],
    ) -> Tuple[Path, ...]:
        cache_key = (
            tuple(seeds)
            + ("|",)
            + tuple(exempt)
            + (str(relative), str(imported_names), str(ancestors))
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            if visit is not None:
                for path in cached:
                    visit(self.key(path), _cached_parse_file(path))
            return cached
        stack: List[Path] = []
        for seed in seeds:
            path = self.primary_root / seed
            stack.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
        seen: Dict[str, Path] = {}
        key_for = cache(self.key)
        location_for = cache(self.module_path)
        while stack:
            path = stack.pop()
            key = key_for(path)
            if key in seen or _exempt(key, exempt):
                continue
            seen[key] = path
            _, root, rel = self._location(path)
            for parent in rel.parents if ancestors else ():
                init = root / parent / "__init__.py"
                if parent != Path(".") and init.is_file():
                    stack.append(init)
            parsed = _cached_parse_file(path)
            if visit is not None:
                visit(key, parsed)
            for package, dotted in self.first_party_imports(
                path, relative=relative, imported_names=imported_names, parsed=parsed
            ):
                nxt = location_for(package, dotted)
                if nxt is not None and key_for(nxt) not in seen:
                    stack.append(nxt)
        result = tuple(seen[k] for k in sorted(seen))
        self._cache[cache_key] = result
        return result


def _exempt(key: str, exempt: Sequence[str]) -> bool:
    return any(key == d or key.startswith(d.rstrip("/") + "/") for d in exempt)


def in_tree_source_tree(repo_root: Path, primary: str) -> SourceTree:
    """The packages of every in-tree distribution ``pip install <repo_root>``
    would install (see ``cidx_testkit.registry``), with *primary* first."""
    from cidx_testkit.registry import in_tree_source_dirs

    packages: Dict[str, Path] = {}
    for source in in_tree_source_dirs(repo_root):
        for child in sorted(source.iterdir()):
            if (child / "__init__.py").is_file():
                packages.setdefault(child.name, child)
    if primary not in packages:
        raise ValueError(f"{primary!r} is not a package of {repo_root}")
    return SourceTree(primary=primary, packages=packages)


def all_files(tree: SourceTree) -> List[Path]:
    """Every ``.py`` file of every package in *tree*, sorted by key."""
    files = [
        path for root in tree.packages.values() for path in sorted(root.rglob("*.py"))
    ]
    return sorted(files, key=tree.key)
