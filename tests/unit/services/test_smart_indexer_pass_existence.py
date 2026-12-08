"""Resume, recorded failures and self-heal ask the PASS whether a file exists.

Each of these filtered its candidates with a local ``Path.exists()``. On a pod
without the checkout that is False for every file, and none of them failed --
each quietly did nothing, then cleared the record of what it had been asked
to do:

* a resumed run kept none of its remaining files and completed as done;
* the files the previous run could not index were dropped AND the stored
  retry list was rewritten empty, so they were never retried;
* self-heal-wiped files were skipped, and the pending set that would have
  brought them back is cleared once the run succeeds.

Pinned against that shape: an empty directory here, and a delegated manifest
listing the repository held elsewhere. ``_exists_in_this_pass`` answers from
the manifest when a pass has one, and from the disk exactly as before when not.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, List, Optional
from unittest.mock import MagicMock

import pytest

from code_indexer.config import Config
from code_indexer.indexing.processor import ProcessingStats
from code_indexer.indexing.repo_manifest import RepoManifest
from code_indexer.server.storage.shared.content_backend import ContentEntry
from code_indexer.services.clean_slot_tracker import CleanSlotTracker
from code_indexer.services.smart_indexer import SmartIndexer

PRESENT = "src/a.py"
GONE = "src/gone.py"
COLLECTION = "voyage-code-3"


@pytest.fixture
def codebase(tmp_path: Path) -> Path:
    """What a mount-less pod holds at the golden repo's path."""
    here = tmp_path / "golden-repos" / "example-router"
    (here / ".code-indexer").mkdir(parents=True)
    return here


def _manifest(root: Path) -> RepoManifest:
    entry = ContentEntry(path=PRESENT, size=1, blob_sha="a" * 40, is_symlink=False)
    return RepoManifest(root, {PRESENT: entry}, backend_is_local=False)


class _RecordingIndexer(SmartIndexer):
    processed: List[List[Path]]
    progressive_metadata: MagicMock

    def process_files_high_throughput(
        self,
        files: List[Path],
        vector_thread_count: int,
        batch_size: int = 50,
        progress_callback: Optional[Callable] = None,
        slot_tracker: Optional[CleanSlotTracker] = None,
        fts_manager: Optional[Any] = None,
    ) -> ProcessingStats:
        self.processed.append(list(files))
        return ProcessingStats()


def _indexer(codebase: Path, manifest: Optional[RepoManifest]) -> _RecordingIndexer:
    indexer = _RecordingIndexer.__new__(_RecordingIndexer)
    indexer.config = Config(codebase_dir=codebase)
    indexer.config.confine_to_codebase_root()
    indexer.repo_manifest = manifest
    indexer.vector_store_client = MagicMock()
    indexer.vector_store_client.get_pending_self_heal_reprocess_paths.return_value = (
        frozenset({PRESENT, GONE})
    )
    indexer.vector_store_client.resolve_collection_name.return_value = COLLECTION
    indexer.progressive_metadata = MagicMock()
    indexer.file_finder = MagicMock()
    indexer.file_finder.is_eligible.return_value = True
    indexer.progress_log = MagicMock()
    indexer.embedding_provider = MagicMock()
    indexer.processed = []
    return indexer


def test_pending_self_heal_paths_are_folded_in_from_the_manifest(
    codebase: Path,
) -> None:
    indexer = _indexer(codebase, _manifest(codebase))
    _, merged = indexer._fold_in_pending_self_heal_paths(COLLECTION, [])
    assert merged == [codebase / PRESENT]


def test_newly_pending_self_heal_paths_are_reprocessed(codebase: Path) -> None:
    indexer = _indexer(codebase, _manifest(codebase))
    indexer._reprocess_newly_pending_self_heal_paths(
        COLLECTION, [], ProcessingStats(), 1, None, None
    )
    assert indexer.processed == [[codebase / PRESENT]]


def test_recorded_failures_are_retried_and_not_wiped(codebase: Path) -> None:
    indexer = _indexer(codebase, _manifest(codebase))
    indexer.progressive_metadata.metadata = {
        "failed_file_paths": [str(codebase / PRESENT), str(codebase / GONE)]
    }

    retried, merged = indexer._merge_recorded_failures([])

    assert retried == [codebase / PRESENT]
    assert merged == [codebase / PRESENT]
    indexer.progressive_metadata.set_failed_file_paths.assert_called_once_with(
        [str(codebase / PRESENT)]
    )


def test_without_a_manifest_the_disk_still_decides(codebase: Path) -> None:
    """The local path is unchanged: only files on this disk count."""
    (codebase / "src").mkdir()
    (codebase / GONE).write_text("x\n")
    indexer = _indexer(codebase, None)
    _, merged = indexer._fold_in_pending_self_heal_paths(COLLECTION, [])
    assert merged == [codebase / GONE]


def test_racy_timestamp_check_never_stats_under_a_delegated_pass(
    codebase: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #2013's racy-timestamp rule stats the working file; under a
    delegated pass the file is not here and the manifest's blob id already
    identifies its content exactly, so the rule does not apply."""
    indexer = _indexer(codebase, _manifest(codebase))
    indexer._reconcile_working_dir_index = {PRESENT: (0.0, "stored-hash")}

    real_stat = Path.stat
    stats: List[Path] = []

    def recording_stat(self: Path, *a: Any, **k: Any) -> Any:
        if str(self).startswith(str(codebase)):
            stats.append(self)
        return real_stat(self, *a, **k)

    monkeypatch.setattr(Path, "stat", recording_stat)
    racy = indexer._working_dir_file_racily_modified(PRESENT)
    monkeypatch.undo()
    assert racy is False
    assert stats == [], "a delegated pass stat'ed the working tree"


def test_racy_timestamp_check_still_runs_locally(codebase: Path) -> None:
    (codebase / "src").mkdir()
    (codebase / PRESENT).write_text("x\n")
    indexer = _indexer(codebase, None)
    indexer._reconcile_working_dir_index = {PRESENT: (0.0, "stored-hash")}
    indexer.file_identifier = MagicMock()
    indexer.file_identifier._get_file_content_hash.return_value = "other-hash"
    assert indexer._working_dir_file_racily_modified(PRESENT) is True
