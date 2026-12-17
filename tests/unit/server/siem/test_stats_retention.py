"""Bounded stats, boundary-window counting and paced retention."""

from __future__ import annotations

import dataclasses
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from code_indexer.server.services.siem_delivery import admin, retention, stats
from code_indexer.server.services.siem_delivery import db as siem_db
from code_indexer.server.services.siem_delivery import state_store
from tests.fixtures.secops_sidecar.harness import SidecarHandle

from .backends import SiemBackendHarness
from .conftest import harness_destination, harness_section
from .test_admin_parity import _CommittedConfig, _scheduler
from .test_arming import _confirmed_canary, _cycle, _ready_process

DEST = "harness:00000000000000aa"


def _now(b: SiemBackendHarness) -> datetime:
    return b.db.read(lambda tx: tx.now())


def _row(
    b: SiemBackendHarness,
    status: str,
    created: datetime,
    *,
    delivered: Optional[datetime] = None,
    boundary: Optional[str] = None,
    dest: str = DEST,
) -> None:
    _rows(b, [(status, created, delivered, boundary, dest)])


_ROW_SQL = (
    "INSERT INTO siem_delivery_queue (event_uuid, destination_key, occurred_at, "
    "action_type, event_payload, status, attempts, next_attempt_at, mapping_version, "
    "boundary_kind, created_at, delivered_at) VALUES (?, ?, 'x', 'user_created', '{}', "
    "?, 0, ?, 1, ?, ?, ?)"
)


def _rows(b: SiemBackendHarness, specs: List[Tuple[Any, ...]]) -> None:
    """Insert (status, created, delivered, boundary, dest) rows in ONE
    transaction (one commit, however many rows)."""
    ts = b.db.dialect.ts

    def _do(tx: Any) -> None:
        for status, created, delivered, boundary, dest in specs:
            tx.execute(
                _ROW_SQL,
                (
                    str(uuid.uuid4()),
                    dest,
                    status,
                    ts(created),
                    boundary,
                    ts(created),
                    ts(delivered) if delivered else None,
                ),
            )

    b.db.write(_do)


