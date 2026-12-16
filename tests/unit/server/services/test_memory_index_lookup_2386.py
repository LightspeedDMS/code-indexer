import contextlib
import json
import logging
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Sequence, cast

import httpx
import numpy as np
import pytest

from code_indexer.server.services import memory_index_lookup as lookup
from code_indexer.server.services.constants import CIDX_META_REPO, CIDX_META_REPO_GLOBAL
from code_indexer.storage.filesystem_vector_store import FilesystemVectorStore
from tests.unit.server._memory_catalog import publish_memory_catalog
from tests.unit.server._search_embed_events import durable_embed_events

COLLECTION = "example-model"
DIM = 4
QUERY = [1.0, 0.0, 0.0, 0.0]
NEAR = [0.9, 0.1, 0.0, 0.0]
FAR = [0.1, 0.9, 0.0, 0.0]
GLOBAL_ID = "a" * 32
REPO_A_ID = "b" * 32
REPO_B_ID = "c" * 32
HIDDEN_ID = "d" * 32
MULTI_ID = "e" * 32
SENTINEL_KEY = "EXAMPLE_FAKE_VOYAGE_KEY"
QUERY_TEXT = "how are retries configured"
VOYAGE_COLLECTION = "voyage-code-3"
VOYAGE_DIM = 1024
# ^ invariant repo config endpoint unused => _load_repo_config resets it to the server-managed default
UNREACHABLE_ENDPOINT = "http://127.0.0.1:9/v1/embeddings"


def _memory(
    root: Path, memory_id: str, scope: str, repo: str = "", body: str = "body"
) -> None:
    lines = ["---", f"id: {memory_id}", f"scope: {scope}"]
    if repo:
        lines.append(f"referenced_repo: {repo}")
    (root / "memories").mkdir(parents=True, exist_ok=True)
    (root / "memories" / f"{memory_id}.md").write_text(
        "\n".join(lines + ["---", body]), encoding="utf-8"
    )


def _memories(root: Path) -> None:
    _memory(root, GLOBAL_ID, "global", body="global-memory-body")
    _memory(root, REPO_A_ID, "repo", "example-repo-global", body="repo-a-memory-body")
    _memory(root, REPO_B_ID, "repo", "other-repo", body="repo-b-memory-body")
    _memory(root, HIDDEN_ID, "global", body="hidden-memory-body")
    _memory(root, MULTI_ID, "global", body="multi-memory-body")


def _point(pid: str, vector: Sequence[float], path: str, **extra) -> Dict:
    return {"id": pid, "vector": list(vector), "payload": {"path": path, **extra}}


def _snapshot(
    root: Path,
    version: str,
    chunks_db: bool,
    noise: int,
    vectors: Sequence[Sequence[float]] = (QUERY, NEAR, FAR),
    collection: str = COLLECTION,
    endpoint: Optional[str] = None,
) -> Path:
    query, near, far = vectors
    points = [_point(f"n{i}", query, f"repos/r{i}.md") for i in range(noise)]
    points += [
        _point("g", near, f"memories/{GLOBAL_ID}.md", hidden_branches=["feature-x"]),
        _point("a", near, f"memories/{REPO_A_ID}.md"),
        _point("b", query, f"memories/{REPO_B_ID}.md"),
        _point("h", query, f"memories/{HIDDEN_ID}.md", hidden_branches=["main"]),
        _point("m1", far, f"memories/{MULTI_ID}.md"),
        _point("m2", query, f"memories/{MULTI_ID}.md"),
        _point("m3", far, f"memories/{MULTI_ID}.md"),
    ]
    published = publish_memory_catalog(
        root, version, _memories, points, collection, chunks_db
    )
    if endpoint is not None:
        config = {
            "codebase_dir": str(published),
            "embedding_provider": "voyage-ai",
            "voyage_ai": {"model": VOYAGE_COLLECTION, "api_endpoint": endpoint},
        }
        (published / ".code-indexer" / "config.json").write_text(json.dumps(config))
    return published


@pytest.fixture(autouse=True)
def _fresh_catalogs():
    lookup.clear_memory_catalogs()
    yield
    lookup.clear_memory_catalogs()


