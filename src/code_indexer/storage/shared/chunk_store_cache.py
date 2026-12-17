"""Per-thread cache of open ChunkStore handles (Story #1492 AC3).

Finding C5 (MEDIUM, report rank 11): ``open_chunk_store_for_path()`` was
called ONCE PER QUERY for mutable collections. ``ChunkStore.__init__``
runs ``_ensure_schema()`` DDL, ``_load_persisted_dim()``, and constructs
fresh zstd compressor/decompressor objects EVERY time it is called --
real, avoidable cost on the query hot path for a REPEAT query against the
SAME collection.

MANDATORY constraint (Story #1456 AC7's established, binding contract):
``sqlite3`` connections are NOT safely shared across threads. This module
respects that ABSOLUTELY: ``ChunkStoreThreadCache`` is built on
``threading.local()`` -- every cached ``ChunkStore`` (and its one open
sqlite3 connection) is visible ONLY to the thread that opened it. Two
different threads calling ``get_or_open()`` for the identical ``db_path``
always receive two DISTINCT ``ChunkStore`` objects with two DISTINCT
connections; nothing here ever hands a connection from one thread to
another. A design that shared one connection across threads would violate
this contract and is explicitly rejected by this implementation.

Cross-thread CLOSE of an IDLE store (#2223, #2218): a connection is still
never USED by two threads, but an idle one (no ``run_reading`` in progress)
may be closed by another thread -- the lease renewal tick hands over stores
on a superseded snapshot once idle for a lease TTL (an idle pool thread never
returns to do it, which pinned deleted snapshots), and the process-wide cap
(``max_open_stores``) hands over the least-recently-used idle store across
all threads. The close itself runs on the ``ChunkStoreCloser`` thread
(``chunk_store_closer.py``), which retries a failed close and releases the
store's reader lease only after a close succeeds. Connections are therefore
opened with ``check_same_thread=False``; the close is claimed under
``_reader_leases_lock`` so it never races a read, the owner drops a claimed
entry on its next access, and ``run_reading`` reopens a store claimed after
``get_or_open`` handed it out.

Invalidation: keyed on ``(str(db_path), mtime_ns)`` -- the CURRENT mtime is
read via a cheap ``os.stat()`` on every ``get_or_open()`` call. A store
whose ``chunks.db`` file was replaced (e.g. ``os.replace`` during a
rebuild/consolidation) gets a fresh mtime, so the stale cached handle is
closed and a new one opened -- it is NEVER used to serve stale or invalid
data. Per-thread cache size is bounded (LRU) so a long-lived worker thread
that touches many distinct collections over its lifetime does not
accumulate an unbounded number of open sqlite3 connections/file
descriptors.

This module does NOT touch the read-only inspection primitive
(``chunk_store_has_real_data``) or the immutable-open branch's semantics --
both remain exactly as Story #1459 hardened them. ``get_or_open()`` simply
wraps ``open_chunk_store_for_path()`` (unchanged), adding a cache layer in
front of it.

Bug #1775 fix -- stale-prefix eviction: golden-repo refresh NEVER replaces
a chunk-store file in place -- every refresh creates a brand-new
``.versioned/<repo>/v_<ts>/.../chunks.db`` path and atomically swaps the
alias pointer (``GoldenRepoManager._cb_swap_alias`` and the other real
alias-swap/publish sites -- see ``server/cache/snapshot_cache_
invalidation.py``). Because the OLD snapshot's own db_path never changes,
the mtime-based invalidation above NEVER fires for it, so the stale handle
(and its open sqlite3 connection / file descriptor) was held forever --
bounded only by the passive per-thread LRU cap, multiplied by thread count
(production incident: ~1260 leaked fds).

Round-3 FINAL design (both an independent Claude review and an
independent Codex review, converged on this after round-2's per-key-only
redesign was found to have deleted the only mechanism that actually
closed leaked handles -- see below): TWO pieces together, not one or the
other.

1. ``_stale_prefixes`` (a plain ``set[str]``) + ``_is_stale()``: the
   round-2 piece, kept as-is because both reviews confirmed it works. A
   cheap (O(path-depth): ``resolved in stale_set`` plus a walk of
   ``PurePosixPath(resolved).parents``), definitive, ALWAYS-current
   correctness check for the SPECIFIC key being requested -- run
   unconditionally on every ``get_or_open()`` call (hit and miss alike).

2. ``_stale_prefixes_ordered`` (an append-only, deduped list) + a
   per-thread cursor (``_local.stale_cursor``) + ``_sweep_stale_same_
   thread()``: restores round-2's ORIGINAL sweep idea, bounded
   differently than round-2's actual defect. Round-2's cursor design
   copied+scanned the FULL historical registry on every cache MISS and
   every new thread's first touch (still effectively O(N) at either
   point, just moved off the hot HIT path). This sweep instead scans
   ONLY the calling thread's own capped (<= 32-entry) dict against the
   DELTA of newly-registered prefixes since THAT THREAD's own last sweep
   -- in steady state that delta is 0 or 1, so this is cheap; it is
   never a full-registry scan.

   WHY THIS IS NECESSARY (not optional): round-2's per-key-only check is
   evaluated ONLY for the key a caller actually requests. After a real
   alias swap, callers resolve to the NEW snapshot target and simply
   never request the OLD path again by name -- so ``_is_stale()`` is
   NEVER evaluated for that old, now-orphaned cache entry. It just sits
   until the 32-entry LRU eventually rotates it out -- reproducing the
   EXACT ``32 x thread-count`` mechanism that produced production's
   ~1260 leaked fds in the first place. Claude's reviewer reproduced
   this directly: after ``invalidate_prefix()`` plus 20 subsequent real
   queries against a NEW target, the OLD snapshot's fd was STILL open.
   The restored sweep is what actually closes it, proactively, without
   requiring the caller to ever touch the old key again.

Round-3 simplification (now that the sweep exists again): a cache MISS on
a key ``_is_stale()`` flags is cached NORMALLY (round-2's "return
uncached" branch, and its dependence on CPython refcounting to avoid a
leak on that path, is removed) -- the sweep proactively re-evicts it
later if this thread stops using it, and the LRU cap remains the final
backstop.

Bounded growth (round-3 MEDIUM remediation, round-4 HONESTY correction):
``_stale_prefixes`` / ``_stale_prefixes_ordered`` growth is capped
(``max_tracked_stale_prefixes``, default 1,000,000 -- both an independent
Claude review and an independent Codex review measured unbounded growth
at fleet scale). Once exceeded, the OLDEST half of BOTH structures is
trimmed together, tracked via ``_stale_prefixes_trim_offset`` so a thread
whose cursor fell behind a trim self-heals: it re-sweeps everything
CURRENTLY tracked once (a safe, idempotent, larger-than-usual sweep).
This never crosses a thread boundary -- the trim only mutates the SHARED
registry (already lock-protected); each thread's own cursor recovery
happens locally, inside its own next ``get_or_open()`` call. The trim
always retains AT LEAST the newest entry (round-4 floor-bug fix): the
old ``trim_count = len(ordered) - (cap // 2)`` math discarded EVERYTHING,
including the entry just added, when ``cap // 2 == 0`` (e.g.
``max_tracked_stale_prefixes=1``), silently disabling invalidation
entirely from that point on.

ROUND-4 HONEST LIMITATION (both an independent Claude review and an
independent Codex review, independently reproduced -- Codex with a
crippled cap): self-heal above only re-syncs against prefixes that are
STILL RETAINED at the time of the sweep. If a prefix is trimmed away
BEFORE the owning thread's cursor ever advances past it (e.g. it is
registered, then enough OTHER prefixes are registered by OTHER threads
to push it out of the retained half, all before this thread's next
``get_or_open()`` call for ANY key), the loss is TOTAL -- discarded from
both the ordered list (breaks the sweep) AND the set (breaks even a
DIRECT per-key ``_is_stale()`` re-check of the exact same path). That one
entry then degrades to LRU-only eviction, identical to the pre-#1775
baseline. This is a narrow, accepted residual risk, not a claim that
growth is "not load-bearing": full watermark-based trim tracking (never
discard a prefix a still-alive thread's cursor hasn't reached) was
considered and judged disproportionate complexity for the size of this
gap -- it also introduces its own hazard (an idle-but-still-alive thread
blocking all trimming indefinitely) that would need its own safety
valve. The chosen mitigation is instead the substantially raised default
cap above (50,000 -> 1,000,000, ~130 bytes/entry, ~130MB worst case --
trivial at this project's fleet scale), which pushes the reachable
window from ~days to ~weeks/months of ZERO cache access from one
specific thread combined with continuous fleet-wide invalidation churn
-- see ``TestPrefixTrimmedBeforeAnySweepIsPermanentlyLost`` for a
deterministic repro at a deliberately crippled cap.

Two spellings of one directory: the golden-repos directory may itself be a
symlink into shared storage, so a store can be opened by its real path
while the alias pointer (and therefore the invalidation) uses the symlink
spelling. ``invalidate_prefix()`` registers BOTH spellings, resolving
symlinks there; a path it cannot resolve is remembered (at most
``max_tracked_stale_prefixes`` paths) and resolved by a later
``invalidate_prefix()`` call for any path. The staleness check on the query
path (``_is_stale()``) stays pure string work (``os.path.normpath()`` plus
set lookups, no filesystem syscall): resolving there would cost a syscall
per query and could block forever on a ``hard`` NFSv3 mount whose host is
unresponsive.

The master-base-clone guard (a repo's FIRST-EVER refresh has
``old_target`` equal to the master clone, not a ``.versioned/`` snapshot)
lives ONE LAYER UP, in ``server/cache/snapshot_cache_invalidation.py``.
"""

