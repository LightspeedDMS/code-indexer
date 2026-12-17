"""SIEM delivery statistics, read through indexes.

Every count is an index range capped at ``COUNT_CAP + 1`` rows (reported as
"10,000+"); minima are index seeks.  One exception: the late-capture count
also reads, without a cap, the rows a retarget moved to a destination that
is still closed.  ONE process per refresh interval
computes the persisted fleet snapshot (claimed with a conditional UPDATE),
including backlog samples and the bounded scan of SIEM boundary rows that
counts pilot rows captured after a disable/clear/change/reset.
"""

from __future__ import annotations

import json
import logging
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from code_indexer.server.services.siem_delivery.capture import (
    CAPTURE_SNAPSHOT_MAX_AGE,
)
from code_indexer.server.services.siem_delivery.db import SiemDb, SiemTx
from code_indexer.server.services.siem_delivery.scope import SIEM_SELF_REPORT_TYPES

logger = logging.getLogger(__name__)

COUNT_CAP = 10_000
BYTES_PER_PENDING_ROW = 4096  # assumed average row size (to be measured)
SAMPLE_RETENTION_HOURS = 24
SLOPE_SAMPLES = 60
BOUNDARY_SCAN_ROWS = 1000
MAX_KNOWN_DESTINATIONS = 50
_DESTINATION_CHANGE = "destination_change"
_CLOSING_KINDS = ("disable", "clear", _DESTINATION_CHANGE, "reset")
_OPENING_KINDS = ("enable", _DESTINATION_CHANGE)
_SELF_REPORT_TYPES = tuple(sorted(SIEM_SELF_REPORT_TYPES))


def capped_count(tx: SiemTx, status: str, destination_key: Optional[str] = None) -> int:
    if destination_key is None:
        row = tx.one(
            "SELECT COUNT(*) AS n FROM (SELECT 1 FROM siem_delivery_queue "
            "WHERE status = ? LIMIT ?) t",
            (status, COUNT_CAP + 1),
        )
    else:
        row = tx.one(
            "SELECT COUNT(*) AS n FROM (SELECT 1 FROM siem_delivery_queue "
            "WHERE status = ? AND destination_key = ? LIMIT ?) t",
            (status, destination_key, COUNT_CAP + 1),
        )
    return int(row["n"]) if row else 0


def _min_created(tx: SiemTx, status: str) -> Any:
    row = tx.one(
        "SELECT MIN(created_at) AS m FROM siem_delivery_queue WHERE status = ?",
        (status,),
    )
    return tx.dialect.parse_ts(row["m"]) if row else None


MIN_ID_SQL = "SELECT MIN(id) AS m FROM siem_delivery_queue WHERE status = ?"


def _min_id(tx: SiemTx, status: str) -> Optional[int]:
    """Lowest id with *status* across EVERY destination: a seek on the
    (status, id) index."""
    row = tx.one(MIN_ID_SQL, (status,))
    return int(row["m"]) if row and row["m"] is not None else None


def due_work(tx: SiemTx, destination_key: Optional[str]) -> bool:
    """A due unbatched row or a due open batch exists for the destination."""
    if destination_key is None:
        return False
    now = tx.ts(tx.now())
    row = tx.one(
        "SELECT 1 AS x FROM siem_delivery_queue WHERE status = 'pending' "
        "AND destination_key = ? AND next_attempt_at <= ? AND batch_id IS NULL LIMIT 1",
        (destination_key, now),
    )
    if row is not None:
        return True
    batch = tx.one(
        "SELECT 1 AS x FROM siem_delivery_batches WHERE destination_key = ? "
        "AND state = 'pending_send' AND next_attempt_at <= ? "
        "AND (lease_expires_at IS NULL OR lease_expires_at < ?) LIMIT 1",
        (destination_key, now, now),
    )
    return batch is not None


def live_counts(tx: SiemTx, destination_key: Optional[str]) -> Dict[str, Any]:
    """Bounded counts for the stats endpoint (pending = not yet delivered)."""
    pending = capped_count(tx, "pending")
    batched = capped_count(tx, "batched")
    quarantined = capped_count(tx, "quarantined")
    oldest = [
        t for t in (_min_created(tx, "pending"), _min_created(tx, "batched")) if t
    ]
    oldest_at = min(oldest) if oldest else None
    now = tx.now()
    return {
        "pending": min(pending + batched, COUNT_CAP + 1),
        "pending_capped": pending + batched > COUNT_CAP,
        "batched": batched,
        "quarantined": quarantined,
        "quarantined_capped": quarantined > COUNT_CAP,
        "oldest_pending_at": oldest_at.isoformat() if oldest_at else None,
        "oldest_pending_age_seconds": (
            (now - oldest_at).total_seconds() if oldest_at else 0.0
        ),
        "unconfigured_destinations": _unconfigured(tx, destination_key),
        "due_work": due_work(tx, destination_key),
    }


