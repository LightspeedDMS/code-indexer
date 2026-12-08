# ^ see doc:server/deployment.md#feature-add-ons-enabled_features; absent key => every installed feature recorded once
# ^ order record_installed_features_at_startup before ConfigService bootstrap strip; strip writes in-memory [] => upgrade loses all add-ons
# ^ invariant explicit enabled_features (incl. []) != rewritten; no config.json => left to ConfigService.load_config default []

from __future__ import annotations

import fcntl
import json
import logging
from pathlib import Path
from typing import IO, Any, Callable, Dict, List, Optional, Tuple

from code_indexer.server.features.loader import (
    FeatureCandidate,
    discover_installed_features,
    normalize_enabled_features,
)
from code_indexer.utils.file_locking import nfs_safe_flock, nfs_safe_funlock

logger = logging.getLogger(__name__)

ENABLED_FEATURES_KEY = "enabled_features"


class EnabledFeaturesMigrationError(RuntimeError):
    pass


def _read_config(config_manager: Any) -> Optional[Dict[str, Any]]:
    path = config_manager.config_file_path
    try:
        raw = config_manager.read_config_file()
    except json.JSONDecodeError as exc:
        raise EnabledFeaturesMigrationError(
            f"{path} is not valid JSON: {exc}. Fix the file and start again."
        ) from exc
    if raw is not None and not isinstance(raw, dict):
        raise EnabledFeaturesMigrationError(
            f"{path} must hold a JSON object, not a {type(raw).__name__}. "
            f"Fix the file and start again."
        )
    return raw


def _lock_beside(path: Path) -> Tuple[IO[str], bool]:
    lock_path = path.with_name(f".{path.name}.lock")
    lock: Optional[IO[str]] = None
    try:
        lock = open(lock_path, "a")
        return lock, nfs_safe_flock(lock.fileno(), fcntl.LOCK_EX)
    except OSError as exc:
        if lock is not None:
            lock.close()
        raise EnabledFeaturesMigrationError(
            f"could not lock {lock_path} to record enabled_features in {path}: "
            f"{exc}. Make the directory writable by the server, or set "
            f"enabled_features in config.json explicitly ([] for none)."
        ) from exc


# ^ hazard calling from async def => sync config.json I/O blocks the event loop; caller initialize_services is sync
def record_installed_features_if_absent(
    config_manager: Any,
    *,
    discover: Callable[[], Dict[str, FeatureCandidate]] = discover_installed_features,
) -> Optional[List[str]]:
    raw = _read_config(config_manager)
    if raw is None or ENABLED_FEATURES_KEY in raw:
        return None
    lock, used_lockf = _lock_beside(config_manager.config_file_path)
    # ^ invariant re-read under the lock; every uvicorn worker runs this, only the first may write
    with lock:
        try:
            raw = _read_config(config_manager)
            if raw is None or ENABLED_FEATURES_KEY in raw:
                return None
            return _record_names(config_manager, raw, discover)
        finally:
            nfs_safe_funlock(lock.fileno(), used_lockf)


def _record_names(
    config_manager: Any,
    raw: Dict[str, Any],
    discover: Callable[[], Dict[str, FeatureCandidate]],
) -> List[str]:
    path = config_manager.config_file_path
    # ^ why sorted, not entry-point order; concurrent workers of one node write identical bytes
    names = normalize_enabled_features(sorted(discover()))
    raw[ENABLED_FEATURES_KEY] = names
    try:
        config_manager.save_config_dict(raw)
    except OSError as exc:
        raise EnabledFeaturesMigrationError(
            f"could not record enabled_features={names!r} in {path}: {exc}. "
            f"Make config.json writable by the server, or set enabled_features "
            f"in it explicitly ([] for none)."
        ) from exc
    logger.info(
        "Feature add-ons: %s had no enabled_features; recorded every installed "
        "feature: %s",
        path,
        ", ".join(names) or "none",
    )
    return names


def record_installed_features_at_startup(
    config_service: Any,
    *,
    discover: Callable[[], Dict[str, FeatureCandidate]] = discover_installed_features,
) -> None:
    record_installed_features_if_absent(
        config_service.config_manager, discover=discover
    )
    # ^ hazard reload only in the recording worker => other workers keep a pre-migration [] (MemoryGovernor sampler cached it) => no features, bootstrap strip writes [] back; test:test_every_worker_serves_the_recorded_features
    config_service.load_config()