from __future__ import annotations

import os
import logging
import threading
import time
import weakref
from collections import OrderedDict
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional, Set, Tuple, TypeVar, Union

from code_indexer.global_repos.snapshot_reader_lease import (
    SNAPSHOT_READER_LEASE_TTL_SECONDS,
    SnapshotReaderLease,
)
from code_indexer.storage.shared.chunk_store_closer import ChunkStoreCloser
from code_indexer.storage.sqlite_chunk_store import (
    ChunkStore,
    ChunkStoreError,
    open_chunk_store_for_path,
)

#: Bound on the number of distinct chunks.db handles a single thread keeps
#: open at once. Generous enough that a normal query-serving thread never
#: evicts a handle it will reuse moments later, but still finite.
_MAX_ENTRIES_PER_THREAD = 32

# ^ perf cap = 4096 open stores per process; ~6% of LimitNOFILE 65536; old bound = 32 x threads (~150 threads x 900 repos would churn); #2218
_MAX_OPEN_STORES = 4096

# ^ invariant run_reading reopens a store claimed under it <= this many times; then raises
_MAX_REOPEN_ATTEMPTS = 3

# ^ why warn, not refuse opens over the cap; a refused open fails a query
_CAP_WARNING_INTERVAL_SECONDS = 60.0

# ^ perf churn summary <= 1 INFO line per 10 min; counts only, no paths
_CHURN_LOG_INTERVAL_SECONDS = 600.0

