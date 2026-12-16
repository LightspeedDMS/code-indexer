# ^ why per-snapshot catalog + stored vectors, not the catalog HNSW; other files crowd memories out of its window; doc:docs/server/memory-retrieval.md #2386
# ^ perf search => no `memories/` listing and no frontmatter read; catalog builds per immutable snapshot = 1

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import (
    AbstractSet,
    Any,
    Callable,
    Dict,
    Hashable,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
)

import numpy as np

from code_indexer.server.services.access_filtering_service import (
    _MEMORY_FILE_RE,
    memory_frontmatter_visible,
)
from code_indexer.server.services.cidx_meta_access.path_policy import MEMORIES_DIR
from code_indexer.server.services.constants import CIDX_META_REPO, CIDX_META_REPO_GLOBAL
from code_indexer.server.services.memory_io import (
    MemoryFileCorruptError,
    read_memory_frontmatter,
)
from code_indexer.server.services.query_path_cache import TTLCache
from code_indexer.server.services.repo_access_guard import normalize_repo_alias
from code_indexer.storage.filesystem_vector_store import collection_name_for_provider
from code_indexer.utils.index_store import index_root

_MAX_CACHED_CATALOGS = 4
_FAILED_BUILD_RETRY_SECONDS = 60.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CatalogMemory:
    path: str
    scope: str
    referenced_repo: Any
    point_ids: Tuple[str, ...]
    vector_files: Tuple[str, ...]


@dataclass(frozen=True)
class MemoryCatalog:
    snapshot: str
    collection_dir: Path
    chunks_db: bool
    memories: Mapping[str, CatalogMemory]
    global_paths: Tuple[str, ...]
    paths_by_repo: Mapping[str, Tuple[str, ...]]


@dataclass(frozen=True)
class _FailedBuild:
    retry_at: float


class MemoryLookupUnavailable(Exception):
    pass


def memory_in_scope(
    frontmatter: Mapping[str, Any], repositories: Iterable[str]
) -> bool:
    scope = frontmatter.get("scope")
    if scope == "global":
        return True
    referenced = frontmatter.get("referenced_repo")
    if scope not in ("repo", "file") or not isinstance(referenced, str):
        return False
    bare = {normalize_repo_alias(name) for name in repositories}
    return normalize_repo_alias(referenced) in bare


def _memory_file_names(snapshot: Path) -> List[str]:
    try:
        with os.scandir(snapshot / MEMORIES_DIR) as entries:
            return sorted(e.name for e in entries if _MEMORY_FILE_RE.match(e.name))
    except FileNotFoundError:
        # ^ hazard missing root and missing memories/ raise alike => root cached as []; test:test_unavailable_is_none_and_nothing_eligible_is_empty
        if not snapshot.is_dir():
            raise
        # ^ why [], not unavailable; no memories/ in the snapshot = no memory published yet; other OSError => unavailable
        return []


def _memory_frontmatters(
    snapshot: Path, names: List[str]
) -> Dict[str, Mapping[str, Any]]:
    found: Dict[str, Mapping[str, Any]] = {}
    for name in names:
        try:
            found[f"{MEMORIES_DIR}/{name}"] = read_memory_frontmatter(
                snapshot / MEMORIES_DIR / name
            )
        except MemoryFileCorruptError:
            # ^ security corrupt frontmatter => memory left out; `I/O` error => lookup unavailable
            continue
    return found


def _published_point_ids(collection_dir: Path) -> AbstractSet[str]:
    # ^ invariant published label map = points the HNSW loaders kept; hidden points excluded; hnsw_index_manager.py:HNSWIndexManager.rebuild_from_vectors
    # ^ hazard read_id_mapping answers {} for a missing or malformed file => every memory silently dropped; strict read here
    from code_indexer.storage.shared.id_mapping_cache import read_id_mapping_strict

    mapping = read_id_mapping_strict(collection_dir / "collection_meta.json")
    return frozenset(mapping.values())


def _chunks_db_locations(
    collection_dir: Path, paths: List[str], published: AbstractSet[str]
) -> Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]]:
    from code_indexer.storage.shared.chunk_store_cache import (
        get_global_chunk_store_cache,
    )

    cache = get_global_chunk_store_cache()
    store = cache.get_or_open(
        collection_dir / "chunks.db", str(collection_dir), read_only=True
    )
    ids = cache.run_reading(store, lambda s: s.point_ids_by_path(paths))
    kept = {p: sorted(set(ids.get(p) or ()) & published) for p in paths}
    return {p: (tuple(point_ids), ()) for p, point_ids in kept.items() if point_ids}


