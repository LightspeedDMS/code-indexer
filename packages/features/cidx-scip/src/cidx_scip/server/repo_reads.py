"""SCIP's repository reads, through the seams on a pod without the repository.

Delegating the SCIP *build* (``scip_backend=delegated-plugin``) moved the
compile step off the pod, but three questions around it still went to the local
disk: which projects the repository holds (discovery), whether a root build file
exists (the freshness and presence shape check), and which commit HEAD is at
(freshness and the build-queue dedupe key). On a mount-less pod those read a
directory holding only cidx's own index state, and answered "no projects",
"no root build file" and "no commit" -- wrong answers, not errors.

Here each question goes where the repository is:

* files: the content backend (the content service) -- ``manifest`` for the listing,
  ``fetch`` for a ``pom.xml``'s text and for the root build-file probe;
* HEAD: the git backend (the git service) -- ``rev_parse(repo, "HEAD")``.

Selected by the content seam alone: when the server reads repository files
through a NON-local content backend, the repository is not on this pod, so SCIP
must not read it either. Otherwise every answer is the local one, from the same
code that answered it before (``ProjectDiscovery``'s ``LocalBuildFileSource``,
``index_freshness.current_commit``).

FAIL LOUD: a delegated content seam with no delegated git backend, a git backend
that cannot resolve HEAD, or a content backend transport error raises
(``ScipRepoReadError`` / the backend's own error). Callers already turn an
exception into a logged skip; what must never happen is the old silent answer.
"""

from __future__ import annotations

import errno
import logging
import os
import threading
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
    Union,
)

from cidx_scip._platform import accepts_prune_dirs
from cidx_scip.discovery import (
    DISCOVERY_PRUNE_DIRS,
    BUILD_FILE_MAPPINGS,
    GRADLE_SETTINGS_FILES,
    BuildFileSource,
    has_root_build_file,
)
from cidx_sdk.seams.content import (
    NOT_FOUND_FETCH_ERRORS,
    UNREADABLE_FETCH_ERRORS,
    ContentBackend,
    ContentPage,
    FetchedFile,
)

from cidx_scip.server import _core

logger = logging.getLogger(__name__)

#: How this module names itself to ``golden_repo_content_root``.
CONSUMER = "scip"
#: Root-level build-file names that can be probed by name (one fetch for all).
ROOT_PROBE_NAMES: Tuple[str, ...] = GRADLE_SETTINGS_FILES + tuple(
    name for name in BUILD_FILE_MAPPINGS if "*" not in name
)
#: (content root, HEAD) -> has a root build file. Immutable per commit.
_ROOT_CACHE_MAX = 4096


class ScipRepoReadError(RuntimeError):
    """A SCIP repository read that the seams could not answer."""


class ScipRepoEmptyError(ScipRepoReadError):
    """git's own answer that the repository has no commit yet (unborn HEAD).

    An answer, not a failed read: there is nothing to index, so callers that
    can say so (no commit, no build file) do, instead of failing.
    """


# ── selection ────────────────────────────────────────────────────────────────


def delegated_content_backend() -> Optional[ContentBackend]:
    """The server's content backend when it is NOT local, else None."""
    backend: Optional[ContentBackend] = _core.server_content_backend()
    if backend is None or backend.is_local:
        return None
    return backend


def _content_root(repo_root: Union[str, Path]) -> Path:
    return Path(_core.golden_repo_content_root(repo_root, consumer=CONSUMER))


def build_file_source(repo_root: Union[str, Path]) -> Optional[BuildFileSource]:
    """The source SCIP discovery must use for *repo_root*; None means local disk."""
    backend = delegated_content_backend()
    if backend is None:
        return None
    return ContentBuildFileSource(backend, Path(repo_root), _content_root(repo_root))


# ── HEAD ─────────────────────────────────────────────────────────────────────


def head_commit(
    repo_root: Union[str, Path], *, local_reader: Callable[[Path], Optional[str]]
) -> Optional[str]:
    """HEAD's commit for SCIP freshness / dedupe.

    Local content seam: ``local_reader(repo_root)``, exactly as before (it may
    answer None). Delegated: the git backend's answer, or ``ScipRepoReadError``
    -- never None, because "no commit" there means "could not ask", not "no
    history", and freshness must not silently read it as stale.
    """
    if delegated_content_backend() is None:
        return local_reader(Path(repo_root))
    try:
        return _delegated_head_commit(repo_root)
    except ScipRepoEmptyError:
        # An empty repository: "no commit" is git's answer here, not "could
        # not ask" -- the local reader answers None for it too.
        return None