#: Bound on the number of distinct stale prefixes tracked at once (both
#: the set AND the ordered/cursor-sweepable list). Once exceeded, the
#: OLDEST half is trimmed -- see module docstring's "Bounded growth"
#: section for why this is safe, how a lagging thread self-heals, and the
#: round-4 honest residual-limitation note (a prefix trimmed away BEFORE
#: the owning thread's next sweep IS genuinely lost, not merely delayed --
#: this cap is deliberately generous, ~130MB worst case, to push that
#: window out to weeks/months rather than days).
_MAX_TRACKED_STALE_PREFIXES = 1_000_000

_CacheEntry = Tuple[Optional[int], ChunkStore]
_T = TypeVar("_T")

logger = logging.getLogger(__name__)


def _matches_stale_prefix(resolved_path: str, prefixes: Set[str]) -> bool:
    """True iff ``resolved_path`` equals a prefix in ``prefixes`` or lives
    under one as a genuine filesystem ANCESTOR directory.

    ``prefixes`` is a ``Set[str]`` (O(1) membership).

    Uses ``PurePosixPath(...).parents`` -- a REAL ancestor-directory
    walk, not a string-prefix-with-separator check -- so a sibling
    snapshot sharing a textual prefix (e.g. ``v_1`` vs ``v_10``) can
    never be mismatched: ``PurePosixPath("/a/b/v_10/x").parents`` never
    yields ``/a/b/v_1``, because that is not an actual ancestor of that
    path.
    """
    if resolved_path in prefixes:
        return True
    for parent in PurePosixPath(resolved_path).parents:
        if str(parent) in prefixes:
            return True
    return False


class _StoreUse:
    """Use state of one open store: reads in progress (``run_reading``) and
    the monotonic time it was last handed out or read."""

    def __init__(self) -> None:
        self.active = 0
        self.touched = time.monotonic()
        self.closed = False
        self.reopen: Optional[Tuple[Union[str, Path], str, bool]] = None

    def idle_for(self, seconds: float) -> bool:
        return self.active == 0 and time.monotonic() - self.touched > seconds


