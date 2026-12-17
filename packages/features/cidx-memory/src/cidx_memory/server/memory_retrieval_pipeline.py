"""MemoryRetrievalPipeline — Story #883 Components 3-9 (pipeline stages)."""

import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from cidx_memory.server.memory_schema import MAX_EVIDENCE_ENTRIES

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level named constants (avoid magic numbers throughout)
# ---------------------------------------------------------------------------

DEFAULT_VOYAGE_MIN_SCORE: float = 0.5
DEFAULT_COHERE_MIN_SCORE: float = 0.4
DEFAULT_K_MULTIPLIER: int = 5
DEFAULT_MAX_BODY_CHARS: int = 2000

# Minimum candidate pool size regardless of limit * multiplier.
MIN_CANDIDATE_POOL_SIZE: int = 20

# Marker appended to bodies that exceed max_body_chars.
_TRUNCATION_MARKER = "\n\n[...truncated]"

# Path to the nudge .md file, relative to this module (Messi Rule #11).
_NUDGE_MD_PATH = Path(__file__).parent / "prompts" / "memory_empty_nudge.md"


@lru_cache(maxsize=1)
def _load_empty_nudge_text() -> str:
    """Return nudge text from prompts/memory_empty_nudge.md (cached, Messi Rule #11)."""
    return _NUDGE_MD_PATH.read_text(encoding="utf-8")


def _build_empty_nudge_entry() -> Dict[str, Any]:
    """Return the __empty_nudge__ sentinel dict for injection into relevant_memories."""
    return {
        "memory_id": "__empty_nudge__",
        "title": "No memories found",
        "body": _load_empty_nudge_text(),
        "hnsw_score": 0.0,
        "is_nudge": True,
    }


def _resolve_confined_memory_path(memory_id: str, memories_dir: Path) -> Optional[Path]:
    """Resolve memory file path and confirm it stays inside memories_dir.

    Uses Path.relative_to() for path-aware confinement (immune to prefix attacks).
    Returns None when the resolved path escapes the directory.
    """
    resolved = (memories_dir / f"{memory_id}.md").resolve()
    try:
        # ^ hazard unresolved root vs resolved candidate => a symlinked golden-repos root (CoW) rejects every memory; #2386
        resolved.relative_to(memories_dir.resolve())
        return resolved
    except ValueError:
        return None


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    # ^ hazard lone surrogate (YAML escape) in the answer => strict JSON clients reject all of it
    # ^ why utf-16, not utf-8 "replace"; an escaped surrogate pair stays its character
    return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def _evidence_line(entry: object) -> str:
    if not isinstance(entry, dict):
        return ""
    commit, file, lines = (_text(entry.get(k)) for k in ("commit", "file", "lines"))
    if commit:
        return f"- commit {commit}"
    if file and lines:
        return f"- {file}:{lines}"
    if file:
        return f"- {file}"
    return ""


def compose_title_and_body(
    frontmatter: Mapping[str, Any], markdown: str
) -> Tuple[str, str]:
    # ^ coupled `body` front matter key with memory_store_service.py:MemoryStoreService.create_memory; the store leaves the markdown section blank
    text = _text(markdown) or _text(frontmatter.get("body"))
    # ^ invariant memory files are hand-editable => values of any type; an invalid one is skipped, never raised
    stored = frontmatter.get("evidence")
    # ^ hazard formatting entries before the slice => YAML aliases expand a file under 1 MiB to gigabytes; test:TestHandEditedMemoryText
    entries = stored[:MAX_EVIDENCE_ENTRIES] if isinstance(stored, list) else []
    lines = [_evidence_line(entry) for entry in entries]
    evidence = "\n".join(["Evidence:", *filter(None, lines)]) if any(lines) else ""
    body = "\n\n".join(filter(None, (text, evidence)))
    return _text(frontmatter.get("summary")), body


# ---------------------------------------------------------------------------
# Configuration dataclass
# ---------------------------------------------------------------------------


@dataclass
class MemoryRetrievalPipelineConfig:
    """Runtime configuration for the memory retrieval pipeline.

    All fields correspond to the 5 Story #883 runtime config keys stored in
    the CIDX server database (not in config.json).

    Attributes:
        memory_retrieval_enabled: Master kill-switch (default True).
        memory_voyage_min_score: HNSW cosine floor; candidates below this are
            dropped before reranking.
        memory_cohere_min_score: Post-rerank floor applied only when the
            reranker is active.
        memory_retrieval_k_multiplier: Candidate pool size = max(MIN, limit*N).
            Must be a positive integer (>= 1).
        memory_retrieval_max_body_chars: Maximum characters per memory title and
            per body; longer text is truncated with _TRUNCATION_MARKER.
            Must be a positive integer (>= 1).
    """

    memory_retrieval_enabled: bool = True
    memory_voyage_min_score: float = DEFAULT_VOYAGE_MIN_SCORE
    memory_cohere_min_score: float = DEFAULT_COHERE_MIN_SCORE
    memory_retrieval_k_multiplier: int = DEFAULT_K_MULTIPLIER
    memory_retrieval_max_body_chars: int = DEFAULT_MAX_BODY_CHARS

    def __post_init__(self) -> None:
        if (
            isinstance(self.memory_retrieval_k_multiplier, bool)
            or not isinstance(self.memory_retrieval_k_multiplier, int)
            or self.memory_retrieval_k_multiplier < 1
        ):
            raise ValueError(
                "memory_retrieval_k_multiplier must be a positive integer (>= 1), "
                f"got {self.memory_retrieval_k_multiplier!r}"
            )
        if (
            isinstance(self.memory_retrieval_max_body_chars, bool)
            or not isinstance(self.memory_retrieval_max_body_chars, int)
            or self.memory_retrieval_max_body_chars < 1
        ):
            raise ValueError(
                "memory_retrieval_max_body_chars must be a positive integer (>= 1), "
                f"got {self.memory_retrieval_max_body_chars!r}"
            )


# ---------------------------------------------------------------------------
# Pipeline class
# ---------------------------------------------------------------------------


class MemoryRetrievalPipeline:
    """Encapsulates memory retrieval filter/order/truncate stages (Story #883).

    Constructed once per request with a MemoryRetrievalPipelineConfig.
    """

    def __init__(self, config: MemoryRetrievalPipelineConfig) -> None:
        self._config = config

    def apply_cohere_floor(
        self,
        memory_pool_items: List[Dict[str, Any]],
        reranker_status: str,
    ) -> List[Dict[str, Any]]:
        """Drop memory pool items below memory_cohere_min_score after rerank.

        Skipped entirely when reranker_status == "disabled" (Scenario 16):
        when no reranker is configured, only the Voyage floor applies.
        """
        if reranker_status == "disabled":
            return list(memory_pool_items)
        floor = self._config.memory_cohere_min_score
        # ^ invariant an item the reranker never scored keeps only the Voyage floor; #2386
        return [
            item
            for item in memory_pool_items
            if "rerank_score" not in item or item["rerank_score"] >= floor
        ]

    def truncate_body(self, text: str) -> str:
        """Truncate text to memory_retrieval_max_body_chars and append marker.

        Short texts (len <= max_body_chars) are returned unchanged.
        Config already validated by __post_init__ so limit is always >= 1.
        """
        limit = self._config.memory_retrieval_max_body_chars
        if len(text) <= limit:
            return text
        return text[:limit] + _TRUNCATION_MARKER
