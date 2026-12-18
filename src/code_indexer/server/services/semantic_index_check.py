# ^ why a check after the search, not errors from the store; every other caller relies on its empty answers; #2090
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from code_indexer.services.multi_index_query_service import MULTIMODAL_MODELS
from code_indexer.storage.filesystem_vector_store import FilesystemVectorStore
from code_indexer.storage.shared.id_mapping_cache import LabelMapReads

logger = logging.getLogger(__name__)


def semantic_index_can_answer(
    store: FilesystemVectorStore,
    collection_name: str,
    label_map_reads: Optional[LabelMapReads],
    *,
    may_be_unpublished: bool = False,
) -> bool:
    try:
        return _can_answer(store, collection_name, label_map_reads, may_be_unpublished)
    except Exception as e:
        logger.warning("Semantic index %s cannot be read: %s", collection_name, e)
        return False


def multimodal_indexes_can_answer(
    store: FilesystemVectorStore, label_map_reads: Optional[LabelMapReads]
) -> bool:
    base = Path(store.base_path)
    # ^ why recorded reads first, not only directories present now; a replacement before the check =&gt; a searched damaged index unjudged; test:test_a_damaged_multimodal_index_stays_a_failure_when_its_directory_is_gone
    return all(
        semantic_index_can_answer(
            store, model, label_map_reads, may_be_unpublished=True
        )
        for model in MULTIMODAL_MODELS
        if (
            label_map_reads is not None
            and label_map_reads.read_of(base / model) is not None
        )
        or (base / model).is_dir()
    )


def _can_answer(
    store: FilesystemVectorStore,
    collection_name: str,
    label_map_reads: Optional[LabelMapReads],
    may_be_unpublished: bool,
) -> bool:
    vectors = Path(store.base_path) / collection_name
    # ^ why the generation this search's HNSWIndexManager.query read, not current metadata; a publish before the check => another verdict; test:test_an_empty_member_stays_an_answer_when_a_populated_generation_replaces_it
    read = None if label_map_reads is None else label_map_reads.read_of(vectors)
    if read is not None:
        if read.expects_labels:
            return read.labels > 0
        return _empty_index_can_answer(
            store, collection_name, read.vector_count, may_be_unpublished
        )
    if not store.collection_exists(collection_name):
        return False
    metadata = store.collection_metadata(collection_name) or {}
    published = metadata.get("hnsw_index") or {}
    vector_count = published.get("vector_count")
    if published.get("id_mapping") or vector_count:
        return False
    return _empty_index_can_answer(
        store, collection_name, vector_count, may_be_unpublished
    )


def _empty_index_can_answer(
    store: FilesystemVectorStore,
    collection_name: str,
    vector_count: object,
    may_be_unpublished: bool,
) -> bool:
    # ^ hazard labels without rows is valid (refresh before publish, all files deleted) => never sample rows here
    return (
        may_be_unpublished
        or vector_count == 0
        or not store.has_committed_points(collection_name)
    )