@pytest.fixture(scope="module")
def corpus(tmp_path_factory) -> Dict[bool, Path]:
    # ^ perf read-only snapshots published once per module; damaged or re-pointed case => own snapshot
    return {
        chunks_db: _snapshot(tmp_path_factory.mktemp("corpus"), "v_1", chunks_db, noise)
        for chunks_db, noise in ((True, 401), (False, 0))
    }


@pytest.mark.parametrize("chunks_db,noise", [(True, 401), (False, 0)])
def test_eligible_memories_ranked_once_by_best_chunk(corpus, chunks_db, noise):
    snapshot = corpus[chunks_db]
    catalog = lookup.memory_catalog(str(snapshot), COLLECTION)

    # ^ invariant accessible = bare golden names; referenced_repo "-global" is stripped before matching
    eligible = lookup.eligible_paths(
        catalog, ["example-repo-global"], accessible={"example-repo", "other-repo"}
    )
    ranked = dict(lookup.rank_paths(catalog, QUERY, eligible))

    # ^ invariant HIDDEN_ID is hidden on the served branch "main" => gone; GLOBAL_ID hidden only on "feature-x" => kept
    expected = {f"memories/{i}.md" for i in (GLOBAL_ID, REPO_A_ID, MULTI_ID)}
    assert set(eligible) == expected
    assert set(ranked) == expected
    assert ranked[f"memories/{MULTI_ID}.md"] == pytest.approx(1.0)
    assert lookup.eligible_paths(catalog, [], accessible=set()) == [
        f"memories/{i}.md" for i in sorted((GLOBAL_ID, MULTI_ID))
    ]


def _collection_dir(snapshot: Path) -> Path:
    return snapshot / ".code-indexer" / "index" / COLLECTION


def _break(snapshot: Path, damage: str) -> None:
    meta = _collection_dir(snapshot) / "collection_meta.json"
    if damage == "meta_missing":
        meta.unlink()
    elif damage == "meta_malformed":
        meta.write_text("{not json", encoding="utf-8")
    elif damage == "id_mapping_missing":
        content = json.loads(meta.read_text(encoding="utf-8"))
        content.pop("hnsw_index", None)
        meta.write_text(json.dumps(content), encoding="utf-8")
    elif damage == "first_build_interrupted":
        content = json.loads(meta.read_text(encoding="utf-8"))
        content.pop("hnsw_index", None)
        content.pop("chunks_db", None)
        meta.write_text(json.dumps(content), encoding="utf-8")
    elif damage == "id_mapping_values_not_strings":
        content = json.loads(meta.read_text(encoding="utf-8"))
        mapping = content["hnsw_index"]["id_mapping"]
        content["hnsw_index"]["id_mapping"] = {k: [v] for k, v in mapping.items()}
        meta.write_text(json.dumps(content), encoding="utf-8")
    elif damage == "path_index_missing":
        (_collection_dir(snapshot) / "path_index.bin").unlink()
    elif damage == "id_index_missing":
        (_collection_dir(snapshot) / "id_index.bin").unlink()
    elif damage == "frontmatter_unreadable":
        target = snapshot / "memories" / f"{GLOBAL_ID}.md"
        target.unlink()
        target.mkdir()
    elif damage == "memories_unreadable":
        # ^ why a file, not chmod 000; root reads a 000 directory => case would not fail
        shutil.rmtree(snapshot / "memories")
        (snapshot / "memories").write_text("not a directory", encoding="utf-8")
    elif damage == "record_path_mismatch":
        for vector_file in _collection_dir(snapshot).rglob("vector_*.json"):
            record = json.loads(vector_file.read_text(encoding="utf-8"))
            if record["payload"]["path"] == f"memories/{REPO_A_ID}.md":
                record["payload"]["path"] = f"memories/{GLOBAL_ID}.md"
                vector_file.write_text(json.dumps(record), encoding="utf-8")
    elif damage == "record_id_mismatch":
        for vector_file in _collection_dir(snapshot).rglob("vector_*.json"):
            record = json.loads(vector_file.read_text(encoding="utf-8"))
            if record["payload"]["path"] == f"memories/{REPO_A_ID}.md":
                record["id"] = "not-the-expected-point"
                vector_file.write_text(json.dumps(record), encoding="utf-8")


