# ^ invariant publish_memory_catalog => `root/.versioned/cidx-meta/<version>`, points indexed, HNSW published; see #2386
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List

from code_indexer.storage.filesystem_vector_store import FilesystemVectorStore


def publish_memory_catalog(
    root: Path,
    version: str,
    write_files: Callable[[Path], None],
    points: List[Dict[str, Any]],
    collection: str,
    chunks_db: bool = True,
    branch: str = "main",
) -> Path:
    # ^ external a .versioned path opens its chunk store immutable => build beside it, then publish by rename
    build = root / f"build-{version}"
    write_files(build)
    store = FilesystemVectorStore(
        base_path=build / ".code-indexer" / "index",
        project_root=build,
        use_chunks_db_for_new_collections=chunks_db,
    )
    assert store.create_collection(collection, len(points[0]["vector"]))
    store.begin_indexing(collection)
    store.upsert_points(collection, points)
    store.set_hnsw_branch_context(
        collection, branch, {p["payload"]["path"] for p in points}
    )
    store.end_indexing(collection)
    published = root / ".versioned" / "cidx-meta" / version
    published.parent.mkdir(parents=True, exist_ok=True)
    build.rename(published)
    return published