def _sharded_locations(
    collection_dir: Path, paths: List[str], published: AbstractSet[str]
) -> Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]]:
    from code_indexer.storage.filesystem_vector_store import PathIndex
    from code_indexer.storage.id_index_manager import IDIndexManager

    index_file = collection_dir / "path_index.bin"
    # ^ hazard PathIndex.load(strict=True) answers an empty index for a missing file => no memory, silently
    if not index_file.is_file():
        raise MemoryLookupUnavailable("catalog path index missing")
    path_index = PathIndex.load(index_file, strict=True)
    # ^ hazard IDIndexManager.load_index answers {} for a missing file => required here even with nothing eligible
    if not (collection_dir / "id_index.bin").is_file():
        raise MemoryLookupUnavailable("catalog id index missing")
    id_files = IDIndexManager().load_index(collection_dir)
    located: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {}
    for path in paths:
        point_ids = sorted(set(path_index.get_point_ids(path)) & published)
        if point_ids:
            # ^ hazard point id missing from `id_index.bin` => KeyError; KeyError => lookup unavailable, never a guessed file
            located[path] = (
                tuple(point_ids),
                tuple(str(id_files[p]) for p in point_ids),
            )
    return located


_K = TypeVar("_K", bound=Hashable)
_V = TypeVar("_V")


def _load_catalog(key: Tuple[str, str]) -> Union[MemoryCatalog, _FailedBuild]:
    return _failure_cached(lambda: _build_catalog(*key))


def _load_memory_names(snapshot: str) -> Union[Tuple[str, ...], _FailedBuild]:
    return _failure_cached(lambda: tuple(_memory_file_names(Path(snapshot))))


class _MemoryListUnreadable(MemoryLookupUnavailable):
    pass


def _built(
    cache: TTLCache[_K, Union[_V, _FailedBuild]],
    key: _K,
    unavailable: MemoryLookupUnavailable,
) -> _V:
    built = cache.get(key)
    if isinstance(built, _FailedBuild) and time.monotonic() >= built.retry_at:
        cache.invalidate_if_current(key, built)
        built = cache.get(key)
    if isinstance(built, _FailedBuild):
        raise unavailable
    return built


def _failure_cached(build: Callable[[], _V]) -> Union[_V, _FailedBuild]:
    try:
        return build()
    except _MemoryListUnreadable:
        # ^ why re-raised, not cached; _MEMORY_NAMES already logged and caches that failure => one WARNING, retried with it
        raise
    except Exception as exc:
        # ^ security log = exception type only; exception text => may name a catalog path
        logger.warning("memory catalog build failed (%s)", type(exc).__name__)
        # ^ perf failed build cached => a broken snapshot is not re-listed per search; retried after _FAILED_BUILD_RETRY_SECONDS
        return _FailedBuild(retry_at=time.monotonic() + _FAILED_BUILD_RETRY_SECONDS)


def _build_catalog(snapshot: str, collection: str) -> MemoryCatalog:
    from code_indexer.storage.shared.chunk_layout import (
        ChunkLayout,
        resolve_chunk_layout,
    )

    collection_dir = index_root(snapshot) / "index" / collection
    # ^ perf names from _MEMORY_NAMES => one memories/ listing per snapshot, shared with the emptiness probe
    names = list(_memory_names(snapshot))
    if not names:
        # ^ why empty, not unavailable; no memory file published => nudge; index unread; test:test_snapshot_without_memory_files_is_an_empty_catalog
        # ^ invariant chunks_db unread for an empty catalog; _records runs per memory only
        return MemoryCatalog(
            snapshot=snapshot,
            collection_dir=collection_dir,
            chunks_db=False,
            memories={},
            global_paths=(),
            paths_by_repo={},
        )
    # ^ hazard memory file without published points (written after indexing) => left out until the next publish
    # ^ hazard missing or malformed index => unavailable, never empty
    layout = resolve_chunk_layout(collection_dir, require_readable=True)
    chunks_db = layout == ChunkLayout.CHUNKS_DB
    frontmatters = _memory_frontmatters(Path(snapshot), names)
    published = _published_point_ids(collection_dir)
    locate = _chunks_db_locations if chunks_db else _sharded_locations
    located = locate(collection_dir, sorted(frontmatters), published)
    memories: Dict[str, CatalogMemory] = {}
    by_repo: Dict[str, List[str]] = {}
    for path, (point_ids, files) in located.items():
        scope = frontmatters[path].get("scope")
        # ^ security referenced_repo kept as stored; memory_frontmatter_visible rejects a non-string one
        referenced = frontmatters[path].get("referenced_repo")
        if not isinstance(scope, str):
            continue
        memories[path] = CatalogMemory(path, scope, referenced, point_ids, files)
        if scope in ("repo", "file") and isinstance(referenced, str) and referenced:
            by_repo.setdefault(normalize_repo_alias(referenced), []).append(path)
    return MemoryCatalog(
        snapshot=snapshot,
        collection_dir=collection_dir,
        chunks_db=chunks_db,
        memories=memories,
        global_paths=tuple(p for p, m in memories.items() if m.scope == "global"),
        paths_by_repo={repo: tuple(paths) for repo, paths in by_repo.items()},
    )


