"""Catalog lease coordination for the dependency-map feature."""

from __future__ import annotations

import logging
from typing import Callable, TypeVar

from cidx_sdk.catalog_lock import DEPENDENCY_MAP_LOCK_OWNER

from code_indexer.global_repos.refresh_scheduler import RefreshScheduler

logger = logging.getLogger(__name__)
_RepairResult = TypeVar("_RepairResult")


def run_admitted_dep_map_repair(
    refresh_scheduler: RefreshScheduler, repair: Callable[[], _RepairResult]
) -> _RepairResult:
    """Run an in-place repair and publish the catalog after releasing its lease."""
    from code_indexer.global_repos.catalog_lock_holder import (
        CatalogBusy,
        admitted_catalog_write,
    )
    from code_indexer.global_repos.meta_description_hook import (
        refresh_after_catalog_write,
    )

    wrote = False
    result: _RepairResult | None = None
    repair_error: Exception | None = None
    try:
        with admitted_catalog_write(
            refresh_scheduler, DEPENDENCY_MAP_LOCK_OWNER
        ) as held:
            if not held:
                # ^ why the repair rewrites map files in place (not staged), so it never piggybacks on another holder
                raise CatalogBusy()
            wrote = True
            try:
                result = repair()
            except Exception as exc:
                repair_error = exc
                raise
            return result
    except Exception as exc:
        if result is None:
            if repair_error is not None and exc is not repair_error:
                raise repair_error from exc
            raise
        # ^ order shared terminal write before lease release; release errors preserve that outcome
        logger.error(
            "Failed to release the catalog lease after DepMap repair", exc_info=True
        )
        return result
    finally:
        if wrote:
            refresh_after_catalog_write(refresh_scheduler, lock_still_held=False)