def _unconfigured(tx: SiemTx, destination_key: Optional[str]) -> List[Dict[str, Any]]:
    """Pending rows still addressed to a destination that is no longer the
    configured one: driven from the (small) known-destinations table, one
    capped index count per key -- never a pass over the pending rows."""
    keys = tx.query(
        "SELECT destination_key FROM siem_destinations WHERE destination_key <> ? "
        "ORDER BY destination_key LIMIT ?",
        (destination_key or "", MAX_KNOWN_DESTINATIONS),
    )
    out = []
    for row in keys:
        key = str(row["destination_key"])
        pending = capped_count(tx, "pending", key)
        if pending:
            out.append({"destination_key": key, "pending": pending})
    return out


def _backlog_estimate(tx: SiemTx) -> int:
    top = tx.one("SELECT MAX(id) AS m FROM siem_delivery_queue")
    lows = [
        i for i in (_min_id(tx, "pending"), _min_id(tx, "batched")) if i is not None
    ]
    if not lows or top is None or top["m"] is None:
        return 0
    return int(top["m"]) - min(lows) + 1


def _slope_per_hour(tx: SiemTx) -> float:
    rows = tx.query(
        "SELECT sampled_at, backlog_rows_estimate FROM siem_backlog_samples "
        "ORDER BY sampled_at DESC LIMIT ?",
        (SLOPE_SAMPLES,),
    )
    if len(rows) < 2:
        return 0.0
    newest, oldest = rows[0], rows[-1]
    t1 = tx.dialect.parse_ts(newest["sampled_at"])
    t0 = tx.dialect.parse_ts(oldest["sampled_at"])
    hours = (t1 - t0).total_seconds() / 3600.0 if t1 and t0 else 0.0
    if hours <= 0:
        return 0.0
    return (
        int(newest["backlog_rows_estimate"]) - int(oldest["backlog_rows_estimate"])
    ) / hours


# ^ hazard counting self-reports => a canary run before re-enabling reads as a late capture
_PILOT_ROWS_IN_WINDOW = (
    "SELECT 1 FROM siem_delivery_queue WHERE {captured_for} "
    "AND created_at > ? AND created_at <= ? AND boundary_kind IS NULL "
    f"AND action_type NOT IN ({', '.join('?' for _ in _SELF_REPORT_TYPES)})"
)
# ^ perf reads every row retargeted to a still closed destination; a partial index would cost every capture
_NEVER_MOVED = "destination_key = ? AND captured_destination_key IS NULL"
# ^ why UNION ALL, not COALESCE(captured_destination_key, destination_key); each half seeks its own index
WINDOW_COUNT_SQL = (
    "SELECT COUNT(*) AS n FROM ("
    f"{_PILOT_ROWS_IN_WINDOW.format(captured_for=_NEVER_MOVED)} UNION ALL "
    f"{_PILOT_ROWS_IN_WINDOW.format(captured_for='captured_destination_key = ?')} "
    "LIMIT ?) t"
)


def _window_params(
    tx: SiemTx, destination_key: str, start: datetime, end: datetime
) -> Tuple[Any, ...]:
    half = (destination_key, tx.ts(start), tx.ts(end), *_SELF_REPORT_TYPES)
    return (*half, *half, COUNT_CAP + 1)


def _window_count(
    tx: SiemTx, destination_key: str, start: datetime, end: datetime
) -> int:
    """Pilot rows captured for *destination_key* in (start, end], wherever a
    retarget moved them; two index ranges, capped together."""
    row = tx.one(WINDOW_COUNT_SQL, _window_params(tx, destination_key, start, end))
    return int(row["n"]) if row else 0