class ChunkStoreThreadCache:
    """Per-thread, mtime-invalidated cache of open :class:`ChunkStore`
    handles.

    Safe to share ONE instance across as many threads as needed (e.g. a
    server's shared query-executor thread pool): the shared instance only
    coordinates which per-thread store lives under ``threading.local()`` --
    it never itself holds or hands out a connection across threads.
    """

    def __init__(
        self,
        max_entries_per_thread: int = _MAX_ENTRIES_PER_THREAD,
        max_tracked_stale_prefixes: int = _MAX_TRACKED_STALE_PREFIXES,
        *,
        lease_root: Optional[Path] = None,
        is_versioned_snapshot: Optional[Callable[[str], bool]] = None,
        max_open_stores: int = _MAX_OPEN_STORES,
    ) -> None:
        if max_entries_per_thread < 1:
            raise ValueError(
                f"max_entries_per_thread must be >= 1, got {max_entries_per_thread}"
            )
        if max_open_stores < 1:
            raise ValueError(f"max_open_stores must be >= 1, got {max_open_stores}")
        self._max_open_stores = max_open_stores
        # ^ invariant every open store of every thread is here, LRU first; guarded by _reader_leases_lock
        # ^ see get_global_chunk_store_cache; the server's one instance => this bound is process-wide
        self._open_stores: "OrderedDict[_StoreUse, weakref.ref[ChunkStore]]" = (
            OrderedDict()
        )
        self._closer = ChunkStoreCloser(on_closed=self._on_store_closed)
        self._cap_warned_at: Optional[float] = None
        self._cap_evictions = 0
        self._store_opens = 0
        self._churn_window_start = time.monotonic()
        self._window_evictions = 0
        self._window_opens = 0
        if max_tracked_stale_prefixes < 1:
            raise ValueError(
                "max_tracked_stale_prefixes must be >= 1, got "
                f"{max_tracked_stale_prefixes}"
            )
        self._max_entries = max_entries_per_thread
        self._max_tracked_stale_prefixes = max_tracked_stale_prefixes
        self._local = threading.local()
        self._lease_root = lease_root
        self._is_versioned_snapshot = is_versioned_snapshot
        # id(lease) -> (normalized snapshot root, lease); a lease leaves only
        # through _release_reader_lease (store closed, store collected, or
        # its snapshot invalidated).
        self._reader_leases: Dict[int, Tuple[str, SnapshotReaderLease, _StoreUse]] = {}
        self._store_use: "weakref.WeakKeyDictionary[ChunkStore, _StoreUse]" = (
            weakref.WeakKeyDictionary()
        )
        # ^ hazard RLock not Lock: a GC finalizer can release a lease while this thread holds it
        self._reader_leases_lock = threading.RLock()
        self._store_finalizers: "weakref.WeakKeyDictionary[ChunkStore, weakref.finalize]" = weakref.WeakKeyDictionary()
        self._lease_stop_event = threading.Event()
        self._lease_thread: Optional[threading.Thread] = None
        # Bug #1775: shared, lock-protected. `_stale_prefixes` (a plain
        # set) backs the definitive per-key `_is_stale()` check.
        # `_stale_prefixes_ordered` (append-only, deduped) + `_stale_
        # prefixes_trim_offset` back the restored per-thread cursor
        # sweep. Both are trimmed together once `max_tracked_stale_
        # prefixes` is exceeded -- see module docstring. ONLY ever
        # read/written under `_stale_prefixes_lock`; NEVER used to reach
        # into another thread's `threading.local()` entries.
        self._stale_prefixes: Set[str] = set()
        self._stale_prefixes_ordered: List[str] = []
        self._stale_prefixes_trim_offset = 0
        # ^ invariant guarded by _stale_prefixes_lock; a path leaves only after its real spelling is registered, or over the cap
        self._unresolved_paths: "OrderedDict[str, None]" = OrderedDict()
        self._stale_prefixes_lock = threading.Lock()

    def _acquire_reader_lease(
        self, collection_path: str
    ) -> Optional[Tuple[str, SnapshotReaderLease]]:
        """Best-effort lease publication for a newly opened versioned reader."""
        if self._is_versioned_snapshot is None:
            return None
        try:
            # Bug #1850: collection_path is a descendant of the snapshot
            # root (the chunks.db index directory); resolve it via
            # ancestor walk before leasing. Deferred import: this module
            # is CLI-reachable (storage/shared), and this server-layer
            # helper's parent packages are heavy to import eagerly --
            # only paid when a lease-configured (server) instance actually
            # opens a versioned-snapshot reader.
            from code_indexer.server.storage.shared.snapshot_paths import (
                resolve_versioned_snapshot_root,
            )

            snapshot_root = resolve_versioned_snapshot_root(
                collection_path, predicate=self._is_versioned_snapshot
            )
            if snapshot_root is None:
                return None
            if self._lease_root is None:
                logger.error(
                    "Snapshot %s (root=%s) is versioned but no lease_root "
                    "is wired into this ChunkStoreThreadCache; skipping "
                    "reader-lease publication",
                    collection_path,
                    snapshot_root,
                )
                return None
            lease = SnapshotReaderLease(
                snapshot_root,
                SNAPSHOT_READER_LEASE_TTL_SECONDS,
                lease_root=self._lease_root,
            )
            self._ensure_lease_renewal_thread()
            lease.acquire()
            return snapshot_root, lease
        except Exception as exc:
            logger.warning(
                "Could not publish snapshot reader lease for %s: %s",
                collection_path,
                exc,
            )
            return None

    def _ensure_lease_renewal_thread(self) -> None:
        with self._reader_leases_lock:
            if self._lease_thread is not None and self._lease_thread.is_alive():
                return
            self._lease_stop_event.clear()

            def renew_loop() -> None:
                try:
                    while not self._lease_stop_event.wait(
                        timeout=SNAPSHOT_READER_LEASE_TTL_SECONDS / 3.0
                    ):
                        self._renew_or_release_reader_leases()
                finally:
                    self._closer.stop()

            self._lease_thread = threading.Thread(
                target=renew_loop, name="ChunkStoreReaderLeaseRenewal", daemon=True
            )
            self._lease_thread.start()

    def _claim(self, use: _StoreUse) -> bool:
        """Caller holds ``_reader_leases_lock``. False when already claimed."""
        if use.closed:
            return False
        use.closed = True
        return True

    def _close_store(self, store: ChunkStore) -> None:
        use = self._use_of(store)
        with self._reader_leases_lock:
            if not self._claim(use):
                return
        self._closer.close_now(store)

    def _on_store_closed(self, store: ChunkStore) -> None:
        # ^ hazard calling this before a SUCCESSFUL close => lease released => cleanup deletes under an open fd
        use = self._use_of(store)
        with self._reader_leases_lock:
            self._open_stores.pop(use, None)
            finalizer = self._store_finalizers.pop(store, None)
        if finalizer is not None:
            finalizer()

    def _register_open(
        self,
        store: ChunkStore,
        db_path: Union[str, Path],
        collection_path: str,
        read_only: bool,
    ) -> None:
        use = self._use_of(store)

        def forget(_ref: object) -> None:
            self._forget_collected(use)

        with self._reader_leases_lock:
            use.reopen = (db_path, collection_path, read_only)
            use.touched = time.monotonic()
            self._open_stores[use] = weakref.ref(store, forget)
            self._store_opens += 1
            self._window_opens += 1

    def _forget_collected(self, use: _StoreUse) -> None:
        with self._reader_leases_lock:
            self._open_stores.pop(use, None)

    def _is_closed(self, store: ChunkStore) -> bool:
        use = self._use_of(store)
        with self._reader_leases_lock:
            return use.closed

    def _close_idle(
        self, select: Callable[[_StoreUse], bool], limit: Optional[int] = None
    ) -> int:
        """Claim stores no read is using, in LRU order, and hand them to the
        closer thread; never a store inside ``run_reading``, never a close on
        the calling thread. Returns how many were handed over."""
        handed = 0
        with self._reader_leases_lock:
            for use, ref in list(self._open_stores.items()):
                if limit is not None and handed >= limit:
                    break
                store = ref()
                if store is None or use.active or use.closed or not select(use):
                    continue
                self._claim(use)
                if not self._closer.submit(store):
                    # ^ order undo the claim => the store stays usable and open; retried on the next open, read or tick
                    use.closed = False
                    break
                handed += 1
        return handed

    def _enforce_process_cap(self, keep: Optional[_StoreUse] = None) -> None:
        with self._reader_leases_lock:
            over = len(self._open_stores) - self._max_open_stores
            if over <= 0:
                return
            # ^ invariant claimed stores still hold descriptors => counted in `over` until their close succeeds
            claimed = sum(1 for use in self._open_stores if use.closed)
        still_needed = over - claimed
        if still_needed > 0:
            handed = self._close_idle(lambda use: use is not keep, limit=still_needed)
            with self._reader_leases_lock:
                self._cap_evictions += handed
                self._window_evictions += handed
        if claimed:
            # ^ why only failed or stalled closes warn; healthy in-flight closes over the cap are routine bursts
            troubled = self._closer.troubled_count()
            if troubled:
                self._warn_cap_exceeded(over, troubled)

    def _maybe_log_churn(self) -> None:
        now = time.monotonic()
        with self._reader_leases_lock:
            window = now - self._churn_window_start
            if window < _CHURN_LOG_INTERVAL_SECONDS:
                return
            evictions, opens = self._window_evictions, self._window_opens
            self._churn_window_start = now
            self._window_evictions = self._window_opens = 0
        if evictions:
            logger.info(
                "Chunk-store cache churn over the last %.0fs: %d cap evictions, "
                "%d opens (process cap %d)",
                window,
                evictions,
                opens,
                self._max_open_stores,
            )

    def _warn_cap_exceeded(self, over: int, closing: int) -> None:
        now = time.monotonic()
        with self._reader_leases_lock:
            last = self._cap_warned_at
            if last is not None and now - last < _CAP_WARNING_INTERVAL_SECONDS:
                return
            self._cap_warned_at = now
        logger.warning(
            "Open chunk stores exceed the process cap of %d by %d: %d closes "
            "failed or are stalled; new opens are still served",
            self._max_open_stores,
            over,
            closing,
        )

    def _bind_lease_to_store(
        self, store: ChunkStore, snapshot_root: str, lease: SnapshotReaderLease
    ) -> None:
        """The lease lives exactly as long as ``store``: released when the
        store is closed, or collected (its thread exited), whichever first."""
        lease_key = id(lease)
        root = os.path.normpath(snapshot_root)
        use = self._use_of(store)
        with self._reader_leases_lock:
            self._reader_leases[lease_key] = (root, lease, use)
            # ^ hazard callback must not reference store => it would never be collected
            self._store_finalizers[store] = weakref.finalize(
                store, self._release_reader_lease, lease_key
            )

    def _use_of(self, store: ChunkStore) -> _StoreUse:
        with self._reader_leases_lock:
            use = self._store_use.get(store)
            if use is None:
                use = self._store_use[store] = _StoreUse()
            return use

    def _touch(self, store: ChunkStore) -> None:
        use = self._use_of(store)
        with self._reader_leases_lock:
            use.touched = time.monotonic()
            if use in self._open_stores:
                self._open_stores.move_to_end(use)

    def _release_reader_lease(self, lease_key: int) -> None:
        with self._reader_leases_lock:
            entry = self._reader_leases.pop(lease_key, None)
        if entry is None:
            return
        try:
            entry[1].release()
        except OSError:
            logger.warning(
                "Could not release chunk-store reader lease for %s; it expires "
                "after its TTL",
                entry[0],
                exc_info=True,
            )

    def _renew_or_release_reader_leases(self) -> None:
        """One renewal tick: every live lease is renewed FIRST; then each store
        on a superseded (invalidated) snapshot that is idle -- no read in
        progress and untouched for a whole lease TTL -- is handed to the closer
        thread, whose successful close releases its lease. The owner thread
        drops the closed entry on its next access."""
        with self._reader_leases_lock:
            entries = list(self._reader_leases.items())
        for _lease_key, (snapshot_root, lease, _use) in entries:
            try:
                lease.renew()
            except OSError:
                logger.warning(
                    "Could not renew chunk-store reader lease for %s; cleanup "
                    "may treat the snapshot as unread once it expires",
                    snapshot_root,
                    exc_info=True,
                )
        self._queue_idle_stale_closes()

    def _queue_idle_stale_closes(self) -> None:
        # ^ hazard closing on this thread => a hung NFS close stops renewal => cleanup deletes under a reader
        # ^ hazard releasing the lease but keeping the handle => cleanup deletes under open fds; #2223
        self._close_idle(
            lambda use: use.reopen is not None
            and use.idle_for(SNAPSHOT_READER_LEASE_TTL_SECONDS)
            and self._is_stale(str(use.reopen[0]))
        )

    def _entries(self) -> "OrderedDict[Tuple[str, bool], _CacheEntry]":
        entries = getattr(self._local, "entries", None)
        if entries is None:
            entries = OrderedDict()
            self._local.entries = entries
        return entries

    def invalidate_prefix(self, path_prefix: str) -> None:
        """Mark ``path_prefix`` (and everything under it) stale.

        Bug #1775: called by ``snapshot_cache_invalidation.
        invalidate_snapshot_caches()`` after a real alias swap/publish,
        with the OLD (now-superseded) snapshot directory. It never touches
        any thread's cached entries directly, so it is safe to call from
        any thread, but it resolves symlinks, so it can block on a stalled
        mount. Eviction happens later: same-thread inside ``get_or_open()``
        (see :meth:`_is_stale` and :meth:`_sweep_stale_same_thread`), and
        for an idle store through the lease renewal loop, which queues it
        for closing (see :meth:`_queue_idle_stale_closes`).

        Adds to BOTH the shared set (definitive correctness) and the
        ordered list (cursor-sweepable) -- repeated registrations of the
        same path dedupe naturally against the set, so the ordered list
        never gets a duplicate append either. Registers the
        ``os.path.normpath()`` spelling, so a non-canonical form (trailing
        slash, double separator, embedded ``./``) still matches on lookup,
        and the symlink-free spelling when it differs (see module
        docstring).

        Trims the OLDEST half of both structures once
        ``max_tracked_stale_prefixes`` is exceeded -- see module
        docstring's "Bounded growth" section.
        """
        if not path_prefix:
            raise ValueError("path_prefix must be a non-empty string")
        with self._stale_prefixes_lock:
            waiting = [p for p in self._unresolved_paths if p != path_prefix]
        self._register_stale(os.path.normpath(path_prefix))
        # ^ invariant storage outage => <= 1 failed resolve here besides this call's own
        for path in waiting:
            if not self._register_real_spelling(path):
                break
        self._register_real_spelling(path_prefix)

    def _register_stale(self, *spellings: str) -> None:
        with self._stale_prefixes_lock:
            self._append_stale(spellings)
            if len(self._stale_prefixes_ordered) > self._max_tracked_stale_prefixes:
                trim_count = len(self._stale_prefixes_ordered) - (
                    self._max_tracked_stale_prefixes // 2
                )
                trimmed = self._stale_prefixes_ordered[:trim_count]
                del self._stale_prefixes_ordered[:trim_count]
                self._stale_prefixes_trim_offset += trim_count
                self._stale_prefixes.difference_update(trimmed)
                self._append_stale(spellings)

    # ^ invariant caller holds _stale_prefixes_lock
    def _append_stale(self, spellings: Tuple[str, ...]) -> None:
        for spelling in spellings:
            if spelling not in self._stale_prefixes:
                self._stale_prefixes.add(spelling)
                self._stale_prefixes_ordered.append(spelling)

    # ^ hazard resolving under _stale_prefixes_lock => a slow mount blocks _is_stale on every query
    def _register_real_spelling(self, path: str) -> bool:
        # ^ why strict=True, not the default; the default swallows every lstat error => unresolved spelling, silently
        try:
            real = os.path.realpath(path, strict=True)
        except FileNotFoundError:
            # ^ order a peer may delete the snapshot before this call; its existing parents still resolve
            real = os.path.realpath(path)
        except OSError as exc:
            self._keep_unresolved(path, exc)
            return False
        self._register_stale(os.path.normpath(path), real)
        with self._stale_prefixes_lock:
            self._unresolved_paths.pop(path, None)
        return True

    def _keep_unresolved(self, path: str, exc: OSError) -> None:
        with self._stale_prefixes_lock:
            already_reported = path in self._unresolved_paths
            self._unresolved_paths[path] = None
            self._unresolved_paths.move_to_end(path)
            if len(self._unresolved_paths) > self._max_tracked_stale_prefixes:
                self._unresolved_paths.popitem(last=False)
        if not already_reported:
            logger.warning(
                "Could not resolve symlinks of superseded snapshot %s (%s); a "
                "store opened by its real path keeps its reader lease until a "
                "later snapshot invalidation in this process resolves it",
                path,
                exc,
            )

    def _is_stale(self, db_path_str: str) -> bool:
        """True iff ``db_path_str`` equals a registered stale prefix, or
        lives under one as a genuine filesystem ANCESTOR directory.

        O(path depth) -- a handful of hash lookups against the shared
        set, held under the lock only for their brief duration (never a
        full copy/scan of the set). Independent of how many prefixes have
        ever been registered, so this is cheap enough to call
        unconditionally on every ``get_or_open()`` call (hit AND miss).
        """
        resolved = os.path.normpath(db_path_str)
        with self._stale_prefixes_lock:
            return _matches_stale_prefix(resolved, self._stale_prefixes)

    def _stale_prefixes_delta_since(self, cursor: int) -> Tuple[Set[str], int]:
        """Return ``(delta, new_cursor)``: the prefixes registered SINCE
        ``cursor``, as a ``Set[str]`` (round-4 fix -- O(1) membership;
        previously a ``list``, O(n), measured ~50ms vs ~0.66ms on a
        25,000-entry delta in code review), and the cursor value to
        persist for the next call.

        Self-healing across a trim: if ``cursor`` predates a trim
        (``cursor < trim_offset``), the slice would otherwise start at a
        negative/invalid index -- clamped to 0 instead, which
        conservatively returns EVERYTHING currently tracked rather than
        silently skipping prefixes this thread never got to see.
        """
        with self._stale_prefixes_lock:
            trim_offset = self._stale_prefixes_trim_offset
            list_start = max(0, cursor - trim_offset)
            delta = set(self._stale_prefixes_ordered[list_start:])
            new_cursor = trim_offset + len(self._stale_prefixes_ordered)
        return delta, new_cursor

    def _sweep_stale_same_thread(
        self, entries: "OrderedDict[Tuple[str, bool], _CacheEntry]"
    ) -> None:
        """Close and drop every entry in THIS thread's own ``entries``
        whose db_path is under a prefix registered SINCE this thread's
        own last sweep. Same-thread only -- always safe per this module's
        sqlite3 thread-affinity contract.

        Bug #1775 round-3 restoration: consumes the shared stale-prefix
        registry via :meth:`_stale_prefixes_delta_since` and a PER-THREAD
        cursor (``_local.stale_cursor``) rather than re-examining the
        full historical registry on every call. In steady state the
        delta since a thread's last sweep is 0 or 1 new prefixes, so this
        scan (bounded by ``_max_entries`` <= 32 cached entries times that
        tiny delta) is cheap -- this is what actually converges leaked
        fds to zero when callers stop referencing an old snapshot
        entirely (the realistic production pattern), not merely when
        they happen to re-request it by name.

        Round-4 addition: FIRST, unconditionally drains this thread's
        ``pending_recheck`` set (populated by :meth:`get_or_open` when a
        stale key is evicted+recached under a prefix that ALREADY
        predates this thread's cursor within that SAME call) -- the
        ordinary cursor-delta scan below can never catch these, because
        the causing prefix is old news to the cursor by the time the
        entry exists to be swept.
        """
        pending = getattr(self._local, "pending_recheck", None)
        if pending:
            for pending_key in pending:
                cached = entries.pop(pending_key, None)
                if cached is not None:
                    _mtime, store = cached
                    self._close_store(store)
            pending.clear()

        cursor = getattr(self._local, "stale_cursor", 0)
        new_prefixes, new_cursor = self._stale_prefixes_delta_since(cursor)
        if not new_prefixes:
            return

        stale_keys = [
            key
            for key in entries
            if _matches_stale_prefix(os.path.normpath(key[0]), new_prefixes)
        ]
        for key in stale_keys:
            _mtime, store = entries.pop(key)
            self._close_store(store)
        self._local.stale_cursor = new_cursor

    def _mark_pending_recheck(self, key: Tuple[str, bool]) -> None:
        """Record ``key`` for a FORCED, unconditional eviction on this
        thread's next sweep opportunity -- see :meth:`_sweep_stale_same_
        thread`'s round-4 addition docstring.
        """
        pending = getattr(self._local, "pending_recheck", None)
        if pending is None:
            pending = set()
            self._local.pending_recheck = pending
        pending.add(key)

    def get_or_open(
        self,
        db_path: Union[str, Path],
        collection_path: str,
        *,
        read_only: bool = False,
    ) -> ChunkStore:
        """Return this THREAD's cached :class:`ChunkStore` for ``db_path``,
        opening (or reopening, on a genuine mtime change) as needed.

        Args:
            db_path: Path to the ``chunks.db``-equivalent SQLite file.
            collection_path: The collection directory path, forwarded to
                ``open_chunk_store_for_path()`` for its mutable-vs-immutable
                decision -- unchanged from the pre-cache call site.
            read_only: Bug #1760 -- forwarded to ``open_chunk_store_for_path
                (..., read_only=read_only)``; also part of the cache key so
                a mutable and a read-only handle for the same db_path are
                never confused. Read-only callers MUST pass True.
        """
        entries = self._entries()

        # Bug #1775 round-3: sweep THIS thread's own (small, <=
        # _max_entries) cached entries for anything that's gone stale
        # since this thread's cursor last advanced -- bounded by the LRU
        # cap times the delta of newly-registered prefixes since this
        # thread's last call, NOT by the full historical registry size.
        # This is what actually closes leaked fds for entries this
        # thread never re-requests by name (the common case after a real
        # alias swap).
        self._sweep_stale_same_thread(entries)

        key = (str(db_path), read_only)

        # Definitive per-key check (always against the FULL current set,
        # cheap: O(path depth) hash lookups) -- catches the requested key
        # even if its prefix predates this thread's cursor.
        is_stale_hit = self._is_stale(key[0])
        if is_stale_hit:
            cached = entries.pop(key, None)
            if cached is not None:
                _mtime, stale_store = cached
                self._close_store(stale_store)
            # Fall through to the normal open+cache path below -- a
            # stale key is now cached normally; the sweep above will
            # proactively re-evict it later if this thread stops using
            # it, and the LRU cap remains the final backstop. Round-4:
            # this thread's cursor already consumed the causing prefix
            # during THIS call (the sweep runs before this check), so
            # _mark_pending_recheck() below forces a one-shot eviction on
            # this thread's NEXT sweep opportunity -- the ordinary
            # cursor-delta scan alone could never catch this entry.

        try:
            current_mtime: Optional[int] = os.stat(db_path).st_mtime_ns
        except OSError:
            # Missing right now (e.g. not yet created) -- open_chunk_store_
            # for_path() will create it (mutable path) or raise
            # (immutable path), matching pre-cache behavior exactly. Not
            # cached under a None-mtime key long-term (fresh_mtime below
            # replaces it immediately after a successful open).
            current_mtime = None

        cached = entries.get(key)
        if cached is not None and self._is_closed(cached[1]):
            del entries[key]
            cached = None
        if cached is not None:
            cached_mtime, store = cached
            if cached_mtime == current_mtime:
                entries.move_to_end(key)
                self._touch(store)
                return store
            # Underlying file identity changed (e.g. os.replace during a
            # rebuild) -- the cached handle must NEVER be reused to serve
            # stale/invalid data. Close it and fall through to reopen.
            self._close_store(store)
            del entries[key]

        # ^ why check_same_thread=False, not owner-only close; an idle pool thread never returns to close it; #2223
        store = open_chunk_store_for_path(
            db_path, collection_path, read_only=read_only, check_same_thread=False
        )
        leased = self._acquire_reader_lease(collection_path)
        if leased is not None:
            self._bind_lease_to_store(store, *leased)
        # ^ order lease bound before register => a closer never closes a store whose lease is still unbound
        self._register_open(store, db_path, collection_path, read_only)
        try:
            fresh_mtime: Optional[int] = os.stat(db_path).st_mtime_ns
        except OSError:
            fresh_mtime = current_mtime
        entries[key] = (fresh_mtime, store)
        if is_stale_hit:
            self._mark_pending_recheck(key)
        entries.move_to_end(key)

        while len(entries) > self._max_entries:
            _, (_, evicted_store) = entries.popitem(last=False)
            self._close_store(evicted_store)
        self._enforce_process_cap(keep=self._use_of(store))
        self._maybe_log_churn()

        return store

    def run_reading(self, store: ChunkStore, read: Callable[[ChunkStore], _T]) -> _T:
        """Run ``read(store)`` with the store marked in use: while it runs, the
        store's reader lease is renewed even if its snapshot was superseded.
        A store another thread closed since it was handed out is reopened."""
        reopens = 0
        while True:
            use = self._use_of(store)
            with self._reader_leases_lock:
                reopen = use.reopen
                if not use.closed:
                    use.active += 1
                    use.touched = time.monotonic()
                    if use in self._open_stores:
                        self._open_stores.move_to_end(use)
                    break
            if reopen is None:
                raise ChunkStoreError(
                    f"ChunkStoreThreadCache: store {store.db_path} was closed "
                    "and has no reopen recipe"
                )
            if reopens == _MAX_REOPEN_ATTEMPTS:
                raise ChunkStoreError(
                    f"ChunkStoreThreadCache: store {store.db_path} was closed "
                    f"after {reopens} reopens before it could be read"
                )
            store = self.get_or_open(reopen[0], reopen[1], read_only=reopen[2])
            reopens += 1
        try:
            return read(store)
        finally:
            with self._reader_leases_lock:
                use.active -= 1
                use.touched = time.monotonic()
            self._enforce_process_cap()

    def close_current_thread(self) -> None:
        """Close and drop every cached handle owned by THIS thread.

        Must be called from the SAME thread that opened the entries
        (threading.local semantics) -- never from a different thread.
        """
        entries = self._entries()
        for _key, (_mtime, store) in entries.items():
            self._close_store(store)
        entries.clear()


