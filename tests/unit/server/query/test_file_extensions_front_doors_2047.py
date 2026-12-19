"""#2047 (S21): one ``file_extensions`` rule for semantic, FTS and hybrid
search, through both server front doors (REST ``/api/query`` and MCP
``search_code``).

Rule: values are case-insensitive, the leading dot is optional, several
values are OR-ed, an extensionless file matches no extension, and the result
is intersected with ``language`` when both are given. Each mode's top-k AFTER
filtering must equal the brute-force answer over every chunk (see
extension_filter_env_2047): the filter may never leave the answer short while
matching chunks exist, nor let a non-matching chunk through.

Real route / handler, real SemanticQueryManager, SemanticSearchService,
FilesystemVectorStore and Tantivy index over a real git repo. Replaced: the
embedding provider (external service), authentication, and the
activated-repo listing (which repos the caller has).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from code_indexer.server.auth.user_manager import User, UserRole
from tests.unit.server._isolated_app import isolated_app
from tests.unit.server.job_polling import poll_job
from tests.unit.server.query.extension_filter_env_2047 import (
    LIMIT,
    QUERY,
    REPO_ALIAS,
    build_corpus_repo,
    expected_fts,
    expected_hybrid,
    expected_semantic,
    passes,
    paths,
    ranked_store_search,
    reversing_reranker,
)

ADMIN = User(
    username="admin",
    password_hash="$2b$12$hash",
    role=UserRole.ADMIN,
    created_at=datetime.now(timezone.utc),
)
NEVER_A_SUFFIX = "never be a file extension"

# The module-scoped env starts a real create_app() and indexes a real corpus
# once (~7 s alone); whichever test runs first pays it, slower under load.
pytestmark = pytest.mark.timeout(60)

# (case id, file_extensions, language)
CASES: List[Tuple[str, List[str], Optional[str]]] = [
    ("bare-lowercase", ["md"], None),
    ("dotted-uppercase", [".PY"], None),
    ("several-values-ored", ["py", ".MD"], None),
    ("txt-excludes-extensionless", ["txt"], None),
    ("intersected-with-language", ["PY", "md"], "python"),
]
CASE_PARAMS = [pytest.param(v, lang, id=cid) for cid, v, lang in CASES]


@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Tuple[Any, Path]]:
    root = tmp_path_factory.mktemp("ext-filter-2047")
    repo = build_corpus_repo(root)
    with pytest.MonkeyPatch.context() as mp:
        # One provider configured -> deterministic primary-only routing.
        mp.delenv("CO_API_KEY", raising=False)
        mp.delenv("VOYAGE_API_KEY", raising=False)
        with isolated_app(root / "app") as app:
            yield app, repo


def _user_repos(repo: Path) -> List[Dict[str, Any]]:
    return [{"user_alias": REPO_ALIAS, "repo_path": str(repo)}]


# --------------------------------------------------------------------- REST


@pytest.fixture
def rest(
    env: Tuple[Any, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Tuple[TestClient, Path]]:
    from code_indexer.server.auth.dependencies import (
        get_current_user,
        get_current_user_hybrid,
    )
    from code_indexer.server.services.access_filtering_service import (
        AccessFilteringService,
    )
    from code_indexer.server.services.group_access_manager import GroupAccessManager

    app, repo = env
    groups = GroupAccessManager(tmp_path / "groups.db")
    admins = groups.get_group_by_name("admins")
    assert admins is not None
    groups.assign_user_to_group(ADMIN.username, admins.id, assigned_by="test")
    service = AccessFilteringService(groups)
    monkeypatch.setattr(app.state, "access_filtering_service", service, raising=False)
    app.dependency_overrides[get_current_user] = lambda: ADMIN
    app.dependency_overrides[get_current_user_hybrid] = lambda: ADMIN
    arm = app.state.semantic_query_manager.activated_repo_manager
    try:
        with (
            ranked_store_search(),
            patch.object(
                arm, "list_activated_repositories", return_value=_user_repos(repo)
            ),
            patch.object(arm, "get_activated_repo_path", return_value=str(repo)),
        ):
            yield TestClient(app), repo
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_current_user_hybrid, None)


def _rest_post(
    client: TestClient, mode: str, values: List[str], language: Optional[str]
) -> Any:
    body: Dict[str, Any] = {
        "query_text": QUERY,
        "repository_alias": REPO_ALIAS,
        "limit": LIMIT,
        "search_mode": mode,
        "file_extensions": values,
    }
    if language is not None:
        body["language"] = language
    return client.post("/api/query", json=body)


def _rest_query(
    client: TestClient, mode: str, values: List[str], language: Optional[str]
) -> Dict[str, Any]:
    response = _rest_post(client, mode, values, language)
    assert response.status_code == 200, response.text
    data: Dict[str, Any] = response.json()
    return data


@pytest.mark.parametrize("values, language", CASE_PARAMS)
def test_rest_semantic_filtered_top_k(rest, values, language) -> None:
    client, _ = rest
    data = _rest_query(client, "semantic", values, language)
    assert paths(data["results"]) == expected_semantic(values, language)


@pytest.mark.parametrize("values, language", CASE_PARAMS)
def test_rest_fts_filtered_top_k(rest, values, language) -> None:
    client, repo = rest
    data = _rest_query(client, "fts", values, language)
    assert paths(data["fts_results"], "path") == expected_fts(repo, values, language)


@pytest.mark.parametrize("values, language", CASE_PARAMS)
def test_rest_hybrid_filtered_top_k(rest, values, language) -> None:
    client, repo = rest
    data = _rest_query(client, "hybrid", values, language)
    assert data["search_mode"] == "hybrid"
    assert paths(data["fts_results"], "path") == expected_fts(repo, values, language)
    assert paths(data["semantic_results"]) == expected_semantic(values, language)


def test_rest_accepts_symbol_extension(rest) -> None:
    client, _ = rest
    assert _rest_query(client, "semantic", ["c++"], None)["results"] == []


def test_rest_rejects_value_that_is_never_a_suffix(rest) -> None:
    client, _ = rest
    response = _rest_post(client, "semantic", ["py", "tar.gz"], None)
    assert response.status_code == 422, response.text
    assert NEVER_A_SUFFIX in response.text


def _rest_async_result(client: TestClient, body: Dict[str, Any]) -> Dict[str, Any]:
    submitted = client.post("/api/query", json={**body, "async_query": True})
    assert submitted.status_code == 202, submitted.text
    job = poll_job(client, submitted.json()["job_id"])
    assert job["status"] == "completed", job
    result: Dict[str, Any] = job["result"]
    return result


def _shape(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    # ^ why compare without cache_handle, not with it; each delivery mints its own handle
    return [{k: v for k, v in row.items() if k != "cache_handle"} for row in rows]


def _assert_delivered_like_sync(job: Dict[str, Any], sync: Dict[str, Any]) -> None:
    assert _shape(job["results"]) == _shape(sync["results"])
    assert job["total_results"] == sync["total_results"]


ASYNC_FILTER_CASES = [
    ("language", {"language": "python"}),
    ("exclude-language", {"exclude_language": "javascript"}),
    ("path-filter", {"path_filter": "docs/*"}),
    ("exclude-path", {"exclude_path": "src/*"}),
]


@pytest.mark.parametrize(
    "filters", [pytest.param(f, id=cid) for cid, f in ASYNC_FILTER_CASES]
)
def test_rest_async_job_filters_like_sync(rest, filters) -> None:
    client, _ = rest
    base = {"query_text": QUERY, "repository_alias": REPO_ALIAS, "limit": LIMIT}
    unfiltered = client.post("/api/query", json=base).json()
    response = client.post("/api/query", json={**base, **filters})
    assert response.status_code == 200, response.text
    filtered = response.json()

    assert paths(filtered["results"]) != paths(unfiltered["results"])
    _assert_delivered_like_sync(_rest_async_result(client, base), unfiltered)
    _assert_delivered_like_sync(
        _rest_async_result(client, {**base, **filters}), filtered
    )


@pytest.mark.parametrize(
    "filters", [pytest.param(f, id=cid) for cid, f in ASYNC_FILTER_CASES]
)
def test_rest_hybrid_semantic_leg_filters_like_semantic(rest, filters) -> None:
    client, _ = rest
    body = {"query_text": QUERY, "repository_alias": REPO_ALIAS, "limit": LIMIT}
    semantic = client.post("/api/query", json={**body, **filters})
    hybrid = client.post(
        "/api/query", json={**body, **filters, "search_mode": "hybrid"}
    )
    assert semantic.status_code == 200, semantic.text
    assert hybrid.status_code == 200, hybrid.text

    expected = paths(semantic.json()["results"])
    assert len(expected) == LIMIT
    assert paths(hybrid.json()["semantic_results"]) == expected


def test_rest_async_rerank_matches_sync(
    rest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.server.services.search_event_recording_harness import recorder

    client, _ = rest
    reversing_reranker(monkeypatch)
    limit = 2
    base = {"query_text": QUERY, "repository_alias": REPO_ALIAS, "limit": limit}
    pool = paths(
        client.post("/api/query", json={**base, "limit": 5 * limit}).json()["results"]
    )
    expected = list(reversed(pool))[:limit]
    assert len(pool) > limit and expected[0] not in pool[:limit]

    reranked = {**base, "rerank_query": "example rerank"}
    with recorder("sqlite", tmp_path) as rec:
        monkeypatch.setattr(
            client.app.state, "search_event_log_writer", rec.writer, raising=False
        )
        sync = client.post("/api/query", json=reranked).json()
        job = _rest_async_result(client, reranked)
        counts = [row["result_count"] for row in rec.rows()]

    assert paths(sync["results"]) == expected
    _assert_delivered_like_sync(job, sync)
    assert counts == [limit, limit]


@pytest.mark.parametrize(
    "refused",
    [
        {"time_range_all": True},
        {"author": "example-author"},
        {"exclude_patterns": ["^example"]},
        {"aggregation_mode": "per_repo"},
        {"case_sensitive": True},
        {"temporal_embedder": "example-embedder"},
        {
            "time_range_all": True,
            "temporal_embedder": "example-embedder",
            "fuzzy": True,
        },
        {"search_mode": "fts", "fuzzy": True, "snippet_lines": 1},
        {"search_mode": "fts", "regex": True, "snippet_lines": 1},
    ],
    ids=lambda refused: "+".join(refused),
)
def test_rest_async_refuses_field_it_cannot_apply(rest, refused) -> None:
    client, _ = rest
    manager = client.app.state.semantic_query_manager
    body = {"query_text": QUERY, "repository_alias": REPO_ALIAS, **refused}
    with patch.object(
        manager, "submit_query_job", wraps=manager.submit_query_job
    ) as submit:
        response = client.post("/api/query", json={**body, "async_query": True})

    assert response.status_code == 400, response.text
    for field in refused:
        assert field in response.json()["detail"]
    submit.assert_not_called()


# ---------------------------------------------------------------------- MCP


def _mcp_body(
    repo: Path,
    tmp_path: Path,
    mode: str,
    values: List[str],
    language: Optional[str],
    *,
    state: Optional[SimpleNamespace] = None,
    by_provider: Optional[Dict[str, Any]] = None,
    **extra: Any,
) -> Dict[str, Any]:
    from code_indexer.server.mcp.handlers import search_code
    from code_indexer.server.query.semantic_query_manager import (
        SemanticQueryManager,
    )

    repo_listing = MagicMock()
    repo_listing.list_activated_repositories.return_value = _user_repos(repo)
    repo_listing.user_has_activated_repo.return_value = True
    manager = SemanticQueryManager(
        data_dir=str(tmp_path / "server-data"),
        activated_repo_manager=repo_listing,
        background_job_manager=MagicMock(),
    )
    app_stand_in = SimpleNamespace(
        app=SimpleNamespace(state=state if state is not None else SimpleNamespace()),
        semantic_query_manager=manager,
        activated_repo_manager=repo_listing,
        golden_repo_manager=None,
    )
    params: Dict[str, Any] = {
        "query_text": QUERY,
        "repository_alias": REPO_ALIAS,
        "limit": LIMIT,
        "min_score": 0.0,
        "search_mode": mode,
        "file_extensions": values,
    }
    if language is not None:
        params["language"] = language
    params.update(extra)
    with (
        ranked_store_search(by_provider),
        patch("code_indexer.server.mcp.handlers._utils.app_module", app_stand_in),
    ):
        response = search_code(params, ADMIN)
    body: Dict[str, Any] = json.loads(response["content"][0]["text"])
    return body


def _mcp_search(
    repo: Path,
    tmp_path: Path,
    mode: str,
    values: List[str],
    language: Optional[str],
    **extra: Any,
) -> List[str]:
    body = _mcp_body(repo, tmp_path, mode, values, language, **extra)
    assert body["success"] is True, body
    return paths(body["results"]["results"])


@pytest.mark.parametrize("values, language", CASE_PARAMS)
def test_mcp_semantic_filtered_top_k(env, tmp_path, values, language) -> None:
    _, repo = env
    got = _mcp_search(repo, tmp_path, "semantic", values, language)
    assert got == expected_semantic(values, language)


@pytest.mark.parametrize(
    "strategy",
    [
        pytest.param(
            {"query_strategy": "specific", "preferred_provider": "voyage-ai"},
            id="specific",
        ),
        pytest.param({"query_strategy": "failover"}, id="failover"),
        pytest.param({"query_strategy": "parallel"}, id="parallel"),
    ],
)
@pytest.mark.parametrize("values", [["md"], [".PY"]], ids=["md", "dot-PY"])
def test_mcp_semantic_strategies_filtered_top_k(
    env, tmp_path, strategy, values
) -> None:
    _, repo = env
    got = _mcp_search(repo, tmp_path, "semantic", values, None, **strategy)
    assert got == expected_semantic(values, None)


@pytest.mark.parametrize("values, language", CASE_PARAMS)
def test_mcp_fts_filtered_top_k(env, tmp_path, values, language) -> None:
    _, repo = env
    got = _mcp_search(repo, tmp_path, "fts", values, language)
    assert got == expected_fts(repo, values, language)


@pytest.mark.parametrize("values, language", CASE_PARAMS)
def test_mcp_hybrid_filtered_top_k(env, tmp_path, values, language) -> None:
    _, repo = env
    got = _mcp_search(repo, tmp_path, "hybrid", values, language)
    fts = expected_fts(repo, values, language)
    semantic = expected_semantic(values, language)
    expected, unambiguous = expected_hybrid(fts, semantic)

    assert all(passes(p, values, language) for p in got), got
    assert len(got) == len(expected) == LIMIT
    if unambiguous:
        assert set(got) == expected
    else:
        assert set(got) <= set(fts) | set(semantic)


def _query_embedding_spy() -> Any:
    """Pass-through class-level spy counting embeddings of the query text."""
    from tests.unit.server.query.extension_filter_env_2047 import (
        RankedEmbeddingProvider,
    )

    return patch.object(
        RankedEmbeddingProvider,
        "_vector_for",
        autospec=True,
        side_effect=RankedEmbeddingProvider._vector_for,
    )


def _query_embeddings(spy: Any) -> int:
    return sum(1 for call in spy.call_args_list if call.args[1] == QUERY)


@pytest.mark.parametrize(
    "strategy",
    [
        pytest.param({}, id="primary"),
        pytest.param(
            {"query_strategy": "specific", "preferred_provider": "voyage-ai"},
            id="specific",
        ),
    ],
)
def test_mcp_semantic_embeds_query_once_across_rounds(env, tmp_path, strategy) -> None:
    _, repo = env
    with _query_embedding_spy() as spy:
        got = _mcp_search(repo, tmp_path, "semantic", ["md"], None, **strategy)
    assert got == expected_semantic(["md"], None)
    assert _query_embeddings(spy) == 1


def _example_config(model: str) -> SimpleNamespace:
    return SimpleNamespace(
        model=model,
        api_key="example-key",
        api_endpoint="https://example.com/v1",
        connect_timeout=5,
        timeout=30,
        max_retries=1,
        retry_delay=1,
        exponential_backoff=False,
    )


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
@pytest.mark.parametrize("dual", [False, True], ids=["primary", "parallel"])
def test_mcp_activated_embeds_once_per_provider_config_1148(
    env, tmp_path, monkeypatch, bind_server_app_attr, dual, warm
) -> None:
    from code_indexer.server.services import governed_call
    from tests.unit.server.query.extension_filter_env_2047 import (
        RankedEmbeddingProvider,
    )
    from tests.unit.server.services.test_coalescer_cache_1147 import (
        _make_real_cache,
    )
    from tests.unit.server.services.test_hit_miss_once_per_key_1148 import (
        _CacheCallProbe,
    )

    _, repo = env
    names = ["voyage-ai", "cohere"] if dual else ["voyage-ai"]
    by_provider: Dict[str, Any] = {}
    for name in names:
        provider = RankedEmbeddingProvider()
        setattr(provider, "config", _example_config(f"example-model-{name}"))
        by_provider[name] = provider
    if dual:
        monkeypatch.setenv("VOYAGE_API_KEY", "example-voyage-key")
        monkeypatch.setenv("CO_API_KEY", "example-cohere-key")
    cache, _ = _make_real_cache(mode="on")
    monkeypatch.setattr(governed_call, "get_query_embedding_cache", lambda: cache)
    # ^ invariant the memory leg (ranked_visible_memories) is the request's second consumer of the voyage config
    from code_indexer.global_repos.alias_manager import AliasManager
    from code_indexer.server.services import memory_index_lookup
    from code_indexer.server.services.memory_index_lookup import (
        CIDX_META_REPO,
        CIDX_META_REPO_GLOBAL,
    )
    from tests.unit.server._memory_catalog import publish_memory_catalog
    from tests.unit.server._memory_feature import (
        memory_context_installed,
        memory_search_section_installed,
    )
    from tests.unit.server.query.content_unavailable_env_1991 import COLLECTION

    golden = tmp_path / "golden"
    memory_path = "memories/" + "a" * 32 + ".md"

    def write_files(root: Path) -> None:
        (root / "memories").mkdir(parents=True, exist_ok=True)
        (root / memory_path).write_text(
            "---\nid: " + "a" * 32 + "\nscope: global\n---\nbody", encoding="utf-8"
        )

    point = {
        "id": "p1",
        "vector": RankedEmbeddingProvider()._vector_for("rank01"),
        "payload": {"path": memory_path},
    }
    snapshot = publish_memory_catalog(golden, "v_1", write_files, [point], COLLECTION)
    write_files(golden / CIDX_META_REPO)
    (golden / "aliases").mkdir()
    AliasManager(str(golden / "aliases")).create_alias(
        CIDX_META_REPO_GLOBAL, str(snapshot)
    )
    monkeypatch.setattr(
        memory_index_lookup,
        "_catalog_provider",
        lambda snapshot: by_provider["voyage-ai"],
    )
    admin_access = MagicMock()
    admin_access.is_admin_user.return_value = True
    admin_access.get_accessible_repos.return_value = set()
    admin_access.filter_query_results.side_effect = lambda results, username: results
    state = SimpleNamespace(
        golden_repos_dir=str(golden),
        access_filtering_service=admin_access,
        query_tracker=None,
        payload_cache=None,
    )
    bind_server_app_attr("app", SimpleNamespace(state=state))

    def search() -> List[str]:
        with (
            memory_search_section_installed(),
            memory_context_installed(
                SimpleNamespace(state=state),
                settings={"memory_retrieval_enabled": True},
            ),
        ):
            body = _mcp_body(
                repo,
                tmp_path,
                "semantic",
                ["md"],
                None,
                state=state,
                by_provider=by_provider,
            )
        assert body["success"] is True, body
        memories = body["results"]["query_metadata"]["relevant_memories"]
        assert [m["memory_id"] for m in memories] == ["a" * 32]
        assert memories[0]["body"] == "body"
        return paths(body["results"]["results"])

    expected = expected_semantic(["md"], None)
    if warm:
        search()
    sends: List[str] = []
    real_vector = RankedEmbeddingProvider._vector_for

    def sending(self: Any, text: str) -> List[float]:
        sends.append(self.config.model)
        return real_vector(self, text)

    monkeypatch.setattr(RankedEmbeddingProvider, "_vector_for", sending)
    probe = _CacheCallProbe(cache, "on")

    assert search() == expected
    # ^ invariant #1148 one activated request = one send per distinct provider config (cold) or one hit each (warm)
    configs = sorted(f"example-model-{name}" for name in names)
    assert sorted(sends) == ([] if warm else configs)
    n = len(names)
    expected_events = {"hits": n, "misses": 0} if warm else {"hits": 0, "misses": n}
    assert probe.snapshot()["on"] == expected_events


def test_rest_semantic_embeds_query_once_across_rounds(rest) -> None:
    client, _ = rest
    with _query_embedding_spy() as spy:
        data = _rest_query(client, "semantic", ["md"], None)
    assert paths(data["results"]) == expected_semantic(["md"], None)
    assert _query_embeddings(spy) == 1


def test_semantic_extension_search_is_one_store_query(env, tmp_path) -> None:
    """The store filters over a widened candidate window, so one query finds
    the .md files ranked below every non-matching file -- no over-fetch
    rounds."""
    from code_indexer.server.services.search_service import SemanticSearchService

    _, repo = env
    with patch.object(
        SemanticSearchService,
        "search_repository_path",
        autospec=True,
        side_effect=SemanticSearchService.search_repository_path,
    ) as searches:
        got = _mcp_search(repo, tmp_path, "semantic", ["md"], None)
    assert searches.call_count == 1
    assert got == expected_semantic(["md"], None)


def test_multimodal_repo_fans_out_once(env, tmp_path) -> None:
    from code_indexer.server.services.search_service import SemanticSearchService
    from code_indexer.services.multi_index_query_service import (
        MultiIndexQueryService,
    )
    from code_indexer.storage.filesystem_vector_store import FilesystemVectorStore
    from tests.unit.server.query.content_unavailable_env_1991 import (
        VECTOR_DIM,
        FakeEmbeddingProvider,
    )

    (tmp_path / "mm").mkdir()
    repo = build_corpus_repo(tmp_path / "mm")
    FilesystemVectorStore(
        base_path=repo / ".code-indexer" / "index", project_root=repo
    ).create_collection("voyage-multimodal-3", vector_size=VECTOR_DIM)

    with (
        patch.object(
            SemanticSearchService,
            "search_repository_path",
            autospec=True,
            side_effect=SemanticSearchService.search_repository_path,
        ) as rounds,
        patch.object(
            MultiIndexQueryService,
            "query_with_separate_kwargs",
            autospec=True,
            side_effect=MultiIndexQueryService.query_with_separate_kwargs,
        ) as fan_outs,
        patch.object(
            MultiIndexQueryService,
            "_get_multimodal_provider",
            return_value=FakeEmbeddingProvider(),
        ),
    ):
        got = _mcp_search(repo, tmp_path, "semantic", ["md"], None)

    assert got == expected_semantic(["md"], None)
    # One store query: one code+multimodal fan-out, embedded once.
    assert rounds.call_count == 1
    assert fan_outs.call_count == 1


@pytest.fixture(scope="module")
def second_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A second corpus repository, built once: the tests using it only search."""
    return build_corpus_repo(tmp_path_factory.mktemp("ext-filter-2047-second"))


