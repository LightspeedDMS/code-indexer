from __future__ import annotations

from typing import Any, Optional

from cidx_sdk.entry_points import INDEX_ARTIFACTS_ENTRY_POINT_GROUP
from cidx_sdk.seams.errors import IndexArtifactsPluginError as IndexArtifactsPluginError

from code_indexer.server.services.backend_plugin_loader import BackendPluginResolver

ENV_VAR = "CIDX_INDEX_ARTIFACTS"
ENTRY_POINT_GROUP = INDEX_ARTIFACTS_ENTRY_POINT_GROUP


_resolver = BackendPluginResolver(
    env_var=ENV_VAR,
    entry_point_group=ENTRY_POINT_GROUP,
    error_type=IndexArtifactsPluginError,
    seam_name="index artifacts",
)


def resolve_index_artifacts() -> Optional[Any]:
    """Instantiate the configured index-artifact client, or None if none is."""
    return _resolver.resolve()


def reset_cache() -> None:
    """Clear the resolved plugin. For tests."""
    _resolver.reset_cache()