# ^ invariant key = canonical proven-immutable snapshot path + collection => no expiry needed; #1082
_CATALOGS: TTLCache[Tuple[str, str], Union[MemoryCatalog, _FailedBuild]] = TTLCache(
    ttl_seconds=None, max_entries=_MAX_CACHED_CATALOGS, loader=_load_catalog
)
# ^ why own cache, not _CATALOGS; catalog key needs the provider's collection => emptiness decided before the provider is built
_MEMORY_NAMES: TTLCache[str, Union[Tuple[str, ...], _FailedBuild]] = TTLCache(
    ttl_seconds=None, max_entries=_MAX_CACHED_CATALOGS, loader=_load_memory_names
)


def _memory_names(real_snapshot: str) -> Tuple[str, ...]:
    return _built(
        _MEMORY_NAMES, real_snapshot, _MemoryListUnreadable("memory list unreadable")
    )


def memory_catalog(real_snapshot: str, collection: str) -> MemoryCatalog:
    # ^ invariant real_snapshot = canonical path; caller resolves it once per search; published_memory_catalog
    return _built(
        _CATALOGS,
        (real_snapshot, collection),
        MemoryLookupUnavailable("catalog index unreadable"),
    )


def clear_memory_catalogs() -> None:
    _CATALOGS.clear()
    _MEMORY_NAMES.clear()


def eligible_paths(
    catalog: MemoryCatalog,
    repositories: Sequence[str],
    accessible: Optional[AbstractSet[str]],
) -> List[str]:
    candidates = list(catalog.global_paths)
    for bare in sorted({normalize_repo_alias(name) for name in repositories}):
        candidates.extend(catalog.paths_by_repo.get(bare, ()))
    return sorted(
        path
        for path in set(candidates)
        if memory_frontmatter_visible(catalog_frontmatter(catalog, path), accessible)
    )


def catalog_frontmatter(catalog: MemoryCatalog, path: str) -> Mapping[str, Any]:
    memory = catalog.memories[path]
    return {"scope": memory.scope, "referenced_repo": memory.referenced_repo}


@contextlib.contextmanager
def _snapshot_held(golden_repos_dir: str, target: str, tracker: Any) -> Iterator[None]:
    from code_indexer.global_repos.snapshot_reader_lease import (
        held_snapshot_reader_lease,
    )

    # ^ coupled lease root = cidx_meta_backup/paths.py:get_cidx_meta_path; startup/index_store_wiring.py
    with held_snapshot_reader_lease(
        target, lease_root=Path(golden_repos_dir) / CIDX_META_REPO
    ):
        if tracker is not None:
            tracker.increment_ref(target)
        try:
            yield
        finally:
            if tracker is not None:
                tracker.decrement_ref(target)


class NoPublishedCatalogSnapshot(MemoryLookupUnavailable):
    pass


@contextlib.contextmanager
def published_memory_catalog(
    state: Any,
) -> Iterator[Optional[Tuple[MemoryCatalog, Any]]]:
    golden_repos_dir = getattr(state, "golden_repos_dir", None)
    if not golden_repos_dir:
        raise MemoryLookupUnavailable("catalog repository not configured")
    from code_indexer.global_repos.alias_manager import AliasManager
    from code_indexer.utils.snapshot_paths import is_immutable_versioned_snapshot

    # ^ security read_pointer, not read_alias; write mode must never redirect a search to the mutable clone
    pointer = AliasManager(str(Path(golden_repos_dir) / "aliases")).read_pointer(
        CIDX_META_REPO_GLOBAL
    )
    if pointer is None:
        raise NoPublishedCatalogSnapshot("no published catalog snapshot")
    if not is_immutable_versioned_snapshot(pointer[0]):
        raise NoPublishedCatalogSnapshot("catalog pointer is not a published snapshot")
    target = pointer[0]
    with _snapshot_held(
        golden_repos_dir, target, getattr(state, "query_tracker", None)
    ):
        # ^ perf realpath once per search under the lease; each call => an lstat chain, possibly over NFS
        snapshot = os.path.realpath(target)
        # ^ invariant no memory file published => None, provider never built; test:test_unavailable_is_none_and_nothing_eligible_is_empty
        if not _memory_names(snapshot):
            yield None
            return
        provider = _catalog_provider(target)
        yield memory_catalog(snapshot, collection_name_for_provider(provider)), provider


