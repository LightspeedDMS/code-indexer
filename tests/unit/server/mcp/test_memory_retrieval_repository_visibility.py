"""Memory retrieval attached to search_code honours repository visibility."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from code_indexer.global_repos.alias_manager import AliasManager
from code_indexer.server.auth.user_manager import User, UserRole
from code_indexer.server.services import memory_index_lookup
from code_indexer.server.services.access_filtering_service import AccessFilteringService
from code_indexer.server.services.constants import CIDX_META_REPO_GLOBAL
from code_indexer.server.services.group_access_manager import GroupAccessManager
from code_indexer.server.services.memory_io import atomic_write_memory_file
from code_indexer.server.services.searched_scope import note_searched
from tests.unit.server._memory_catalog import publish_memory_catalog
from tests.unit.server._memory_feature import (
    memory_context_installed,
    memory_search_section_installed,
)
from tests.unit.server.services.test_memory_store_service import _build_service

GLOBAL_ID = "1" * 32
REPO_A_ID = "a" * 32
REPO_B_ID = "b" * 32
REPO_B_GLOBAL_ALIAS_ID = "c" * 32
NO_SCOPE_ID = "d" * 32
REPO_SCOPE_NO_REPO_ID = "e" * 32

BODIES = {
    GLOBAL_ID: "global memory body",
    REPO_A_ID: "repo-a memory body",
    REPO_B_ID: "repo-b memory body",
    REPO_B_GLOBAL_ALIAS_ID: "repo-b global alias memory body",
    NO_SCOPE_ID: "memory without scope body",
    REPO_SCOPE_NO_REPO_ID: "repo scope without repository body",
}
FRONTMATTERS: Dict[str, Dict[str, Any]] = {
    GLOBAL_ID: {"scope": "global"},
    REPO_A_ID: {"scope": "repo", "referenced_repo": "repo-a"},
    REPO_B_ID: {"scope": "file", "referenced_repo": "repo-b"},
    REPO_B_GLOBAL_ALIAS_ID: {"scope": "repo", "referenced_repo": "repo-b-global"},
    NO_SCOPE_ID: {},
    REPO_SCOPE_NO_REPO_ID: {"scope": "repo"},
}
COLLECTION = "example-model"
QUERY_VECTOR = [1.0, 0.0, 0.0, 0.0]

_APP_MODULE_PATCH = "code_indexer.server.mcp.handlers._utils.app_module"


def _write_memories(root: Path) -> None:
    memories = root / "memories"
    memories.mkdir(parents=True, exist_ok=True)
    for memory_id, frontmatter in FRONTMATTERS.items():
        fm: Dict[str, Any] = {
            "id": memory_id,
            "type": "gotcha",
            "summary": "example summary",
            "tags": [],
            "created_by": "example-author",
            "created_at": "2024-01-01T00:00:00+00:00",
            "edited_by": None,
            "edited_at": None,
            **frontmatter,
        }
        atomic_write_memory_file(memories / f"{memory_id}.md", fm, BODIES[memory_id])


@pytest.fixture(scope="module")
def published_snapshot(tmp_path_factory) -> Path:
    # ^ perf read-only snapshot => built once per module; each test gets its own live tree and pointer
    points = [
        {
            "id": f"p{i}",
            "vector": [1.0, 0.05 * i, 0.0, 0.0],
            "payload": {"path": f"memories/{memory_id}.md"},
        }
        for i, memory_id in enumerate(FRONTMATTERS)
    ]
    return publish_memory_catalog(
        tmp_path_factory.mktemp("catalog"), "v_1", _write_memories, points, COLLECTION
    )


@pytest.fixture
def golden_dir(tmp_path: Path, published_snapshot: Path) -> Path:
    golden = tmp_path / "golden-repos"
    _write_memories(golden / "cidx-meta")
    snapshot = published_snapshot
    (golden / "aliases").mkdir()
    AliasManager(str(golden / "aliases")).create_alias(
        CIDX_META_REPO_GLOBAL, str(snapshot)
    )
    return golden


@pytest.fixture(scope="module")
def _catalog_kept() -> Iterator[None]:
    # ^ perf one immutable published corpus => its catalog is built once per module, not per test
    memory_index_lookup.clear_memory_catalogs()
    yield
    memory_index_lookup.clear_memory_catalogs()


@pytest.fixture
def lookups(monkeypatch, _catalog_kept) -> Iterator[MagicMock]:
    from code_indexer.server.services import governed_call

    embed = MagicMock(
        return_value=(QUERY_VECTOR, governed_call.EmbeddingCacheMetadata())
    )
    monkeypatch.setattr(
        memory_index_lookup,
        "_catalog_provider",
        lambda snapshot: SimpleNamespace(get_current_model=lambda: COLLECTION),
    )
    monkeypatch.setattr(governed_call, "coalesced_query_embedding", embed)
    yield embed


def _group_id(manager: GroupAccessManager, name: str) -> int:
    group = manager.get_group_by_name(name)
    assert group is not None, name
    return group.id


@pytest.fixture(scope="module")
def group_manager(tmp_path_factory) -> GroupAccessManager:
    # ^ perf grants are read-only for every test => one SQLite group store per module
    manager = GroupAccessManager(tmp_path_factory.mktemp("groups") / "groups.db")
    powerusers = _group_id(manager, "powerusers")
    users = _group_id(manager, "users")
    manager.grant_repo_access("repo-a", powerusers, "system:test")
    manager.grant_repo_access("repo-b", users, "system:test")
    manager.assign_user_to_group("user-a", powerusers, "admin")
    manager.assign_user_to_group("user-b", users, "admin")
    manager.assign_user_to_group("admin-user", _group_id(manager, "admins"), "admin")
    return manager


@pytest.fixture
def access_service(
    group_manager: GroupAccessManager, golden_dir: Path
) -> AccessFilteringService:
    memories_dir = golden_dir / "cidx-meta" / "memories"
    return AccessFilteringService(group_manager, memories_dir=memories_dir)


def _user(username: str) -> User:
    return User(
        username=username,
        password_hash="unused",
        role=UserRole.NORMAL_USER,
        created_at=datetime.now(timezone.utc),
    )


def _settings(
    cohere_min_score: float = 0.4, max_body_chars: int = 2000
) -> Dict[str, Any]:
    """The memory feature's config section."""
    return {
        "memory_cohere_min_score": cohere_min_score,
        "memory_retrieval_max_body_chars": max_body_chars,
    }