def _lookup(snapshot: Path) -> List[Any]:
    catalog = lookup.memory_catalog(str(snapshot), COLLECTION)
    eligible = lookup.eligible_paths(catalog, ["example-repo-global"], None)
    return lookup.rank_paths(catalog, QUERY, eligible)


@pytest.mark.parametrize(
    "chunks_db,damage",
    [
        (True, "meta_missing"),
        (True, "meta_malformed"),
        (True, "id_mapping_missing"),
        (False, "id_mapping_missing"),
        (True, "first_build_interrupted"),
        (True, "id_mapping_values_not_strings"),
        (True, "frontmatter_unreadable"),
        (False, "path_index_missing"),
        (False, "id_index_missing"),
        (True, "memories_unreadable"),
    ],
)
def test_broken_index_state_makes_the_lookup_unavailable(
    tmp_path, monkeypatch, caplog, chunks_db, damage
):
    snapshot = _snapshot(tmp_path, "v_1", chunks_db, 0)
    _break(snapshot, damage)

    with caplog.at_level("WARNING", logger=lookup.__name__):
        with pytest.raises(lookup.MemoryLookupUnavailable):
            _lookup(snapshot)

        # ^ invariant failed build cached => no listing again within the retry interval
        def no_listing(path: Any) -> Any:
            raise AssertionError("rebuilt inside the retry interval")

        with monkeypatch.context() as patched:
            patched.setattr(lookup.os, "scandir", no_listing)
            with pytest.raises(lookup.MemoryLookupUnavailable):
                lookup.memory_catalog(str(snapshot), COLLECTION)

    logged = [r.getMessage() for r in caplog.records if r.name == lookup.__name__]
    assert len(logged) == 1 and "memory catalog build failed" in logged[0]
    assert str(tmp_path) not in logged[0]
    monkeypatch.setattr(lookup, "_FAILED_BUILD_RETRY_SECONDS", 0.0)
    with pytest.raises(lookup.MemoryLookupUnavailable):
        _lookup(snapshot)


@pytest.mark.parametrize(
    "chunks_db,memories,index",
    [
        (True, "empty_dir", "intact"),
        (False, "no_dir", "intact"),
        (True, "no_dir", "absent"),
        (False, "empty_dir", "meta_malformed"),
    ],
)
def test_snapshot_without_memory_files_is_an_empty_catalog(
    tmp_path, monkeypatch, caplog, chunks_db, memories, index
):
    # ^ invariant no memory file in the published snapshot => [] and nudge; index state irrelevant => absent/malformed cases
    snapshot = _snapshot(tmp_path, "v_1", chunks_db, 0)
    memories_dir = snapshot / "memories"
    shutil.rmtree(memories_dir)
    if memories == "empty_dir":
        memories_dir.mkdir()
        (memories_dir / "README.md").write_text("not a memory", encoding="utf-8")
    if index == "absent":
        shutil.rmtree(_collection_dir(snapshot))
    elif index == "meta_malformed":
        _break(snapshot, "meta_malformed")

    with caplog.at_level("WARNING"):
        assert _lookup(snapshot) == []

        def no_listing(path: Any) -> Any:
            raise AssertionError("empty catalog rebuilt per search")

        monkeypatch.setattr(lookup.os, "scandir", no_listing)
        assert lookup.memory_catalog(str(snapshot), COLLECTION).memories == {}

    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert [r.getMessage() for r in warnings] == []


@pytest.mark.parametrize("damage", ["record_path_mismatch", "record_id_mismatch"])
def test_stored_chunk_whose_path_disagrees_with_its_id_is_unavailable(tmp_path, damage):
    snapshot = _snapshot(tmp_path, "v_1", False, 0)
    _break(snapshot, damage)

    with pytest.raises(lookup.MemoryLookupUnavailable):
        _lookup(snapshot)