def ranked_visible_memories(
    # ^ why Any, not a Protocol; app.state is a Starlette State namespace read with getattr
    state: Any,
    viewer: str,
    query_text: str,
    repositories: Sequence[str],
) -> List[Tuple[str, float]]:
    from code_indexer.server.services.governed_call import coalesced_query_embedding
    from code_indexer.server.services.request_embedding_memo import (
        current_request_embedding_memo,
    )
    from code_indexer.server.services.search_embed_event_emit import emit_embed_event

    # ^ security no access-filtering service => no memory; same rule as visible_memory_ids
    if getattr(state, "access_filtering_service", None) is None:
        return []
    with published_memory_catalog(state) as published:
        if published is None:
            return []
        catalog, provider = published
        eligible = eligible_paths(
            catalog, repositories, caller_accessible(state, viewer)
        )
        if not eligible:
            return []
        memo = current_request_embedding_memo()
        vector, meta = coalesced_query_embedding(
            provider,
            query_text,
            no_embedding_cache_shortcut=bool(
                memo is not None and memo.no_embedding_cache_shortcut
            ),
        )
        emit_embed_event(meta)
        return rank_paths(catalog, vector, eligible)


def _catalog_provider(snapshot: str) -> Any:
    from code_indexer.server.services.search_service import (
        _get_http_client_factory,
        _load_repo_config,
    )
    from code_indexer.services.embedding_factory import EmbeddingProviderFactory

    # ^ coupled same config seam as code search => server-managed endpoint + RepoConfigCache; search_service.py:_load_repo_config
    return EmbeddingProviderFactory.create(
        config=_load_repo_config(snapshot),
        http_client_factory=_get_http_client_factory(),
    )


def caller_accessible(state: Any, viewer: str) -> Optional[AbstractSet[str]]:
    from code_indexer.server.services.cidx_meta_access import resolve_meta_visibility
    from code_indexer.server.services.cidx_meta_access.visibility import (
        memory_accessible,
    )
    from code_indexer.server.services.request_embedding_memo import (
        current_request_embedding_memo,
    )

    def resolve() -> Optional[AbstractSet[str]]:
        vis = resolve_meta_visibility(
            viewer, getattr(state, "access_filtering_service", None)
        )
        return None if vis.unrestricted else memory_accessible(vis)

    memo = current_request_embedding_memo()
    if memo is None:
        return resolve()
    # ^ perf grant resolutions per request = 1; ranking and hydration judge => same grants
    accessible, _reused = memo.get_or_compute(
        ("memory_caller_accessible", viewer), resolve
    )
    return accessible


def _records(
    catalog: MemoryCatalog, wanted: List[CatalogMemory]
) -> List[Tuple[str, str, Dict[str, Any]]]:
    if catalog.chunks_db:
        from code_indexer.storage.shared.chunk_store_cache import (
            get_global_chunk_store_cache,
        )

        owner = {pid: memory.path for memory in wanted for pid in memory.point_ids}
        cache = get_global_chunk_store_cache()
        store = cache.get_or_open(
            catalog.collection_dir / "chunks.db",
            str(catalog.collection_dir),
            read_only=True,
        )
        rows = cache.run_reading(store, lambda s: s.read_many(list(owner)))
        return [
            (str(row.get("id")), owner.get(str(row.get("id")), ""), row) for row in rows
        ]
    records = []
    for memory in wanted:
        for point_id, vector_file in zip(memory.point_ids, memory.vector_files):
            with open(vector_file, encoding="utf-8") as handle:
                records.append((point_id, memory.path, json.load(handle)))
    return records


def rank_paths(
    catalog: MemoryCatalog, query_vector: Sequence[float], paths: Iterable[str]
) -> List[Tuple[str, float]]:
    wanted = [
        catalog.memories[p] for p in dict.fromkeys(paths) if p in catalog.memories
    ]
    query = np.asarray(query_vector, dtype=np.float64)
    query_norm = float(np.linalg.norm(query))
    best: Dict[str, float] = {}
    if not wanted or query_norm == 0.0:
        return []
    for expected_id, expected, record in _records(catalog, wanted):
        # ^ security a stored chunk whose id or path disagrees with the catalog => lookup unavailable, never another memory's score
        if (
            str(record.get("id")) != expected_id
            or (record.get("payload") or {}).get("path") != expected
        ):
            raise MemoryLookupUnavailable("stored chunk does not match its memory")
        vector = np.asarray(record.get("vector"), dtype=np.float64)
        norm = float(np.linalg.norm(vector))
        if vector.shape != query.shape or norm == 0.0:
            continue
        score = float(np.dot(query, vector) / (query_norm * norm))
        best[expected] = max(score, best.get(expected, -1.0))
    return sorted(best.items(), key=lambda item: (-item[1], item[0]))
