from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

from code_indexer.global_repos.control_plane_metadata import (
    ControlPlaneMetadata,
    MetadataFiles,
)
from code_indexer.server.services.content_writer_plugin import (
    ETRANSPORT,
    EUNAVAILABLE,
)
from code_indexer.server.services.metadata_outbox.sinks import (
    MetadataSink,
    MetadataSinkUnavailableError,
    build_sink,
)
from code_indexer.server.storage.protocols.control_plane_metadata_backend import (
    KIND_WRITE_MODE,
    ControlPlaneMetadataBackend,
    OutboxRow,
    OutboxState,
)
from code_indexer.server.utils.config_manager import (
    DEFAULT_METADATA_OUTBOX_DRAIN_TIMEOUT_S,
    METADATA_OUTBOX_SINK_LOCAL_FILES,
)

logger = logging.getLogger(__name__)

#: Seconds between sweeps on the leader.
DEFAULT_SWEEP_INTERVAL_SECONDS = 10.0
#: Rows claimed per sweep. Several rows for one key collapse to one write.
DEFAULT_SWEEP_BATCH_SIZE = 500
#: Seconds between recovery probes while stopped at the drain bound.
DEFAULT_STOPPED_PROBE_INTERVAL_SECONDS = 60.0
#: Ceiling of the wait between sweeps while the sink is down (doubling from
#: the sweep interval).
MAX_SINK_DOWN_BACKOFF_SECONDS = 300.0

#: Writer error codes that say the SINK cannot take any write right now, not
#: that this one key failed: every other key would fail the same way.
_SINK_DOWN_CODES = frozenset({EUNAVAILABLE, ETRANSPORT})

#: Log message prefix for the one-per-sweep "sink down" warning.
SINK_DOWN_LOG = "metadata outbox: sink unavailable"


def _sink_is_down(exc: BaseException) -> bool:
    """Whether *exc* says the sink is down (stop the sweep), not just one key."""
    return isinstance(exc, MetadataSinkUnavailableError) or (
        getattr(exc, "code", None) in _SINK_DOWN_CODES
    )


STOP_REASON_DRAIN_TIMEOUT = "drain_timeout"
STOP_REASON_ABANDONED = "abandoned"

#: Log message prefixes operators (and the tests) select on.
UNDRAINED_KEY_LOG = "metadata outbox: undrained key"
ABANDONED_KEY_LOG = "metadata outbox: abandoned key"

Key = Tuple[str, str]


@dataclass(frozen=True)
class OutboxSettings:
    """The sweeper's two runtime switches. ``sink`` is the resolved name."""

    sink: str = METADATA_OUTBOX_SINK_LOCAL_FILES
    drain_timeout_s: int = DEFAULT_METADATA_OUTBOX_DRAIN_TIMEOUT_S


@dataclass
class SweepReport:
    """What one sweep did."""

    replayed: List[Key] = field(default_factory=list)
    failed: List[Key] = field(default_factory=list)
    stopped: Optional[str] = None
    undrained: List[Key] = field(default_factory=list)
    #: True when the sweep stopped at a sink-down error.
    sink_unavailable: bool = False


def _row_key(row: OutboxRow) -> Key:
    return (row.kind, row.name)