def _app_module(golden: Path, service: Optional[AccessFilteringService]) -> Any:
    state = SimpleNamespace(
        golden_repos_dir=str(golden),
        access_filtering_service=service,
        payload_cache=None,
    )
    return SimpleNamespace(app=SimpleNamespace(state=state))


def _run(
    username: str,
    golden: Path,
    service: Optional[AccessFilteringService],
    reranker_status: str = "disabled",
    cohere_min_score: float = 0.4,
    repositories: Tuple[str, ...] = ("repo-a", "repo-b"),
    limit: int = 5,
    max_body_chars: int = 2000,
) -> List[Dict[str, Any]]:
    from cidx_memory.server.retrieval import relevant_memories
    from cidx_sdk import SearchAugmentRequest

    from code_indexer.server.services.request_embedding_memo import (
        request_embedding_memo,
    )

    app_module = _app_module(golden, service)
    # ^ coupled request scope = search_code's request_embedding_memo; code_search.py
    with (
        patch(_APP_MODULE_PATCH, app_module),
        memory_context_installed(
            app_module.app,
            settings=_settings(
                cohere_min_score=cohere_min_score, max_body_chars=max_body_chars
            ),
        ),
        request_embedding_memo(),
    ):
        result = relevant_memories(
            SearchAugmentRequest(
                username=username,
                query_text="example query",
                search_mode="semantic",
                limit=limit,
                reranker_status=reranker_status,
                repositories=repositories,
            )
        )
    assert result is not None
    return [dict(m) for m in result]