# ---------------------------------------------------------------------------
# Singleton accessor (mirrors get_global_id_index_cache / reset_global_id_
# index_cache in server/cache/id_index_cache.py, and the identical
# collection_meta_cache.py accessor added alongside this one).
#
# Post-manual-E2E-test production fix (Story #1492 follow-up): a real
# running server was strace-verified to show ZERO cross-request benefit
# from this cache, because FilesystemVectorStore.__init__ only constructs
# a ChunkStoreThreadCache() when the caller passes None -- and every query
# constructs a brand-new FilesystemVectorStore, so every instance got its
# own private, single-use cache that died with it. This module's own
# docstring already documents that ONE shared instance is safe across as
# many threads as needed (it only coordinates which per-thread store lives
# under threading.local() -- it never itself holds or hands out a
# connection across threads), so FilesystemBackend.get_vector_store_
# client() must inject THIS singleton in server mode.
# ---------------------------------------------------------------------------

_global_chunk_store_cache_instance: Optional[ChunkStoreThreadCache] = None
_global_chunk_store_cache_lock = threading.Lock()


class ChunkStoreLeaseConfigurationError(RuntimeError):
    """Raised by :func:`get_global_chunk_store_cache` when a caller supplies
    real lease configuration for a process-wide singleton that was already
    constructed UNLEASED by an earlier, lease-less caller (Bug #1847 round 2,
    Defect 1).

    Round 1 gave this getter ``lease_root``/``is_versioned_snapshot`` kwargs
    that are only applied on the FIRST construction of the singleton -- any
    later call's kwargs are otherwise silently discarded. Two real callers
    (``FilesystemBackend.get_vector_store_client()`` and
    ``snapshot_cache_invalidation.py``) pass no lease kwargs at all; if
    either of them runs before ``server/startup/lifespan.py``'s real, leased
    call in a server process, the singleton is permanently unleased and
    chunks.db reader leases are never published in that process -- with no
    exception and no warning. That silent failure mode is unacceptable
    inside a server process, so it is surfaced here as a loud error at the
    moment it would otherwise happen, instead of being allowed to occur
    silently.
    """


