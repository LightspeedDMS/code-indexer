"""Schedule golden-catalog sync when the configured mode enables it.

The mode is read before each pass. The default is off.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Dict, List

logger = logging.getLogger(__name__)


def _catalog_pass(manager: Any) -> Dict[str, Any]:
    from code_indexer.server.services import golden_catalog_sync as catalog

    mode = catalog.sync_mode(catalog.MODE_ENV)
    if mode == "off":
        return {"mode": "off"}
    return catalog.run_sync(catalog.deps_from_manager(manager), mode).as_dict()


async def _loop(name: str, interval: int, run: Callable[[], Dict[str, Any]]) -> None:
    import anyio.to_thread as to_thread

    while True:
        try:
            result = await to_thread.run_sync(run)
            if result.get("mode") != "off":
                logger.info("%s pass: %s", name, result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a pass failure never stops the loop
            logger.error("%s pass failed: %s", name, exc, exc_info=True)
        await asyncio.sleep(interval)


def start(manager: Any) -> List["asyncio.Task[None]"]:
    """Start the catalog loop, which idles while its mode is off."""
    from code_indexer.server.services import golden_catalog_sync as catalog

    return [
        asyncio.create_task(
            _loop(
                "golden catalog sync",
                catalog.positive_int_env(
                    catalog.INTERVAL_ENV, catalog.DEFAULT_INTERVAL_SECONDS
                ),
                lambda: _catalog_pass(manager),
            )
        )
    ]


def validate_scope(scope: str) -> None:
    if scope == "workspaces":
        raise ValueError("Workspace registration is unavailable in this distribution")
    if scope not in ("catalog", "all"):
        raise ValueError(f"scope must be catalog or all, got {scope!r}")


def run_once(manager: Any, *, scope: str, dry_run: bool) -> Dict[str, Any]:
    """Run one catalog pass in dry-run or apply, regardless of its configured mode."""
    from code_indexer.server.services import golden_catalog_sync as catalog

    validate_scope(scope)
    mode = "dry-run" if dry_run else "apply"
    return {
        "catalog": catalog.run_sync(catalog.deps_from_manager(manager), mode).as_dict()
    }