def _delegated_head_commit(repo_root: Union[str, Path]) -> str:
    git = _core.server_delegated_git_backend()
    if git is None:
        raise ScipRepoReadError(
            "content_backend is delegated (the repository is not on this pod) but "
            "git_backend is local: SCIP cannot read HEAD of "
            f"{repo_root}. Configure git_backend=delegated (the git service)."
        )
    target = _content_root(repo_root)
    memo = _head_memo.get()
    if memo is not None and str(target) in memo:
        return memo[str(target)]
    try:
        commit = str(git.rev_parse(str(target), "HEAD")).strip()
    except Exception as exc:  # the backend's transport, whatever it is
        from cidx_scip._platform import is_unborn_head

        if is_unborn_head(exc):
            raise ScipRepoEmptyError(
                f"{target} has no commit yet (empty repository)"
            ) from exc
        raise ScipRepoReadError(
            f"git backend could not resolve HEAD of {target}: {exc}"
        ) from exc
    if not commit:
        raise ScipRepoReadError(f"git backend returned no HEAD commit for {target}")
    if memo is not None:
        memo[str(target)] = commit
    return commit


#: Within ``head_memo()``: content root -> HEAD already resolved in this scope.
_head_memo: ContextVar[Optional[Dict[str, str]]] = ContextVar(
    "scip_repo_reads_head_memo", default=None
)


@contextmanager
def head_memo() -> Iterator[None]:
    """Resolve each repository's HEAD at most once inside this block.

    For a sweep: presence and freshness of one repo both ask HEAD, a few
    statements apart. Scoped to the block (one cycle), so a HEAD that moves is
    seen by the next cycle; outside a block every call asks the git service.
    """
    token = _head_memo.set({})
    try:
        yield
    finally:
        _head_memo.reset(token)


# ── root build file ──────────────────────────────────────────────────────────

_root_cache: "OrderedDict[Tuple[str, str], bool]" = OrderedDict()
_root_cache_lock = threading.Lock()


def repo_has_root_build_file(
    repo_root: Union[str, Path], *, head: Optional[str] = None
) -> bool:
    """``discovery.has_root_build_file`` asked of wherever the repository is.

    Delegated answers are cached per (repository, HEAD): the build files at one
    commit never change, and the backfill sweep asks every repo every cycle.
    ``head`` is HEAD when the caller already resolved it (freshness does), so
    it is not asked again. Only answers built from real files and definite
    absences are cached; a failed read raises and caches nothing.
    """
    backend = delegated_content_backend()
    if backend is None:
        return has_root_build_file(Path(repo_root))
    try:
        commit = head or _delegated_head_commit(repo_root)
    except ScipRepoEmptyError:
        return False  # no commit, so no file at all -- let alone a build file
    key = (str(_content_root(repo_root)), commit)
    with _root_cache_lock:
        if key in _root_cache:
            _root_cache.move_to_end(key)
            return _root_cache[key]
    source = ContentBuildFileSource(backend, Path(repo_root), _content_root(repo_root))
    answer = has_root_build_file(Path(repo_root), source)
    with _root_cache_lock:
        _root_cache[key] = answer
        while len(_root_cache) > _ROOT_CACHE_MAX:
            _root_cache.popitem(last=False)
    return answer


def reset_cache() -> None:
    """Forget cached root build-file answers. For tests."""
    with _root_cache_lock:
        _root_cache.clear()


def _is_directory(fetched: FetchedFile) -> bool:
    return fetched.error in ("EISDIR", os.strerror(errno.EISDIR))


# ── the content-seam source ──────────────────────────────────────────────────


class _BuildFileBackend(Protocol):
    """Content operations shared by current and legacy build-file backends."""

    def manifest(
        self, repo_path: Path, *, cursor: Optional[str] = None
    ) -> ContentPage: ...

    def fetch(self, repo_path: Path, paths: Sequence[str]) -> Iterator[FetchedFile]: ...


