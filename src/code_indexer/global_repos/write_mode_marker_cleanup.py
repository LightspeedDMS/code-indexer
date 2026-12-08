"""Lease-safe write-mode marker cleanup and local file compare-delete.

The marker lives on shared storage, so a live write-mode session of another
node or worker survives this process's restart. A marker's lock is released
only when the lock has no live holder (its lease lapsed, or its holder process
on this host is gone); a live holder keeps both lock and marker, whether or
not the cleanup is forced. The release itself re-checks staleness in the same
atomic step (``release_if_stale``), so a lease renewed after the check keeps
lock and marker. The decision and the release token come from ONE read of the
marker, and only that exact marker is ever removed.
"""

from __future__ import annotations

import itertools
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator, Optional

if TYPE_CHECKING:
    from .write_mode_markers import WriteModeMarkers

logger = logging.getLogger(__name__)

WRITE_MODE_OWNER = "mcp_write_mode"

#: Claim files one sweep examines (each costs a stat, maybe an unlink, on
#: shared storage); a backlog drains over later scheduler ticks.
CLAIMS_PER_SWEEP = 100
MARKERS_PER_BATCH = 100


def marker_owner_token(document: Optional[dict]) -> Optional[str]:
    token = document.get("owner_token") if document else None
    return token if isinstance(token, str) and token else None


def _older_than(content: Optional[dict], ttl_seconds: float, name: str) -> bool:
    """True when the marker is past its TTL; unreadable or missing
    timestamps count as past it."""
    entered_at = content.get("entered_at") if content else None
    if not entered_at:
        logger.warning(f"Write mode marker {name} is corrupt or has no 'entered_at'")
        return True
    try:
        moment = datetime.fromisoformat(entered_at)
    except (TypeError, ValueError):
        logger.warning(f"Write mode marker {name} has unparseable 'entered_at'")
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - moment).total_seconds() > ttl_seconds


def remove_marker_if_unchanged(marker_path: Path, evaluated: bytes | str) -> bool:
    """Remove the marker only if it still holds the evaluated content: claim
    it by an atomic rename, compare, and restore it without clobbering a
    newer marker when a new session replaced it meanwhile."""
    expected = evaluated.encode() if isinstance(evaluated, str) else evaluated
    claimed = marker_path.with_name(f".{marker_path.name}.cleanup-{uuid.uuid4().hex}")
    try:
        os.rename(marker_path, claimed)
    except FileNotFoundError:
        return False
    try:
        # ^ why sweep_leftover_claims ages a claim from the claim, not from the marker's write
        os.utime(claimed)
    except OSError as exc:
        logger.warning(
            "Could not touch write-mode marker claim (%s)", type(exc).__name__
        )
    matched = False
    try:
        matched = claimed.read_bytes() == expected
    finally:
        if not matched:
            try:
                os.link(claimed, marker_path)
            except FileExistsError:
                pass
        claimed.unlink(missing_ok=True)
    return matched


def scan_directory(directory: Path) -> Iterator[os.DirEntry[str]]:
    try:
        entries = os.scandir(directory)
    except FileNotFoundError:
        return
    with entries:
        yield from entries


def sweep_leftover_claims(
    write_mode_dir: Path,
    ttl_seconds: float,
    claims: Optional[Iterator[os.DirEntry[str]]] = None,
) -> Optional[Iterator[os.DirEntry[str]]]:
    """Examine a bounded batch and return the scan position for the next pass."""
    entries = claims if claims is not None else scan_directory(write_mode_dir)
    batch = list(itertools.islice(entries, CLAIMS_PER_SWEEP))
    for entry in batch:
        if not entry.name.startswith(".") or ".json.cleanup-" not in entry.name:
            continue
        try:
            if time.time() - entry.stat().st_mtime > ttl_seconds:
                Path(entry.path).unlink(missing_ok=True)
                logger.info("Removed leftover write mode marker claim %s", entry.name)
        except FileNotFoundError:
            continue
        except PermissionError:
            logger.warning(
                "Permission denied cleaning a leftover write-mode marker claim"
            )
    return entries if len(batch) == CLAIMS_PER_SWEEP else None


def cleanup_write_mode_marker(
    markers: WriteModeMarkers,
    alias: str,
    *,
    force: bool,
    ttl_seconds: float,
    is_locked: Callable[[str], bool],
    release: Callable[..., bool],
) -> None:
    """Release a stale holder by its recorded token and compare-delete its marker."""
    snapshot = markers.snapshot(alias)
    if snapshot is None:
        return
    if not force and not _older_than(snapshot.document, ttl_seconds, alias):
        return
    if is_locked(alias):
        return
    token = marker_owner_token(snapshot.document)
    if token is None:
        logger.warning("Write mode marker %r has no lock token", alias)
    elif not release(alias, WRITE_MODE_OWNER, owner_token=token):
        logger.warning(
            "Keeping write mode marker %r: its lock release was refused", alias
        )
        return
    if markers.remove_if_unchanged(alias, snapshot):
        logger.info("Cleaned up write mode marker %r", alias)