def _closed_keys(tx: SiemTx, boundary: Dict[str, Any]) -> List[str]:
    """Destinations a closing boundary stops capture for: its own, or -- for
    a destination change -- every OTHER known destination."""
    if boundary["boundary_kind"] != _DESTINATION_CHANGE:
        return [str(boundary["destination_key"])]
    rows = tx.query(
        "SELECT destination_key FROM siem_destinations WHERE destination_key <> ? "
        "ORDER BY destination_key LIMIT ?",
        (boundary["destination_key"], MAX_KNOWN_DESTINATIONS),
    )
    return [str(r["destination_key"]) for r in rows]


# ^ why captured key first, not destination_key; a retargeted boundary row still describes its old destination
_CAPTURED_KEY = "COALESCE(captured_destination_key, destination_key)"
# ^ why one query per kind, not boundary_kind IN; IN sorts every match before LIMIT applies
CLOSING_ROWS_SQL = (
    f"SELECT id, {_CAPTURED_KEY} AS destination_key, boundary_kind, created_at, "
    "boundary_settled_keys FROM siem_delivery_queue "
    "WHERE boundary_kind = ? AND id > ? AND boundary_settled_at IS NULL "
    "ORDER BY id LIMIT ?"
)
# ^ why ORDER BY id, not MIN(created_at); MIN reads every row of the destination through idx_siem_queue_dest_created
KEY_OPENER_SQL = (
    "SELECT created_at FROM siem_delivery_queue "
    f"WHERE boundary_kind = ? AND id > ? AND {_CAPTURED_KEY} = ? ORDER BY id LIMIT 1"
)


class _RowSettlement(NamedTuple):
    """What one refresh can settle of a closing row."""

    row_id: int
    counts: Dict[str, Tuple[int, int]]  # destination key: (after, late)
    complete: bool  # every destination the row closed is settled


def _settled_keys(row: Dict[str, Any]) -> List[str]:
    return list(json.loads(row["boundary_settled_keys"] or "[]"))


def _settle_row(tx: SiemTx, settlement: _RowSettlement) -> Tuple[int, int]:
    """Record the settlement; returns the (after, late) counts it adds."""
    row = tx.one(
        "SELECT boundary_settled_keys FROM siem_delivery_queue "
        "WHERE id = ? AND boundary_settled_at IS NULL",
        (settlement.row_id,),
    )
    if row is None:
        return 0, 0
    listed = _settled_keys(row)
    # ^ hazard adding counts of a listed key => an overlapping refresh counts it twice
    added = {k: v for k, v in settlement.counts.items() if k not in listed}
    updated = tx.execute(
        "UPDATE siem_delivery_queue SET boundary_settled_keys = ?, "
        "boundary_settled_at = ? WHERE id = ?",
        (
            json.dumps(sorted([*listed, *added])),
            tx.ts(tx.now()) if settlement.complete else None,
            settlement.row_id,
        ),
    )
    # ^ external PostgreSQL retention can delete the row between the read and the UPDATE
    if updated == 0:
        return 0, 0
    return sum(a for a, _ in added.values()), sum(n for _, n in added.values())


def _unsettled_closing_rows(tx: SiemTx, cursor: int) -> List[Dict[str, Any]]:
    rows = [
        row
        for kind in _CLOSING_KINDS
        for row in tx.query(CLOSING_ROWS_SQL, (kind, cursor, BOUNDARY_SCAN_ROWS))
    ]
    return sorted(rows, key=lambda r: int(r["id"]))[:BOUNDARY_SCAN_ROWS]


def _reopened_at(
    tx: SiemTx,
    boundary: Dict[str, Any],
    closed_at: datetime,
    key: str,
    state: Dict[str, Any],
) -> Optional[datetime]:
    """When capture for the closed destination *key* legitimately resumed
    (None while it is still closed)."""
    openers = [
        tx.one(KEY_OPENER_SQL, (kind, boundary["id"], key)) for kind in _OPENING_KINDS
    ]
    times = [tx.dialect.parse_ts(r["created_at"]) for r in openers if r]
    destination = tx.one(
        "SELECT last_armed_at FROM siem_destinations WHERE destination_key = ?", (key,)
    )
    # ^ hazard dropping the armings => events captured before a late or missing opener row count as late
    armings = [destination["last_armed_at"]] if destination else []
    # ^ external older nodes arm without writing last_armed_at
    if state["armed_destination_key"] == key:
        armings.append(state["armed_at"])
    times += [t for t in map(tx.dialect.parse_ts, armings) if t and t > closed_at]
    return min((t for t in times if t), default=None)


