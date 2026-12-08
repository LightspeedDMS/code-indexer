"""Run-boundary durability flush + integrity gate for ordinary golden-repo
refresh (Bug #1506).

Ordinary refresh (`RefreshScheduler._execute_refresh` -> `_index_source`)
writes `chunks.db` in place against the live `master_path` with zero
integrity gating before publish. This test module proves the new gate
module (`code_indexer.global_repos.refresh_integrity_gate`):

1. Discovers only CHUNKS_DB-layout collections under an index dir (a
   SHARDED_JSON collection has no chunks.db to check -- must skip cleanly,
   never error).
2. Detects GENUINE SQLite corruption via flush_durable() + a fresh-connection
   PRAGMA integrity_check -- using a REAL chunks.db file that is REALLY
   corrupted (a targeted byte-flip at the file's midpoint, the exact
   technique Bug #1486's own test suite empirically confirmed produces a
   database that still OPENS and even answers simple queries, but fails
   integrity_check). No sqlite3 mocking anywhere in this file.
3. Self-heals a corrupt chunks.db by restoring it from the corresponding
   collection in a "last known good" snapshot directory with an atomic
   single-file copy (Bug #2157) -- proven via a REAL restore, verified by
   reading the restored file back with a real ChunkStore.
"""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import traceback
from pathlib import Path
from typing import Any, Iterator

import pytest

from code_indexer.global_repos.refresh_integrity_gate import (
    RefreshIntegrityGateResult,
    count_collection_points,
    discover_chunks_db_collection_dirs,
    flush_and_check_chunks_db_integrity,
    restore_chunks_db_file,
    run_refresh_integrity_gate,
)
from code_indexer.storage.shared.chunk_layout import (
    MULTIMODAL_CONTAINER_DIRNAME,
    ChunkLayout,
    resolve_chunk_layout,
    write_chunks_db_discriminator,
)
from code_indexer.storage.sqlite_chunk_store import ChunkStore


def _write_collection_meta(collection_dir: Path) -> None:
    collection_dir.mkdir(parents=True, exist_ok=True)
    (collection_dir / "collection_meta.json").write_text(
        json.dumps({"name": collection_dir.name, "vector_size": 4})
    )


def _make_chunks_db_collection(collection_dir: Path, records: list) -> Path:
    """Build a real CHUNKS_DB-layout collection directory: collection_meta.json
    + a real chunks.db (written via the real ChunkStore write path, not
    hand-crafted bytes) + the durable discriminator flip. Returns the
    chunks.db path."""
    _write_collection_meta(collection_dir)
    chunks_db_path = collection_dir / "chunks.db"
    with ChunkStore(chunks_db_path) as store:
        store.write_batch(records)
    write_chunks_db_discriminator(collection_dir)
    assert resolve_chunk_layout(collection_dir) == ChunkLayout.CHUNKS_DB
    return chunks_db_path


def _make_sharded_json_collection(collection_dir: Path) -> None:
    """A legacy SHARDED_JSON collection: collection_meta.json with no
    chunks_db discriminator, and no chunks.db file at all."""
    _write_collection_meta(collection_dir)
    assert resolve_chunk_layout(collection_dir) == ChunkLayout.SHARDED_JSON


def _real_records(count: int) -> list:
    """Enough real records to span multiple SQLite pages -- required so a
    targeted mid-file byte-flip corrupts an INNER data page while leaving
    the header/schema openable (Bug #1486's own empirically-confirmed
    corruption technique)."""
    records = []
    for i in range(count):
        records.append(
            {
                "id": f"point-{i:04d}",
                "vector": [float(i), float(i + 1), float(i + 2), float(i + 3)],
                "payload": {"path": f"src/file_{i}.py"},
                "chunk_text": f"def function_{i}(): pass  " + ("x" * 200),
            }
        )
    return records


# SQLite stores a page size of 65536 as 1 in its 16-bit header field
# (0x10000 does not fit in 16 bits), per the SQLite file format spec.
_SQLITE_HEADER_PAGE_SIZE_64K_SENTINEL = 1
_SQLITE_PAGE_SIZE_64K = 65536
_SQLITE_MIN_PAGE_SIZE = 512
_SQLITE_MAX_PAGE_SIZE = 65536
# SQLite file header: page size lives at byte offset 16-17 (big-endian
# uint16), so the header must be at least 18 bytes long to read it.
_SQLITE_HEADER_PAGE_SIZE_OFFSET_START = 16
_SQLITE_HEADER_PAGE_SIZE_OFFSET_END = 18
_SQLITE_MIN_HEADER_LENGTH = _SQLITE_HEADER_PAGE_SIZE_OFFSET_END
_FIRST_INTERIOR_PAGE_INDEX = 1  # page 0 is the header/schema page
_BYTE_FLIP_XOR_MASK = 0xFF


def _is_valid_sqlite_page_size(page_size: int) -> bool:
    """SQLite page sizes are a power of two between 512 and 65536,
    inclusive, per the SQLite file format spec."""
    in_range = _SQLITE_MIN_PAGE_SIZE <= page_size <= _SQLITE_MAX_PAGE_SIZE
    is_power_of_two = (page_size & (page_size - 1)) == 0
    return in_range and is_power_of_two