def _ids(memories: List[Dict[str, Any]]) -> List[str]:
    return [m["memory_id"] for m in memories]


ALL_SCOPED = [GLOBAL_ID, REPO_A_ID, REPO_B_ID, REPO_B_GLOBAL_ALIAS_ID]


class TestMemorySectionVisibility:
    # Reranker "success" with a zero post-rerank floor lets memories reach the
    # response on the rerank path, so the visibility check is proven there too.
    @pytest.mark.parametrize(
        "reranker_status,cohere_min",
        [("disabled", 0.4), ("success", 0.0), ("skipped", 0.0)],
    )
    def test_repo_a_user_gets_global_and_repo_a_but_never_repo_b(
        self, golden_dir, access_service, lookups, reranker_status, cohere_min
    ):
        result = _run("user-a", golden_dir, access_service, reranker_status, cohere_min)
        assert sorted(_ids(result)) == sorted([GLOBAL_ID, REPO_A_ID])
        bodies = {m["memory_id"]: m["body"] for m in result}
        assert bodies[GLOBAL_ID] == BODIES[GLOBAL_ID]
        assert BODIES[REPO_B_ID] not in json.dumps(result)

    def test_repo_b_user_gets_repo_b_memories(
        self, golden_dir, access_service, lookups
    ):
        result = _run("user-b", golden_dir, access_service)
        assert sorted(_ids(result)) == sorted(
            [GLOBAL_ID, REPO_B_ID, REPO_B_GLOBAL_ALIAS_ID]
        )

    def test_admin_gets_every_scoped_memory_never_an_unscoped_one(
        self, golden_dir, access_service, lookups
    ):
        result = _run("admin-user", golden_dir, access_service)
        assert sorted(_ids(result)) == sorted(ALL_SCOPED)

    def test_all_hidden_is_identical_to_no_match(
        self, golden_dir, access_service, lookups
    ):
        # ^ invariant global memory gone from the live tree => repo-b memories are user-a's only candidates
        (golden_dir / "cidx-meta" / "memories" / f"{GLOBAL_ID}.md").unlink()
        no_match = _run("user-a", golden_dir, access_service, repositories=())
        all_hidden = _run(
            "user-a", golden_dir, access_service, repositories=("repo-b",)
        )
        assert all_hidden == no_match
        assert _ids(all_hidden) == ["__empty_nudge__"]
        assert all_hidden[0]["is_nudge"] is True and all_hidden[0]["body"]

    def test_hidden_memory_file_is_never_read(
        self, golden_dir, access_service, lookups
    ):
        from cidx_memory.server import retrieval

        full_reads: List[str] = []
        real_read = retrieval.read_memory_file

        def _recording_read(path: Path, **kwargs: Any) -> Any:
            full_reads.append(Path(path).name)
            return real_read(path, **kwargs)

        with patch.object(retrieval, "read_memory_file", _recording_read):
            result = _run("user-a", golden_dir, access_service)

        assert sorted(_ids(result)) == sorted([GLOBAL_ID, REPO_A_ID])
        assert f"{REPO_B_ID}.md" not in full_reads
        assert f"{REPO_B_GLOBAL_ALIAS_ID}.md" not in full_reads

    @pytest.mark.parametrize(
        "content",
        [
            "---\nnot: [closed\n---\nbody",
            # ^ invariant the cap is the whole file's bytes, judged before parsing; the body here is tiny
            "---\nscope: repo\nreferenced_repo: repo-a\nnotes: "
            + "x" * (1024 * 1024)
            + "\n---\nbody",
        ],
    )
    def test_unreadable_or_oversized_memory_is_dropped_with_a_warning(
        self, golden_dir, access_service, lookups, caplog, content, monkeypatch
    ):
        from code_indexer.server.services import memory_io

        parsed: List[int] = []
        real_parse = memory_io.deserialize_memory

        def recording_parse(text: str) -> Tuple[Dict[str, Any], str]:
            parsed.append(len(text))
            return real_parse(text)

        monkeypatch.setattr(memory_io, "deserialize_memory", recording_parse)
        live = golden_dir / "cidx-meta" / "memories" / f"{REPO_A_ID}.md"
        live.write_text(content, encoding="utf-8")
        with caplog.at_level("WARNING", logger="cidx_memory.server.retrieval"):
            result = _run("user-a", golden_dir, access_service)
        assert _ids(result) == [GLOBAL_ID]
        assert [r for r in caplog.records if REPO_A_ID in r.getMessage()]
        assert all(size <= 1024 * 1024 for size in parsed)

    def test_hydration_resolves_grants_once_and_bounds_read_attempts(
        self, golden_dir, access_service, lookups, monkeypatch
    ):
        from cidx_memory.server import retrieval

        from code_indexer.server.services import cidx_meta_access

        resolved: List[str] = []
        from code_indexer.server.services.cidx_meta_access.visibility import (
            MetaVisibility,
        )

        real_resolve = cidx_meta_access.resolve_meta_visibility

        def recording_resolve(viewer: str, svc: Any) -> MetaVisibility:
            resolved.append(viewer)
            return real_resolve(viewer, svc)

        monkeypatch.setattr(
            cidx_meta_access, "resolve_meta_visibility", recording_resolve
        )
        reads: List[str] = []

        def failing_read(path: Path, **kwargs: Any) -> Any:
            reads.append(Path(path).name)
            raise OSError("unreadable")

        admitted = _run("admin-user", golden_dir, access_service)
        assert len(admitted) == len(ALL_SCOPED)
        # ^ invariant grant resolutions per request = 1; rank and re-check => same grants, whatever the hydrated count
        assert resolved == ["admin-user"]

        monkeypatch.setattr(retrieval, "read_memory_file", failing_read)
        _run("admin-user", golden_dir, access_service, limit=1)
        # ^ invariant hydration stops after 2 x min(limit, 100) read attempts
        assert len(reads) == 2

    def test_kill_switch_omits_the_section(self, golden_dir, access_service, lookups):
        from cidx_memory.server.retrieval import relevant_memories
        from cidx_sdk import SearchAugmentRequest

        app_module = _app_module(golden_dir, access_service)
        settings = {"memory_retrieval_enabled": False}
        with memory_context_installed(app_module.app, settings=settings):
            answered = relevant_memories(
                SearchAugmentRequest(
                    username="user-a",
                    query_text="example query",
                    search_mode="semantic",
                    limit=5,
                )
            )
        assert answered is None
        assert lookups.call_count == 0

    def test_without_access_service_no_memory_is_returned(self, golden_dir, lookups):
        result = _run("admin-user", golden_dir, None)
        assert _ids(result) == ["__empty_nudge__"]
        assert lookups.call_count == 0