def test_concurrent_readers_at_failed_build_expiry_rebuild_once(monkeypatch):
    import threading
    import time

    readers = 8
    builds: List[str] = []
    seen_failure = threading.Barrier(readers, timeout=5.0)
    gated = threading.local()

    def build(snapshot: str, collection: str) -> Any:
        if not builds:
            builds.append("failed")
            raise OSError("unreadable")
        builds.append("rebuilt")
        return "catalog"

    def monotonic() -> float:
        # ^ invariant every reader reads the expired failure before any rebuild
        if not getattr(gated, "passed", False):
            gated.passed = True
            seen_failure.wait()
        return time.monotonic() + lookup._FAILED_BUILD_RETRY_SECONDS

    monkeypatch.setattr(lookup, "_build_catalog", build)
    with pytest.raises(lookup.MemoryLookupUnavailable):
        lookup.memory_catalog("/example/snapshot", COLLECTION)
    monkeypatch.setattr(lookup, "time", SimpleNamespace(monotonic=monotonic))

    results: List[Any] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                lookup.memory_catalog("/example/snapshot", COLLECTION)
            )
        )
        for _ in range(readers)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)

    assert results == ["catalog"] * readers
    assert builds == ["failed", "rebuilt"]


class _FailingRelease:
    def increment_ref(self, path: str) -> None:
        pass

    def decrement_ref(self, path: str) -> None:
        raise RuntimeError("bookkeeping failed")


def _private_renewer(monkeypatch: Any) -> Any:
    from code_indexer.global_repos import snapshot_reader_lease as leases

    renewer = leases._LeaseRenewer()
    monkeypatch.setattr(leases, "_RENEWER", renewer)
    monkeypatch.setattr(leases, "_RENEW_INTERVAL_SECONDS", 3600.0)
    return renewer


def _lease_world(tmp_path: Path) -> Any:
    from code_indexer.global_repos import snapshot_reader_lease as leases

    golden = tmp_path / "golden"
    target = golden / CIDX_META_REPO / ".versioned" / CIDX_META_REPO / "v_1"
    target.mkdir(parents=True)
    lease_dir = leases.ensure_primary_lease_directory(golden / CIDX_META_REPO)
    return golden, target, lease_dir


def _stamps(lease_dir: Path) -> List[float]:
    return [
        json.loads(f.read_text(encoding="utf-8"))["updated_at"]
        for f in lease_dir.glob("*.json")
    ]


def test_snapshot_hold_renews_its_lease_and_releases_when_bookkeeping_raises(
    tmp_path, monkeypatch
):
    renewer = _private_renewer(monkeypatch)
    golden, target, lease_dir = _lease_world(tmp_path)

    try:
        with pytest.raises(RuntimeError, match="bookkeeping failed"):
            with lookup._snapshot_held(str(golden), str(target), _FailingRelease()):
                first = _stamps(lease_dir)
                assert renewer._renew_held()
                assert len(first) == 1 and _stamps(lease_dir)[0] > first[0]
    finally:
        renewer._stop.set()

    assert _stamps(lease_dir) == []