def _two_repo_manager(first_repo: Path, second_repo: Path, tmp_path: Path) -> Any:
    from code_indexer.server.query.semantic_query_manager import (
        SemanticQueryManager,
    )

    listing = MagicMock()
    listing.list_activated_repositories.return_value = [
        {"user_alias": "repo-a", "repo_path": str(first_repo)},
        {"user_alias": "repo-b", "repo_path": str(second_repo)},
    ]
    return SemanticQueryManager(
        data_dir=str(tmp_path / "server-data"),
        activated_repo_manager=listing,
        background_job_manager=MagicMock(),
    )


def test_one_request_deadline_shared_across_repositories(
    env, second_repo, tmp_path
) -> None:
    import time

    from code_indexer.services.tantivy_index_manager import TantivyIndexManager

    manager = _two_repo_manager(env[1], second_repo, tmp_path)
    deadline = time.monotonic() + 3600
    with patch.object(
        TantivyIndexManager,
        "search",
        autospec=True,
        side_effect=TantivyIndexManager.search,
    ) as fts_searches:
        response = manager.query_user_repositories(
            username="admin",
            query_text=QUERY,
            limit=LIMIT,
            file_extensions=["c++"],  # cannot be pushed down: every hit inspected
            search_mode="fts",
            extension_deadline=deadline,
        )

    assert response["results"] == []
    deadlines = [c.kwargs["deadline"] for c in fts_searches.call_args_list]
    assert deadlines == [deadline, deadline]


