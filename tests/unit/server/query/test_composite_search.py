from __future__ import annotations

import json
import os
import shutil
import struct
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Sequence, Tuple
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from code_indexer.config import Config, ConfigManager
from code_indexer.global_repos.query_tracker import QueryTracker
from code_indexer.proxy.config_manager import ProxyConfigManager
from code_indexer.server.query.semantic_query_manager import (
    QueryResult,
    SearchRequestError,
    SemanticQueryError,
    SemanticQueryManager,
)
from code_indexer.server.routers.inline_query import register_query_routes
from code_indexer.server.services import embedding_cache_audit, semantic_index_check
from code_indexer.server.services.governed_call import EmbeddingCacheMetadata
from code_indexer.server.services.search_event_outcomes import failure_error_class
from code_indexer.server.services.search_service import SemanticSearchService
from code_indexer.services.multi_index_query_service import (
    MultiIndexQueryService,
    MultiIndexQueryTimeoutError,
)
from code_indexer.storage.filesystem_vector_store import FilesystemVectorStore
from code_indexer.storage.shared import id_mapping_cache
from code_indexer.storage.shared.collection_meta_cache import CollectionMetaCache
from tests.unit.server.query.content_unavailable_env_1991 import COLLECTION
from tests.unit.server.query.extension_filter_env_2047 import (
    CORPUS,
    LIMIT,
    QUERY,
    REPO_ALIAS,
    VECTOR_DIM,
    RankedEmbeddingProvider,
    build_corpus_repo,
    expected_fts,
    expected_semantic,
    paths,
    ranked_store_search,
)
from tests.unit.server.query.test_file_extensions_front_doors_2047 import (  # noqa: F401 -- rest is a pytest fixture built on this module's env
    _mcp_body,
    _rest_post,
    rest,
)

MEMBERS = ("alpha", "beta")
PER_MEMBER = 2
MODES = ["semantic", "fts", "hybrid"]
FULL_TEXT_INDEX = ".code-indexer/tantivy_index"

pytestmark = pytest.mark.timeout(60)


def _compose(root: Path, corpus: Path) -> Path:
    composite = root / "composite"
    composite.mkdir(parents=True)
    for member in MEMBERS:
        shutil.copytree(corpus, composite / member)
        ConfigManager(composite / member / ".code-indexer" / "config.json").save(
            Config(codebase_dir=composite / member)
        )
    ConfigManager(composite / ".code-indexer" / "config.json").save(
        Config(codebase_dir=composite, proxy_mode=True, discovered_repos=list(MEMBERS))
    )
    return composite


def _manager(root: Path) -> SemanticQueryManager:
    return SemanticQueryManager(
        data_dir=str(root / "server-data"),
        activated_repo_manager=MagicMock(),
        background_job_manager=MagicMock(),
    )


