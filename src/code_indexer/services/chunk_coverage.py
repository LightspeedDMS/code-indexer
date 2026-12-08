"""Chunk coverage of the text index.

Without a multimodal client, all chunks are text chunks. With a client,
image-bearing chunks go to the multimodal collection and the remaining
text points carry the expected text count while keeping their original
chunk indexes. Older points have only the total count.

Reconcile compares whole files. Each index records ``CHUNK_COVERAGE_KEY``: below ``CHUNK_COVERAGE_VERSION`` the next run
reads the stored payloads once (no vectors, no re-chunking), re-processes only
the incomplete files -- their stored chunks are reused by content hash, so
only the missing chunks are embedded -- and records the current version. A
complete index records it without processing anything. Bump the version only
for a change that leaves already-indexed files incomplete again.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping, Optional, Set, Tuple

#: Version of the chunk routing an index's stored files were checked against.
CHUNK_COVERAGE_VERSION = 1
#: Index metadata key holding the version the store was last checked against.
CHUNK_COVERAGE_KEY = "chunk_coverage_version"


def recorded_coverage_version(metadata: Mapping[str, Any]) -> int:
    """The chunk coverage version an index metadata records; 0 when absent or
    malformed (an index older than the check)."""
    value = metadata.get(CHUNK_COVERAGE_KEY)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def coverage_is_current(metadata: Mapping[str, Any]) -> bool:
    """Whether the index was checked against the current chunk routing."""
    return recorded_coverage_version(metadata) >= CHUNK_COVERAGE_VERSION


def incomplete_chunk_paths(
    points: Iterable[Mapping[str, Any]], current_branch: Optional[str]
) -> Set[str]:
    """Stored paths whose visible version lacks some of its chunks.

    Points are grouped by ``(path, file_hash)``: one version of a file. A
    point hidden on ``current_branch`` belongs to another branch's version and
    is ignored, so re-processing the file as it is now always clears it. A
    version is incomplete when it has fewer distinct in-range chunk indexes
    than the expected text count. Legacy payloads expect every index in
    ``range(total_chunks)``. Points without usable chunk numbers are ignored."""
    seen: Dict[Tuple[str, Any], Set[int]] = {}
    totals: Dict[Tuple[str, Any], int] = {}
    for point in points:
        payload = point.get("payload") or {}
        path = payload.get("path")
        index = _count(payload.get("chunk_index"))
        total = _count(payload.get("total_chunks"))
        if not isinstance(path, str) or index is None or total is None:
            continue
        if current_branch and current_branch in (payload.get("hidden_branches") or []):
            continue
        key = (path, payload.get("file_hash"))
        indexes = seen.setdefault(key, set())
        if index < total:
            indexes.add(index)
        text_count = _count(payload.get("text_chunk_count"))
        expected = text_count if text_count and text_count <= total else total
        totals[key] = max(totals.get(key, 0), expected)
    return {
        path
        for (path, file_hash), total in totals.items()
        if len(seen[(path, file_hash)]) < total
    }


def _count(value: object) -> Optional[int]:
    """``value`` when it is a non-negative int (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value
