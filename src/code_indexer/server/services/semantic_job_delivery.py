from __future__ import annotations

from typing import Any, Dict, Optional

from ..cache.handle_binding import reset_handle_binding
from .cidx_meta_access.cached_handles import bind_catalog_handles
from .cidx_meta_access.catalog_search import reproject_job_result
from .cidx_meta_access.request_activations import request_activations

SEMANTIC_QUERY_OPERATION = "semantic_query"


# ^ why truncate per read, not in the job; handles expire (900 s) before the job (720 h); test:test_async_job_delivers_catalog_content_like_sync
def deliverable_job_result(
    job_status: Dict[str, Any],
    username: str,
    access_service: Optional[Any],
    app_state: Optional[Any],
) -> Any:
    result = reproject_job_result(job_status.get("result"), username, access_service)
    if (
        job_status.get("operation_type") != SEMANTIC_QUERY_OPERATION
        or app_state is None
        or not isinstance(result, dict)
        or not isinstance(result.get("results"), list)
    ):
        return result
    from code_indexer.server.app_helpers import _apply_rest_semantic_truncation

    binding = bind_catalog_handles(
        job_status.get("repo_alias") or "*",
        username,
        access_service,
        request_activations(getattr(app_state, "activated_repo_manager", None)),
    )
    try:
        # ^ hazard truncating stored rows in place => the job loses its snippets
        rows = _apply_rest_semantic_truncation(
            [dict(row) for row in result["results"]],
            payload_cache=getattr(app_state, "payload_cache", None),
            owner=username,
        )
    finally:
        reset_handle_binding(binding)
    return {**result, "results": rows}
