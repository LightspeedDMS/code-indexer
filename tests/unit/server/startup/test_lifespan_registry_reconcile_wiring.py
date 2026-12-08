from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]
_LIFESPAN_PATH = (
    _REPO_ROOT / "src" / "code_indexer" / "server" / "startup" / "lifespan.py"
)


class TestLifespanRegistryReconcileWiringSourceGuard:
    """Source-text guard: lifespan.py must schedule reconcile_registry_from_filesystem."""

    def test_registry_reconcile_scheduled_in_lifespan_source(self):
        source = _LIFESPAN_PATH.read_text()
        assert "reconcile_registry_from_filesystem" in source, (
            "lifespan.py no longer invokes "
            "reconcile_registry_from_filesystem — the registry/disk split-brain "
            "(indexed-but-unregistered golden repos) silently returns on every node. "
            "Re-add the background reconcile task after the golden_repo_manager wiring."
        )
        assert (
            "asyncio.create_task(" in source and "_run_registry_reconcile()" in source
        ), (
            "the registry reconcile must be scheduled as a background "
            "task (asyncio.create_task) so it is actually invoked."
        )
        # A referenced handle (not fire-and-forget) so the periodic task is neither
        # garbage-collected mid-flight nor leaked past shutdown.
        assert "app.state.registry_reconcile_task" in source, (
            "the reconcile task must be kept on app.state so it survives "
            "GC and can be cancelled on shutdown."
        )

    def test_registry_reconcile_is_periodic(self):
        source = _LIFESPAN_PATH.read_text()
        assert "CIDX_REGISTRY_RECONCILE_INTERVAL_SECONDS" in source, (
            "the reconcile interval must be configurable "
            "(CIDX_REGISTRY_RECONCILE_INTERVAL_SECONDS)."
        )
        marker = "async def _run_registry_reconcile"
        start = source.find(marker)
        assert start != -1, "_run_registry_reconcile helper is missing"
        body = source[start : source.find("app.state.registry_reconcile_task", start)]
        assert "while True:" in body and "asyncio.sleep" in body, (
            "the reconcile helper must loop (while True + asyncio.sleep) "
            "to run periodically, not just once at startup."
        )

    def test_registry_reconcile_runs_off_the_event_loop(self):
        """The reconcile scans the golden set on NFS; it must run OFF the event loop
        (anyio.to_thread) so it never blocks the async lifespan / pod readiness."""
        source = _LIFESPAN_PATH.read_text()
        marker = "async def _run_registry_reconcile"
        start = source.find(marker)
        assert start != -1, "_run_registry_reconcile helper is missing"
        # inspect only the helper body (up to where the task is scheduled)
        body = source[start : source.find("app.state.registry_reconcile_task", start)]
        assert "to_thread.run_sync" in body, (
            "reconcile_registry_from_filesystem must be dispatched via "
            "anyio.to_thread.run_sync so the NFS scan does not block the event loop."
        )
