"""REST /api/query serves a restricted caller only their projected view of
the catalog: sync semantic, FTS, no-alias fan-out, async job reads (re-checked
on read) and payload-cache handles bound to the caller's view.

Real app routes, real indexes and a real small-preview payload cache
(catalog_search_env); only authentication (the caller) and the embedding
provider are replaced.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest
from fastapi.testclient import TestClient

from code_indexer.server.cache.handle_binding import HANDLE_BINDING_MARKER
from code_indexer.server.cache.payload_cache import PayloadCache, PayloadCacheConfig
from tests.shared.cidx_meta_visibility_fixture import ALPHA, CANARY, GAMMA
from tests.unit.server.query.catalog_search_env import (
    CATALOG_ALIAS,
    RESTRICTED,
    CatalogEnv,
    catalog_app,
    dump,
)
from tests.unit.server.query.extension_filter_env_2047 import (
    ranked_store_search,
    reversing_reranker,
)
from tests.unit.server.app_state_patch import patch_app_state
from tests.unit.server.job_polling import poll_job

pytestmark = pytest.mark.timeout(90)


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[CatalogEnv]:
    tmp = tmp_path_factory.mktemp("rest-query-doors")
    with catalog_app(tmp) as catalog:
        cache = PayloadCache(
            db_path=tmp / "payload.db",
            config=PayloadCacheConfig(preview_size_chars=12),
        )
        cache.initialize()
        previous = getattr(catalog.app.state, "payload_cache", None)
        catalog.app.state.payload_cache = cache
        try:
            yield catalog
        finally:
            catalog.app.state.payload_cache = previous
            cache.close()


@pytest.fixture
def client(env: CatalogEnv) -> Iterator[TestClient]:
    from code_indexer.server.auth import dependencies

    overrides = env.app.dependency_overrides
    for dep in (dependencies.get_current_user, dependencies.get_current_user_hybrid):
        overrides[dep] = lambda: RESTRICTED
    try:
        with ranked_store_search():
            yield TestClient(env.app)
    finally:
        for dep in (
            dependencies.get_current_user,
            dependencies.get_current_user_hybrid,
        ):
            overrides.pop(dep, None)


def _post(client: TestClient, **body: Any) -> Dict[str, Any]:
    response = client.post("/api/query", json=body)
    assert response.status_code in (200, 202), response.text
    return dict(response.json())


def _handles(value: Any) -> List[str]:
    found: List[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key.endswith("cache_handle") and isinstance(item, str):
                found.append(item)
            else:
                found.extend(_handles(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_handles(item))
    return found


def test_sync_semantic_catalog_query_is_projected(client: TestClient) -> None:
    body = _post(
        client, query_text="payments", repository_alias=CATALOG_ALIAS, limit=40
    )
    dumped = dump(body["results"])
    assert CANARY not in dumped and GAMMA not in dumped
    assert ALPHA in dumped


def test_no_alias_query_is_projected(client: TestClient) -> None:
    body = _post(client, query_text="payments", limit=40)
    dumped = dump(body["results"])
    assert CANARY not in dumped and GAMMA not in dumped
    assert body["results"]


def test_fts_for_the_canary_returns_nothing(client: TestClient) -> None:
    body = _post(
        client,
        query_text=CANARY,
        repository_alias=CATALOG_ALIAS,
        search_mode="fts",
        limit=10,
    )
    assert body["fts_results"] == []


def test_rest_catalog_handles_are_bound_and_projected(
    client: TestClient, env: CatalogEnv
) -> None:
    body = _post(
        client, query_text="payments", repository_alias=CATALOG_ALIAS, limit=40
    )
    handles = _handles(body)
    assert handles, "the small preview size must mint handles"
    for handle in handles:
        assert HANDLE_BINDING_MARKER in handle
        assert CANARY not in env.app.state.payload_cache.retrieve_full(handle).lower()


@pytest.mark.parametrize(
    "search_type", ["semantic", "fts", pytest.param("regex", marks=pytest.mark.slow)]
)
def test_multi_query_catalog_rows_are_projected(
    client: TestClient,
    search_type: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if search_type == "regex":
        path_python = tmp_path / "python3"
        path_python.write_text(
            f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -I -S -c 'import cidx_sdk'\n"
        )
        path_python.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    query = "payments" if search_type == "semantic" else CANARY
    response = client.post(
        "/api/query/multi",
        json={
            "repositories": [CATALOG_ALIAS, f"{ALPHA}-global"],
            "query": query,
            "search_type": search_type,
            "limit": 40,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert CATALOG_ALIAS not in (body.get("errors") or {}), body["errors"]
    results = body["results"]
    assert CATALOG_ALIAS in results, "the catalog search must complete"
    catalog_rows = results[CATALOG_ALIAS]
    if search_type == "semantic":
        assert catalog_rows
        dumped = dump(results)
        assert CANARY not in dumped and GAMMA not in dumped
    else:
        assert catalog_rows == []


def _row_text(row: Dict[str, Any], cache: PayloadCache) -> str:
    if "code_snippet" in row:
        return str(row["code_snippet"])
    assert row.get("cache_handle"), row
    return cache.retrieve_full(row["cache_handle"])


# ^ invariant rerank limit x5 rerank x2 access over-fetch <= 200; InternalSemanticSearchRequest.limit
@pytest.mark.parametrize(
    ("rerank_query", "limit"), [(None, 40), ("example rerank", 20)]
)
def test_async_job_delivers_catalog_content_like_sync(
    client: TestClient,
    env: CatalogEnv,
    monkeypatch: pytest.MonkeyPatch,
    rerank_query: Optional[str],
    limit: int,
) -> None:
    body: Dict[str, Any] = dict(
        query_text="talks", repository_alias=CATALOG_ALIAS, limit=limit
    )
    if rerank_query:
        reversing_reranker(monkeypatch)
        body["rerank_query"] = rerank_query
    cache = env.app.state.payload_cache
    sync_rows = _post(client, **body)["results"]
    sync = {r["file_path"]: _row_text(r, cache) for r in sync_rows}
    assert sync
    if rerank_query:
        assert all(isinstance(r.get("rerank_score"), float) for r in sync_rows)
    job_id = _post(client, **body, async_query=True)["job_id"]
    job = poll_job(client, job_id)
    assert job["status"] == "completed", job
    polled = client.get(f"/api/query/result/{job_id}").json()
    for rows in (job["result"]["results"], polled["results"]):
        assert {r["file_path"]: _row_text(r, cache) for r in rows} == sync
        # ^ why compare without cache_handle, not with it; every read mints its own handles
        assert [dict(r, cache_handle=None) for r in rows] == [
            dict(r, cache_handle=None) for r in sync_rows
        ]
    stored = env.app.state.semantic_query_manager.background_job_manager.get_job_status(
        job_id, RESTRICTED.username
    )["result"]["results"]
    # ^ invariant stored job rows hold no cache_handle; #2429
    assert not _handles(stored)


def test_async_job_results_are_rechecked_on_read(
    client: TestClient, env: CatalogEnv
) -> None:
    job_id = _post(
        client,
        query_text="talks",
        repository_alias=CATALOG_ALIAS,
        limit=40,
        async_query=True,
    )["job_id"]
    status = poll_job(client, job_id)
    assert status["status"] == "completed", status
    assert CANARY not in dump(status["result"])
    assert f"{ALPHA}.md" in dump(status["result"])
    polled = dict(client.get(f"/api/query/result/{job_id}").json())
    assert CANARY not in dump(polled)

    gam = env.fx.group_manager
    team = gam.get_group_by_name("fixture-team")
    assert team is not None
    gam.revoke_repo_access(ALPHA, team.id)
    try:
        after = dict(client.get(f"/api/jobs/{job_id}").json())
        assert f"{ALPHA}.md" not in dump(after["result"])
        polled_after = dict(client.get(f"/api/query/result/{job_id}").json())
        assert f"{ALPHA}.md" not in dump(polled_after)
    finally:
        gam.grant_repo_access(ALPHA, team.id, granted_by="test")


@pytest.mark.parametrize("mode", ["fts", "semantic", "hybrid"])
def test_query_is_refused_without_the_access_service(
    env: CatalogEnv,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    patch_app_state(monkeypatch, env.app.state, "access_filtering_service", None)
    response = client.post(
        "/api/query",
        json={
            "query_text": CANARY,
            "repository_alias": CATALOG_ALIAS,
            "search_mode": mode,
            "limit": 10,
        },
    )
    assert response.status_code == 500, response.text
    assert "access_control_unavailable" in response.text
    assert CANARY not in response.text.replace(f'"{CANARY}"', "").lower()