# ^ perf the route alone, not the complete server app; creating that app costs ~12 s
@pytest.fixture(scope="module")
def env(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Tuple[FastAPI, Path]]:
    root = tmp_path_factory.mktemp("composite-search")
    corpus = build_corpus_repo(tmp_path_factory.mktemp("composite-corpus"))
    composite = _compose(root, corpus)
    manager = _manager(root)
    app = FastAPI()
    app.state.semantic_query_manager = manager
    register_query_routes(
        app,
        semantic_query_manager=manager,
        activated_repo_manager=manager.activated_repo_manager,
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("CO_API_KEY", raising=False)
        mp.delenv("VOYAGE_API_KEY", raising=False)
        yield app, composite


@pytest.fixture
def composite_rest(env, rest) -> Iterator[Tuple[TestClient, Path]]:  # noqa: F811 -- pytest fixture
    app, composite = env
    client, _ = rest
    record = {"user_alias": REPO_ALIAS, "is_composite": True}
    with patch.object(
        app.state.semantic_query_manager.activated_repo_manager,
        "list_activated_repositories",
        return_value=[{**record, "repo_path": str(composite)}],
    ):
        yield client, composite


@contextmanager
def _moved_aside(path: Path, tmp_path: Path) -> Iterator[None]:
    aside = tmp_path / "aside"
    path.rename(aside)
    try:
        yield
    finally:
        aside.rename(path)


def _search(composite: Path, tmp_path: Path, **kwargs: Any) -> List[QueryResult]:
    manager = _manager(tmp_path)
    request: Dict[str, Any] = {
        "repo_path": str(composite),
        "repository_alias": REPO_ALIAS,
        "query_text": QUERY,
        "limit": PER_MEMBER * len(MEMBERS),
        "min_score": None,
        "file_extensions": None,
    }
    request.update(kwargs)
    with ranked_store_search():
        return manager._search_single_repository(**request)


def _interleaved(member_paths: Sequence[str]) -> List[str]:
    return [f"{member}/{path}" for path in member_paths for member in MEMBERS]


def _expected(composite: Path, mode: str, values: List[str]) -> List[str]:
    if mode == "fts":
        member = composite / MEMBERS[0]
        return _interleaved(expected_fts(member, values, None, PER_MEMBER))
    return _interleaved(expected_semantic(values, None, PER_MEMBER))


@pytest.mark.parametrize("mode", MODES)
def test_mcp_returns_the_rows_of_every_member(env, tmp_path, mode) -> None:
    _, composite = env
    limit = PER_MEMBER * len(MEMBERS)

    body = _mcp_body(composite, tmp_path, mode, ["js"], None, limit=limit)

    assert body["success"] is True, body
    assert paths(body["results"]["results"]) == _expected(composite, mode, ["js"])


@pytest.mark.parametrize("mode", MODES)
def test_rest_returns_the_rows_of_every_member(composite_rest, mode) -> None:
    client, composite = composite_rest

    response = _rest_post(client, mode, ["md"], None)

    assert response.status_code == 200, response.text
    data = response.json()
    if mode != "semantic":
        assert data["search_mode"] == mode
        rows = data["fts_results"]
        assert paths(rows, "path") == _expected(composite, "fts", ["md"])[:LIMIT]
        assert (rows[0]["line_start"], rows[0]["language"]) == (1, "md")
        assert rows[0]["repository_alias"] == REPO_ALIAS
    if mode != "fts":
        rows = data["results" if mode == "semantic" else "semantic_results"]
        assert paths(rows) == _expected(composite, "semantic", ["md"])[:LIMIT]
    if mode == "semantic":
        assert {row["source_repo"] for row in rows} == set(MEMBERS)


@pytest.mark.parametrize("strategy", [None, "failover"], ids=["parallel", "failover"])
def test_both_providers_search_every_member(
    env, tmp_path, monkeypatch, strategy
) -> None:
    _, composite = env
    monkeypatch.setenv("VOYAGE_API_KEY", "example-voyage-key")
    monkeypatch.setenv("CO_API_KEY", "example-cohere-key")

    rows = _search(composite, tmp_path, query_strategy=strategy)

    assert [r.file_path for r in rows] == _expected(composite, "semantic", ["js"])
    assert [r.source_repo for r in rows] == list(MEMBERS) * PER_MEMBER
    assert {r.repository_alias for r in rows} == {REPO_ALIAS}


@pytest.mark.parametrize(
    "mode, lost, both_providers",
    [
        ("fts", ".code-indexer/tantivy_index", False),
        ("hybrid", ".code-indexer/tantivy_index", False),
        ("semantic", ".code-indexer/index", False),
        ("semantic", ".code-indexer/index", True),
        ("hybrid", ".code-indexer/index", True),
        ("semantic", ".code-indexer", False),
        ("semantic", ".", False),
    ],
)
def test_a_member_that_cannot_be_searched_fails_the_search_by_name(
    env, tmp_path, monkeypatch, mode, lost, both_providers
) -> None:
    _, composite = env
    if both_providers:
        for key in ("VOYAGE_API_KEY", "CO_API_KEY"):
            monkeypatch.setenv(key, "example-key")

    with (
        _moved_aside(composite / "beta" / lost, tmp_path),
        pytest.raises(Exception, match="beta"),
    ):
        _search(composite, tmp_path, search_mode=mode)


COLLECTION_META = ".code-indexer/index/voyage-code-3/collection_meta.json"
FULL_TEXT_META = f"{FULL_TEXT_INDEX}/meta.json"
TextEdit = Callable[[str], str]
Fields = List[Dict[str, Any]]


@contextmanager
def _edited(path: Path, edit: TextEdit) -> Iterator[None]:
    original = path.read_text()
    path.write_text(edit(original))
    try:
        yield
    finally:
        path.write_text(original)


def _cut_off(text: str) -> str:
    return text[: len(text) // 2]


def _without_label_map(text: str) -> str:
    metadata = json.loads(text)
    del metadata["hnsw_index"]["id_mapping"]
    return json.dumps(metadata)


def _with_a_non_numeric_label(text: str) -> str:
    metadata = json.loads(text)
    labels = metadata["hnsw_index"]["id_mapping"]
    first = next(iter(labels))
    metadata["hnsw_index"]["id_mapping"] = {
        (f"{label}x" if label == first else label): point
        for label, point in labels.items()
    }
    return json.dumps(metadata)


def _with_fields(select: Callable[[Fields], Fields]) -> TextEdit:
    def edit(text: str) -> str:
        metadata = json.loads(text)
        metadata["schema"] = select(metadata["schema"])
        return json.dumps(metadata)

    return edit


def _without_identifiers(fields: Fields) -> Fields:
    return [field for field in fields if field["name"] != "identifiers"]


def _numeric_text_fields(fields: Fields) -> Fields:
    number = next(field for field in fields if field["name"] == "line_start")
    return [
        {**number, "name": field["name"]}
        if field["name"] in ("content", "content_raw", "identifiers")
        else field
        for field in fields
    ]


@pytest.mark.parametrize(
    "mode, damaged, edit",
    [
        ("semantic", COLLECTION_META, _cut_off),
        ("semantic", COLLECTION_META, _without_label_map),
        ("hybrid", COLLECTION_META, _without_label_map),
        ("semantic", COLLECTION_META, _with_a_non_numeric_label),
        ("hybrid", COLLECTION_META, _with_a_non_numeric_label),
        ("fts", FULL_TEXT_META, _with_fields(_without_identifiers)),
        ("fts", FULL_TEXT_META, _with_fields(_numeric_text_fields)),
    ],
    ids=[
        "metadata",
        "rows",
        "hybrid_rows",
        "label",
        "hybrid_label",
        "full_text_schema",
        "full_text_types",
    ],
)
def test_a_member_index_that_cannot_answer_is_not_an_empty_answer(
    env, tmp_path, mode, damaged, edit
) -> None:
    _, composite = env

    with (
        _edited(composite / "beta" / damaged, edit),
        pytest.raises(Exception, match="beta"),
    ):
        _search(composite, tmp_path, search_mode=mode)


def _replaced_atomically(path: Path, text: str) -> None:
    staged = path.with_name(f".{path.name}.staged")
    staged.write_text(text)
    os.replace(staged, path)


@contextmanager
def _replaced_before_the_check(meta: Path, text: str) -> Iterator[List[Path]]:
    real_check = semantic_index_check.semantic_index_can_answer
    real_get = CollectionMetaCache.get
    metadata_reads: List[Path] = []

    def counted_get(self: Any, collection_dir: Any) -> Any:
        metadata_reads.append(Path(collection_dir))
        return real_get(self, collection_dir)

    def check_after_replacement(store: Any, *args: Any, **kwargs: Any) -> bool:
        if "beta" not in Path(store.base_path).parts:
            return real_check(store, *args, **kwargs)
        _replaced_atomically(meta, text)
        with patch.object(CollectionMetaCache, "get", counted_get):
            return real_check(store, *args, **kwargs)

    with patch.object(
        semantic_index_check, "semantic_index_can_answer", check_after_replacement
    ):
        yield metadata_reads


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
@pytest.mark.parametrize("replacement", ["populated", "empty"])
def test_a_damaged_label_map_stays_a_failure_when_replaced_before_the_check(
    env, tmp_path, mode, replacement
) -> None:
    _, composite = env
    meta = composite / "beta" / COLLECTION_META
    text = (
        meta.read_text()
        if replacement == "populated"
        else _empty_generation(tmp_path, composite)
    )

    with (
        _edited(meta, _with_a_non_numeric_label),
        _replaced_before_the_check(meta, text) as metadata_reads,
        pytest.raises(SearchRequestError, match="beta"),
    ):
        _search(composite, tmp_path, search_mode=mode)

    assert metadata_reads == []


def test_an_empty_member_stays_an_answer_when_a_populated_generation_replaces_it(
    env, tmp_path
) -> None:
    _, shared = env
    composite = _compose(tmp_path, shared / "alpha")
    meta = composite / "beta" / COLLECTION_META
    populated = meta.read_text()
    _empty_metadata_over_the_old_index(_beta_store(composite))

    with _replaced_before_the_check(meta, populated) as metadata_reads:
        rows = _search(composite, tmp_path)

    assert {r.source_repo for r in rows} == {"alpha"}
    assert metadata_reads == []


@pytest.mark.parametrize("damaged", [False, True], ids=["healthy_no_match", "damaged"])
def test_the_check_parses_no_label_map_the_search_did_not(
    env, tmp_path, damaged
) -> None:
    _, composite = env
    vectors = (composite / "beta" / COLLECTION_META).parent.resolve()
    parsed: List[Path] = []
    real = id_mapping_cache.read_id_mapping_strict

    def counted(meta_file: Path) -> Dict[int, str]:
        parsed.append(Path(meta_file).parent.resolve())
        return real(meta_file)

    with (
        _edited(
            composite / "beta" / COLLECTION_META,
            _with_a_non_numeric_label if damaged else (lambda text: text),
        ),
        # ^ why budget 1 byte, not the default; a map over the budget is never cached => every lookup parses
        patch.object(id_mapping_cache, "_instance", id_mapping_cache.IdMappingCache(1)),
        patch.object(id_mapping_cache, "read_id_mapping_strict", counted),
    ):
        if damaged:
            with pytest.raises(SearchRequestError, match="beta"):
                _search(composite, tmp_path)
        else:
            # ^ why a filter matching nothing; a member that returned rows skips its check
            assert _search(composite, tmp_path, path_filter="no-such-directory/*") == []

    assert parsed.count(vectors) == 1


def _sampled_for_audit(
    provider: Any,
    text: str,
    *,
    no_embedding_cache_shortcut: bool = False,
    audit_ctx: Any = None,
) -> Tuple[List[float], EmbeddingCacheMetadata]:
    vector = provider.get_embedding(text)
    if audit_ctx is not None:
        audit_ctx.update(
            sampled=True,
            mode="shadow",
            provider="voyage-ai",
            cached_blob=struct.pack(f"<{len(vector)}f", *vector),
        )
    return vector, EmbeddingCacheMetadata()


def test_a_sampled_fidelity_audit_never_fails_a_healthy_search(env, tmp_path) -> None:
    _, shared = env
    composite = _compose(tmp_path, shared / "alpha")
    meta = composite / "beta" / COLLECTION_META
    damaged = _with_a_non_numeric_label(meta.read_text())
    audited = threading.Event()
    auditing = threading.local()
    audit_reads: List[Path] = []
    real_audit = embedding_cache_audit._run_deep_fidelity_audit
    real_note = id_mapping_cache.LabelMapReads.note
    real_check = semantic_index_check.semantic_index_can_answer

    def audit_after_a_damaged_publish(**kwargs: Any) -> None:
        of_beta = "beta" in Path(kwargs["collection_path"]).parts
        if of_beta:
            _replaced_atomically(meta, damaged)
        auditing.active = True
        try:
            real_audit(**kwargs)
        finally:
            auditing.active = False
            if of_beta:
                audited.set()

    def noted(
        self: Any, collection_path: Path, read: id_mapping_cache.LabelMapRead
    ) -> None:
        if getattr(auditing, "active", False):
            audit_reads.append(collection_path)
        real_note(self, collection_path, read)

    def check_after_the_audit(store: Any, *args: Any, **kwargs: Any) -> bool:
        if "beta" in Path(store.base_path).parts:
            assert audited.wait(timeout=30)
        return real_check(store, *args, **kwargs)

    fsv = "code_indexer.storage.filesystem_vector_store"
    with (
        patch(f"{fsv}.coalesced_query_embedding", side_effect=_sampled_for_audit),
        patch(f"{fsv}._run_deep_fidelity_audit", audit_after_a_damaged_publish),
        patch.object(id_mapping_cache.LabelMapReads, "note", noted),
        patch.object(
            semantic_index_check, "semantic_index_can_answer", check_after_the_audit
        ),
    ):
        # ^ why a filter matching nothing; a member that returned rows skips its check
        assert _search(composite, tmp_path, path_filter="no-such-directory/*") == []

    assert audited.is_set()
    assert audit_reads == []


def test_only_a_composite_member_search_records_its_label_map_reads(
    env, tmp_path
) -> None:
    _, composite = env
    noted: List[Path] = []
    real = id_mapping_cache.LabelMapReads.note

    def spy(
        self: Any, collection_path: Path, read: id_mapping_cache.LabelMapRead
    ) -> None:
        noted.append(collection_path)
        real(self, collection_path, read)

    with patch.object(id_mapping_cache.LabelMapReads, "note", spy):
        assert _search(composite / MEMBERS[0], tmp_path)
        assert noted == []
        _search(composite, tmp_path)

    assert noted == [
        composite / member / ".code-indexer" / "index" / COLLECTION
        for member in MEMBERS
    ]


def test_a_failed_schema_read_does_not_change_a_regex_search(env, tmp_path) -> None:
    _, composite = env
    request = {"search_mode": "fts", "query_text": "widget rank.*pad", "regex": True}
    assert _search(composite, tmp_path, **request)

    with (
        patch(
            "code_indexer.services.tantivy_index_manager.open",
            side_effect=OSError("store detail"),
            create=True,
        ),
        pytest.raises(SemanticQueryError, match=MEMBERS[0]),
    ):
        _search(composite, tmp_path, **request)


def test_an_unreadable_multimodal_index_fails_the_member(env, tmp_path) -> None:
    _, composite = env
    collection = composite / "beta" / ".code-indexer" / "index" / "voyage-multimodal-3"
    collection.mkdir()
    try:
        with (
            patch.object(
                MultiIndexQueryService,
                "_get_multimodal_provider",
                return_value=RankedEmbeddingProvider(),
            ),
            pytest.raises(SearchRequestError, match="beta"),
        ):
            _search(composite, tmp_path)
    finally:
        collection.rmdir()


def _beta_store(composite: Path) -> FilesystemVectorStore:
    member = composite / "beta"
    return FilesystemVectorStore(
        base_path=member / ".code-indexer" / "index",
        project_root=member,
        use_chunks_db_for_new_collections=True,
    )


def _write_unpublished_row(store: FilesystemVectorStore, collection: str) -> None:
    payload = {"path": "src/new.js", "content": QUERY, "language": "js"}
    point = {
        "id": "new-chunk",
        "vector": RankedEmbeddingProvider().get_embedding(QUERY),
        "payload": {**payload, "line_start": 1, "line_end": 1},
    }
    store.begin_indexing(collection)
    store.upsert_points(collection, [point])
    assert store.has_committed_points(collection)


def _publish_empty(store: FilesystemVectorStore) -> None:
    store.begin_indexing(COLLECTION)
    store.delete_points(COLLECTION, [f"chunk-{i}" for i in range(len(CORPUS))])
    store.end_indexing(COLLECTION)


def _empty_metadata_over_the_old_index(store: FilesystemVectorStore) -> None:
    index = store.base_path / COLLECTION / "hnsw_index.bin"
    before = index.read_bytes()
    _publish_empty(store)
    # ^ why the old binary back; an empty publish leaves only deleted labels => hnswlib refuses the query
    index.write_bytes(before)


def _empty_generation(tmp_path: Path, shared: Path) -> str:
    composite = _compose(tmp_path / "empty-generation", shared / "alpha")
    store = _beta_store(composite)
    _publish_empty(store)
    return (store.base_path / COLLECTION / "collection_meta.json").read_text()


def _never_indexed(store: FilesystemVectorStore) -> None:
    shutil.rmtree(store.base_path / COLLECTION)
    store.create_collection(COLLECTION, vector_size=VECTOR_DIM)


def _emptied(store: FilesystemVectorStore) -> None:
    published = [
        store.base_path / COLLECTION / name
        for name in ("collection_meta.json", "hnsw_index.bin")
    ]
    before = [path.read_bytes() for path in published]
    _publish_empty(store)
    for path, content in zip(published, before):
        path.write_bytes(content)
    assert store.get_point("chunk-0", COLLECTION) is None


def _refreshed(store: FilesystemVectorStore) -> None:
    _emptied(store)
    _write_unpublished_row(store, COLLECTION)


@pytest.mark.parametrize(
    "change",
    [_never_indexed, _refreshed, _emptied],
    ids=["empty", "refresh", "emptied"],
)
def test_a_member_without_matching_published_rows_does_not_fail(
    env, tmp_path, change
) -> None:
    _, shared = env
    composite = _compose(tmp_path, shared / "alpha")
    change(_beta_store(composite))

    rows = _search(composite, tmp_path)

    assert {r.source_repo for r in rows} == {"alpha"}


def test_a_code_index_that_was_never_published_fails_the_member(env, tmp_path) -> None:
    _, shared = env
    composite = _compose(tmp_path, shared / "alpha")
    store = _beta_store(composite)
    _never_indexed(store)
    _write_unpublished_row(store, COLLECTION)

    with pytest.raises(SearchRequestError, match="beta"):
        _search(composite, tmp_path)


@pytest.mark.parametrize("unpublished", [False, True], ids=["empty", "unpublished"])
def test_an_empty_multimodal_index_does_not_fail_the_member(
    env, tmp_path, unpublished
) -> None:
    _, composite = env
    store = _beta_store(composite)
    store.create_collection("voyage-multimodal-3", vector_size=VECTOR_DIM)
    try:
        if unpublished:
            _write_unpublished_row(store, "voyage-multimodal-3")
        with patch.object(
            MultiIndexQueryService,
            "_get_multimodal_provider",
            return_value=RankedEmbeddingProvider(),
        ):
            rows = _search(composite, tmp_path)
    finally:
        shutil.rmtree(store.base_path / "voyage-multimodal-3")

    assert {r.source_repo for r in rows} == set(MEMBERS)


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_a_damaged_multimodal_index_stays_a_failure_when_its_directory_is_gone(
    env, tmp_path, mode
) -> None:
    _, shared = env
    composite = _compose(tmp_path, shared / "alpha")
    store = _beta_store(composite)
    multimodal = store.base_path / "voyage-multimodal-3"
    shutil.copytree(store.base_path / COLLECTION, multimodal)
    meta = multimodal / "collection_meta.json"
    meta.write_text(_with_a_non_numeric_label(meta.read_text()))
    real_check = semantic_index_check.multimodal_indexes_can_answer

    def check_after_a_code_only_generation(checked: Any, reads: Any) -> bool:
        if "beta" in Path(checked.base_path).parts and multimodal.exists():
            multimodal.rename(tmp_path / "code-only-generation-aside")
        return real_check(checked, reads)

    with (
        patch.object(
            MultiIndexQueryService,
            "_get_multimodal_provider",
            return_value=RankedEmbeddingProvider(),
        ),
        patch.object(
            semantic_index_check,
            "multimodal_indexes_can_answer",
            check_after_a_code_only_generation,
        ),
        pytest.raises(SearchRequestError, match="beta"),
    ):
        _search(composite, tmp_path, search_mode=mode)


@pytest.mark.parametrize("regex", [False, True], ids=["plain", "regex"])
def test_a_full_text_index_without_the_newer_fields_is_searched(
    env, tmp_path, regex
) -> None:
    _, composite = env

    with _edited(
        composite / "beta" / FULL_TEXT_META, _with_fields(lambda fields: fields[:8])
    ):
        rows = _search(composite, tmp_path, search_mode="fts", regex=regex)

    assert {r.source_repo for r in rows} == set(MEMBERS)


@pytest.mark.parametrize(
    "config, reason",
    [
        ('{"proxy_mode": true, "discovered_repos": []}', "no member"),
        ("{", "configuration"),
        ('{"proxy_mode": false}', "configuration"),
        (None, "configuration"),
    ],
    ids=["no_members", "malformed", "not_a_proxy", "missing"],
)
def test_a_composite_without_a_usable_member_list_is_an_error(
    tmp_path, config, reason
) -> None:
    (tmp_path / ".code-indexer").mkdir()
    if config is not None:
        (tmp_path / ".code-indexer" / "config.json").write_text(config)

    with ranked_store_search(), pytest.raises(SemanticQueryError, match=reason):
        _manager(tmp_path).search_composite(tmp_path, QUERY)


@pytest.mark.parametrize(
    "member, reason",
    [
        ("../composite-other", "not a plain name"),
        ("", "not a plain name"),
        (".", "not a plain name"),
        ("./alpha", "not a plain name"),
        ("{composite}/alpha", "not a plain name"),
        ("linked", "not a usable repository"),
        ("sibling", "not a usable repository"),
        ("nested", "itself a composite"),
    ],
)
def test_a_member_that_is_not_a_repository_inside_the_composite_is_refused(
    tmp_path, member, reason
) -> None:
    composite = tmp_path / "composite"
    elsewhere = tmp_path / "elsewhere"
    sibling = tmp_path / "composite-other"
    for repo in (composite / "alpha", sibling, elsewhere):
        (repo / ".code-indexer").mkdir(parents=True)
    (composite / "linked").symlink_to(elsewhere)
    (composite / "sibling").symlink_to(sibling)
    for repo, members in (
        (composite / "nested", ["inner"]),
        (composite, [member.format(composite=composite)]),
    ):
        ConfigManager(repo / ".code-indexer" / "config.json").save(
            Config(codebase_dir=repo, proxy_mode=True, discovered_repos=members)
        )

    with pytest.raises(SearchRequestError, match=reason) as refused:
        _search(composite, tmp_path, search_mode="fts")

    assert "/" not in str(refused.value)


@pytest.mark.parametrize("nested", ["packages/inner", ".code-indexer/scip"])
def test_a_nested_indexed_directory_belongs_to_its_member(
    env, tmp_path, caplog, nested
) -> None:
    _, shared = env
    composite = _compose(tmp_path, shared / "alpha")
    shutil.copytree(shared / "alpha", composite / "alpha" / nested)
    proxy = ProxyConfigManager(composite)
    proxy.refresh_repositories()
    assert proxy.get_repositories() == ["alpha", f"alpha/{nested}", "beta"]

    with caplog.at_level("WARNING"):
        rows = _search(composite, tmp_path)

    assert [r.file_path for r in rows] == _expected(composite, "semantic", ["js"])
    assert {r.source_repo for r in rows} == set(MEMBERS)
    assert not [r for r in caplog.records if "not a plain name" in r.getMessage()]


@pytest.mark.parametrize(
    "entry",
    [
        "alpha/../beta",
        "alpha/./src",
        "alpha//src",
        "alpha/",
        "other/src",
        "alpha/..\\beta",
        "alpha/x\\y",
    ],
)
def test_a_malformed_nested_entry_is_refused(env, tmp_path, caplog, entry) -> None:
    _, shared = env
    composite = _compose(tmp_path, shared / "alpha")
    ProxyConfigManager(composite).set_repositories([*MEMBERS, entry])

    with caplog.at_level("WARNING"):
        with pytest.raises(SearchRequestError, match="not a plain name") as refused:
            _search(composite, tmp_path)

    warned = [r for r in caplog.records if "not a plain name" in r.getMessage()]
    assert len(warned) == 1 and warned[0].levelname == "WARNING"
    assert "/" not in str(refused.value)


def test_a_member_timeout_keeps_its_type_and_names_the_member(env, tmp_path) -> None:
    _, composite = env
    real = SemanticSearchService.search_repository_path

    def search(self: Any, repo_path: str, *args: Any, **kwargs: Any) -> Any:
        if Path(repo_path).name == "beta":
            raise MultiIndexQueryTimeoutError(["code"], 30.0)
        return real(self, repo_path, *args, **kwargs)

    with (
        patch.object(SemanticSearchService, "search_repository_path", search),
        pytest.raises(MultiIndexQueryTimeoutError, match="beta"),
    ):
        _search(composite, tmp_path)


@pytest.mark.parametrize("mode", ["fts", "hybrid"])
def test_rest_names_the_member_without_a_full_text_index(
    composite_rest, tmp_path, mode
) -> None:
    client, composite = composite_rest

    with _moved_aside(composite / "beta" / FULL_TEXT_INDEX, tmp_path):
        response = _rest_post(client, mode, ["md"], None)

    assert response.status_code == 400, response.text
    assert "beta" in response.text


class _UnreadableIndex:
    def __init__(self, error: Exception) -> None:
        self._error = error

    def reload(self) -> None:
        raise self._error


@contextmanager
def _full_text_read_fails(member: str, error: Exception) -> Iterator[None]:
    from code_indexer.services.tantivy_index_manager import TantivyIndexManager

    real = TantivyIndexManager.open_for_search

    def open_for_search(self: Any) -> None:
        real(self)
        if member in self.index_dir.parts:
            self._index = _UnreadableIndex(error)

    with patch.object(TantivyIndexManager, "open_for_search", open_for_search):
        yield


@pytest.mark.parametrize("mode", ["fts", "hybrid"])
@pytest.mark.parametrize(
    "error, status, message",
    [
        (OSError("store detail"), 500, "Search failed"),
        (TimeoutError("store detail"), 504, "Search timed out"),
        (ValueError("store detail"), 500, "Search failed"),
    ],
    ids=["io", "timeout", "index_state"],
)
def test_a_failing_full_text_read_is_not_an_empty_answer(
    composite_rest, tmp_path, caplog, mode, error, status, message
) -> None:
    client, composite = composite_rest

    with _full_text_read_fails("beta", error):
        body = _mcp_body(composite, tmp_path, mode, ["md"], None, limit=LIMIT)
        response = _rest_post(client, mode, ["md"], None)

    assert body["success"] is False, body
    assert message in body["error"]
    assert response.status_code == status, response.text
    assert message in response.text
    assert "store detail" not in json.dumps(body) + response.text
    assert "Composite member 'beta'" in caplog.text


@pytest.mark.parametrize("mode", MODES)
def test_filters_reach_the_members(env, tmp_path, mode) -> None:
    _, composite = env

    found = _search(
        composite,
        tmp_path,
        search_mode=mode,
        limit=3,
        language="python",
        path_filter="pkg/*",
        exclude_path="*/m1.py",
    )
    nothing = _search(
        composite, tmp_path, search_mode=mode, path_filter="no-such-directory/*"
    )

    assert [r.file_path for r in found] == _interleaved(["pkg/m3.py", "pkg/m5.py"])[:3]
    assert nothing == []


@pytest.mark.parametrize(
    "options, rows_per_member",
    [
        ({"query_text": "widgat"}, 0),
        ({"query_text": "widgat", "fuzzy": True}, PER_MEMBER),
        ({"query_text": "WID.*", "regex": True}, PER_MEMBER),
        ({"query_text": "WID.*", "regex": True, "case_sensitive": True}, 0),
        ({"snippet_lines": 0}, PER_MEMBER),
    ],
    ids=["none", "fuzzy", "regex", "case_sensitive", "snippet_lines"],
)
def test_full_text_options_reach_the_members(
    env, tmp_path, options, rows_per_member
) -> None:
    _, composite = env

    def search(path: Path, limit: int) -> List[Tuple[str, str]]:
        found = _search(path, tmp_path, search_mode="fts", limit=limit, **options)
        return [(r.file_path, r.code_snippet) for r in found]

    own = search(composite / "alpha", PER_MEMBER)

    assert len(own) == rows_per_member
    assert search(composite, PER_MEMBER * len(MEMBERS)) == [
        (f"{member}/{path}", snippet) for path, snippet in own for member in MEMBERS
    ]


def test_a_failing_member_is_recorded_as_a_failed_search(env, tmp_path) -> None:
    _, composite = env

    with (
        _moved_aside(composite / "beta" / FULL_TEXT_INDEX, tmp_path),
        pytest.raises(SearchRequestError) as raised,
    ):
        _search(composite, tmp_path, search_mode="fts")

    assert failure_error_class(raised.value) == "CompositeMemberError"


def test_rest_hybrid_fails_when_a_member_semantic_search_fails(composite_rest) -> None:
    client, _ = composite_rest

    with patch.object(
        SemanticSearchService,
        "search_repository_path",
        side_effect=RuntimeError("store failure"),
    ):
        response = _rest_post(client, "hybrid", ["md"], None)

    assert response.status_code == 500, response.text


class _BrokenProvider(RankedEmbeddingProvider):
    def _vector_for(self, text: str) -> List[float]:
        raise RuntimeError("provider detail")


@pytest.mark.parametrize(
    "broken", [["voyage-ai", "cohere"], ["cohere"]], ids=["every", "one_of_two"]
)
def test_mcp_fails_by_name_only_when_no_provider_answers(
    env, tmp_path, monkeypatch, broken
) -> None:
    _, composite = env
    for key in ("VOYAGE_API_KEY", "CO_API_KEY"):
        monkeypatch.setenv(key, "example-key")

    body = _mcp_body(
        composite,
        tmp_path,
        "semantic",
        ["js"],
        None,
        limit=PER_MEMBER * len(MEMBERS),
        by_provider={name: _BrokenProvider() for name in broken},
    )

    if len(broken) == 2:
        assert body["success"] is False, body
        assert MEMBERS[0] in body["error"]
        assert "provider detail" not in json.dumps(body)
    else:
        rows = body["results"]["results"]
        assert paths(rows) == _expected(composite, "semantic", ["js"])
        assert "completeness" not in body["results"]["query_metadata"]


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_rest_fails_by_name_when_no_provider_answers(
    composite_rest, monkeypatch, mode
) -> None:
    client, _ = composite_rest
    for key in ("VOYAGE_API_KEY", "CO_API_KEY"):
        monkeypatch.setenv(key, "example-key")

    with ranked_store_search(
        by_provider={name: _BrokenProvider() for name in ("voyage-ai", "cohere")}
    ):
        response = _rest_post(client, mode, ["md"], None)

    assert response.status_code == 400, response.text
    assert MEMBERS[0] in response.text
    assert "provider detail" not in response.text


def _perform(composite: Path, tmp_path: Path, **kwargs: Any) -> Any:
    record = {
        "user_alias": REPO_ALIAS,
        "repo_path": str(composite),
        "is_composite": True,
    }
    return _manager(tmp_path)._perform_search(
        username="admin",
        user_repos=[record],
        query_text=QUERY,
        limit=LIMIT,
        min_score=None,
        file_extensions=None,
        **kwargs,
    )


def test_no_member_search_starts_after_the_time_budget(env, tmp_path) -> None:
    _, composite = env

    with pytest.raises(TimeoutError, match=MEMBERS[0]):
        _perform(composite, tmp_path, extension_deadline=0.0)


def test_a_member_name_never_turns_an_error_into_a_timeout(tmp_path) -> None:
    (tmp_path / "timeout-lib" / ".code-indexer").mkdir(parents=True)
    ConfigManager(tmp_path / ".code-indexer" / "config.json").save(
        Config(codebase_dir=tmp_path, proxy_mode=True, discovered_repos=["timeout-lib"])
    )

    with pytest.raises(SearchRequestError, match="timeout-lib"):
        _perform(tmp_path, tmp_path, search_mode="fts")


@pytest.mark.parametrize("mode", ["fts", "hybrid"])
def test_rest_answers_an_invalid_regex_with_its_reason(composite_rest, mode) -> None:
    client, _ = composite_rest

    response = client.post(
        "/api/query",
        json={
            "query_text": "^widget",
            "repository_alias": REPO_ALIAS,
            "search_mode": mode,
            "regex": True,
        },
    )

    assert response.status_code == 400, response.text
    assert response.json()["detail"]["error"] == "Invalid FTS query"
    assert "^widget" in response.json()["detail"]["message"]


class _RecordingTracker(QueryTracker):
    def __init__(self) -> None:
        super().__init__()
        self.admitted: List[str] = []

    def try_increment_ref_if_not_quiescing(self, path: str) -> bool:
        self.admitted.append(path)
        return super().try_increment_ref_if_not_quiescing(path)


def test_rest_full_text_holds_one_reference_to_the_composite(
    env, composite_rest, monkeypatch
) -> None:
    app, _ = env
    client, _ = composite_rest
    manager = app.state.semantic_query_manager
    tracker = _RecordingTracker()
    monkeypatch.setattr(app.state, "query_tracker", tracker, raising=False)
    monkeypatch.setattr(manager, "query_tracker", tracker)
    record = {
        "user_alias": REPO_ALIAS,
        "is_composite": True,
        "golden_repo_aliases": list(MEMBERS),
    }

    with patch.object(
        manager.activated_repo_manager,
        "list_activated_repositories",
        return_value=[record],
    ):
        response = _rest_post(client, "fts", ["md"], None)

    assert response.status_code == 200, response.text
    assert len(tracker.admitted) == 1
    assert tracker.get_ref_count(tracker.admitted[0]) == 0


def test_an_ordinary_repository_reports_an_unusable_config_as_a_failed_search(
    tmp_path, caplog
) -> None:
    config = tmp_path / ".code-indexer" / "config.json"
    config.parent.mkdir()
    config.write_text("[]")
    from code_indexer.server.query.semantic_query_manager import (
        SearchRepositoryNotFoundError,
    )

    with pytest.raises(SearchRepositoryNotFoundError):
        _search(tmp_path, tmp_path)

    assert "Failed to search repository" in caplog.text


def test_rest_full_text_of_an_ordinary_repository_ignores_a_malformed_config(
    env,
    rest,  # noqa: F811 -- pytest fixture
    tmp_path,
) -> None:
    app, composite = env
    client, _ = rest
    repo = composite / MEMBERS[0]
    arm = app.state.semantic_query_manager.activated_repo_manager

    with (
        _moved_aside(repo / ".code-indexer" / "config.json", tmp_path),
        patch.object(arm, "get_activated_repo_path", return_value=str(repo)),
    ):
        config = repo / ".code-indexer" / "config.json"
        config.write_text("{")
        response = _rest_post(client, "fts", ["md"], None)
        config.unlink()

    assert response.status_code == 200, response.text
    assert paths(response.json()["fts_results"], "path") == expected_fts(
        repo, ["md"], None
    )
