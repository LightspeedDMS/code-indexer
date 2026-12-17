# ^ see docs/server/memory-retrieval.md; the ranking (scope + visibility before embedding) is the core's access_projection; #2386
# ^ security every returned file is re-read and re-judged fresh => a memory re-scoped or denied since publish is dropped

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from cidx_sdk import SearchAugmenterContribution, SearchAugmentRequest

from cidx_memory._platform import read_memory_file, server_platform
from cidx_memory.server import runtime
from cidx_memory.server.memory_retrieval_pipeline import (
    MIN_CANDIDATE_POOL_SIZE,
    MemoryRetrievalPipeline,
    MemoryRetrievalPipelineConfig,
    _build_empty_nudge_entry,
    _resolve_confined_memory_path,
    compose_title_and_body,
)

logger = logging.getLogger(__name__)

#: The ``query_metadata`` key the section is answered under.
SECTION_KEY = "relevant_memories"
#: Modes that trigger memory retrieval alongside code search.
MEMORY_SEARCH_MODES = ("semantic", "hybrid")
#: The catalog repository's directory under the golden repositories directory.
CIDX_META_DIR_NAME = "cidx-meta"
MAX_RETURNED_MEMORIES = 100
MAX_POOL_SIZE = 200
MAX_MEMORY_FILE_BYTES = 1024 * 1024


def _memories_dir() -> Path:
    app = server_platform().app_attr("app")
    golden_repos_dir = getattr(getattr(app, "state", None), "golden_repos_dir", None)
    if not golden_repos_dir:
        raise RuntimeError("golden_repos_dir not configured in app.state")
    return Path(golden_repos_dir) / CIDX_META_DIR_NAME / "memories"


def is_active() -> bool:
    """The kill-switch (``memory_retrieval_enabled``)."""
    try:
        return bool(runtime.memory_retrieval_config().memory_retrieval_enabled)
    except Exception:
        logger.warning(
            "Memory retrieval: settings unreadable; skipped for this request.",
            exc_info=True,
        )
        return False


def pool_size(limit: int, k_multiplier: int) -> int:
    return min(MAX_POOL_SIZE, max(MIN_CANDIDATE_POOL_SIZE, limit * k_multiplier))


def _read_live(
    memory_id: str, memories_dir: Path
) -> Optional[Tuple[Dict[str, Any], str]]:
    path = _resolve_confined_memory_path(memory_id, memories_dir)
    if path is None:
        return None
    try:
        # ^ hazard local os.stat => every memory dropped on a pod with delegated catalog content; test:test_memory_readers_read_the_shared_content
        frontmatter, body, _hash = read_memory_file(
            path, max_bytes=MAX_MEMORY_FILE_BYTES
        )
    except Exception as exc:
        logger.warning(
            "Memory %s skipped: unreadable (%s).", memory_id, type(exc).__name__
        )
        return None
    return frontmatter, body


def _hydrate(
    ranked: Sequence[Tuple[str, float]],
    request: SearchAugmentRequest,
    projection: Any,
    pipeline: MemoryRetrievalPipeline,
) -> List[Dict[str, Any]]:
    wanted = min(request.limit, MAX_RETURNED_MEMORIES)
    if not ranked:
        return []
    memories_dir = _memories_dir()
    admissible = projection.memory_admissible(request.username, request.repositories)
    items: List[Dict[str, Any]] = []
    # ^ invariant at most 2 x wanted file reads per request (<= 200), never the whole pool
    for path, score in ranked[: 2 * wanted]:
        if len(items) >= wanted:
            break
        memory_id = Path(path).stem
        live = _read_live(memory_id, memories_dir)
        # ^ security deleted, re-scoped or now-denied memory => dropped; fresh frontmatter decides
        if live is None or not admissible(live[0]):
            continue
        title, body = compose_title_and_body(*live)
        items.append(
            {
                "memory_id": memory_id,
                "title": pipeline.truncate_body(title),
                "hnsw_score": score,
                "body": pipeline.truncate_body(body),
            }
        )
    return items


def relevant_memories(
    request: SearchAugmentRequest,
) -> Optional[Sequence[Mapping[str, object]]]:
    if request.search_mode not in MEMORY_SEARCH_MODES:
        return None
    cfg = runtime.memory_retrieval_config()
    if not cfg.memory_retrieval_enabled:
        return None
    projection = runtime.access_projection()
    if projection is None:
        logger.warning(
            "Memory retrieval: access projection unavailable; section omitted."
        )
        return None
    ranked = projection.rank_visible_memories(
        request.username, request.query_text, request.repositories
    )
    if ranked is None:
        return None
    pool = ranked[: pool_size(request.limit, cfg.memory_retrieval_k_multiplier)]
    floored = sorted(
        ((p, s) for p, s in pool if s >= cfg.memory_voyage_min_score),
        key=lambda item: (-item[1], item[0]),
    )
    pipeline = MemoryRetrievalPipeline(
        MemoryRetrievalPipelineConfig(
            memory_retrieval_enabled=cfg.memory_retrieval_enabled,
            memory_voyage_min_score=cfg.memory_voyage_min_score,
            memory_cohere_min_score=cfg.memory_cohere_min_score,
            memory_retrieval_k_multiplier=cfg.memory_retrieval_k_multiplier,
            memory_retrieval_max_body_chars=cfg.memory_retrieval_max_body_chars,
        )
    )
    hydrated = _hydrate(floored, request, projection, pipeline)
    kept = pipeline.apply_cohere_floor(hydrated, request.reranker_status)
    return kept or [_build_empty_nudge_entry()]


MEMORY_SEARCH_AUGMENTER = SearchAugmenterContribution(
    key=SECTION_KEY,
    search_modes=MEMORY_SEARCH_MODES,
    is_active=is_active,
    augment=relevant_memories,
    # ^ why catalog provider, not a core query vector; catalog config != code search config => own send; equal configs => one send; request_embedding_memo.py
    wants_query_vector=False,
)
