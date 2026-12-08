# ^ see doc:server/deployment.md#feature-add-ons-enabled_features; absent key => every installed feature recorded once
# ^ order record_installed_features_at_startup before ConfigService bootstrap strip; strip writes in-memory [] => upgrade loses all add-ons
# ^ invariant explicit enabled_features (incl. []) != rewritten; no config.json => left to ConfigService.load_config default []

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, List, Optional

from code_indexer.server.features.loader import (
    FeatureCandidate,
    discover_installed_features,
    normalize_enabled_features,
)

logger = logging.getLogger(__name__)

ENABLED_FEATURES_KEY = "enabled_features"


class EnabledFeaturesMigrationError(RuntimeError):
    pass


# ^ hazard calling from async def => sync config.json I/O blocks the event loop; caller initialize_services is sync
def record_installed_features_if_absent(
    config_manager: Any,
    *,
    discover: Callable[[], Dict[str, FeatureCandidate]] = discover_installed_features,
) -> Optional[List[str]]:
    path = config_manager.config_file_path
    try:
        raw = config_manager.read_config_file()
    except json.JSONDecodeError as exc:
        raise EnabledFeaturesMigrationError(
            f"{path} is not valid JSON: {exc}. Fix the file and start again."
        ) from exc
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EnabledFeaturesMigrationError(
            f"{path} must hold a JSON object, not a {type(raw).__name__}. "
            f"Fix the file and start again."
        )
    if ENABLED_FEATURES_KEY in raw:
        return None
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
    recorded = record_installed_features_if_absent(
        config_service.config_manager, discover=discover
    )
    # ^ hazard skipping reload => config cached earlier in process keeps [] => wire_features loads none
    if recorded is not None:
        config_service.load_config()
