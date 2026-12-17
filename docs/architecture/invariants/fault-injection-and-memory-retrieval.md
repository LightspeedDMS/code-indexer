# Fault Injection and Memory Retrieval Invariants

Index of all invariant groups: [README](README.md).

## Fault injection harness

Operator guide: [Fault Injection](../../server/fault-injection.md).

- Non-production only and off by default. Both switches are bootstrap keys in `config.json`:
  `fault_injection_enabled` and `fault_injection_nonprod_ack` (both `false`).
- Enabled without the acknowledgement, or enabled in production, logs CRITICAL and exits with status 1
  (`src/code_indexer/server/fault_injection/startup.py`).
- All outbound HTTP to embedding and reranking providers goes through `HttpClientFactory`
  (`src/code_indexer/server/fault_injection/http_client_factory.py`). Direct `httpx` client construction outside the
  factory is caught by `tests/unit/server/fault_injection/test_http_client_factory.py`.
- With fault injection on, the factory ignores pooling and gives every call a fresh client with the fault-injecting
  transport, so every scripted fault intercepts every call. See
  [Server Runtime Invariants](server-runtime.md#server-memory-and-pooling) for the pooled production client.

## Memory retrieval

Operator guide: [Memory Retrieval](../../server/memory-retrieval.md).

- A parallel pipeline on semantic and hybrid `search_code`, the cidx-memory feature's `relevant_memories` search
  section (`packages/features/cidx-memory/src/cidx_memory/server/{retrieval,memory_retrieval_pipeline}.py`, see
  [cidx-memory](../cidx-memory.md)): one `access_projection.rank_visible_memories` call
  (`server/services/memory_index_lookup.py`), score floors, live re-check (`access_projection.memory_admissible`),
  hydration, empty-state nudge.
- Eligible first, never a global HNSW window: the cidx-meta published snapshot is resolved once per request, its
  memory list (id, scope, repository, point ids present in the published `collection_meta.json` id mapping, the
  HNSW loaders' branch rule) is a per-process catalog (`query_path_cache.TTLCache`), and eligibility is decided
  from it, never from a per-search listing; the snapshot is held with a `SnapshotReaderLease` plus a QueryTracker
  ref for the whole lookup. A catalog that cannot be built, or a stored chunk that disagrees with it, makes the
  lookup unavailable, never an empty answer. Emptiness comes from the memory files, never the index: no memory
  file in the published snapshot => empty answer before the embedding provider is built (per-snapshot cached
  name list, also read by the catalog build, so one listing per snapshot; index not read, nudge, no WARNING); a
  pointer whose snapshot directory is missing when its names are listed => unavailable, never empty (a cached
  entry is not re-checked: published snapshots are immutable and cleanup never removes the current alias target
  or a leased snapshot); memory files + any missing or malformed index state => unavailable; a memory file whose points are not in the published index => left out,
  like a branch-hidden one, until the next publish covers it; no published snapshot => unavailable, logged at INFO
  once per reason per access projection, one per feature per worker process
  (`access_projection._UnavailableReporter`). Cache key,
  bound, rebuild and retry rules: operator guide
  [Pipeline step 1](../../server/memory-retrieval.md#pipeline). Only memories visible to the caller AND in the
  search scope are scored. Nothing eligible => no embedding. The search handler is a sync `def` run off the event
  loop.
- Runs on every semantic/hybrid `search_code` path (`-global`, activated, omni / list / wildcard), once per
  request; memories are scoped to the golden repositories this execution ANSWERED
  (`server/services/searched_scope.py`, recorded by the per-repository search loops; skipped, failed and
  budget-stopped targets excluded, zero-hit ones included), passed as `SearchAugmentRequest.repositories`:
  `global` always, `repo`/`file` only when they name a searched repository. The lookup embeds with the catalog
  collection's provider through `coalesced_query_embedding`; the request memo
  (`server/services/request_embedding_memo.py`, opened in `search_code`) makes that at most one provider send per
  provider configuration per request, shared with the code search and every omni repository (the fan-out copies
  the context per repository). The Cohere floor judges only items that carry a `rerank_score` (memories are
  never reranked).
- Kill switch: the runtime setting `feature_settings.memory.memory_retrieval_enabled`, read on each request.
- Memory files are confined to the memories directory with `Path.relative_to()`; memory ids are validated.
- A candidate that cannot be hydrated (unreadable, unparsable, whole file over 1 MiB, checked before parsing) is
  skipped with a WARNING; hydration reads at most `2 x min(limit, 100)` files, judges them with grants resolved
  once per request, and never raises into the search. A composite repository embeds once per component
  `cidx query` subprocess (not shared by the request memo).
- The returned `title` and `body` come from that one live read, after the grant re-check
  (`memory_retrieval_pipeline.compose_title_and_body`): the memory store keeps `summary`, `body` and `evidence` in
  the front matter and leaves the markdown section blank, so the markdown section alone is never the memory's text.
  A missing or wrongly typed value is skipped, never raised. Both fields go through `truncate_body`.
