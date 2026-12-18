# ^ perf uncached id_mapping parse = 42 ms per query at 57k labels; 7.7% of GIL under fan-out; #2226

# ^ invariant every collection_meta.json writer replaces it atomically => new inode; test:test_atomic_replace_with_same_size_and_mtime_is_observed
# ^ see filesystem_vector_store.py:FilesystemVectorStore._atomic_write_json; hnsw_index_manager.py:HNSWIndexManager._atomic_write_metadata_durable
# ^ see chunk_layout.py:_atomic_write_json_durable; temporal_projection_matrix.py; fleet_migration/completion_gate.py

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from types import MappingProxyType
from typing import (
    Callable,
    Dict,
    Iterator,
    Mapping,
    NamedTuple,
    Optional,
    Tuple,
    Union,
)

from code_indexer.server.services.query_path_cache import (
    is_immutable_versioned_snapshot,
)
from code_indexer.storage.shared.collection_meta_cache import (
    CollectionMetaCache,
    _MetaCacheKey,
)

logger = logging.getLogger(__name__)

_COLLECTION_META_FILENAME = "collection_meta.json"
_MUTABLE_TTL_SECONDS = 30.0
# ^ perf parsed map = 3.5 x its JSON (tracemalloc, 57k and 400k labels); 4 x whole file over-counts => safe bound
_WEIGHT_PER_FILE_BYTE = 4
# ^ perf node budget 256 MiB = 1/16 of DEFAULT_MAX_CACHE_SIZE_MB; largest seen map (400k labels) = 62 MiB parsed
_NODE_BUDGET_BYTES = 256 * 1024 * 1024
_MIN_WORKER_BUDGET_BYTES = 64 * 1024 * 1024

_EMPTY: Mapping[int, str] = MappingProxyType({})


class PublishedIdMapping(Dict[int, str]):
    # ^ why the shape travels with the map, not a second parse; #2090 decides from the search's own read
    def __init__(
        self,
        mapping: Mapping[int, str],
        *,
        expects_labels: bool,
        vector_count: object,
    ) -> None:
        super().__init__(mapping)
        self.expects_labels = expects_labels
        self.vector_count = vector_count


def read_id_mapping_strict(meta_file: Path) -> PublishedIdMapping:
    with open(meta_file) as f:
        published = json.load(f)["hnsw_index"]
    id_mapping_str = published["id_mapping"]
    if not isinstance(id_mapping_str, dict):
        raise TypeError("id_mapping is not an object")
    mapping: Dict[int, str] = {}
    for label, point_id in id_mapping_str.items():
        if not isinstance(point_id, str):
            raise TypeError("point id is not a string")
        mapping[int(label)] = point_id
    vector_count = published.get("vector_count")
    return PublishedIdMapping(
        mapping,
        expects_labels=bool(id_mapping_str) or bool(vector_count),
        vector_count=vector_count,
    )


def read_id_mapping(meta_file: Path) -> PublishedIdMapping:
    if not meta_file.exists():
        return PublishedIdMapping({}, expects_labels=False, vector_count=None)
    try:
        return read_id_mapping_strict(meta_file)
    except (json.JSONDecodeError, KeyError, ValueError, TypeError):
        # ^ invariant an unparsable map expects labels => its empty read fails a composite member
        return PublishedIdMapping({}, expects_labels=True, vector_count=None)


def _weight(key: _MetaCacheKey) -> int:
    return _WEIGHT_PER_FILE_BYTE * key[2]


class PublishedLabelMap(NamedTuple):
    labels: Mapping[int, str]
    expects_labels: bool
    vector_count: object


def _published(parsed: PublishedIdMapping) -> PublishedLabelMap:
    return PublishedLabelMap(
        MappingProxyType(parsed), parsed.expects_labels, parsed.vector_count
    )


class _Entry(NamedTuple):
    value: PublishedLabelMap
    weight: int
    expires_at: Optional[float]


class _KeyLock:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.refcount = 0