def test_expired_deadline_starts_no_further_repository_search(
    env, second_repo, tmp_path, caplog
) -> None:
    """No repository search starts once the request's budget has passed:
    the index is never queried, although .md files would match."""
    import logging
    import time

    from code_indexer.services.tantivy_index_manager import TantivyIndexManager

    manager = _two_repo_manager(env[1], second_repo, tmp_path)
    with (
        patch.object(
            TantivyIndexManager,
            "search",
            autospec=True,
            side_effect=TantivyIndexManager.search,
        ) as fts_searches,
        caplog.at_level(logging.INFO, logger=SQM_LOGGER),
    ):
        response = manager.query_user_repositories(
            username="admin",
            query_text=QUERY,
            limit=LIMIT,
            file_extensions=["md"],
            search_mode="fts",
            extension_deadline=time.monotonic() - 1,
        )

    assert fts_searches.call_count == 0
    assert response["results"] == []
    assert any("not searched" in r.getMessage() for r in caplog.records), caplog.records


SQM_LOGGER = "code_indexer.server.query.semantic_query_manager"


TANTIVY_LOGGER = "code_indexer.services.tantivy_index_manager"


def test_rest_hybrid_halves_share_one_deadline(rest) -> None:
    from code_indexer.server.query.semantic_query_manager import (
        SemanticQueryManager,
    )
    from code_indexer.services.tantivy_index_manager import TantivyIndexManager

    client, _ = rest
    with (
        patch.object(
            TantivyIndexManager,
            "search",
            autospec=True,
            side_effect=TantivyIndexManager.search,
        ) as fts_searches,
        patch.object(
            SemanticQueryManager,
            "_search_single_repository",
            autospec=True,
            side_effect=SemanticQueryManager._search_single_repository,
        ) as repo_searches,
    ):
        _rest_query(client, "hybrid", ["md"], None)

    fts_deadline = fts_searches.call_args.kwargs["deadline"]
    assert fts_deadline is not None
    assert repo_searches.call_args.kwargs["extension_deadline"] == fts_deadline