class TestMemoryEntryText:
    def test_stored_memory_is_returned_with_its_current_summary_text_and_evidence(
        self, golden_dir, access_service, lookups, tmp_path
    ):
        from cidx_memory.server.memory_file_lock_manager import MemoryFileLockManager
        from cidx_memory.server.memory_rate_limiter import (
            MemoryRateLimiter,
            RateLimitConfig,
        )

        store, _, _ = _build_service(
            golden_dir / "cidx-meta" / "memories",
            MemoryFileLockManager(tmp_path / "locks"),
            MemoryRateLimiter(RateLimitConfig(capacity=10, refill_per_second=1.0)),
            id_factory=lambda: GLOBAL_ID,
        )

        def returned(**kwargs: Any) -> Tuple[str, str]:
            result = _run("user-a", golden_dir, access_service, **kwargs)
            (entry,) = [m for m in result if m["memory_id"] == GLOBAL_ID]
            return entry["title"], entry["body"]

        created = store.create_memory(
            {
                "type": "gotcha",
                "scope": "global",
                "summary": "first summary",
                "evidence": [{"file": "src/example.py", "lines": "10-20"}],
            },
            "example-author",
        )
        assert returned() == ("first summary", "Evidence:\n- src/example.py:10-20")

        store.edit_memory(
            GLOBAL_ID,
            {
                "summary": "second summary",
                "evidence": [
                    {"file": "src/other.py", "lines": "1-2"},
                    {"commit": "abc123"},
                ],
                "body": "Details of the memory.",
            },
            created["content_hash"],
            "example-author",
        )
        body = (
            "Details of the memory.\n\nEvidence:\n- src/other.py:1-2\n- commit abc123"
        )
        assert returned() == ("second summary", body)
        assert returned(max_body_chars=10) == (
            "second sum\n\n[...truncated]",
            "Details of\n\n[...truncated]",
        )