class IdMappingCache:
    def __init__(
        self,
        budget_bytes: int = _NODE_BUDGET_BYTES,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if budget_bytes < 1:
            raise ValueError(f"budget_bytes must be >= 1, got {budget_bytes}")
        self._budget = budget_bytes
        self._time_fn = time_fn
        self._lock = threading.Lock()
        self._entries: "OrderedDict[_MetaCacheKey, _Entry]" = OrderedDict()
        self._key_of_path: Dict[str, _MetaCacheKey] = {}
        self._key_locks: Dict[_MetaCacheKey, _KeyLock] = {}
        self._bytes = 0
        self._oversize_logged = False

    @property
    def budget_bytes(self) -> int:
        return self._budget

    def retained_bytes(self) -> int:
        with self._lock:
            return self._bytes

    def get(self, collection_dir: Union[str, Path]) -> Mapping[int, str]:
        return self.get_published(collection_dir).labels

    def get_published(self, collection_dir: Union[str, Path]) -> PublishedLabelMap:
        key = CollectionMetaCache._stat_key(collection_dir)
        if key is None:
            # ^ hazard returning empty here => EACCES/EIO answers empty results; test:test_unreadable_metadata_raises_instead_of_empty_mapping
            meta_file = Path(collection_dir) / _COLLECTION_META_FILENAME
            return _published(read_id_mapping(meta_file))
        hit = self._hit(key)
        if hit is not None:
            return hit
        with self._single_flight(key):
            hit = self._hit(key)
            if hit is not None:
                return hit
            value = _published(
                read_id_mapping(Path(key[0]) / _COLLECTION_META_FILENAME)
            )
            self._store(key, value, _weight(key))
            return value

    @contextmanager
    def _single_flight(self, key: _MetaCacheKey) -> Iterator[None]:
        with self._lock:
            holder = self._key_locks.setdefault(key, _KeyLock())
            holder.refcount += 1
        try:
            with holder.lock:
                yield
        finally:
            with self._lock:
                holder.refcount -= 1
                if holder.refcount == 0:
                    del self._key_locks[key]

    def _hit(self, key: _MetaCacheKey) -> Optional[PublishedLabelMap]:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.expires_at is not None and self._time_fn() >= entry.expires_at:
                self._drop(key)
                return None
            self._entries.move_to_end(key)
            return entry.value

    def _drop(self, key: _MetaCacheKey) -> None:
        entry = self._entries.pop(key)
        self._bytes -= entry.weight
        if self._key_of_path.get(key[0]) == key:
            del self._key_of_path[key[0]]

    def _store(self, key: _MetaCacheKey, value: PublishedLabelMap, weight: int) -> None:
        if weight > self._budget:
            self._log_oversize(key[0], weight)
            return
        immutable = is_immutable_versioned_snapshot(key[0])
        with self._lock:
            older = self._key_of_path.get(key[0])
            if older is not None and older in self._entries:
                self._drop(older)
            expires_at = None if immutable else self._time_fn() + _MUTABLE_TTL_SECONDS
            self._entries[key] = _Entry(value, weight, expires_at)
            self._key_of_path[key[0]] = key
            self._bytes += weight
            while self._bytes > self._budget:
                self._drop(next(iter(self._entries)))
            assert 0 <= self._bytes <= self._budget

    def _log_oversize(self, path: str, weight: int) -> None:
        with self._lock:
            if self._oversize_logged:
                return
            self._oversize_logged = True
        logger.info(
            "HNSW id mapping of %s (~%d MiB weighed) exceeds the %d MiB id-mapping "
            "cache budget (%d MiB retained); it is parsed on every query",
            path,
            weight // (1024 * 1024),
            self._budget // (1024 * 1024),
            self.retained_bytes() // (1024 * 1024),
        )


_instance: Optional[IdMappingCache] = None
_instance_lock = threading.Lock()


def get_global_id_mapping_cache() -> IdMappingCache:
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = IdMappingCache()
    return _instance


def configure_global_id_mapping_cache(worker_count: int) -> None:
    global _instance
    budget = max(_MIN_WORKER_BUDGET_BYTES, _NODE_BUDGET_BYTES // max(1, worker_count))
    with _instance_lock:
        if _instance is None:
            _instance = IdMappingCache(budget_bytes=budget)


def reset_global_id_mapping_cache() -> None:
    global _instance
    with _instance_lock:
        _instance = None


class LabelMapRead(NamedTuple):
    labels: int
    expects_labels: bool
    vector_count: object


def _severity(read: LabelMapRead) -> Tuple[bool, int]:
    return (not (read.expects_labels and read.labels == 0), read.labels)


class LabelMapReads:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reads: Dict[str, LabelMapRead] = {}

    def note(self, collection_path: Path, read: LabelMapRead) -> None:
        key = str(collection_path)
        with self._lock:
            held = self._reads.get(key)
            # ^ invariant worst read wins; an expected map read empty once in the search => its rows may be missing
            if held is None or _severity(read) < _severity(held):
                self._reads[key] = read

    def read_of(self, collection_path: Path) -> Optional[LabelMapRead]:
        with self._lock:
            return self._reads.get(str(collection_path))


# ^ invariant one shared mutable recorder => a read in a copied worker context still reaches the caller
_LABEL_MAP_READS: contextvars.ContextVar[Optional[LabelMapReads]] = (
    contextvars.ContextVar("cidx_label_map_reads", default=None)
)


@contextmanager
def recording_label_map_reads() -> Iterator[LabelMapReads]:
    reads = LabelMapReads()
    token = _LABEL_MAP_READS.set(reads)
    try:
        yield reads
    finally:
        _LABEL_MAP_READS.reset(token)


@contextmanager
def label_map_reads_unrecorded() -> Iterator[None]:
    token = _LABEL_MAP_READS.set(None)
    try:
        yield
    finally:
        _LABEL_MAP_READS.reset(token)


def current_label_map_reads() -> Optional[LabelMapReads]:
    return _LABEL_MAP_READS.get()


def note_label_map_read(collection_path: Path, published: PublishedLabelMap) -> None:
    reads = _LABEL_MAP_READS.get()
    if reads is not None:
        reads.note(
            collection_path,
            LabelMapRead(
                len(published.labels), published.expects_labels, published.vector_count
            ),
        )