def get_global_chunk_store_cache(
    *,
    lease_root: Optional[Path] = None,
    is_versioned_snapshot: Optional[Callable[[str], bool]] = None,
) -> ChunkStoreThreadCache:
    """Get or create the process-wide ChunkStoreThreadCache singleton.

    Lease arguments are injected by the server startup layer; CLI/solo callers
    leave them unset and retain the pre-existing cache behavior.

    Raises:
        ChunkStoreLeaseConfigurationError: a non-``None`` ``lease_root`` was
            supplied but the singleton already exists and was constructed
            WITHOUT a lease_root -- i.e. a lease-less caller already won the
            construction race. Silently discarding the supplied lease
            configuration is exactly the Bug #1847 failure class this
            module exists to eliminate, so this is rejected loudly instead.
            A caller supplying no lease kwargs (CLI/solo, or a server caller
            that only wants the existing instance) never trips this check.
    """
    global _global_chunk_store_cache_instance
    existing = _global_chunk_store_cache_instance
    if existing is None:
        with _global_chunk_store_cache_lock:
            existing = _global_chunk_store_cache_instance
            if existing is None:
                _global_chunk_store_cache_instance = ChunkStoreThreadCache(
                    lease_root=lease_root,
                    is_versioned_snapshot=is_versioned_snapshot,
                )
                return _global_chunk_store_cache_instance

    if lease_root is not None and existing._lease_root is None:
        raise ChunkStoreLeaseConfigurationError(
            f"get_global_chunk_store_cache() was called with lease_root="
            f"{lease_root!r}, but the process-wide ChunkStoreThreadCache "
            "singleton already exists and was constructed WITHOUT a "
            "lease_root -- a lease-less caller (e.g. FilesystemBackend."
            "get_vector_store_client() or snapshot_cache_invalidation.py) "
            "won the singleton construction race ahead of this call. "
            "Silently discarding this lease configuration would leave "
            "chunks.db reader leases unpublished in this process while "
            "snapshot cleanup proceeds as if no reader existed (Bug "
            "#1847). Fix the startup ordering so the leased caller "
            "constructs the singleton first (e.g. server/startup/"
            "lifespan.py's call), or call reset_global_chunk_store_cache() "
            "before this point in tests."
        )
    return existing


def reset_global_chunk_store_cache() -> None:
    """Reset the singleton (for testing)."""
    global _global_chunk_store_cache_instance
    with _global_chunk_store_cache_lock:
        _global_chunk_store_cache_instance = None