class TestMemorySectionSearchScope:
    # ^ invariant admin sees every memory => only the search scope decides; #2386
    @pytest.mark.parametrize(
        "repositories,expected",
        [
            (("repo-b",), [GLOBAL_ID, REPO_B_ID, REPO_B_GLOBAL_ALIAS_ID]),
            (("repo-b-global",), [GLOBAL_ID, REPO_B_ID, REPO_B_GLOBAL_ALIAS_ID]),
            (("unrelated-repo-global",), [GLOBAL_ID]),
            ((), [GLOBAL_ID]),
        ],
    )
    def test_only_memories_of_searched_repositories_are_returned(
        self, golden_dir, access_service, lookups, repositories, expected
    ):
        result = _run(
            "admin-user", golden_dir, access_service, repositories=repositories
        )
        assert sorted(_ids(result)) == sorted(expected)
        assert BODIES[REPO_A_ID] not in json.dumps(result)


_REPO_SEARCH = "code_indexer.server.mcp.handlers.search.repo_search"
_RERANKING = "code_indexer.server.mcp.reranking"
_CODE_ROW = {
    "file_path": "src/example.py",
    "content": "def example(): pass",
    "score": 0.9,
    "repository_alias": "repo-a",
}


def _search_code(
    golden: Path,
    service: AccessFilteringService,
    username: str,
    rerank_query: Optional[str],
    alias: str = "repo-a",
    search_mode: str = "semantic",
    rerank_success: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    # ^ external registry, reranker provider, code search = the replaced boundaries
    app_module = MagicMock()
    app_module.app.state = _app_module(golden, service).app.state
    app_module.golden_repo_manager._repo_category_service.get_repo_category_map.return_value = {}
    row = MagicMock()
    row.to_dict.return_value = dict(_CODE_ROW)

    def answered(result: Any) -> Any:
        # ^ external code search reports the golden repository it answered; services/searched_scope.py
        def search(*args: Any, **kwargs: Any) -> Any:
            note_searched("repo-a")
            return result

        return search

    manager = app_module.semantic_query_manager
    manager.query_user_repositories.side_effect = answered(
        {
            "results": [dict(_CODE_ROW)],
            "total_results": 1,
            "query_metadata": {"query_text": "example query"},
        }
    )
    manager._perform_search.side_effect = answered(([row], "primary_only"))
    app_module.activated_repo_manager.list_activated_repositories.return_value = [
        {"user_alias": alias, "golden_repo_alias": "repo-a"}
    ]
    app_module.app.state.activated_repo_manager = app_module.activated_repo_manager
    params: Dict[str, Any] = {
        "query_text": "example query",
        "search_mode": search_mode,
        "limit": 5,
        "repository_alias": alias,
    }
    if rerank_query is not None:
        params["rerank_query"] = rerank_query
    models = ("example-rerank-model", None) if rerank_success else (None, None)
    with (
        patch(_APP_MODULE_PATCH, app_module),
        memory_search_section_installed(),
        memory_context_installed(app_module.app, settings=_settings()),
        patch(
            f"{_REPO_SEARCH}._resolve_global_repo_target",
            return_value=({"repo_name": "repo-a"}, str(golden), None),
        ),
        patch(f"{_RERANKING}._load_provider_models", return_value=models),
        patch(
            f"{_RERANKING}._run_provider_chain",
            return_value=([(0, 0.9)], "voyage", None, 5),
        ),
    ):
        from code_indexer.server.mcp.handlers import search_code

        response = search_code(params, _user(username))
    payload = json.loads(response["content"][0]["text"])
    assert payload.get("success") is True, payload
    qm = payload["results"]["query_metadata"]
    assert qm["reranker_used"] is rerank_success, qm
    manager = app_module.semantic_query_manager
    called = (
        manager._perform_search.call_args or manager.query_user_repositories.call_args
    )
    return qm.get("relevant_memories", []), dict(called.kwargs)


class TestSearchCodeHandlerVisibility:
    @pytest.mark.parametrize("rerank_query", [None, "example rerank"])
    def test_search_code_hides_repo_b_memory_from_repo_a_user(
        self, golden_dir, access_service, lookups, rerank_query
    ):
        memories, _ = _search_code(golden_dir, access_service, "user-a", rerank_query)
        assert sorted(_ids(memories)) == sorted([GLOBAL_ID, REPO_A_ID])
        assert BODIES[REPO_B_ID] not in json.dumps(memories)

    # ^ invariant each target path => one lookup; target paths = activated alias equal to its golden name, renamed activated alias, `-global`; #2386
    @pytest.mark.parametrize(
        "alias,search_mode",
        [
            ("repo-a", "semantic"),
            ("my-copy", "semantic"),
            ("repo-a-global", "semantic"),
            ("repo-a-global", "hybrid"),
        ],
    )
    def test_search_code_returns_scoped_memories_on_every_single_repo_path(
        self, golden_dir, access_service, lookups, alias, search_mode
    ):
        memories, search_kwargs = _search_code(
            golden_dir,
            access_service,
            "admin-user",
            "example rerank",
            alias=alias,
            search_mode=search_mode,
            rerank_success=True,
        )
        assert sorted(_ids(memories)) == sorted([GLOBAL_ID, REPO_A_ID])
        assert lookups.call_count == 1
        # ^ invariant omni pre-embed = none; code search => embeds with its own provider; #2386
        assert search_kwargs.get("precomputed_query_vector") is None

    def test_fts_search_makes_no_lookup(self, golden_dir, access_service, lookups):
        memories, _ = _search_code(
            golden_dir, access_service, "admin-user", None, search_mode="fts"
        )
        assert memories == []
        assert lookups.call_count == 0


def _omni_search(
    golden: Path, service: AccessFilteringService, search_mode: str, aliases: List[str]
) -> Dict[str, Any]:
    from code_indexer.server.multi.models import (
        MultiSearchMetadata,
        MultiSearchResponse,
    )

    def fake_search(request: Any) -> MultiSearchResponse:
        # ^ invariant repo-b-global fails => its memories never qualify, even for an admin
        searched = [r for r in request.repositories if r != "repo-b-global"]
        note_searched(*searched)
        return MultiSearchResponse(
            results={r: [dict(_CODE_ROW, repository=r)] for r in searched},
            metadata=MultiSearchMetadata(
                total_results=len(searched),
                total_repos_searched=len(searched),
                execution_time_ms=1,
            ),
            errors={"repo-b-global": "example failure"},
        )

    app_module = MagicMock()
    app_module.app.state = _app_module(golden, service).app.state
    app_module.golden_repo_manager._repo_category_service.get_repo_category_map.return_value = {}
    listed = [{"alias_name": "repo-a-global"}, {"alias_name": "repo-b-global"}]
    params = {
        "query_text": "example query",
        "search_mode": search_mode,
        "limit": 5,
        "repository_alias": aliases,
    }
    with (
        patch(_APP_MODULE_PATCH, app_module),
        memory_search_section_installed(),
        memory_context_installed(app_module.app, settings=_settings()),
        patch(
            "code_indexer.server.mcp.handlers._utils._list_global_repos",
            return_value=listed,
        ),
        patch(
            "code_indexer.server.multi.multi_search_service.MultiSearchService"
        ) as service_class,
    ):
        service_class.get_instance.return_value.search.side_effect = fake_search
        from code_indexer.server.mcp.handlers import search_code

        response = search_code(params, _user("admin-user"))
    payload: Dict[str, Any] = json.loads(response["content"][0]["text"])
    return payload


class TestOmniSearchCodeMemories:
    # ^ invariant one lookup per omni request, scoped to the targets that searched; #2386
    @pytest.fixture(autouse=True)
    def _no_server_app_build(self, bind_server_app_attr):
        # ^ why bound, not read; omni.py reads `_server_hnsw_cache` => unbound triggers create_app()
        bind_server_app_attr("_server_hnsw_cache", None)

    @pytest.mark.parametrize(
        "search_mode,aliases",
        [
            ("semantic", ["repo-a-global", "repo-b-global"]),
            ("hybrid", ["repo-a-global", "repo-b-global"]),
            ("semantic", ["repo-*-global"]),
        ],
    )
    def test_omni_search_returns_memories_of_searched_targets_once(
        self, golden_dir, access_service, lookups, search_mode, aliases
    ):
        payload = _omni_search(golden_dir, access_service, search_mode, aliases)
        memories = payload["results"]["query_metadata"]["relevant_memories"]
        assert sorted(_ids(memories)) == sorted([GLOBAL_ID, REPO_A_ID])
        assert lookups.call_count == 1

    def test_omni_fts_makes_no_lookup(self, golden_dir, access_service, lookups):
        payload = _omni_search(
            golden_dir, access_service, "fts", ["repo-a-global", "repo-b-global"]
        )
        assert "relevant_memories" not in json.dumps(payload)
        assert lookups.call_count == 0

    async def test_regex_search_tool_returns_no_memories(
        self, golden_dir, access_service, lookups
    ):
        from code_indexer.server.mcp.handlers import handle_regex_search

        found = MagicMock(
            matches=[],
            total_matches=0,
            truncated=False,
            read_capped=False,
            search_engine="ripgrep",
            search_time_ms=1,
        )
        app_module = MagicMock()
        app_module.app.state = _app_module(golden_dir, access_service).app.state
        args = {"repository_alias": "repo-a-global", "pattern": "def example"}
        with (
            patch(_APP_MODULE_PATCH, app_module),
            memory_search_section_installed(),
            memory_context_installed(app_module.app, settings=_settings()),
            patch(
                "code_indexer.server.mcp.handlers._resolve_repo_path",
                return_value=str(golden_dir),
            ),
            patch(
                "code_indexer.global_repos.regex_search.RegexSearchService"
            ) as service_class,
        ):
            service_class.return_value.search = AsyncMock(return_value=found)
            response = await handle_regex_search(args, _user("admin-user"))
        payload = json.loads(response["content"][0]["text"])
        assert payload.get("success") is True, payload
        assert "relevant_memories" not in json.dumps(payload)
        assert lookups.call_count == 0

    def test_temporal_search_makes_no_lookup(self, golden_dir, access_service, lookups):
        app_module = MagicMock()
        app_module.app.state = _app_module(golden_dir, access_service).app.state
        temporal = MagicMock(
            return_value={"content": [{"type": "text", "text": '{"success": true}'}]}
        )
        params = {
            "query_text": "example query",
            "repository_alias": "repo-a-global",
            "time_range_all": True,
        }
        with (
            patch(_APP_MODULE_PATCH, app_module),
            memory_search_section_installed(),
            memory_context_installed(app_module.app, settings=_settings()),
            patch(
                "code_indexer.server.mcp.handlers.search.code_search."
                "_execute_temporal_via_live_dispatch",
                temporal,
            ),
        ):
            from code_indexer.server.mcp.handlers import search_code

            search_code(params, _user("admin-user"))
        assert temporal.call_count == 1
        assert lookups.call_count == 0