def test_renewer_start_failure_releases_the_lease_and_a_later_hold_starts_one(
    tmp_path, monkeypatch
):
    import threading

    from code_indexer.global_repos import snapshot_reader_lease as leases

    class _Unstartable(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("cannot start thread")

    class _ThreadingWithUnstartableThread:
        Thread = _Unstartable

        def __getattr__(self, name: str) -> Any:
            return getattr(threading, name)

    renewer = _private_renewer(monkeypatch)
    golden, target, lease_dir = _lease_world(tmp_path)
    lease_root = golden / CIDX_META_REPO
    monkeypatch.setattr(leases, "threading", _ThreadingWithUnstartableThread())

    with pytest.raises(RuntimeError, match="cannot start thread"):
        with leases.held_snapshot_reader_lease(str(target), lease_root=lease_root):
            pass

    assert _stamps(lease_dir) == [] and renewer._thread is None
    monkeypatch.setattr(leases, "threading", threading)
    try:
        with leases.held_snapshot_reader_lease(str(target), lease_root=lease_root):
            assert renewer._thread is not None and renewer._thread.is_alive()
    finally:
        renewer._stop.set()


class _Grants:
    def __init__(self, repos: Sequence[str]) -> None:
        self._repos = set(repos)

    def is_admin_user(self, username: str) -> bool:
        return False

    def get_accessible_repos(self, username: str) -> set:
        return set(self._repos)


def _voyage_vectors() -> List[List[float]]:
    from tests.utils.fake_voyage_provider import load_fake_voyage_server_module

    query = np.asarray(
        load_fake_voyage_server_module().deterministic_vector(QUERY_TEXT, VOYAGE_DIM)
    )
    other = np.random.default_rng(7).standard_normal(VOYAGE_DIM)
    other -= other.dot(query) * query
    other /= np.linalg.norm(other)
    near = 0.8 * query + 0.6 * other
    return [query.tolist(), near.tolist(), other.tolist()]


@pytest.fixture(scope="module")
def voyage_server() -> Iterator[Any]:
    from tests.utils.fake_voyage_provider import running_fake_voyage_server

    with running_fake_voyage_server(SENTINEL_KEY) as server:
        yield server


def _world(base: Path, voyage_server: Any) -> SimpleNamespace:
    from code_indexer.global_repos.alias_manager import AliasManager
    from code_indexer.global_repos.query_tracker import QueryTracker
    from code_indexer.server.features.access_projection import (
        CoreAccessProjectionCapability,
    )

    # ^ external CoW layouts symlink golden-repos (startup/lifespan.py); the lookup must key and confine on the real path
    (base / "real-golden" / "aliases").mkdir(parents=True)
    root = base / "golden"
    root.symlink_to(base / "real-golden", target_is_directory=True)
    _memories(root / "cidx-meta")
    factory = _ToFakeVoyage(voyage_server.base_url, root / CIDX_META_REPO)
    state = SimpleNamespace(
        golden_repos_dir=str(root),
        query_tracker=QueryTracker(),
        access_filtering_service=_Grants(["example-repo"]),
        http_client_factory=factory,
    )
    app = SimpleNamespace(state=state)

    def publish(version: str, point: bool = True) -> Path:
        snapshot = _snapshot(
            root,
            version,
            True,
            401,
            _voyage_vectors(),
            VOYAGE_COLLECTION,
            UNREACHABLE_ENDPOINT,
        )
        factory.snapshot = str(snapshot)
        if point:
            AliasManager(str(root / "aliases")).create_alias(
                CIDX_META_REPO_GLOBAL, str(snapshot)
            )
        return snapshot

    return SimpleNamespace(
        root=root,
        app=app,
        publish=publish,
        projection=CoreAccessProjectionCapability(app),
        server=voyage_server,
        factory=factory,
    )


@pytest.fixture(scope="module")
def _published_world(tmp_path_factory, voyage_server) -> SimpleNamespace:
    world = _world(tmp_path_factory.mktemp("world"), voyage_server)
    world.v1 = world.publish("v_1")
    return world


def _bound(world: SimpleNamespace, monkeypatch: Any, bind: Any) -> SimpleNamespace:
    from tokenizers import Tokenizer
    from tokenizers.models import WordLevel

    from code_indexer.services.embedded_voyage_tokenizer import VoyageTokenizer

    # ^ external Hugging Face tokenizer download => cold offline runner fails; seed the in-memory cache instead
    monkeypatch.setitem(
        VoyageTokenizer._tokenizer_cache,
        VOYAGE_COLLECTION,
        Tokenizer(WordLevel({"[UNK]": 0}, unk_token="[UNK]")),
    )
    monkeypatch.setenv("VOYAGE_API_KEY", SENTINEL_KEY)
    bind("app", world.app)
    world.factory.held_during_send.clear()
    world.sends_before = _total_sends(world.server)
    return world


@pytest.fixture
def golden(_published_world, monkeypatch, bind_server_app_attr) -> SimpleNamespace:
    # ^ invariant callers = read-only tests; re-pointing or emptying the catalog => fresh_golden
    return _bound(_published_world, monkeypatch, bind_server_app_attr)


@pytest.fixture
def fresh_golden(
    tmp_path, voyage_server, monkeypatch, bind_server_app_attr
) -> SimpleNamespace:
    return _bound(_world(tmp_path, voyage_server), monkeypatch, bind_server_app_attr)


class _ToFakeVoyage:
    # ^ external provider HTTP boundary => server-managed default endpoint routed to the fake server
    def __init__(self, base_url: str, lease_root: Path) -> None:
        self._base = httpx.URL(base_url)
        self._lease_root = lease_root
        self.snapshot = ""
        self.held_during_send: List[bool] = []

    def create_sync_client(self, *, transport: Any = None, pooled: bool = False, **kw):
        outer = self

        class _Redirect(httpx.HTTPTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                from code_indexer.global_repos.snapshot_reader_lease import (
                    LeaseDirectoryAmbiguousError,
                    snapshot_has_live_reader,
                )

                try:
                    held = snapshot_has_live_reader(
                        outer.snapshot, lease_root=outer._lease_root
                    )
                except LeaseDirectoryAmbiguousError:
                    held = False
                outer.held_during_send.append(held)
                request.url = request.url.copy_with(
                    scheme=outer._base.scheme,
                    host=outer._base.host,
                    port=outer._base.port,
                )
                return super().handle_request(request)

        return httpx.Client(transport=_Redirect(), **kw)


def _total_sends(server: Any) -> int:
    return int(server.ledger.totals()["requests"])


def _sends(world: SimpleNamespace) -> int:
    return _total_sends(world.server) - int(world.sends_before)


def test_capability_ranks_visible_in_scope_memories_once(golden, tmp_path):
    with durable_embed_events(tmp_path / "events.db") as rows:
        ranked = golden.projection.rank_visible_memories(
            "example-user", QUERY_TEXT, ["example-repo-global"]
        )

    assert rows == [1]

    # ^ invariant 401 noise chunks score 1.0, above every memory; REPO_B_ID invisible; HIDDEN_ID hidden on the served branch
    assert [path for path, _ in ranked] == [
        f"memories/{MULTI_ID}.md",
        f"memories/{GLOBAL_ID}.md",
        f"memories/{REPO_A_ID}.md",
    ]
    assert ranked[0][1] == pytest.approx(1.0, abs=1e-6)
    assert ranked[1][1] == pytest.approx(0.8, abs=1e-6)
    assert _sends(golden) == 1
    # ^ invariant snapshot reader lease held during the send; held lease => cleanup never deletes the snapshot
    assert golden.factory.held_during_send == [True]


@contextlib.contextmanager
def _memory_section(golden: Any, values: Dict[str, object]) -> Iterator[None]:
    from cidx_sdk import FeatureContext
    from cidx_sdk.capabilities import ACCESS_PROJECTION, CONFIG
    from cidx_memory.server import runtime

    capabilities = {
        ACCESS_PROJECTION: golden.projection,
        CONFIG: SimpleNamespace(section=lambda: dict(values)),
    }
    context = SimpleNamespace(
        has_capability=lambda name: name in capabilities,
        capability=lambda name: capabilities[name],
    )
    # ^ why cast, not a full FeatureContext; runtime => reads only `has_capability` and `capability`
    runtime.CONTEXT.install(cast(FeatureContext, context))
    try:
        yield
    finally:
        runtime.CONTEXT.uninstall()


def _section_ids() -> List[Dict[str, object]]:
    from cidx_sdk import SearchAugmentRequest
    from cidx_memory.server import retrieval

    answered = retrieval.relevant_memories(
        SearchAugmentRequest(
            username="example-user",
            query_text=QUERY_TEXT,
            search_mode="semantic",
            limit=10,
            query_vector=(),
            reranker_status="disabled",
            repositories=("example-repo-global",),
        )
    )
    assert answered is not None
    return [dict(m) for m in answered]


def test_section_applies_floor_body_cap_and_live_scope(golden):
    # ^ invariant live file re-scoped after publish => dropped at hydration
    _memory(golden.root / "cidx-meta", REPO_A_ID, "repo", "other-repo")
    values: Dict[str, object] = {"memory_retrieval_max_body_chars": 5}
    answers = {}
    last: List[Dict[str, object]] = []
    try:
        ranked = golden.projection.rank_visible_memories(
            "example-user", QUERY_TEXT, ["example-repo-global"]
        )
        exact = dict(ranked)[f"memories/{GLOBAL_ID}.md"]
        with _memory_section(golden, values):
            for floor in (0.75, exact, 0.9):
                values["memory_voyage_min_score"] = floor
                last = _section_ids()
                answers[floor] = [m["memory_id"] for m in last]
    finally:
        _memories(golden.root / "cidx-meta")

    # ^ invariant REPO_A_ID score 0.8 => dropped by live scope only; GLOBAL_ID score 0.8 => dropped by the 0.9 floor only
    # ^ invariant score = floor => kept
    assert answers == {
        0.75: [MULTI_ID, GLOBAL_ID],
        exact: [MULTI_ID, GLOBAL_ID],
        0.9: [MULTI_ID],
    }
    body = str(last[0]["body"])
    assert (
        body.startswith("multi") and "memory-body" not in body and "truncated" in body
    )


def test_warm_search_lists_nothing_opens_only_the_shortlist_and_a_pointer_swap_changes_the_response(
    fresh_golden, monkeypatch
):
    import builtins
    import io

    from code_indexer.global_repos.alias_manager import AliasManager

    golden = fresh_golden
    first = golden.publish("v_1")
    second = golden.publish("v_2", point=False)
    os.remove(second / "memories" / f"{MULTI_ID}.md")
    cold_listed: List[str] = []
    cold_resolved: List[str] = []
    listed: List[str] = []
    resolved: List[str] = []
    opened: List[str] = []

    def traced(real: Any, into: List[str], caller: str = "") -> Any:
        def call(target: Any, *args: Any, **kwargs: Any) -> Any:
            if not caller or sys._getframe(1).f_globals.get("__name__") == caller:
                into.append(str(target))
            return real(target, *args, **kwargs)

        return call

    def tracing(patched: Any, into: List[str], paths: List[str]) -> None:
        for owner, name, sink, caller in (
            (os, "scandir", into, ""),
            (os, "listdir", into, ""),
            (os.path, "realpath", paths, lookup.__name__),
        ):
            patched.setattr(owner, name, traced(getattr(owner, name), sink, caller))

    with _memory_section(golden, {"memory_voyage_min_score": 0.0}):
        with monkeypatch.context() as patched:
            tracing(patched, cold_listed, cold_resolved)
            cold = _section_ids()
        # ^ invariant warm search => no directory listing; opened files = live files of returned memories; #2386
        with monkeypatch.context() as patched:
            tracing(patched, listed, resolved)
            for owner, name in ((builtins, "open"), (io, "open")):
                patched.setattr(owner, name, traced(getattr(owner, name), opened))
            warm = _section_ids()
        AliasManager(str(golden.root / "aliases")).swap_alias(
            CIDX_META_REPO_GLOBAL, str(second), str(first)
        )
        after = _section_ids()

    returned = [str(m["memory_id"]) for m in warm]
    assert warm == cold and MULTI_ID in returned
    # ^ invariant listings = one reader-lease directory lookup per acquire; catalog or memories listing => never
    assert [t for t in listed if "snapshot-reader-leases" not in t] == []
    # ^ invariant cold search => one memories/ listing; every search => one snapshot realpath
    cold_lists = [t for t in cold_listed if "snapshot-reader-leases" not in t]
    assert [Path(t).name for t in cold_lists] == ["memories"]
    assert len(cold_resolved) == 1 and len(resolved) == 1
    live_opens = [Path(t) for t in opened if "memories" in t]
    assert all(p.parent.parent.name == CIDX_META_REPO for p in live_opens)
    assert sorted(p.name for p in live_opens) == sorted(f"{m}.md" for m in returned)
    assert MULTI_ID not in [m["memory_id"] for m in after]


@pytest.mark.parametrize("shared_executor", [True, False])
def test_code_search_and_memory_lookup_share_one_send(
    golden, shared_executor, tmp_path
):
    from concurrent.futures import ThreadPoolExecutor

    from code_indexer.server.services.request_embedding_memo import (
        request_embedding_memo,
    )

    snapshot = golden.v1
    provider = lookup._catalog_provider(str(snapshot))
    store = FilesystemVectorStore(
        base_path=snapshot / ".code-indexer" / "index", project_root=snapshot
    )
    with durable_embed_events(tmp_path / "events.db") as rows:
        with ThreadPoolExecutor(max_workers=2) as pool, request_embedding_memo():
            store.search(
                QUERY_TEXT,
                provider,
                collection_name=VOYAGE_COLLECTION,
                limit=3,
                parallel_executor=pool if shared_executor else None,
            )
            assert golden.projection.rank_visible_memories(
                "example-user", QUERY_TEXT, []
            )

    assert _sends(golden) == 1 and rows == [1]


def test_unavailable_is_none_and_nothing_eligible_is_empty(
    fresh_golden, caplog, monkeypatch
):
    from code_indexer.global_repos.alias_manager import AliasManager
    from code_indexer.server.features import access_projection

    golden = fresh_golden

    def three_searches(projection: Any) -> List[Any]:
        return [
            projection.rank_visible_memories("example-user", QUERY_TEXT, [])
            for _ in range(3)
        ]

    # ^ invariant no published snapshot = fresh server until the first swap => INFO once per reason, never a WARNING per search (e2e log audit)
    with caplog.at_level("INFO", logger=access_projection.logger.name):
        assert three_searches(golden.projection) == [None] * 3
        AliasManager(str(golden.root / "aliases")).create_alias(
            CIDX_META_REPO_GLOBAL, str(golden.root / CIDX_META_REPO)
        )
        assert three_searches(golden.projection) == [None] * 3
    logged = [r for r in caplog.records if r.name == access_projection.logger.name]
    assert [r.levelname for r in logged] == ["INFO", "INFO"]
    assert len({r.getMessage() for r in logged}) == 2
    assert all(str(golden.root) not in r.getMessage() for r in logged)

    caplog.clear()
    unconfigured = access_projection.CoreAccessProjectionCapability(
        SimpleNamespace(
            state=SimpleNamespace(access_filtering_service=_Grants(["example-repo"]))
        )
    )
    with caplog.at_level("INFO", logger=access_projection.logger.name):
        assert three_searches(unconfigured) == [None] * 3
    assert [r.levelname for r in caplog.records] == ["WARNING"] * 3

    golden.publish("v_1")
    for name in (GLOBAL_ID, MULTI_ID, HIDDEN_ID):
        os.remove(
            golden.root / ".versioned" / "cidx-meta" / "v_1" / "memories" / f"{name}.md"
        )

    assert golden.projection.rank_visible_memories("example-user", QUERY_TEXT, []) == []
    assert _sends(golden) == 0

    # ^ invariant no memory file published => [] before the provider is built; missing provider key => no WARNING
    shutil.rmtree(golden.publish("v_2") / "memories")
    monkeypatch.delenv("VOYAGE_API_KEY")
    caplog.clear()
    with caplog.at_level("WARNING"):
        assert (
            golden.projection.rank_visible_memories("example-user", QUERY_TEXT, [])
            == []
        )
    assert [r.getMessage() for r in caplog.records] == []
    assert _sends(golden) == 0

    aliases = AliasManager(str(golden.root / "aliases"))
    versioned = golden.root / ".versioned" / CIDX_META_REPO
    caplog.clear()
    with caplog.at_level("WARNING"):
        # ^ invariant pointer to a missing snapshot root => unavailable, never a cached []
        aliases.create_alias(CIDX_META_REPO_GLOBAL, str(versioned / "v_9"))
        assert (
            golden.projection.rank_visible_memories("example-user", QUERY_TEXT, [])
            is None
        )
        # ^ invariant memory files published + provider cannot be built (no key) => unavailable
        aliases.create_alias(CIDX_META_REPO_GLOBAL, str(versioned / "v_1"))
        assert (
            golden.projection.rank_visible_memories("example-user", QUERY_TEXT, [])
            is None
        )
    reported = [
        r.getMessage()
        for r in caplog.records
        if r.name == access_projection.logger.name
    ]
    assert reported == [
        "Memory lookup unavailable (memory list unreadable); section omitted.",
        "Memory lookup unavailable (ValueError); section omitted.",
    ]
    assert sum("(ValueError)" in r.getMessage() for r in caplog.records) == 1
    assert _sends(golden) == 0