def _unique_keys(rows: List[OutboxRow]) -> List[Key]:
    return list(dict.fromkeys(_row_key(row) for row in rows))


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class MetadataOutboxSweeper:
    """Replays the outbox to the files; runs on the elected leader only."""

    def __init__(
        self,
        *,
        metadata: ControlPlaneMetadata,
        backend: ControlPlaneMetadataBackend,
        settings: Callable[[], OutboxSettings],
        sink_factory: Callable[[str], MetadataSink] = build_sink,
        leader_check: Callable[[], bool] = lambda: True,
        now_fn: Callable[[], float] = time.time,
        interval_s: float = DEFAULT_SWEEP_INTERVAL_SECONDS,
        batch_size: int = DEFAULT_SWEEP_BATCH_SIZE,
        probe_interval_s: float = DEFAULT_STOPPED_PROBE_INTERVAL_SECONDS,
    ) -> None:
        self._metadata = metadata
        self._backend = backend
        self._settings = settings
        self._sink_factory = sink_factory
        self._leader_check = leader_check
        self._now_fn = now_fn
        self._interval_s = interval_s
        self._batch_size = batch_size
        self._probe_interval_s = probe_interval_s
        self._last_probe: Optional[float] = None
        self._sinks: Dict[str, MetadataSink] = {}
        self._sink_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Sweeping
    # ------------------------------------------------------------------

    def _sink(self, name: str) -> MetadataSink:
        with self._sink_lock:
            if name not in self._sinks:
                self._sinks[name] = self._sink_factory(name)
            return self._sinks[name]

    def depth(self) -> int:
        return self._backend.outbox_depth()

    def sweep_once(self) -> SweepReport:
        """One sweep: honour the stop state and the drain bound, then replay
        up to one batch of claimed keys."""
        settings = self._settings()
        state = self._backend.get_outbox_state()

        if state.stopped_at is not None:
            if state.stopped_sink == settings.sink:
                if state.stopped_reason == STOP_REASON_DRAIN_TIMEOUT:
                    return self._probe(settings)
                return SweepReport(stopped=state.stopped_reason)
            logger.info(
                "metadata outbox: sink changed %s -> %s; sweeper resumes",
                state.stopped_sink,
                settings.sink,
            )
            state = OutboxState()
            self._backend.save_outbox_state(state)

        bound_report = self._apply_drain_bound(settings, state)
        if bound_report is not None:
            return bound_report

        report = self._replay(self._sink(settings.sink))
        self._advance_drain_clock(settings, state, report)
        return report

    def _probe(self, settings: OutboxSettings) -> SweepReport:
        """Stopped at the drain bound: replay once per probe interval, and
        resume when a replay fails no key. The probe time is per process: a
        new leader, or a restart, probes on its first sweep."""
        now = self._now_fn()
        if (
            self._last_probe is not None
            and now - self._last_probe < self._probe_interval_s
        ):
            return SweepReport(stopped=STOP_REASON_DRAIN_TIMEOUT)
        self._last_probe = now
        report = self._replay(self._sink(settings.sink))
        if report.failed:
            report.stopped = STOP_REASON_DRAIN_TIMEOUT
            return report
        current = self._backend.get_outbox_state()
        if current.stopped_reason != STOP_REASON_DRAIN_TIMEOUT:
            # Abandoned on another node meanwhile: that stop stands.
            report.stopped = current.stopped_reason
            return report
        logger.info(
            "metadata outbox: replay through %s succeeded again; the sweeper "
            "stopped at its drain bound resumes",
            settings.sink,
        )
        self._backend.save_outbox_state(OutboxState())
        self._last_probe = None
        return report

    def _clear_drain_clock(self, state: OutboxState) -> None:
        if state.drain_started_epoch is None and state.drain_sink is None:
            return
        state.drain_started_epoch = None
        state.drain_sink = None
        self._backend.save_outbox_state(state)

    def _advance_drain_clock(
        self, settings: OutboxSettings, state: OutboxState, report: SweepReport
    ) -> None:
        """After a local-files replay: a sweep with no failed key clears the
        clock; the first failing sweep of a run starts it."""
        if settings.sink != METADATA_OUTBOX_SINK_LOCAL_FILES or not report.failed:
            self._clear_drain_clock(state)
            return
        if state.drain_started_epoch is not None and state.drain_sink == settings.sink:
            return
        state.drain_started_epoch = self._now_fn()
        state.drain_sink = settings.sink
        self._backend.save_outbox_state(state)
        logger.warning(
            "metadata outbox: replay to local files is failing; the sweeper "
            "stops if it keeps failing for %ss",
            settings.drain_timeout_s,
        )

    def _apply_drain_bound(
        self, settings: OutboxSettings, state: OutboxState
    ) -> Optional[SweepReport]:
        """Stop the sweeper when local-files replay has been failing for the
        whole bound. Returns a report when it stopped."""
        if settings.sink != METADATA_OUTBOX_SINK_LOCAL_FILES:
            self._clear_drain_clock(state)
            return None
        if state.drain_started_epoch is None or state.drain_sink != settings.sink:
            return None
        if self._now_fn() - state.drain_started_epoch < settings.drain_timeout_s:
            return None

        undrained = _unique_keys(self._backend.outbox_rows())
        if not undrained:
            return None  # fully drained: nothing to stop, nothing to log
        for kind, name in undrained:
            logger.error(
                "%s %s %r (drain bound %ss reached; the sweeper stops)",
                UNDRAINED_KEY_LOG,
                kind,
                name,
                settings.drain_timeout_s,
            )
        state.stopped_at = _now_iso()
        state.stopped_reason = STOP_REASON_DRAIN_TIMEOUT
        state.stopped_sink = settings.sink
        self._backend.save_outbox_state(state)
        self._last_probe = self._now_fn()  # the first probe is one interval out
        return SweepReport(stopped=STOP_REASON_DRAIN_TIMEOUT, undrained=undrained)

    def _replay(self, sink: MetadataSink) -> SweepReport:
        report = SweepReport()
        files = self._metadata.files
        with self._backend.claim_outbox(self._batch_size) as claim:
            keys = list(claim.keys())
            for index, (kind, name, up_to_id) in enumerate(keys):
                try:
                    if kind == KIND_WRITE_MODE:
                        claim.complete(kind, name, up_to_id)
                        continue
                    document = claim.current(kind, name)
                    path = str(files.path_for(kind, name))
                    if document is None:
                        sink.delete(path)
                    else:
                        sink.put(path, MetadataFiles.encode(document))
                    claim.complete(kind, name, up_to_id)
                except Exception as exc:
                    if _sink_is_down(exc):
                        left = [(k, n) for k, n, _ in keys[index:]]
                        report.failed.extend(left)
                        report.sink_unavailable = True
                        logger.warning(
                            "%s: %s cannot take writes (%s); %d key(s) kept for "
                            "a later sweep, which backs off while it stays down",
                            SINK_DOWN_LOG,
                            sink.name,
                            type(exc).__name__ if kind == KIND_WRITE_MODE else exc,
                            len(left),
                        )
                        break
                    report.failed.append((kind, name))
                    logger.warning(
                        "metadata outbox: replay of %s %r through %s failed "
                        "(row kept, retried next sweep): %s",
                        kind,
                        name,
                        sink.name,
                        type(exc).__name__ if kind == KIND_WRITE_MODE else exc,
                    )
                    continue
                report.replayed.append((kind, name))
        return report

    def next_delay(self, report: Optional[SweepReport], previous: float) -> float:
        """Seconds to wait before the next sweep: the sweep interval, doubled
        after each consecutive sink-down sweep up to
        MAX_SINK_DOWN_BACKOFF_SECONDS, and back to the interval on the first
        sweep that is not."""
        if report is None or not report.sink_unavailable:
            return self._interval_s
        return min(max(previous, self._interval_s) * 2, MAX_SINK_DOWN_BACKOFF_SECONDS)

    # ------------------------------------------------------------------
    # Operator override
    # ------------------------------------------------------------------

    def abandon(self, requested_by: str) -> List[Key]:
        """Log the remaining keys by name, delete exactly those rows, and stop
        the sweeper. Returns the abandoned keys."""
        rows = self._backend.outbox_rows()
        keys = _unique_keys(rows)
        for kind, name in keys:
            logger.warning(
                "%s %s %r (abandoned by %s; re-apply by hand if a rolled-back "
                "server needs it)",
                ABANDONED_KEY_LOG,
                kind,
                name,
                requested_by,
            )
        deleted = self._backend.delete_outbox_rows([row.id for row in rows])
        state = self._backend.get_outbox_state()
        state.stopped_at = _now_iso()
        state.stopped_reason = STOP_REASON_ABANDONED
        state.stopped_sink = self._settings().sink
        self._backend.save_outbox_state(state)
        logger.warning(
            "metadata outbox: %d row(s) for %d key(s) abandoned by %s; sweeper stopped",
            deleted,
            len(keys),
            requested_by,
        )
        return keys

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, name="MetadataOutboxSweeper", daemon=True
        )
        self._thread.start()
        logger.info("MetadataOutboxSweeper started")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=10)
        logger.info("MetadataOutboxSweeper stopped")

    def _loop(self) -> None:
        delay = self._interval_s
        while not self._stop_event.wait(delay):
            report: Optional[SweepReport] = None
            try:
                if self._leader_check():
                    report = self.sweep_once()
            except Exception:
                logger.exception("metadata outbox: sweep failed; retrying next cycle")
            delay = self.next_delay(report, delay)
