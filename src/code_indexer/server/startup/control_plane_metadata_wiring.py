"""Startup wiring for control-plane metadata in the registry (content seam 5a).

Installs the registry-backed :class:`ControlPlaneMetadata` for the server's
golden-repos directory -- so every ``AliasManager`` / ``WriteModeMarkers``
built for it reads and writes the registry -- and starts the one-time import
of the existing alias files. The lifespan discards legacy write-mode marker
files in registry mode, leaving any file whose owner token still holds the
alias lease. Runs in ``service_init`` after the storage backends exist and
before anything resolves an alias.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator, Optional, Tuple

import anyio.to_thread

from code_indexer.global_repos.control_plane_metadata import (
    IMPORT_RETRY_DELAYS_SECONDS,
    ControlPlaneMetadata,
    MetadataSettings,
    install_control_plane_metadata,
)
from code_indexer.global_repos.write_mode_marker_cleanup import WRITE_MODE_OWNER
from code_indexer.global_repos.write_mode_markers import (
    WriteModeMarkers,
    log_startup_marker_cleanup_failure,
)

if TYPE_CHECKING:
    from code_indexer.global_repos.refresh_scheduler import RefreshScheduler

logger = logging.getLogger(__name__)

STORAGE_MODE_POSTGRES = "postgres"
CONTENT_BACKEND_DELEGATED = "delegated"


def settings_from_config_service(
    get_config: Optional[Callable[[], Any]] = None,
) -> Callable[[], MetadataSettings]:
    """A settings provider reading ``control_plane_metadata_config`` from the
    runtime (DB-backed) config on every call."""

    def _get_config() -> Any:
        if get_config is not None:
            return get_config()
        from code_indexer.server.services.config_service import get_config_service

        return get_config_service().get_config()

    def _provider() -> MetadataSettings:
        cpm = _get_config().control_plane_metadata_config
        return MetadataSettings(
            read_source=cpm.metadata_read_source,
            file_dual_write=bool(cpm.metadata_file_dual_write),
        )

    return _provider


def install_registry_metadata(
    backend_registry: Any,
    golden_repos_dir: Path,
    *,
    storage_mode: str,
    settings: Optional[Callable[[], MetadataSettings]] = None,
    start_import: bool = True,
    content_backend: str = "local",
) -> Optional[ControlPlaneMetadata]:
    """Install the registry-backed component and start the file import.

    Returns None (files stay the store) when the registry has no
    control-plane metadata backend.

    Under ``content_backend='delegated'`` the alias and write-mode FILES -- the
    startup import, the read-through before it finishes, and the
    ``metadata_read_source=files`` rollback -- are read and written through
    the content seam (the content service), never this pod's disk.
    """
    backend = getattr(backend_registry, "control_plane_metadata", None)
    if backend is None:
        logger.warning(
            "Control-plane metadata: no registry backend; aliases and write-mode "
            "markers stay in files under %s",
            golden_repos_dir,
        )
        return None
    files = None
    if content_backend == CONTENT_BACKEND_DELEGATED:
        from code_indexer.server.services.control_plane_metadata_seam import (
            SeamMetadataFiles,
        )

        files = SeamMetadataFiles(golden_repos_dir)
    metadata = ControlPlaneMetadata(
        golden_repos_dir,
        backend=backend,
        settings=settings if settings is not None else settings_from_config_service(),
        cluster=storage_mode == STORAGE_MODE_POSTGRES,
        files=files,
    )
    install_control_plane_metadata(metadata)
    logger.info(
        "Control-plane metadata: aliases and write-mode markers in the %s "
        "registry for %s",
        storage_mode,
        golden_repos_dir,
    )
    if start_import:
        metadata.start_import()
    return metadata


async def reconcile_startup_markers(
    scheduler: RefreshScheduler, metadata: Optional[ControlPlaneMetadata]
) -> None:
    """Run bounded marker cleanup batches outside readiness."""

    def _markers_and_names() -> Tuple[WriteModeMarkers, Iterator[Optional[str]]]:
        markers = WriteModeMarkers(scheduler.golden_repos_dir, metadata=metadata)
        return markers, markers.scan_names()

    try:
        markers, names = await anyio.to_thread.run_sync(_markers_and_names)
        while await anyio.to_thread.run_sync(
            lambda: scheduler.cleanup_marker_batch(markers, names, force=True)
        ):
            pass
    except Exception as exc:
        log_startup_marker_cleanup_failure(exc)

    if metadata is not None:

        def holds_lease(alias: str, token: str) -> bool:
            return scheduler.write_lock_manager.is_held_by(
                alias, WRITE_MODE_OWNER, token
            )

        delays = (0.0, *IMPORT_RETRY_DELAYS_SECONDS)
        for delay in delays:
            if delay:
                await asyncio.sleep(delay)
            names = metadata.files.scan_marker_names()
            failures = 0
            try:
                while (
                    batch_failures := await anyio.to_thread.run_sync(
                        metadata.discard_legacy_marker_batch, names, holds_lease
                    )
                ) is not None:
                    failures += batch_failures
            except Exception as exc:
                failures += 1
                logger.warning(
                    "Legacy write-mode marker scan failed (%s)", type(exc).__name__
                )
            if not failures:
                break


# ----------------------------------------------------------------------
# Outbox sweeper (dual-write to the files during the rollback window)
# ----------------------------------------------------------------------


def outbox_settings_from_config_service(
    get_config: Optional[Callable[[], Any]] = None,
) -> Callable[[], Any]:
    """An OutboxSettings provider over the runtime (DB-backed) config.

    The sink is RESOLVED here (``auto`` -> ``the content service`` under a delegated
    ``content_backend``, else ``local-files``), so everything the sweeper keys
    on the sink -- the drain bound, the stop state's "sink changed" check, the
    sink an abandon records -- sees the sink actually written through, and a
    stop recorded under it is not cleared on the next sweep.
    """
    from code_indexer.server.services.metadata_outbox.sweeper import OutboxSettings
    from code_indexer.server.utils.config_manager import (
        resolve_metadata_outbox_sink,
    )

    def _get_config() -> Any:
        if get_config is not None:
            return get_config()
        from code_indexer.server.services.config_service import get_config_service

        return get_config_service().get_config()

    def _provider() -> OutboxSettings:
        config = _get_config()
        cpm = config.control_plane_metadata_config
        return OutboxSettings(
            sink=resolve_metadata_outbox_sink(
                cpm.metadata_outbox_sink,
                getattr(config, "content_backend", "local") or "local",
            ),
            drain_timeout_s=int(cpm.metadata_outbox_drain_timeout_s),
        )

    return _provider


def start_metadata_outbox_sweeper(app: Any, telemetry_manager: Any = None) -> Any:
    """Build and start the leader-gated outbox sweeper; park it on
    ``app.state.metadata_outbox_sweeper`` and register the depth gauge.

    Returns the sweeper, or None when no registry-backed component is
    installed (files are the store; there is no outbox).
    """
    from code_indexer.server.services.metadata_outbox.depth_gauge import (
        register_outbox_depth_gauge,
    )
    from code_indexer.server.services.metadata_outbox.sweeper import (
        MetadataOutboxSweeper,
    )
    from code_indexer.server.startup.leader_gate import resolve_sweep_leader

    metadata = getattr(app.state, "control_plane_metadata", None)
    app.state.metadata_outbox_sweeper = None
    if metadata is None or metadata.backend is None:
        logger.info("Metadata outbox sweeper not started: no registry installed")
        return None
    sweeper = MetadataOutboxSweeper(
        metadata=metadata,
        backend=metadata.backend,
        settings=outbox_settings_from_config_service(
            app.state.config_service.get_config
        ),
        leader_check=lambda: resolve_sweep_leader(app.state),
    )
    sweeper.start()
    app.state.metadata_outbox_sweeper = sweeper
    if telemetry_manager is not None:
        register_outbox_depth_gauge(
            telemetry_manager.get_meter("cidx.metadata"), sweeper.depth
        )
    return sweeper


def stop_metadata_outbox_sweeper(app: Any) -> None:
    sweeper = getattr(app.state, "metadata_outbox_sweeper", None)
    if sweeper is not None:
        sweeper.stop()