def _scan_boundaries(tx: SiemTx, state: Dict[str, Any]) -> Dict[str, Any]:
    """Count pilot rows captured after closing boundaries.

    Each closing boundary opens one interval per closed destination, ending
    when that destination reopens; rows inside the 90 s snapshot bound are
    ``after``, rows beyond it (and after the upgrade baseline) are ``late``
    (a defect).  An interval is SETTLED -- counted once into the persisted
    totals and its destination listed on the row -- when the destination
    reopened longer ago than the bound, whatever the state of other
    destinations and earlier rows; open intervals are recounted on every
    refresh, so captures that arrive later stay observable.  Bounded:
    BOUNDARY_SCAN_ROWS closing rows per refresh.
    """
    now = tx.now()
    window = timedelta(seconds=CAPTURE_SNAPSHOT_MAX_AGE)
    baseline = tx.dialect.parse_ts(state["boundary_baseline_at"])
    cursor = int(state["last_boundary_scanned_id"])
    settled: List[_RowSettlement] = []
    open_after = open_late = 0
    contiguous = True
    for row in _unsettled_closing_rows(tx, cursor):
        start = tx.dialect.parse_ts(row["created_at"])
        assert start is not None, "siem_delivery_queue.created_at is NOT NULL"
        bound = start + window
        late_start = max(bound, baseline) if baseline else bound
        counts: Dict[str, Tuple[int, int]] = {}
        complete = bound <= now
        listed = _settled_keys(row)
        for key in _closed_keys(tx, row):
            if key in listed:
                continue
            end = _reopened_at(tx, row, start, key, state)
            after = _window_count(tx, key, start, min(bound, end) if end else bound)
            late_end = end or now
            late = (
                _window_count(tx, key, late_start, late_end)
                if late_end > late_start
                else 0
            )
            if end is not None and end + window <= now:
                counts[key] = (after, late)
            else:
                complete = False
                open_after += after
                open_late += late
        if counts or complete:
            settled.append(_RowSettlement(int(row["id"]), counts, complete))
        # ^ invariant cursor < id of every unsettled closing row
        contiguous = contiguous and complete
        if contiguous:
            cursor = int(row["id"])
    return {
        "settled": settled,
        "open_after": open_after,
        "open_late": open_late,
        "last": cursor,
    }