def test_pending_counts_undelivered_rows_and_caps(
    siem_backend: SiemBackendHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = _now(siem_backend)
    for status in ("pending", "pending", "batched", "quarantined", "delivered"):
        _row(siem_backend, status, now - timedelta(minutes=30))
    counts = siem_backend.db.read(lambda tx: stats.live_counts(tx, DEST))
    assert counts["pending"] == 3 and counts["quarantined"] == 1
    assert counts["oldest_pending_age_seconds"] >= 1700
    assert counts["due_work"] is True
    monkeypatch.setattr(stats, "COUNT_CAP", 1)
    capped = siem_backend.db.read(lambda tx: stats.live_counts(tx, DEST))
    assert capped["pending_capped"] is True


def _register(b: SiemBackendHarness, key: str) -> None:
    b.raw(
        "INSERT INTO siem_destinations (destination_key, first_seen_at) VALUES (?, ?)",
        (key, b.db.dialect.ts(_now(b))),
    )


def test_unconfigured_destination_rows_are_reported(
    siem_backend: SiemBackendHarness,
) -> None:
    now = _now(siem_backend)
    for key in (DEST, "gsecops:00000000000000ff", "gsecops:00000000000000ee"):
        _register(siem_backend, key)  # every captured key was once configured
    _row(siem_backend, "pending", now, dest="gsecops:00000000000000ff")
    _row(siem_backend, "pending", now, dest=DEST)
    counts = siem_backend.db.read(lambda tx: stats.live_counts(tx, DEST))
    assert counts["unconfigured_destinations"] == [
        {"destination_key": "gsecops:00000000000000ff", "pending": 1}
    ]


def test_backlog_estimate_spans_every_destination(
    siem_backend: SiemBackendHarness,
) -> None:
    now = _now(siem_backend)
    _row(siem_backend, "pending", now, dest="harness:zzzzzzzzzzzzzzzz")  # lowest id
    _row(siem_backend, "pending", now, dest="harness:0000000000000000")
    _row(siem_backend, "delivered", now)
    estimate = siem_backend.db.read(stats._backlog_estimate)
    assert estimate == 3


def test_one_refresher_per_interval(siem_backend: SiemBackendHarness) -> None:
    first = stats.maybe_refresh_stats(
        siem_backend.db, refresh_seconds=60, destination_key=DEST
    )
    second = stats.maybe_refresh_stats(
        siem_backend.db, refresh_seconds=60, destination_key=DEST
    )
    assert first is not None and second is None
    snapshot = stats.persisted_snapshot(state_store.read_state(siem_backend.db))
    assert snapshot["pending"] == 0


def test_capture_after_boundary_is_counted_and_late_is_a_defect(
    siem_backend: SiemBackendHarness,
) -> None:
    now = _now(siem_backend)
    boundary = now - timedelta(seconds=600)
    _row(siem_backend, "delivered", boundary, boundary="disable")
    _row(siem_backend, "delivered", boundary + timedelta(seconds=30))
    _row(siem_backend, "pending", boundary + timedelta(seconds=120))
    # captured before the boundary: not counted
    _row(siem_backend, "pending", boundary - timedelta(seconds=5))
    stats.maybe_refresh_stats(siem_backend.db, refresh_seconds=0, destination_key=DEST)
    st = state_store.read_state(siem_backend.db)
    assert st["capture_after_boundary_total"] == 1
    assert st["capture_after_boundary_late_total"] == 1


def _refresh_and_state(b: SiemBackendHarness) -> Dict[str, Any]:
    stats.maybe_refresh_stats(b.db, refresh_seconds=0, destination_key=DEST)
    return state_store.read_state(b.db)


def test_reenable_ends_the_closing_interval(siem_backend: SiemBackendHarness) -> None:
    now = _now(siem_backend)
    t0 = now - timedelta(seconds=900)
    _row(siem_backend, "delivered", t0, boundary="disable")
    _row(siem_backend, "delivered", t0 + timedelta(seconds=30))  # within 90 s
    _row(siem_backend, "delivered", t0 + timedelta(seconds=200), boundary="enable")
    _row(siem_backend, "delivered", t0 + timedelta(seconds=300))  # legitimate
    _row(siem_backend, "delivered", t0 + timedelta(seconds=400))  # legitimate
    st = _refresh_and_state(siem_backend)
    assert st["capture_after_boundary_total"] == 1
    assert st["capture_after_boundary_late_total"] == 0
    st = _refresh_and_state(siem_backend)  # settled: never counted twice
    assert st["capture_after_boundary_total"] == 1
    assert st["capture_after_boundary_late_total"] == 0


def test_late_rows_arriving_after_a_scan_are_still_counted(
    siem_backend: SiemBackendHarness,
) -> None:
    now = _now(siem_backend)
    t1 = now - timedelta(seconds=300)
    _row(siem_backend, "delivered", t1, boundary="disable")
    st = _refresh_and_state(siem_backend)
    assert st["capture_after_boundary_late_total"] == 0
    # a row committed after that scan, captured 150 s after the disable
    _row(siem_backend, "pending", t1 + timedelta(seconds=150))
    st = _refresh_and_state(siem_backend)
    assert st["capture_after_boundary_late_total"] == 1
    st = _refresh_and_state(siem_backend)  # the open window is recounted
    assert st["capture_after_boundary_late_total"] == 1


def test_destination_change_closes_the_other_destinations(
    siem_backend: SiemBackendHarness,
) -> None:
    other = "harness:00000000000000bb"
    for key in (DEST, other):
        siem_backend.raw(
            "INSERT INTO siem_destinations (destination_key, first_seen_at) "
            "VALUES (?, ?)",
            (key, siem_backend.db.dialect.ts(_now(siem_backend))),
        )
    now = _now(siem_backend)
    t0 = now - timedelta(seconds=900)
    _row(siem_backend, "delivered", t0, boundary="destination_change", dest=other)
    _row(siem_backend, "delivered", t0 + timedelta(seconds=10), dest=DEST)  # after
    _row(siem_backend, "pending", t0 + timedelta(seconds=500), dest=DEST)  # late
    _row(siem_backend, "pending", t0 + timedelta(seconds=500), dest=other)  # new dest
    st = _refresh_and_state(siem_backend)
    assert st["capture_after_boundary_total"] == 1
    assert st["capture_after_boundary_late_total"] == 1


RETIRED = "harness:00000000000000cc"


def _late(state: Dict[str, Any]) -> int:
    return int(state["capture_after_boundary_late_total"])


def _set_armed(b: SiemBackendHarness, key: str, at: datetime) -> None:
    b.raw(
        "UPDATE siem_delivery_state SET armed_destination_key = ?, armed_at = ?",
        (key, b.db.dialect.ts(at)),
    )


@pytest.mark.parametrize(
    "closing_status,audit_hours,refresh_before_prune,openers_left",
    [
        ("abandoned", 24 * 30, False, 1),
        ("quarantined", 1, True, 0),
    ],
    ids=["opener_delivered_over_24h_ago", "settled_then_opener_pruned"],
)
def test_closed_interval_stays_closed_after_retention(
    siem_backend: SiemBackendHarness,
    closing_status: str,
    audit_hours: int,
    refresh_before_prune: bool,
    openers_left: int,
) -> None:
    now = _now(siem_backend)
    t0 = now - timedelta(hours=40)
    reopened = t0 + timedelta(hours=1)
    # a retired destination that never reopens heads the scan
    _row(siem_backend, closing_status, t0, boundary="clear", dest=RETIRED)
    _row(siem_backend, closing_status, t0, boundary="clear")
    _row(siem_backend, "delivered", reopened, delivered=reopened, boundary="enable")
    if refresh_before_prune:
        assert _late(_refresh_and_state(siem_backend)) == 0
    retention.prune_terminal(
        siem_backend.db, threading.Event(), audit_retention_hours=audit_hours
    )
    _row(siem_backend, "delivered", now - timedelta(minutes=10), delivered=now)
    openers = siem_backend.count(
        "SELECT COUNT(*) FROM siem_delivery_queue WHERE boundary_kind = 'enable'"
    )
    assert openers == openers_left
    st = _refresh_and_state(siem_backend)
    assert (_late(st), st["capture_after_boundary_total"]) == (0, 0)
    settled = siem_backend.db.read(
        lambda tx: tx.query(
            "SELECT destination_key FROM siem_delivery_queue "
            "WHERE boundary_settled_at IS NOT NULL"
        )
    )
    assert settled == [{"destination_key": DEST}]


def test_destination_change_interval_ends_per_destination(
    siem_backend: SiemBackendHarness,
) -> None:
    current = "harness:00000000000000bb"
    for key in (DEST, RETIRED, current):
        _register(siem_backend, key)
    t0 = _now(siem_backend) - timedelta(seconds=900)
    _row(siem_backend, "delivered", t0, boundary="destination_change", dest=current)
    _row(siem_backend, "delivered", t0 + timedelta(seconds=200), boundary="enable")
    _row(siem_backend, "delivered", t0 + timedelta(seconds=300))  # legitimate
    assert _late(_refresh_and_state(siem_backend)) == 0
    _row(siem_backend, "delivered", t0 + timedelta(seconds=400), dest=RETIRED)
    assert _late(_refresh_and_state(siem_backend)) == 1


@pytest.mark.parametrize(
    "armed_key,armed_after_seconds,expected_late",
    [(DEST, 300, 0), (DEST, -60, 1), (RETIRED, 300, 1)],
    ids=["armed_after_the_close", "armed_before_the_close", "other_key_armed"],
)
def test_arming_after_the_close_ends_an_interval_without_an_opener_row(
    siem_backend: SiemBackendHarness,
    armed_key: str,
    armed_after_seconds: int,
    expected_late: int,
) -> None:
    now = _now(siem_backend)
    t0 = now - timedelta(seconds=900)
    _row(siem_backend, "abandoned", t0, boundary="clear")
    _set_armed(siem_backend, armed_key, t0 + timedelta(seconds=armed_after_seconds))
    _row(siem_backend, "delivered", t0 + timedelta(seconds=400))
    assert _late(_refresh_and_state(siem_backend)) == expected_late
    # armed again later: neither verdict changes
    _set_armed(siem_backend, armed_key, now - timedelta(seconds=5))
    assert _late(_refresh_and_state(siem_backend)) == expected_late


def test_a_reopened_destination_stays_settled_after_a_disarm(
    siem_backend: SiemBackendHarness,
) -> None:
    current = "harness:00000000000000bb"
    for key in (DEST, RETIRED, current):
        _register(siem_backend, key)
    t0 = _now(siem_backend) - timedelta(seconds=900)
    # RETIRED never reopens; the row that reopened DEST is missing
    _row(siem_backend, "abandoned", t0, boundary="destination_change", dest=current)
    _row(siem_backend, "delivered", t0 + timedelta(seconds=30))
    _row(siem_backend, "delivered", t0 + timedelta(seconds=150))  # late
    _set_armed(siem_backend, DEST, t0 + timedelta(seconds=200))
    _row(siem_backend, "delivered", t0 + timedelta(seconds=300))  # legitimate
    expected = {
        "capture_after_boundary_total": 1,
        "capture_after_boundary_late_total": 1,
    }
    st = _refresh_and_state(siem_backend)
    assert {k: st[k] for k in expected} == expected
    siem_backend.raw("UPDATE siem_delivery_state SET armed_destination_key = NULL")
    st = _refresh_and_state(siem_backend)
    assert {k: st[k] for k in expected} == expected
    _row(siem_backend, "delivered", t0 + timedelta(seconds=400), dest=RETIRED)
    assert _late(_refresh_and_state(siem_backend)) == 2


def test_a_second_destination_change_does_not_reopen_the_first_destination(
    siem_backend: SiemBackendHarness,
) -> None:
    second, third = "harness:00000000000000bb", RETIRED
    for key in (DEST, second, third):
        _register(siem_backend, key)
    t0 = _now(siem_backend) - timedelta(seconds=900)
    changed_again = t0 + timedelta(seconds=200)
    _row(siem_backend, "delivered", t0, boundary="destination_change", dest=second)
    _row(
        siem_backend,
        "delivered",
        changed_again,
        boundary="destination_change",
        dest=third,
    )
    _row(siem_backend, "delivered", changed_again + timedelta(seconds=20))
    assert _late(_refresh_and_state(siem_backend)) == 1


def test_a_late_total_written_by_an_older_node_is_not_reported(
    siem_backend: SiemBackendHarness,
) -> None:
    assert _late(_refresh_and_state(siem_backend)) == 0
    siem_backend.raw(
        "UPDATE siem_delivery_state SET boundary_settled_late_total = "
        "boundary_settled_late_total + 3, capture_after_boundary_late_total = 3"
    )
    assert _late(_refresh_and_state(siem_backend)) == 0


def _retarget(
    b: SiemBackendHarness, sidecar: SidecarHandle, source: str, instance: str
) -> None:
    """The operator's Retarget, with *instance* as the configured destination."""
    section = harness_section(sidecar, instance_id=instance)
    scheduler = _scheduler(b, _CommittedConfig(dataclasses.asdict(section)))
    assert admin.retarget_destination(scheduler, "alice", source)["retargeted"] > 0


def test_retargeted_events_are_never_late_for_their_new_destination(
    siem_backend: SiemBackendHarness, siem_sidecar: SidecarHandle
) -> None:
    first, second, reopened = (
        harness_destination(siem_sidecar, instance_id=name).key
        for name in ("instance-a", "instance-b", "instance-c")
    )
    t0 = _now(siem_backend) - timedelta(seconds=900)
    _row(siem_backend, "delivered", t0, boundary="clear", dest=reopened)
    _row(siem_backend, "pending", t0 + timedelta(seconds=200), dest=first)
    _retarget(siem_backend, siem_sidecar, first, "instance-b")
    _retarget(siem_backend, siem_sidecar, second, "instance-c")
    assert _late(_refresh_and_state(siem_backend)) == 0
    reopened_at = t0 + timedelta(seconds=400)
    _row(siem_backend, "delivered", reopened_at, boundary="enable", dest=reopened)
    assert _late(_refresh_and_state(siem_backend)) == 0
    moved = siem_backend.db.read(
        lambda tx: tx.query(
            "SELECT destination_key, captured_destination_key "
            "FROM siem_delivery_queue WHERE boundary_kind IS NULL"
        )
    )
    assert moved == [{"destination_key": reopened, "captured_destination_key": first}]


def test_a_late_capture_counts_for_its_destination_wherever_it_is_moved(
    siem_backend: SiemBackendHarness, siem_sidecar: SidecarHandle
) -> None:
    source, other = (
        harness_destination(siem_sidecar, instance_id=name).key
        for name in ("instance-a", "instance-b")
    )
    t0 = _now(siem_backend) - timedelta(seconds=900)
    _row(siem_backend, "delivered", t0, boundary="clear", dest=source)
    _row(siem_backend, "pending", t0 + timedelta(seconds=300), dest=source)
    assert _late(_refresh_and_state(siem_backend)) == 1
    _retarget(siem_backend, siem_sidecar, source, "instance-b")
    assert _late(_refresh_and_state(siem_backend)) == 1
    _retarget(siem_backend, siem_sidecar, other, "instance-a")
    assert _late(_refresh_and_state(siem_backend)) == 1


@pytest.mark.parametrize("opener_recorded", [True, False])
def test_an_event_captured_before_its_opener_row_is_not_late_after_a_disarm(
    siem_backend: SiemBackendHarness,
    monkeypatch: pytest.MonkeyPatch,
    opener_recorded: bool,
) -> None:
    b = siem_backend
    _row(b, "delivered", _now(b) - timedelta(seconds=900), boundary="clear")
    recorded = (
        "SELECT last_armed_at FROM siem_destinations WHERE last_armed_at IS NOT NULL"
    )
    _cycle(b, 1)  # not ready yet: cannot arm
    assert b.db.read(lambda tx: tx.one(recorded)) is None
    _confirmed_canary(b)
    _ready_process(b, "solo:1:a")
    state = _cycle(b, 1)
    assert b.db.read(lambda tx: tx.one(recorded)) == {
        "last_armed_at": state["armed_at"]
    }
    armed_at = b.db.dialect.parse_ts(state["armed_at"])
    assert armed_at is not None
    _row(b, "delivered", armed_at + timedelta(milliseconds=10))
    if opener_recorded:
        _row(b, "delivered", armed_at + timedelta(milliseconds=60), boundary="enable")
    _row(b, "delivered", armed_at + timedelta(seconds=5), boundary="disable")
    assert _cycle(b, 2, enabled=False)["armed_destination_key"] is None

    real_now = siem_db.SiemTx.now
    for seconds_later, settled_rows in ((60, 0), (200, 1)):
        later = timedelta(seconds=seconds_later)
        monkeypatch.setattr(siem_db.SiemTx, "now", lambda tx: real_now(tx) + later)
        assert _late(_refresh_and_state(b)) == 0
        assert settled_rows == b.count(
            "SELECT COUNT(*) FROM siem_delivery_queue "
            "WHERE boundary_settled_at IS NOT NULL"
        )


def test_retargeted_boundary_rows_describe_the_destination_they_were_captured_for(
    siem_backend: SiemBackendHarness, siem_sidecar: SidecarHandle
) -> None:
    source, target = (
        harness_destination(siem_sidecar, instance_id=name).key
        for name in ("instance-a", "instance-b")
    )
    t0 = _now(siem_backend) - timedelta(seconds=900)
    _row(siem_backend, "delivered", t0, boundary="clear", dest=target)
    for seconds, kind in ((100, "enable"), (150, "disable")):
        created = t0 + timedelta(seconds=seconds)
        _row(siem_backend, "pending", created, boundary=kind, dest=source)
    _retarget(siem_backend, siem_sidecar, source, "instance-b")
    # genuine late captures: one for the target, two for the source
    for key in (target, source, source):
        _row(siem_backend, "delivered", t0 + timedelta(seconds=300), dest=key)
    assert _late(_refresh_and_state(siem_backend)) == 3


def test_a_closing_row_deleted_before_its_settlement_adds_no_counts(
    siem_backend: SiemBackendHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _row(siem_backend, "delivered", _now(siem_backend), boundary="disable")
    row_id = siem_backend.count("SELECT MAX(id) FROM siem_delivery_queue")

    def _settle(tx: Any) -> Tuple[int, int]:
        def _pruned_after_the_read(_row: Dict[str, Any]) -> List[str]:
            tx.execute("DELETE FROM siem_delivery_queue WHERE id = ?", (row_id,))
            return []

        monkeypatch.setattr(stats, "_settled_keys", _pruned_after_the_read)
        return stats._settle_row(
            tx, stats._RowSettlement(row_id, {DEST: (1, 1)}, complete=True)
        )

    assert siem_backend.db.write(_settle) == (0, 0)


def test_admin_self_reports_while_closed_are_not_late_pilot_captures(
    siem_backend: SiemBackendHarness,
) -> None:
    t0 = _now(siem_backend) - timedelta(seconds=900)
    _row(siem_backend, "delivered", t0, boundary="clear")
    _row(siem_backend, "delivered", t0 + timedelta(seconds=200))
    siem_backend.raw(
        "UPDATE siem_delivery_queue SET action_type = 'siem_canary_sent' "
        "WHERE boundary_kind IS NULL"
    )
    _row(siem_backend, "delivered", t0 + timedelta(seconds=300), boundary="enable")
    assert _late(_refresh_and_state(siem_backend)) == 0


def test_overlapping_refreshes_settle_an_interval_once(
    siem_backend: SiemBackendHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = "harness:00000000000000bb"
    for key in (DEST, RETIRED, current):
        _register(siem_backend, key)
    t0 = _now(siem_backend) - timedelta(seconds=900)
    # RETIRED never reopens, so the row stays open after DEST is settled
    _row(siem_backend, "delivered", t0, boundary="destination_change", dest=current)
    _row(siem_backend, "delivered", t0 + timedelta(seconds=30))
    _row(siem_backend, "delivered", t0 + timedelta(seconds=200), boundary="enable")
    between_scan_and_persist = stats._hours_to_full
    nested: List[Any] = []

    def _overlap(db: Any, growth: float) -> Any:
        monkeypatch.setattr(stats, "_hours_to_full", between_scan_and_persist)
        nested.append(
            stats.maybe_refresh_stats(db, refresh_seconds=-1, destination_key=DEST)
        )
        return between_scan_and_persist(db, growth)

    monkeypatch.setattr(stats, "_hours_to_full", _overlap)
    st = _refresh_and_state(siem_backend)
    assert nested and nested[0] is not None
    assert st["capture_after_boundary_total"] == 1


def test_a_missing_boundary_period_row_fails_the_state_read(
    siem_backend: SiemBackendHarness,
) -> None:
    siem_backend.raw("DELETE FROM siem_boundary_period")
    with pytest.raises(AssertionError, match="row missing"):
        state_store.read_state(siem_backend.db)


def _counts(b: SiemBackendHarness) -> List[Any]:
    return b.db.read(
        lambda tx: tx.query(
            "SELECT status, COUNT(*) AS n FROM siem_delivery_queue "
            "GROUP BY status ORDER BY status"
        )
    )


def test_retention_prunes_only_terminal_rows_in_paced_transactions(
    siem_backend: SiemBackendHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A small per-transaction cap keeps the data small while still forcing
    # several paced rounds (10 + 10 + 5) through the real statements.
    monkeypatch.setattr(retention, "PRUNE_ROWS_PER_TX", 10)
    monkeypatch.setattr(retention, "PRUNE_YIELD_SECONDS", 0.0)
    now = _now(siem_backend)
    old = now - timedelta(days=60)
    specs: List[Tuple[Any, ...]] = [("delivered", old, old, None, DEST)] * 25
    specs.append(("delivered", now, now, None, DEST))
    for status in ("pending", "batched", "quarantined", "abandoned", "unrecoverable"):
        specs.append((status, old, None, None, DEST))
    _rows(siem_backend, specs)
    target = retention._targets(24 * 30)[0]
    first_round = retention._delete_round(siem_backend.db, target)
    assert first_round == retention.PRUNE_ROWS_PER_TX
    retention.prune_terminal(
        siem_backend.db, threading.Event(), audit_retention_hours=24 * 30
    )
    remaining = {r["status"]: int(r["n"]) for r in _counts(siem_backend)}
    assert remaining == {"batched": 1, "delivered": 1, "pending": 1, "quarantined": 1}


@pytest.mark.parametrize("mode", ["sqlite", "postgres"])
def test_retention_fails_loudly_without_the_siem_store(
    tmp_path: Path, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A backend registry without the SIEM store (or PostgreSQL mode with no
    registry) is a wiring defect: reported as a failed table, never patched
    over by opening the SQLite file."""
    from types import SimpleNamespace

    from code_indexer.server.services.data_retention_scheduler import (
        DataRetentionScheduler,
    )

    registries = [SimpleNamespace()] + ([None] if mode == "postgres" else [])
    for registry in registries:
        scheduler = DataRetentionScheduler(
            log_db_path=tmp_path / "logs.db",
            main_db_path=tmp_path / "main.db",
            groups_db_path=tmp_path / "groups.db",
            config_service=None,
            storage_mode=mode,
            backend_registry=registry,
        )
        failed: List[str] = []
        errors: Dict[str, str] = {}
        cfg = SimpleNamespace(audit_logs_retention_hours=720)
        with caplog.at_level(logging.ERROR):
            assert scheduler._safe_prune_siem(cfg, failed, errors) == 0
        assert failed == ["siem_delivery"]
        assert "SIEM delivery store" in errors["siem_delivery"]
        assert not (tmp_path / "groups.db").exists()


def test_sqlite_retention_without_siem_tables_is_a_no_op(tmp_path: Path) -> None:
    """SQLite mode without a registry cleans each table in its own file, and
    a table that does not exist there has nothing to clean (as for every
    other table).  It must neither fail the cycle nor create groups.db."""
    import sqlite3
    from types import SimpleNamespace

    from code_indexer.server.services.audit_log_service import AuditLogService
    from code_indexer.server.services.data_retention_scheduler import (
        DataRetentionScheduler,
    )

    groups = tmp_path / "groups.db"

    def _prune() -> Tuple[int, List[str]]:
        scheduler = DataRetentionScheduler(
            log_db_path=tmp_path / "logs.db",
            main_db_path=tmp_path / "main.db",
            groups_db_path=groups,
            config_service=None,
        )
        failed: List[str] = []
        cfg = SimpleNamespace(audit_logs_retention_hours=720)
        return scheduler._safe_prune_siem(cfg, failed, {}), failed

    assert _prune() == (0, [])
    assert not groups.exists()  # never created by the prune
    sqlite3.connect(str(groups)).close()  # a groups.db without SIEM tables
    assert _prune() == (0, [])
    AuditLogService(groups)  # creates the SIEM tables beside audit_logs
    conn = sqlite3.connect(str(groups))
    try:
        conn.execute(
            "INSERT INTO siem_delivery_queue (event_uuid, destination_key, "
            "occurred_at, action_type, status, attempts, next_attempt_at, "
            "mapping_version, created_at, delivered_at) VALUES ('u', 'd', 'x', "
            "'a', 'delivered', 0, '2000-01-01T00:00:00.000Z', 1, "
            "'2000-01-01T00:00:00.000Z', '2000-01-01T00:00:00.000Z')"
        )
        conn.commit()
    finally:
        conn.close()
    assert _prune() == (1, [])


_PLANS = (
    (
        "siem_delivery_queue",
        "id",
        "status",
        "delivered",
        "delivered_at",
        "idx_siem_queue_status_delivered",
    ),
    (
        "siem_delivery_queue",
        "id",
        "status",
        "abandoned",
        "created_at",
        "idx_siem_queue_status_created",
    ),
    (
        "siem_delivery_batches",
        "batch_id",
        "state",
        "delivered",
        "created_at",
        "idx_siem_batches_state_created",
    ),
)


def _bulk_queue(b: SiemBackendHarness) -> None:
    """A realistic queue: almost every row is delivered, a few are pending."""
    b.raw(
        "INSERT INTO siem_delivery_queue (event_uuid, destination_key, occurred_at, "
        "action_type, status, attempts, next_attempt_at, mapping_version, created_at, "
        "delivered_at) SELECT gen_random_uuid()::text, "
        "(ARRAY['d1','d2','d3'])[1 + g % 3], 'x', 'a', "
        "CASE WHEN g % 1000 = 0 THEN 'pending' ELSE 'delivered' END, 0, "
        "now() - (g || ' seconds')::interval, 1, now() - (g || ' seconds')::interval, "
        "now() FROM generate_series(1, 30000) g"
    )
    b.raw("ANALYZE siem_delivery_queue")


def _plan(b: SiemBackendHarness, sql: str, params: tuple) -> str:
    if b.name == "sqlite":
        return b.db.read(
            lambda tx: " ".join(
                str(r.get("detail"))
                for r in tx.query(f"EXPLAIN QUERY PLAN {sql}", params)
            )
        )
    rows = b.db.read(lambda tx: tx.query(f"EXPLAIN {sql}", params))
    return " ".join(str(list(r.values())[0]) for r in rows)


def test_min_id_is_an_index_seek(siem_backend: SiemBackendHarness) -> None:
    if siem_backend.name == "postgres":
        _bulk_queue(siem_backend)
    text = _plan(siem_backend, stats.MIN_ID_SQL, ("pending",))
    assert "idx_siem_queue_status_id" in text, text


def test_candidate_read_walks_an_index_without_sorting(
    siem_backend: SiemBackendHarness,
) -> None:
    from code_indexer.server.services.siem_delivery.claim import CANDIDATE_SQL

    if siem_backend.name == "postgres":
        _bulk_queue(siem_backend)
    params = ("d1", siem_backend.db.dialect.ts(_now(siem_backend)), 100)
    text = _plan(siem_backend, CANDIDATE_SQL, params)
    assert "idx_siem_queue_status_dest_id" in text, text
    assert "TEMP B-TREE" not in text.upper(), text
    assert "Sort" not in text, text


_DELIVERED_PLAIN, _DELIVERED_BOUNDARY = retention._targets(24 * 30)[:2]


def test_boundary_statements_are_index_served(siem_backend: SiemBackendHarness) -> None:
    if siem_backend.name == "postgres":
        _bulk_queue(siem_backend)
    old = siem_backend.db.dialect.ts(_now(siem_backend) - timedelta(days=60))
    boundary_index = "idx_siem_queue_boundary"
    for sql, params, indexes in (
        (stats.CLOSING_ROWS_SQL, ("clear", 0, 1000), (boundary_index,)),
        (stats.KEY_OPENER_SQL, ("enable", 0, "d1"), (boundary_index,)),
        (
            retention._delete_sql(_DELIVERED_PLAIN),
            ("delivered", old, 500),
            ("idx_siem_queue_status_delivered",),
        ),
        (
            retention._delete_sql(_DELIVERED_BOUNDARY),
            ("delivered", old, 500),
            ("idx_siem_queue_status_created", boundary_index),
        ),
    ):
        text = _plan(siem_backend, sql, params)
        assert any(index in text for index in indexes), f"{sql}: {text}"
        assert "TEMP B-TREE" not in text.upper(), f"{sql}: {text}"
        assert "Seq Scan" not in text, f"{sql}: {text}"
    end = _now(siem_backend)
    window = siem_backend.db.read(
        lambda tx: stats._window_params(tx, "d1", end - timedelta(hours=1), end)
    )
    text = _plan(siem_backend, stats.WINDOW_COUNT_SQL, window)
    for index in ("idx_siem_queue_dest_created", "idx_siem_queue_captured_created"):
        assert index in text, text
    assert "Seq Scan" not in text, text


@pytest.mark.parametrize("plan", _PLANS, ids=[p[5] for p in _PLANS])
def test_retention_statements_are_index_served(
    siem_backend: SiemBackendHarness, plan: Any
) -> None:
    table, key, col, value, cutoff, index = plan
    inner = (
        f"SELECT {key} FROM {table} WHERE {col} = ? AND {cutoff} < ? "
        f"ORDER BY {cutoff} LIMIT 500"
    )
    if siem_backend.name == "sqlite":
        text = siem_backend.db.read(
            lambda tx: " ".join(
                str(r.get("detail"))
                for r in tx.query(f"EXPLAIN QUERY PLAN {inner}", (value, "2026"))
            )
        )
        uses_index = (
            f"USING INDEX {index}" in text or f"USING COVERING INDEX {index}" in text
        )
        assert uses_index, text
        assert "SCAN" not in text.replace(f"INDEX {index}", ""), text
        return
    if table == "siem_delivery_queue":
        siem_backend.raw(
            "INSERT INTO siem_delivery_queue (event_uuid, destination_key, occurred_at, "
            "action_type, status, attempts, next_attempt_at, mapping_version, created_at, "
            "delivered_at) SELECT gen_random_uuid()::text, 'd', 'x', 'a', "
            "(ARRAY['delivered','abandoned','pending'])[1 + g % 3], 0, now(), 1, "
            "now() - (g || ' seconds')::interval, now() - (g || ' seconds')::interval "
            "FROM generate_series(1, 30000) g"
        )
    else:
        siem_backend.raw(
            "INSERT INTO siem_delivery_batches (batch_id, destination_key, body_sha256, "
            "event_count, mapping_version, state, created_at, next_attempt_at) "
            "SELECT gen_random_uuid()::text, 'd', 'h', 1, 1, "
            "(ARRAY['delivered','split','pending_send'])[1 + g % 3], "
            "now() - (g || ' seconds')::interval, now() FROM generate_series(1, 30000) g"
        )
    siem_backend.raw(f"ANALYZE {table}")
    cutoff_value = datetime.now(timezone.utc) - timedelta(seconds=29_500)
    rows = siem_backend.db.read(
        lambda tx: tx.query(f"EXPLAIN {inner}", (value, cutoff_value))
    )
    text = " ".join(str(list(r.values())[0]) for r in rows)
    assert index in text, text