def _flip_bytes_at_midpoint(path: Path, span: int = 200) -> None:
    """Corrupt real table/index B-tree content so PRAGMA integrity_check
    reliably detects it, while the database still OPENS fine (Bug #1486's
    original empirical finding).

    Flips a span at the midpoint of EVERY interior page (skipping page 0,
    the header/schema page) instead of a single file-midpoint offset -- a
    single offset stopped being reliable once Bug #1575 Part A's indexed
    ``type`` column shifted page packing, sometimes landing the flip on
    unused padding. Hitting every interior page guarantees at least one
    flip lands inside real content. Page size is read from the file's own
    header (bytes 16-17, big-endian) rather than assumed."""
    if span <= 0:
        raise ValueError(f"span must be positive, got {span}")

    raw = path.read_bytes()
    if len(raw) < _SQLITE_MIN_HEADER_LENGTH:
        raise ValueError(f"{path} is too small to be a valid SQLite file")

    page_size = int.from_bytes(
        raw[_SQLITE_HEADER_PAGE_SIZE_OFFSET_START:_SQLITE_HEADER_PAGE_SIZE_OFFSET_END],
        "big",
    )
    if page_size == _SQLITE_HEADER_PAGE_SIZE_64K_SENTINEL:
        page_size = _SQLITE_PAGE_SIZE_64K
    if not _is_valid_sqlite_page_size(page_size):
        raise ValueError(f"{path} has an invalid SQLite page size: {page_size}")

    size = path.stat().st_size
    with open(path, "r+b") as f:
        page = _FIRST_INTERIOR_PAGE_INDEX
        while page * page_size < size:
            offset = page * page_size + (page_size // 2)
            f.seek(offset)
            data = f.read(min(span, size - offset))
            f.seek(offset)
            f.write(bytes(b ^ _BYTE_FLIP_XOR_MASK for b in data))
            page += 1


class TestDiscoverChunksDbCollectionDirs:
    def test_finds_only_chunks_db_layout_collections(self, tmp_path: Path) -> None:
        index_dir = tmp_path / "index"
        index_dir.mkdir()

        chunks_db_coll = index_dir / "semantic_coll"
        _make_chunks_db_collection(chunks_db_coll, _real_records(3))

        sharded_coll = index_dir / "legacy_coll"
        _make_sharded_json_collection(sharded_coll)

        result = discover_chunks_db_collection_dirs(index_dir)

        assert result == [chunks_db_coll]

    def test_missing_index_dir_returns_empty_list_not_error(
        self, tmp_path: Path
    ) -> None:
        missing = tmp_path / "does-not-exist"
        assert discover_chunks_db_collection_dirs(missing) == []

    def test_index_dir_with_no_collections_returns_empty_list(
        self, tmp_path: Path
    ) -> None:
        index_dir = tmp_path / "index"
        index_dir.mkdir()
        assert discover_chunks_db_collection_dirs(index_dir) == []

    def test_multimodal_container_marker_stat_error_is_unknown_layout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        index = tmp_path / "index"
        container = index / MULTIMODAL_CONTAINER_DIRNAME
        container.mkdir(parents=True)
        marker = container / "collection_meta.json"
        real_stat = Path.stat

        def stat_with_marker_error(path: Path, **kwargs: Any) -> os.stat_result:
            if path == marker:
                raise OSError(errno.EIO, "collection marker stat failed", path)
            return real_stat(path, **kwargs)

        with monkeypatch.context() as scoped:
            scoped.setattr(Path, "stat", stat_with_marker_error)
            result = run_refresh_integrity_gate(
                source_index_dir=index, healthy_index_dir=None, previous_points={}
            )

        assert not result.passed
        assert not result.checked_collections
        assert len(result.failures) == 1
        assert result.failures[0].collection_dir == container
        assert result.failures[0].check_inconclusive


class TestFlushAndCheckChunksDbIntegrity:
    def test_healthy_db_passes(self, tmp_path: Path) -> None:
        collection_dir = tmp_path / "coll"
        chunks_db_path = _make_chunks_db_collection(collection_dir, _real_records(20))

        ok, detail = flush_and_check_chunks_db_integrity(chunks_db_path)

        assert ok is True
        assert detail == "ok"

    def test_missing_file_fails_cleanly(self, tmp_path: Path) -> None:
        ok, detail = flush_and_check_chunks_db_integrity(tmp_path / "chunks.db")

        assert ok is False
        assert "does not exist" in detail

    def test_genuinely_corrupted_db_is_detected(self, tmp_path: Path) -> None:
        """RED-then-GREEN discriminating case: a real chunks.db, corrupted
        via a targeted mid-file byte-flip, must fail this gate. This is
        NOT the trivial "file is not a database" case (which any check
        would catch) -- the corrupted file still opens fine; only a real
        PRAGMA integrity_check against a fresh connection detects it."""
        collection_dir = tmp_path / "coll"
        chunks_db_path = _make_chunks_db_collection(collection_dir, _real_records(200))

        _flip_bytes_at_midpoint(chunks_db_path)

        # Sanity: confirm the corruption technique produced a genuinely
        # openable-but-corrupt file (not a hard-broken file that any naive
        # check would trivially catch).
        import sqlite3

        conn = sqlite3.connect(str(chunks_db_path))
        try:
            row_count = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()
        finally:
            conn.close()
        assert row_count is not None, (
            "Fixture invariant violated: corrupted file must still be openable "
            "and answer simple queries -- this is the exact 'subtly corrupt "
            "but openable' scenario the gate exists to catch."
        )

        ok, detail = flush_and_check_chunks_db_integrity(chunks_db_path)

        assert ok is False
        assert detail != "ok"


class TestRestoreChunksDbFile:
    def test_restores_corrupt_file_from_healthy_snapshot(self, tmp_path: Path) -> None:
        healthy_collection = tmp_path / "healthy" / "coll"
        healthy_chunks_db = _make_chunks_db_collection(
            healthy_collection, _real_records(10)
        )

        corrupt_collection = tmp_path / "corrupt" / "coll"
        corrupt_chunks_db = _make_chunks_db_collection(
            corrupt_collection, _real_records(10)
        )
        # Overwrite with garbage to simulate the corrupted master_path file.
        corrupt_chunks_db.write_bytes(b"not a valid sqlite database at all")

        restore_chunks_db_file(healthy_chunks_db, corrupt_chunks_db)

        # Verify via a REAL ChunkStore read -- the restored file is a valid,
        # readable chunks.db with the healthy snapshot's data.
        with ChunkStore(corrupt_chunks_db) as store:
            assert store.count() == 10
            record = store.read("point-0000")
        assert record["chunk_text"].startswith("def function_0")

    def test_missing_source_raises_and_leaves_target_intact(
        self, tmp_path: Path
    ) -> None:
        import pytest

        target = tmp_path / "corrupt.db"
        target.write_bytes(b"previous content")

        with pytest.raises(FileNotFoundError):
            restore_chunks_db_file(tmp_path / "healthy.db", target)

        assert target.read_bytes() == b"previous content"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["corrupt.db"]


class TestRunRefreshIntegrityGate:
    def test_skips_cleanly_when_no_chunks_db_collections(self, tmp_path: Path) -> None:
        source_index_dir = tmp_path / "source" / "index"
        _make_sharded_json_collection(source_index_dir / "legacy_coll")

        result = run_refresh_integrity_gate(
            source_index_dir=source_index_dir,
            healthy_index_dir=None,
        )

        assert result.passed is True
        assert result.checked_collections == []
        assert result.failures == []

    def test_passes_when_all_chunks_db_collections_healthy(
        self, tmp_path: Path
    ) -> None:
        source_index_dir = tmp_path / "source" / "index"
        _make_chunks_db_collection(source_index_dir / "coll", _real_records(15))

        result = run_refresh_integrity_gate(
            source_index_dir=source_index_dir,
            healthy_index_dir=None,
        )

        assert result.passed is True
        assert len(result.checked_collections) == 1

    def test_fails_and_self_heals_from_healthy_snapshot(self, tmp_path: Path) -> None:
        healthy_index_dir = tmp_path / "healthy_snapshot" / ".code-indexer" / "index"
        _make_chunks_db_collection(healthy_index_dir / "coll", _real_records(50))

        source_index_dir = tmp_path / "master" / ".code-indexer" / "index"
        source_chunks_db = _make_chunks_db_collection(
            source_index_dir / "coll", _real_records(50)
        )
        _flip_bytes_at_midpoint(source_chunks_db)

        result = run_refresh_integrity_gate(
            source_index_dir=source_index_dir,
            healthy_index_dir=healthy_index_dir,
        )

        assert result.passed is False
        assert len(result.failures) == 1
        failure = result.failures[0]
        assert failure.self_heal_attempted is True
        assert failure.self_heal_succeeded is True

        # master_path's chunks.db must now be genuinely readable again.
        with ChunkStore(source_chunks_db) as store:
            assert store.count() == 50

    def test_fails_without_self_heal_when_no_healthy_snapshot_available(
        self, tmp_path: Path
    ) -> None:
        """First-ever refresh case: no prior snapshot exists to restore
        from. The gate must still fail (refuse to publish) but must not
        attempt/claim a self-heal that cannot happen."""
        source_index_dir = tmp_path / "master" / ".code-indexer" / "index"
        source_chunks_db = _make_chunks_db_collection(
            source_index_dir / "coll", _real_records(50)
        )
        _flip_bytes_at_midpoint(source_chunks_db)

        result = run_refresh_integrity_gate(
            source_index_dir=source_index_dir,
            healthy_index_dir=None,
        )

        assert result.passed is False
        assert len(result.failures) == 1
        failure = result.failures[0]
        assert failure.self_heal_attempted is False
        assert failure.self_heal_succeeded is False

    def test_refuses_to_self_heal_when_healthy_snapshot_itself_is_corrupt(
        self, tmp_path: Path
    ) -> None:
        """Codex review Finding 3: the self-heal source must itself be
        integrity-checked BEFORE being trusted. If the "healthy" snapshot
        is ALSO corrupt, the gate must refuse to restore from it (never
        confidently copy corruption over master_path) and must surface
        this as a more severe condition than an ordinary single-sided
        failure."""
        healthy_index_dir = tmp_path / "healthy_snapshot" / ".code-indexer" / "index"
        healthy_chunks_db = _make_chunks_db_collection(
            healthy_index_dir / "coll", _real_records(50)
        )
        _flip_bytes_at_midpoint(healthy_chunks_db)

        source_index_dir = tmp_path / "master" / ".code-indexer" / "index"
        source_chunks_db = _make_chunks_db_collection(
            source_index_dir / "coll", _real_records(50)
        )
        _flip_bytes_at_midpoint(source_chunks_db)
        corrupt_bytes_before = source_chunks_db.read_bytes()

        result = run_refresh_integrity_gate(
            source_index_dir=source_index_dir,
            healthy_index_dir=healthy_index_dir,
        )

        assert result.passed is False
        assert len(result.failures) == 1
        failure = result.failures[0]
        assert failure.self_heal_attempted is False
        assert failure.self_heal_succeeded is False
        assert failure.source_snapshot_also_corrupt is True

        # Never restored -- master_path's corrupt bytes must be untouched.
        assert source_chunks_db.read_bytes() == corrupt_bytes_before

    def test_self_heal_restore_re_verified_post_restore_failure_is_reported(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Codex review Finding 3: even after the restore copy completes
        without raising, the RESTORED destination must be re-verified via a
        fresh integrity_check before self-heal is reported as successful. A
        restore whose destination fails this post-check must be reported as
        a self-heal FAILURE, never a success."""
        import os
        import shutil

        real_copyfileobj = shutil.copyfileobj

        def copy_then_corrupt(source, destination, *args) -> None:
            """Fault injection: the copy completes without raising but the
            destination is corrupt (e.g. corruption during the copy)."""
            real_copyfileobj(source, destination, *args)
            destination.flush()
            _flip_bytes_at_midpoint(
                Path(os.readlink(f"/proc/self/fd/{destination.fileno()}"))
            )

        monkeypatch.setattr(shutil, "copyfileobj", copy_then_corrupt)

        healthy_index_dir = tmp_path / "healthy_snapshot" / ".code-indexer" / "index"
        _make_chunks_db_collection(healthy_index_dir / "coll", _real_records(50))

        source_index_dir = tmp_path / "master" / ".code-indexer" / "index"
        source_chunks_db = _make_chunks_db_collection(
            source_index_dir / "coll", _real_records(50)
        )
        _flip_bytes_at_midpoint(source_chunks_db)

        result = run_refresh_integrity_gate(
            source_index_dir=source_index_dir,
            healthy_index_dir=healthy_index_dir,
        )

        assert result.passed is False
        assert len(result.failures) == 1
        failure = result.failures[0]
        assert failure.self_heal_attempted is True
        assert failure.self_heal_succeeded is False
        assert failure.self_heal_error is not None
        assert "post-restore" in failure.self_heal_error.lower()


class TestMetadataRestoreAfterSelfHeal:
    """Bug #1509: a self-healed chunks.db (restored from the last-known-good
    snapshot) must NOT be left paired with a sibling metadata-{provider}.json
    that still claims the NEW commit was fully indexed -- _index_source()
    already wrote that stale claim to master_path's .code-indexer/ dir
    earlier in the SAME refresh cycle, before the integrity gate ever runs.
    Without also restoring metadata from the same healthy snapshot, the
    next scheduled refresh's git-ref-only has_changes() check is permanently
    fooled into believing chunks.db is already caught up."""

    def test_self_heal_also_restores_metadata_json_files(self, tmp_path: Path) -> None:
        # Healthy last-known-good snapshot: chunks.db reflects the OLD
        # commit, and its sibling metadata file (one level up from
        # .code-indexer/index/) records that same OLD commit.
        healthy_root = tmp_path / "healthy_snapshot" / ".code-indexer"
        healthy_index_dir = healthy_root / "index"
        _make_chunks_db_collection(healthy_index_dir / "coll", _real_records(50))
        healthy_metadata = healthy_root / "metadata-voyage-ai.json"
        healthy_metadata.write_text(
            json.dumps({"status": "completed", "current_commit": "old_sha"})
        )

        # master_path (source): chunks.db is corrupt, but _index_source()
        # already wrote a metadata file claiming the NEW commit is fully
        # indexed -- this is the pre-existing drift the gate must fix up.
        source_root = tmp_path / "master" / ".code-indexer"
        source_index_dir = source_root / "index"
        source_chunks_db = _make_chunks_db_collection(
            source_index_dir / "coll", _real_records(50)
        )
        _flip_bytes_at_midpoint(source_chunks_db)
        source_metadata = source_root / "metadata-voyage-ai.json"
        source_metadata.write_text(
            json.dumps({"status": "completed", "current_commit": "new_sha"})
        )

        result = run_refresh_integrity_gate(
            source_index_dir=source_index_dir,
            healthy_index_dir=healthy_index_dir,
        )

        assert result.passed is False
        assert len(result.failures) == 1
        assert result.failures[0].self_heal_succeeded is True

        # The chunks.db self-heal succeeded (already covered by other
        # tests) -- the NEW assertion for Bug #1509 is that the sibling
        # metadata file was ALSO restored from the healthy snapshot, so
        # master_path's metadata now honestly reflects what chunks.db
        # actually contains (the OLD, restored commit) rather than the
        # stale "new commit fully indexed" claim.
        restored_metadata = json.loads(source_metadata.read_text())
        assert restored_metadata["current_commit"] == "old_sha"


# ---------------------------------------------------------------------------
# An emptied index is healthy SQLite: the gate must refuse it on its counts.
# ---------------------------------------------------------------------------


def _empty(chunks_db: Path) -> None:
    con = sqlite3.connect(str(chunks_db))
    con.execute("DELETE FROM chunks")
    con.commit()
    con.close()


class TestCountCollectionPoints:
    def test_counts_every_chunks_db_collection_by_name(self, tmp_path: Path) -> None:
        index = tmp_path / "index"
        _make_chunks_db_collection(index / "a", _real_records(7))
        _make_chunks_db_collection(index / "b", [])
        _make_sharded_json_collection(index / "legacy")
        assert count_collection_points(index) == {"a": 7, "b": 0}
        assert count_collection_points(index, include_unreadable=True) == {
            "a": 7,
            "b": 0,
        }

    def test_a_missing_index_dir_has_no_counts(self, tmp_path: Path) -> None:
        assert count_collection_points(tmp_path / "nope") == {}

    def test_an_unreadable_count_is_left_out_not_zero(self, tmp_path: Path) -> None:
        """Unknown is not zero: a zero would read as a collapse."""
        index = tmp_path / "index"
        chunks_db = _make_chunks_db_collection(index / "a", _real_records(3))
        chunks_db.write_bytes(b"not a database at all " * 64)
        assert count_collection_points(index) == {}


class TestCollapseRefusal:
    @pytest.mark.parametrize(
        ("side", "fault", "published_size", "refreshed_size", "decision", "nested"),
        [
            ("published", "layout", 20, 0, "proof", False),
            ("published", "missing-layout", 20, 0, "proof", False),
            ("published", "malformed-layout", 20, 0, "proof", False),
            ("published", "layout", 20, 1, "publish", False),
            ("published", "layout", 20, None, "proof", False),
            ("published", "listing", 20, 0, "proof", False),
            ("published", "listing", 20, 1, "publish", False),
            ("published", "listing", 20, None, "proof", False),
            ("refreshed", "layout", 20, 1, "refuse", False),
            ("refreshed", "listing", 20, 0, "refuse", False),
            ("refreshed", "check", 20, 1, "refuse", False),
            ("refreshed", "check-stat", 20, 1, "refuse", False),
            ("published", "count", 20, 1, "publish", False),
            ("published", "count", 20, 0, "proof", False),
            ("refreshed", "count", 20, 0, "proof", False),
            ("refreshed", "count", 0, 0, "publish", False),
            ("refreshed", "count", None, 1, "publish", False),
            ("refreshed", "none", None, 0, "publish", False),
            ("refreshed", "none", 0, 0, "publish", False),
            ("refreshed", "none", 0, None, "publish", False),
            ("refreshed", "none", None, None, "publish", False),
            ("published", "none", 20, None, "proof", True),
        ],
    )
    def test_publication_rule(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        side: str,
        fault: str,
        published_size: int | None,
        refreshed_size: int | None,
        decision: str,
        nested: bool,
    ) -> None:
        from code_indexer.global_repos import refresh_integrity_gate

        published = tmp_path / "published" / ".code-indexer" / "index"
        refreshed = tmp_path / "refreshed" / ".code-indexer" / "index"
        collection = (
            Path(MULTIMODAL_CONTAINER_DIRNAME, "coll") if nested else Path("coll")
        )
        for index, size in ((published, published_size), (refreshed, refreshed_size)):
            if size is not None:
                _make_chunks_db_collection(index / collection, _real_records(size))

        fault_index = published if side == "published" else refreshed
        fault_db = fault_index / collection / "chunks.db"
        proof_calls: list[Path] = []
        fault_calls: list[Path] = []
        read_text = Path.read_text
        iterdir = Path.iterdir
        exists = Path.exists

        def read_layout(path: Path, *args: Any, **kwargs: Any) -> str:
            if path == fault_db.with_name("collection_meta.json") and not fault_calls:
                fault_calls.append(path)
                if fault == "missing-layout":
                    raise FileNotFoundError(errno.ENOENT, "layout missing")
                if fault == "malformed-layout":
                    return "{invalid"
                raise OSError(errno.EIO, "layout unreadable")
            return read_text(path, *args, **kwargs)

        def list_collections(path: Path) -> Iterator[Path]:
            if path == fault_index and not fault_calls:
                fault_calls.append(path)
                raise OSError(errno.EIO, "collection listing unreadable")
            return iterdir(path)

        def store_exists(path: Path) -> bool:
            if path == fault_db:
                fault_calls.append(path)
                raise OSError(errno.EIO, "store stat failed")
            return exists(path)

        def open_count(path: Path, **kwargs: Any) -> ChunkStore:
            if path == fault_db and (fault == "check" or kwargs.get("read_only")):
                fault_calls.append(path)
                raise OSError(errno.EIO, "store unreadable")
            return ChunkStore(path, **kwargs)

        def prove_empty(root: Path) -> bool:
            proof_calls.append(root)
            return source_empty

        if fault.endswith("layout"):
            monkeypatch.setattr(Path, "read_text", read_layout)
        elif fault == "listing":
            monkeypatch.setattr(Path, "iterdir", list_collections)
        elif fault == "check-stat":
            monkeypatch.setattr(Path, "exists", store_exists)
        elif fault != "none":
            monkeypatch.setattr(refresh_integrity_gate, "ChunkStore", open_count)

        for source_empty in (False, True):
            fault_calls.clear()
            proof_calls.clear()
            before = count_collection_points(published, include_unreadable=True)
            if nested:
                assert before == {collection.as_posix(): published_size}
            result = run_refresh_integrity_gate(
                source_index_dir=refreshed,
                healthy_index_dir=published,
                previous_points=before,
                restore_missing_stores=True,
                delegated_source_is_empty=prove_empty,
            )
            if fault != "none":
                assert fault_calls
            assert proof_calls == (
                [refreshed.parent.parent] if decision == "proof" else []
            )
            assert result.passed is (
                decision == "publish" or (decision == "proof" and source_empty)
            )
            assert bool(result.collapse_refusals) is (
                decision == "proof" and not source_empty
            )
            assert bool(result.failures) is (decision == "refuse")
            assert all(failure.check_inconclusive for failure in result.failures)

    def test_a_collection_emptied_since_publish_fails_the_gate(
        self, tmp_path: Path
    ) -> None:
        index = tmp_path / "index"
        chunks_db = _make_chunks_db_collection(index / "coll", _real_records(20))
        before = count_collection_points(index)
        _empty(chunks_db)

        result = run_refresh_integrity_gate(
            source_index_dir=index, healthy_index_dir=None, previous_points=before
        )

        assert result.passed is False
        assert not result.failures
        assert result.collapse_refusals == {
            "coll": "collection collapsed from 20 points to 0 -- refusing to publish "
            "an emptied index; source emptiness could not be verified"
        }

    @pytest.mark.parametrize(
        ("files", "passes"),
        [({}, True), ({"app.py": "def f():\n    return 1\n"}, False)],
    )
    def test_a_collapse_publishes_only_when_the_repository_has_nothing_to_index(
        self, tmp_path: Path, files: dict, passes: bool
    ) -> None:
        from code_indexer.config import Config, ConfigManager

        root = tmp_path / "repo"
        index = root / ".code-indexer" / "index"
        chunks_db = _make_chunks_db_collection(index / "coll", _real_records(20))
        ConfigManager(root / ".code-indexer" / "config.json").save(
            Config(codebase_dir=root)
        )
        before = count_collection_points(index)
        _empty(chunks_db)
        for name, text in files.items():
            (root / name).write_text(text)

        result = run_refresh_integrity_gate(
            source_index_dir=index, healthy_index_dir=None, previous_points=before
        )

        assert result.passed is passes

    @pytest.mark.parametrize("source", ["root-metadata", "external-gitignore"])
    def test_collapse_uses_server_indexing_rules(
        self, tmp_path: Path, source: str
    ) -> None:
        from code_indexer.config import Config, ConfigManager
        from code_indexer.indexing.file_finder import FileFinder

        root = tmp_path / "repo"
        index = root / ".code-indexer" / "index"
        chunks_db = _make_chunks_db_collection(index / "coll", _real_records(20))
        config = Config(codebase_dir=root, file_extensions=["md"])
        if source == "root-metadata":
            config.exclude_dirs.remove(".code-indexer")
            retained = index.parent / "retained.md"
        else:
            retained = root / "retained.md"
            external_rules = tmp_path / "gitignore"
            external_rules.write_text("retained.md\n")
            (root / ".gitignore").symlink_to(external_rules)
        retained.write_text("# Retained\n")
        manager = ConfigManager(index.parent / "config.json")
        manager.save(config)
        server_config = manager.load()
        server_config.confine_to_codebase_root()
        assert list(FileFinder(server_config).find_files()) == [retained]
        before = count_collection_points(index)
        _empty(chunks_db)

        result = run_refresh_integrity_gate(
            source_index_dir=index, healthy_index_dir=None, previous_points=before
        )

        assert not result.passed

    def test_collapse_refuses_when_a_source_directory_cannot_be_listed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from code_indexer.config import Config, ConfigManager

        root = tmp_path / "repo"
        index = root / ".code-indexer" / "index"
        chunks_db = _make_chunks_db_collection(index / "coll", _real_records(20))
        ConfigManager(index.parent / "config.json").save(Config(codebase_dir=root))
        retained = root / "src"
        retained.mkdir()
        (retained / "retained.py").write_text("value = 1\n")
        before = count_collection_points(index)
        _empty(chunks_db)
        scandir = os.scandir

        def blocked(path: str | Path) -> os.ScandirIterator[str]:
            if Path(path) == retained:
                raise PermissionError(errno.EACCES, "Permission denied", path)
            return scandir(path)

        monkeypatch.setattr(os, "scandir", blocked)
        result = run_refresh_integrity_gate(
            source_index_dir=index, healthy_index_dir=None, previous_points=before
        )

        assert not result.passed
        assert not result.failures
        assert list(result.collapse_refusals) == ["coll"]

    def test_collapse_refuses_directory_classification_error_after_preflight(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from code_indexer.config import Config, ConfigManager
        from code_indexer.global_repos.local_source_manifest import (
            record_source_manifest,
        )

        root = tmp_path / "repo"
        index = root / ".code-indexer" / "index"
        db = _make_chunks_db_collection(index / "coll", _real_records(20))
        ConfigManager(index.parent / "config.json").save(Config(codebase_dir=root))
        source_dir = root / "src"
        source_dir.mkdir()
        retained = source_dir / "retained.md"
        retained.write_text("# Retained\n")
        assert record_source_manifest(str(root), None).reconcile
        before = count_collection_points(index)
        _empty(db)

        def run_gate() -> RefreshIntegrityGateResult:
            return run_refresh_integrity_gate(
                source_index_dir=index, healthy_index_dir=None, previous_points=before
            )

        assert not run_gate().passed
        real_scandir = os.scandir
        failures = 0

        class StaleDirectoryEntry:
            def __init__(self, entry: os.DirEntry[str]) -> None:
                self.entry = entry

            def __getattr__(self, name: str) -> Any:
                return getattr(self.entry, name)

            def is_dir(self, *, follow_symlinks: bool = True) -> bool:
                nonlocal failures
                failures += 1
                raise OSError(errno.ESTALE, "Stale file handle", self.entry.path)

        class StaleScandir:
            def __init__(self, entries: os.ScandirIterator[str]) -> None:
                self.entries = entries

            def __iter__(self) -> Iterator[os.DirEntry[str] | StaleDirectoryEntry]:
                return self

            def __next__(self) -> os.DirEntry[str] | StaleDirectoryEntry:
                entry = next(self.entries)
                if Path(entry.path) == source_dir:
                    return StaleDirectoryEntry(entry)
                return entry

            def __enter__(self) -> StaleScandir:
                return self

            def __exit__(self, *exc: object) -> None:
                self.entries.close()

        def stale_scandir(path: str | Path) -> StaleScandir:
            return StaleScandir(real_scandir(path))

        with monkeypatch.context() as scoped:
            scoped.setattr(os, "scandir", stale_scandir)
            result = run_gate()

        assert failures == 1
        assert retained.read_text() == "# Retained\n"
        assert not result.passed
        assert not result.failures
        assert list(result.collapse_refusals) == ["coll"]

    def test_collapse_refuses_when_eligible_symlink_resolution_fails(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from code_indexer.config import Config, ConfigManager

        root = tmp_path / "repo"
        index = root / ".code-indexer" / "index"
        db = _make_chunks_db_collection(index / "coll", _real_records(20))
        ConfigManager(index.parent / "config.json").save(Config(codebase_dir=root))
        target = root / "content.unknown"
        target.write_text("# Retained\n")
        link = root / "retained.md"
        link.symlink_to(target)
        before = count_collection_points(index)
        _empty(db)

        def run_gate() -> RefreshIntegrityGateResult:
            return run_refresh_integrity_gate(
                source_index_dir=index, healthy_index_dir=None, previous_points=before
            )

        assert not run_gate().passed
        real_resolve = Path.resolve

        def stale_resolve(path: Path, strict: bool = False) -> Path:
            if path == link:
                raise OSError(errno.ESTALE, "Stale file handle", path)
            return real_resolve(path, strict=strict)

        with monkeypatch.context() as scoped:
            scoped.setattr(Path, "resolve", stale_resolve)
            result = run_gate()

        assert link.read_text() == "# Retained\n"
        assert any(
            record.levelname == "WARNING" and "Stale file handle" in record.getMessage()
            for record in caplog.records
        )
        assert not result.passed
        assert not result.failures
        assert list(result.collapse_refusals) == ["coll"]

    @pytest.mark.parametrize("rule_source", ["gitignore", "override"])
    def test_collapse_refuses_when_source_eligibility_rules_cannot_be_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule_source: str
    ) -> None:
        from code_indexer.config import OVERRIDE_FILENAME, Config, ConfigManager

        root = tmp_path / "repo"
        index = root / ".code-indexer" / "index"
        db = _make_chunks_db_collection(index / "coll", _real_records(20))
        ConfigManager(index.parent / "config.json").save(Config(codebase_dir=root))
        retained = root / "build" / "retained.md"
        retained.parent.mkdir()
        retained.write_text("# Retained\n")
        if rule_source == "gitignore":
            rules = root / ".gitignore"
            rules.write_text("!build/\n!build/retained.md\n")
        else:
            rules = root / OVERRIDE_FILENAME
            rules.write_text(
                "add_extensions: []\n"
                "remove_extensions: []\n"
                "add_exclude_dirs: []\n"
                "add_include_dirs: []\n"
                "force_include_patterns: [build/retained.md]\n"
                "force_exclude_patterns: []\n"
            )
        before = count_collection_points(index)
        _empty(db)

        def run_gate() -> RefreshIntegrityGateResult:
            return run_refresh_integrity_gate(
                source_index_dir=index, healthy_index_dir=None, previous_points=before
            )

        assert not run_gate().passed
        real_open = open
        failures = 0

        def stale_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal failures
            if file == rules:
                failures += 1
                raise OSError(errno.ESTALE, "Stale file handle", rules)
            return real_open(file, *args, **kwargs)

        with monkeypatch.context() as scoped:
            scoped.setattr("builtins.open", stale_open)
            result = run_gate()

        assert failures == 1
        assert retained.read_text() == "# Retained\n"
        assert not result.passed
        assert not result.failures
        assert list(result.collapse_refusals) == ["coll"]

    @pytest.mark.parametrize("error", [errno.ESTALE, errno.EACCES, errno.EIO])
    def test_collapse_refuses_when_a_source_eligibility_stat_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: int
    ) -> None:
        from code_indexer.config import Config, ConfigManager
        from code_indexer.indexing.file_finder import FileFinder

        root = tmp_path / "repo"
        index = root / ".code-indexer" / "index"
        db = _make_chunks_db_collection(index / "coll", _real_records(20))
        config = Config(codebase_dir=root)
        ConfigManager(index.parent / "config.json").save(config)
        retained = root / "retained.md"
        retained.write_text("# Retained\n")
        before = count_collection_points(index)
        _empty(db)

        def run_gate() -> RefreshIntegrityGateResult:
            return run_refresh_integrity_gate(
                source_index_dir=index, healthy_index_dir=None, previous_points=before
            )

        assert run_gate().passed is False
        real_stat = Path.stat
        visits = 0

        def stat_with_eligibility_failure(path: Path, **kwargs: Any) -> os.stat_result:
            nonlocal visits
            if (
                path == retained
                and kwargs.get("follow_symlinks", True)
                and any(
                    frame.name in {"file_size", "_check_file_eligibility"}
                    for frame in traceback.extract_stack(limit=8)
                )
            ):
                visits += 1
                raise OSError(error, os.strerror(error), path)
            return real_stat(path, **kwargs)

        with monkeypatch.context() as scoped:
            scoped.setattr(Path, "stat", stat_with_eligibility_failure)
            result = run_gate()
            assert visits == 1
            visits = 0
            assert list(FileFinder(config).find_files()) == []
            assert visits == 1

        assert retained.read_text() == "# Retained\n"
        assert result.passed is False
        assert not result.failures
        assert list(result.collapse_refusals) == ["coll"]

    def test_a_collection_that_vanished_fails_the_gate(self, tmp_path: Path) -> None:
        index = tmp_path / "index"
        _make_chunks_db_collection(index / "keep", _real_records(2))
        result = run_refresh_integrity_gate(
            source_index_dir=index,
            healthy_index_dir=None,
            previous_points={"keep": 2, "gone": 5},
        )
        assert result.passed is False
        assert not result.failures
        assert list(result.collapse_refusals) == ["gone"]

    def test_integrity_check_without_publication_context_passes(
        self, tmp_path: Path
    ) -> None:
        index = tmp_path / "index"
        _make_chunks_db_collection(index / "coll", [])
        result = run_refresh_integrity_gate(
            source_index_dir=index, healthy_index_dir=None
        )
        assert result.passed is True

    def test_a_large_drop_publishes_but_is_logged(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Only zero is refused: a real mass deletion would otherwise be
        refused forever, since the previous count never changes."""
        index = tmp_path / "index"
        _make_chunks_db_collection(index / "coll", _real_records(3))
        result = run_refresh_integrity_gate(
            source_index_dir=index,
            healthy_index_dir=None,
            previous_points={"coll": 100},
        )
        assert result.passed is True
        assert any(
            "shrank coll from 100 to 3" in r.getMessage() for r in caplog.records
        )

    def test_a_large_drop_warning_names_the_index(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        index = tmp_path / "index"
        _make_chunks_db_collection(index / "coll", _real_records(3))
        with caplog.at_level("WARNING"):
            result = run_refresh_integrity_gate(
                source_index_dir=index,
                healthy_index_dir=None,
                previous_points={"coll": 100},
            )
        assert result.passed is True
        (warning,) = [r for r in caplog.records if r.levelname == "WARNING"]
        assert warning.getMessage() == (
            f"Refresh shrank coll from 100 to 3 points in {index} -- publishing, "
            "but verify the repository really lost that much."
        )


def _make_bookkeeping_dirs(index: Path) -> None:
    quarantine = index / ".dedup-quarantine"
    quarantine.mkdir(parents=True)
    (quarantine / "vector_0001.json.quarantined").write_text("{}")
    temporal = index / "code-indexer-temporal"
    temporal.mkdir()
    (temporal / "temporal_meta.json").write_text("{}")


class TestOnlyLostPointsAreACollapse:
    @pytest.mark.parametrize(
        ("code_after", "passes"), [(21, True), (0, False)], ids=["code-kept", "N->0"]
    )
    def test_an_already_empty_collection_beside_a_populated_one(
        self, tmp_path: Path, code_after: int, passes: bool
    ) -> None:
        published = tmp_path / "published" / ".code-indexer" / "index"
        refreshed = tmp_path / "refreshed" / ".code-indexer" / "index"
        _make_chunks_db_collection(published / "voyage-code-3", _real_records(20))
        _make_chunks_db_collection(published / "voyage-multimodal-3", [])
        _make_chunks_db_collection(
            refreshed / "voyage-code-3", _real_records(code_after)
        )
        _make_chunks_db_collection(refreshed / "voyage-multimodal-3", [])
        proof_calls: list[Path] = []

        def repository_has_files(root: Path) -> bool:
            proof_calls.append(root)
            return False

        result = run_refresh_integrity_gate(
            source_index_dir=refreshed,
            healthy_index_dir=published,
            previous_points=count_collection_points(published, include_unreadable=True),
            delegated_source_is_empty=repository_has_files,
        )

        assert result.passed is passes
        assert not result.failures
        assert list(result.collapse_refusals) == ([] if passes else ["voyage-code-3"])
        assert proof_calls == ([] if passes else [refreshed.parent.parent])

    def test_bookkeeping_dirs_are_not_collections(self, tmp_path: Path) -> None:
        published = tmp_path / "published" / ".code-indexer" / "index"
        refreshed = tmp_path / "refreshed" / ".code-indexer" / "index"
        for index, size in ((published, 20), (refreshed, 21)):
            _make_chunks_db_collection(index / "voyage-code-3", _real_records(size))
            _make_bookkeeping_dirs(index)

        before = count_collection_points(published, include_unreadable=True)
        result = run_refresh_integrity_gate(
            source_index_dir=refreshed,
            healthy_index_dir=published,
            previous_points=before,
            restore_missing_stores=True,
        )

        assert before == {"voyage-code-3": 20}
        assert result.passed is True
        assert not result.failures
        assert result.checked_collections == [refreshed / "voyage-code-3"]


class TestMissingPublishedMetadataFailsClosed:
    @pytest.mark.parametrize("fault", ["deleted", "transient-enoent"])
    def test_published_collection_without_metadata_needs_the_proof(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
    ) -> None:
        published = tmp_path / "published" / ".code-indexer" / "index"
        refreshed = tmp_path / "refreshed" / ".code-indexer" / "index"
        _make_chunks_db_collection(published / "coll", _real_records(20))
        _make_chunks_db_collection(refreshed / "coll", [])
        meta = published / "coll" / "collection_meta.json"
        stat_faults: list[Path] = []
        real_stat = Path.stat

        def stat_with_one_enoent(path: Path, **kwargs: Any) -> os.stat_result:
            if path == meta and not stat_faults:
                stat_faults.append(path)
                raise FileNotFoundError(errno.ENOENT, "transient", path)
            return real_stat(path, **kwargs)

        if fault == "deleted":
            meta.unlink()
            before = count_collection_points(published, include_unreadable=True)
        else:
            with monkeypatch.context() as scoped:
                scoped.setattr(Path, "stat", stat_with_one_enoent)
                before = count_collection_points(published, include_unreadable=True)
            assert stat_faults == [meta]
        proof_calls: list[Path] = []

        def repository_has_files(root: Path) -> bool:
            proof_calls.append(root)
            return False

        result = run_refresh_integrity_gate(
            source_index_dir=refreshed,
            healthy_index_dir=published,
            previous_points=before,
            restore_missing_stores=True,
            delegated_source_is_empty=repository_has_files,
        )

        assert result.passed is False
        assert result.collapse_refusals
        assert proof_calls == [refreshed.parent.parent]

    def test_absent_from_an_incomplete_baseline_is_not_known_empty(
        self, tmp_path: Path
    ) -> None:
        published = tmp_path / "published" / ".code-indexer" / "index"
        refreshed = tmp_path / "refreshed" / ".code-indexer" / "index"
        _make_chunks_db_collection(published / "coll", _real_records(20))
        _make_chunks_db_collection(published / "other", _real_records(30))
        _make_chunks_db_collection(refreshed / "coll", [])
        _make_chunks_db_collection(refreshed / "other", _real_records(30))
        (published / "coll" / "collection_meta.json").unlink()
        proof_calls: list[Path] = []

        def repository_has_files(root: Path) -> bool:
            proof_calls.append(root)
            return False

        result = run_refresh_integrity_gate(
            source_index_dir=refreshed,
            healthy_index_dir=published,
            previous_points=count_collection_points(published, include_unreadable=True),
            restore_missing_stores=True,
            delegated_source_is_empty=repository_has_files,
        )

        assert result.passed is False
        assert list(result.collapse_refusals) == ["coll"]
        assert proof_calls == [refreshed.parent.parent]