def maybe_refresh_stats(
    db: SiemDb, *, refresh_seconds: float, destination_key: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Compute and persist the fleet snapshot when this process wins the
    refresh slot; returns the snapshot, or None when not due here."""
    from code_indexer.server.services.siem_delivery.state_store import state_in

    def _claim(tx: SiemTx) -> bool:
        now = tx.now()
        n = tx.execute(
            "UPDATE siem_delivery_state SET stats_refreshed_at = ? WHERE id = 1 AND "
            "(stats_refreshed_at IS NULL OR stats_refreshed_at < ?)",
            (tx.ts(now), tx.ts(now - timedelta(seconds=refresh_seconds))),
        )
        return n == 1

    if not db.write(_claim, phase="stats"):
        return None

    def _compute(tx: SiemTx) -> Dict[str, Any]:
        snap = live_counts(tx, destination_key)
        snap["backlog_rows_estimate"] = _backlog_estimate(tx)
        snap["backlog_bytes_estimate"] = (
            snap["backlog_rows_estimate"] * BYTES_PER_PENDING_ROW
        )
        snap["growth_per_hour"] = _slope_per_hour(tx)
        snap["refreshed_at"] = tx.now().isoformat()
        snap["boundary_scan"] = _scan_boundaries(tx, state_in(tx))
        return snap

    snap = db.read(_compute)
    snap["projected_hours_to_disk_full"] = _hours_to_full(db, snap["growth_per_hour"])
    scan = snap.pop("boundary_scan")

    def _persist(tx: SiemTx) -> None:
        now = tx.now()
        # ^ order state row lock before queue row updates; see src/code_indexer/server/services/siem_delivery/state_store.py
        state = state_in(tx, lock=True)
        settled_after = settled_late = 0
        for settlement in scan["settled"]:
            after, late = _settle_row(tx, settlement)
            settled_after += after
            settled_late += late
        # ^ why a new late total, not boundary_settled_late_total; older nodes still add false counts to that one
        tx.execute(
            "UPDATE siem_boundary_period SET late_total = late_total + ? WHERE id = 1",
            (settled_late,),
        )
        # reported totals = settled (persisted once) + open (recounted); the
        # right-hand sides read the row's values before this UPDATE
        tx.execute(
            "UPDATE siem_delivery_state SET stats_json = ?, "
            "boundary_settled_after_total = boundary_settled_after_total + ?, "
            "capture_after_boundary_total = boundary_settled_after_total + ? + ?, "
            "capture_after_boundary_late_total = "
            "(SELECT late_total FROM siem_boundary_period WHERE id = 1) + ?, "
            "last_boundary_scanned_id = ? WHERE id = 1",
            (
                json.dumps(snap),
                settled_after,
                settled_after,
                scan["open_after"],
                scan["open_late"],
                max(int(state["last_boundary_scanned_id"]), scan["last"]),
            ),
        )
        tx.execute(
            "INSERT INTO siem_backlog_samples (sampled_at, backlog_rows_estimate) "
            "VALUES (?, ?) ON CONFLICT (sampled_at) DO NOTHING",
            (tx.ts(now), snap["backlog_rows_estimate"]),
        )

    db.write(_persist, phase="stats")
    return snap


def _hours_to_full(db: SiemDb, growth_per_hour: float) -> Optional[float]:
    """SQLite only: free space of the groups.db directory over growth."""
    if db.dialect.name != "sqlite" or not db.groups_db_path or growth_per_hour <= 0:
        return None
    free = shutil.disk_usage(str(Path(db.groups_db_path).parent)).free
    return free / (growth_per_hour * BYTES_PER_PENDING_ROW)


def persisted_snapshot(state: Dict[str, Any]) -> Dict[str, Any]:
    from code_indexer.server.storage.json_column import parse_json_column

    raw = state.get("stats_json")
    if raw is None:
        return {}
    return parse_json_column(raw, dict, "stats_json") or {}


def list_quarantined(db: SiemDb, limit: int) -> List[Dict[str, Any]]:
    def _q(tx: SiemTx) -> List[Dict[str, Any]]:
        rows = tx.query(
            "SELECT event_uuid, action_type, destination_key, quarantine_reason, "
            "quarantine_signature, created_at FROM siem_delivery_queue "
            "WHERE status = 'quarantined' ORDER BY status, created_at LIMIT ?",
            (limit,),
        )
        for row in rows:
            created = tx.dialect.parse_ts(row["created_at"])
            row["created_at"] = created.isoformat() if created else None
        return rows

    return db.read(_q)


# --- keyset pages for the Web recovery panel ----------------------------------------


# Never ``body``: a page shows a batch, never its events.
_BATCH_COLUMNS = (
    "batch_id, destination_key, event_count, state, created_at, send_attempts, "
    "last_class, lease_expires_at"
)
_BATCH_TIMESTAMPS = ("created_at", "lease_expires_at")


def _slice_page(
    rows: List[Dict[str, Any]], limit: int, cursor_of: Callable[[Dict[str, Any]], Any]
) -> Dict[str, Any]:
    """One page from ``limit + 1`` fetched rows: the extra row only proves
    that more exist; ``next_after`` is the cursor of the last shown row."""
    if limit < 1:
        raise ValueError("page limit must be >= 1")
    shown = rows[:limit]
    return {
        "rows": shown,
        "has_more": len(rows) > limit,
        "next_after": cursor_of(shown[-1]) if shown else None,
    }


def _iso(tx: SiemTx, value: Any) -> Optional[str]:
    parsed = tx.dialect.parse_ts(value)
    return parsed.isoformat() if parsed else None


def quarantine_page(tx: SiemTx, after_id: int, limit: int = 100) -> Dict[str, Any]:
    """Quarantined rows with ``id > after_id`` in id order (status, id index)."""
    rows = tx.query(
        "SELECT id, event_uuid, action_type, destination_key, quarantine_reason, "
        "quarantine_signature, created_at FROM siem_delivery_queue "
        "WHERE status = 'quarantined' AND id > ? ORDER BY id LIMIT ?",
        (int(after_id), limit + 1),
    )
    for row in rows:
        row["id"] = int(row["id"])
        row["created_at"] = _iso(tx, row["created_at"])
    return _slice_page(rows, limit, lambda r: r["id"])


def open_batches_page(
    tx: SiemTx, after: Optional[str], limit: int = 50
) -> Dict[str, Any]:
    """Open batches after the ``"<created_at iso>|<batch_id>"`` cursor, in
    (created_at, batch_id) order (state, created_at index)."""
    where = "state = 'pending_send'"
    params: List[Any] = []
    if after:
        when, sep, batch_id = after.partition("|")
        parsed = tx.dialect.parse_ts(when) if sep else None
        if parsed is None or not batch_id:
            raise ValueError("invalid open-batch cursor")
        cut = tx.ts(parsed)
        where += " AND (created_at > ? OR (created_at = ? AND batch_id > ?))"
        params = [cut, cut, batch_id]
    rows = tx.query(
        f"SELECT {_BATCH_COLUMNS} FROM siem_delivery_batches WHERE {where} "
        "ORDER BY created_at, batch_id LIMIT ?",
        [*params, limit + 1],
    )
    for row in rows:
        for name in _BATCH_TIMESTAMPS:
            row[name] = _iso(tx, row[name])
    return _slice_page(rows, limit, lambda r: f"{r['created_at']}|{r['batch_id']}")


# Per known key: the pending count capped at COUNT_CAP + 1 (exact at or under
# the cap) and whether batched / quarantined rows exist.  The count reads at
# most cap + 1 queue rows and never sorts (no ORDER BY): on the covering
# (status, destination_key, id) index for SQLite and a vacuumed PostgreSQL
# table; before autovacuum PostgreSQL may use a bitmap scan, whose INDEX side
# still collects all of the key's TIDs while its heap reads stop at cap + 1.
_STRANDED_PAGE_SQL = (
    "SELECT k.destination_key, k.region, k.project_id, k.instance_id, "
    "(SELECT COUNT(*) FROM (SELECT 1 FROM siem_delivery_queue q "
    "WHERE q.status = 'pending' AND q.destination_key = k.destination_key "
    "LIMIT ?) c) AS pending, "
    "EXISTS (SELECT 1 FROM siem_delivery_queue q WHERE q.status = 'batched' "
    "AND q.destination_key = k.destination_key) AS has_batched, "
    "EXISTS (SELECT 1 FROM siem_delivery_queue q WHERE q.status = 'quarantined' "
    "AND q.destination_key = k.destination_key) AS has_quarantined "
    "FROM siem_destinations k WHERE {where} ORDER BY k.destination_key LIMIT ?"
)


def stranded_page(
    tx: SiemTx, configured_key: Optional[str], after_key: str, limit: int = 50
) -> Dict[str, Any]:
    """Known destinations other than the configured one, keyset by key, in
    ONE bounded statement.

    The cursor is the last EXAMINED key: a key with nothing undelivered is
    left out of ``rows`` but still advances paging, so a page may show fewer
    than *limit* keys while ``has_more`` stays truthful."""
    where, params = "k.destination_key > ?", [after_key]
    if configured_key is not None:
        where += " AND k.destination_key <> ?"
        params.append(configured_key)
    keys = tx.query(
        _STRANDED_PAGE_SQL.format(where=where),
        [COUNT_CAP + 1, *params, limit + 1],
    )
    page = _slice_page(keys, limit, lambda r: str(r["destination_key"]))
    rows = []
    for row in page["rows"]:
        entry = {
            **row,
            "pending": int(row["pending"]),
            "has_batched": bool(row["has_batched"]),
            "has_quarantined": bool(row["has_quarantined"]),
        }
        if entry["pending"] or entry["has_batched"] or entry["has_quarantined"]:
            rows.append(entry)
    return {**page, "rows": rows}


def destination_summary(tx: SiemTx, key: str) -> Dict[str, Any]:
    """Any destination by key: its coordinates (when known) and capped
    counts of what is still undelivered for it."""
    coords = tx.one(
        "SELECT region, project_id, location, instance_id FROM siem_destinations "
        "WHERE destination_key = ?",
        (key,),
    )
    out: Dict[str, Any] = {
        "destination_key": key,
        "known": coords is not None,
        **(
            coords or dict.fromkeys(("region", "project_id", "location", "instance_id"))
        ),
    }
    for status in ("pending", "batched", "quarantined"):
        count = capped_count(tx, status, key)
        out[status] = count
        out[f"{status}_capped"] = count > COUNT_CAP
    return out


def batch_by_id(tx: SiemTx, batch_id: str) -> Optional[Dict[str, Any]]:
    """One batch by primary key (never its body), or None."""
    row = tx.one(
        f"SELECT {_BATCH_COLUMNS} FROM siem_delivery_batches WHERE batch_id = ?",
        (batch_id,),
    )
    if row is not None:
        for name in _BATCH_TIMESTAMPS:
            row[name] = _iso(tx, row[name])
    return row