@pytest.mark.parametrize(
    "strategy",
    [
        pytest.param({}, id="primary"),
        pytest.param({"query_strategy": "parallel"}, id="parallel"),
    ],
)
@pytest.mark.parametrize(
    "values, message",
    [
        pytest.param(["py", "tar.gz"], NEVER_A_SUFFIX, id="never-a-suffix"),
        pytest.param("py", "must be a list", id="bare-string"),
    ],
)
def test_mcp_rejects_invalid_file_extensions_before_searching(
    env, tmp_path, strategy, values, message
) -> None:
    """Validated once, before any repository is searched: an invalid value
    is a clear error, never an empty success (the parallel strategy used to
    swallow it per provider)."""
    from code_indexer.server.services.search_service import SemanticSearchService

    _, repo = env
    with (
        patch.object(SemanticSearchService, "search_repository_path") as primary,
        patch.object(
            SemanticSearchService, "search_repository_path_with_provider"
        ) as per_provider,
    ):
        body = _mcp_body(repo, tmp_path, "semantic", values, None, **strategy)
    assert body["success"] is False, body
    assert message in json.dumps(body)
    assert primary.call_count == 0 and per_provider.call_count == 0


@pytest.mark.parametrize("mode", ["semantic", "fts"])
def test_mcp_rejects_value_that_is_never_a_suffix(env, tmp_path, mode) -> None:
    _, repo = env
    body = _mcp_body(repo, tmp_path, mode, ["py", "tar.gz"], None)
    assert body["success"] is False, body
    assert NEVER_A_SUFFIX in json.dumps(body)