class ContentBuildFileSource:
    """``BuildFileSource`` over a content backend: nothing is read on this pod.

    * ``iter_files``: one paged ``manifest`` (``.git``/index dirs pruned, also
      filtered here for a backend that cannot prune), kept for this source's
      lifetime so ``exists``/``root_glob`` after a walk cost nothing;
    * ``exists`` of a root-level build-file name before any walk: ONE ``fetch``
      of every such name, so the root shape check usually needs no manifest;
    * ``read_text``: ``fetch`` of that one file.

    Paths in and out are under ``repo_root`` (what discovery and its callers
    know); requests go to ``content_root`` (where the backend sees it).
    """

    def __init__(
        self, backend: _BuildFileBackend, repo_root: Path, content_root: Path
    ) -> None:
        self._backend = backend
        self.repo_root = Path(repo_root)
        self._content_root = Path(content_root)
        self._listing: Optional[List[str]] = None
        self._listing_set: Set[str] = set()
        self._root_probe: Optional[Dict[str, bool]] = None

    # -- BuildFileSource ----------------------------------------------------

    def iter_files(self) -> Iterator[Path]:
        for rel in self._list():
            yield self.repo_root / rel

    def exists(self, path: Path) -> bool:
        rel = self._rel(path)
        if rel is None:
            return False
        if self._listing is None and rel in ROOT_PROBE_NAMES:
            return self._probe_root()[rel]
        self._list()
        return rel in self._listing_set

    def root_glob(self, pattern: str) -> bool:
        return any(
            "/" not in rel and PurePosixPath(rel).match(pattern) for rel in self._list()
        )

    def read_text(self, path: Path) -> Optional[str]:
        rel = self._rel(path)
        if rel is None:
            return None
        for fetched in self._backend.fetch(self._content_root, [rel]):
            if fetched.error is None:
                return fetched.data.decode("utf-8", errors="ignore")
            # What the local read answers None for (OSError on a missing file
            # or a directory); anything else is a failed read, not an answer.
            if fetched.error in NOT_FOUND_FETCH_ERRORS or _is_directory(fetched):
                return None
            raise self._read_failure(fetched)
        raise ScipRepoReadError(
            f"content backend returned no record for {rel!r} in {self._content_root}"
        )

    # -- internals ----------------------------------------------------------

    def _rel(self, path: Path) -> Optional[str]:
        try:
            return Path(path).relative_to(self.repo_root).as_posix()
        except ValueError:
            return None

    def _list(self) -> List[str]:
        if self._listing is None:
            prune = sorted(DISCOVERY_PRUNE_DIRS)
            kwargs: Dict[str, Any] = (
                {"prune_dirs": prune} if accepts_prune_dirs(self._backend) else {}
            )
            listing: List[str] = []
            cursor: Optional[str] = None
            seen: Set[str] = set()
            while True:
                page = self._backend.manifest(
                    self._content_root, cursor=cursor, **kwargs
                )
                listing.extend(
                    entry.path
                    for entry in page.entries
                    if not DISCOVERY_PRUNE_DIRS.intersection(entry.path.split("/")[:-1])
                )
                if page.next_cursor is None:
                    break
                if page.next_cursor in seen:
                    # A cursor handed out twice would page forever (or loop).
                    raise ScipRepoReadError(
                        f"content backend manifest of {self._content_root} did not "
                        f"advance past cursor {page.next_cursor!r}"
                    )
                seen.add(page.next_cursor)
                cursor = page.next_cursor
            self._listing = listing
            self._listing_set = set(listing)
        return self._listing

    def _probe_root(self) -> Dict[str, bool]:
        if self._root_probe is None:
            present: Dict[str, bool] = {}
            for fetched in self._backend.fetch(
                self._content_root, list(ROOT_PROBE_NAMES)
            ):
                if fetched.path not in ROOT_PROBE_NAMES:
                    continue
                if fetched.error is None or fetched.error in UNREADABLE_FETCH_ERRORS:
                    present[fetched.path] = True  # there, as Path.exists() says
                elif fetched.error in NOT_FOUND_FETCH_ERRORS:
                    present[fetched.path] = False
                else:
                    raise self._read_failure(fetched)
            missing = [n for n in ROOT_PROBE_NAMES if n not in present]
            if missing:
                raise ScipRepoReadError(
                    f"content backend returned no record for {missing} in "
                    f"{self._content_root}"
                )
            self._root_probe = present
        return self._root_probe

    def _read_failure(self, fetched: FetchedFile) -> ScipRepoReadError:
        return ScipRepoReadError(
            f"content backend could not read {fetched.path!r} in "
            f"{self._content_root}: {fetched.error}"
        )
