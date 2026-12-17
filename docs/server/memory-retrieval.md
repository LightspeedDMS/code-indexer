# Memory Retrieval

How the server attaches stored technical memories to semantic search results, which settings control it, and what
it logs.

Memory retrieval is part of the `cidx-memory` feature add-on (modular phase 4f): it runs only while `"memory"` is
in `enabled_features` ([cidx-memory](../architecture/cidx-memory.md)).

Code: `packages/features/cidx-memory/src/cidx_memory/server/retrieval.py` (the `relevant_memories` search section
`search_code` hands its results to) and `memory_retrieval_pipeline.py` (floors, body cap, nudge) next to it; the
lookup itself is core work, reached through the `access_projection` capability
(`src/code_indexer/server/features/access_projection.py`, `rank_visible_memories` and `memory_admissible`) and
implemented in `src/code_indexer/server/services/memory_index_lookup.py`. The core calls the section through
`server/features/search_augmenters.py`.

## What it does

Technical memories are Markdown files created with the MCP tools `create_memory`, `edit_memory` and
`delete_memory`. They live in the shared memory store of the `cidx-meta` repository
(`<golden-repos dir>/cidx-meta/memories/<id>.md`) and are indexed with the rest of that repository.

When an MCP `search_code` call runs a semantic or hybrid search, the server also looks up memories similar to the
query and returns them in `query_metadata.relevant_memories` of the same response, whatever the repository
argument names: a `-global` repository, an activated repository, or several repositories (a list or a wildcard
pattern). A multi-repository search runs the lookup once for the whole request, not once per repository. Clients
get relevant memories without any client-side hook.

The memories returned are the ones that belong to the search:

- `global` memories, for a search of any repository;
- `repo` and `file` memories whose `referenced_repo` names a searched repository. The searched repositories are
  the golden repositories this search actually answered from (an activated repository counts as the golden
  repository it was activated from; a repository that answered with zero hits counts; one that was skipped,
  failed or was not started because the time budget ran out does not), never the raw request aliases.

A memory of repository A is therefore never returned for a search limited to repository B.

It does not run for:

- `search_mode` `fts` or `regex`, or temporal queries;
- the `regex_search` tool;
- REST `/api/query`.

The lookup is **on by default** while the feature is enabled.

## Pipeline

For a qualifying request, after the code search and its reranking:

1. **Eligible memories.** The lookup reads the `cidx-meta` repository's published snapshot (resolved once per
   request) and keeps only the memories the caller may see (`global` memories for everyone, `repo` and `file`
   memories for callers granted their repository, every memory for admins) and that belong to the search (see
   [What it does](#what-it-does)). The list of memories of a snapshot (id, scope, repository, and the ids and
   locations of its indexed points; never the vectors) is cached per process, keyed by the snapshot's resolved
   path and the collection, in at most 4 entries (failed builds included) with the least recently used evicted;
   a successful entry has no time-based expiry. A lookup that finds no cached entry (a new snapshot or collection,
   an evicted entry, a restarted process) builds it: one listing of the memories directory and one frontmatter
   read per memory file, on the search's worker thread, never the event loop. While the entry stays cached,
   eligibility is decided from it without listing the directory or reading memory files (step 4 still reads the
   live front matter of the memories it returns). Only memories whose points are visible in the snapshot's
   published index are listed, the same branch rule the code search applies. A memory file whose points are not in
   the published index (for example one written while a refresh was publishing) is left out the same way, like a
   branch-hidden one, until the next publish covers it; a memory created after the last publish is not in that
   snapshot at all. The snapshot is held with a reader lease for the whole lookup, renewed
   every 40 seconds while held; a renewal that fails is logged at WARNING, and the lease then lapses 120 seconds
   after its last renewal, after which cleanup may remove the snapshot. If the list cannot be built (missing or
   malformed `collection_meta.json` id mapping, for the sharded layout a missing `path_index.bin` or
   `id_index.bin`, or an unreadable memory file), the lookup is unavailable; the failed build stays cached and
   the first lookup at or after 60 seconds builds again (an evicted failure is rebuilt by the next lookup; no
   retry is scheduled). Emptiness is decided from the memory files, never from the index: a published snapshot
   with no memory file (no `memories/` directory, or one with no `<32 hex>.md` file) is not a failure: the
   lookup returns an empty list without building the embedding provider or reading the index (a provider that
   could not be built, for example one with no API key, logs nothing), and the response carries the nudge of
   step 7 with no WARNING. The memory file names of a snapshot are cached the same way (keyed by the snapshot's
   resolved path alone, at most 4 entries, failures retried after 60 seconds), so this check lists nothing while
   the entry stays cached; the list build above takes its names from this entry, so a cold lookup lists the
   directory once. A `memories/` directory that cannot be listed (any error other than "does not exist") is a
   failed build, and so is an alias pointer whose snapshot directory itself does not exist when its names are
   listed (the lookup is unavailable, never empty). A published snapshot is immutable and cleanup never removes
   the current alias target or a leased snapshot, so a cached entry is not re-checked against the disk. When the
   snapshot holds at least one memory file, any missing or malformed index state
   makes the lookup unavailable, never empty. A stored chunk read during ranking whose id or path disagrees with
   the list makes that request's lookup unavailable; this check is not remembered. No published snapshot (the
   `cidx-meta-global` alias pointer is missing, or does not point to a published versioned snapshot, as on a new
   server before the first catalog refresh) also makes the lookup unavailable; that state is logged at INFO at
   most once per reason by each access projection (the feature registry builds one per feature in each server
   worker process, and only the memory feature runs this lookup), not at WARNING per search.
2. **Ranking.** If no memory is eligible, nothing is embedded and the response carries the nudge entry of step 7.
   Otherwise the query is embedded with the provider of the indexed `cidx-meta` collection and only the eligible
   memories' stored vectors are scored. Within one request the query is embedded at most once per provider
   configuration, so the code search and the memory lookup share one provider call when they use the same
   configuration. A composite repository is searched by one `cidx query` process per component, each of which
   embeds the query itself; those calls are not shared. `no_embedding_cache_shortcut` applies to the memory
   lookup's embedding too. The best `max(20, limit x memory_retrieval_k_multiplier)` (at most 200) are kept, where `limit`
   is the search's `limit` parameter.
3. **Voyage floor.** Memories with a similarity below `memory_voyage_min_score` are dropped (a memory at the
   threshold is kept). The rest are sorted by similarity, highest first.
4. **Live check.** Kept memories are read in order, each file once, and its current front matter is checked
   again against the caller's grants (resolved once per request): a memory deleted, re-scoped or no longer
   visible since the snapshot was published is dropped. A file larger than 1 MiB (the whole file, checked before
   it is parsed) or one that cannot be read or parsed is skipped with a WARNING. At most `limit` memories (and
   never more than 100) are returned, and reading stops after `2 x min(limit, 100)` files.
5. **Title and body.** Both are composed from the file read in step 4, so an edited memory shows its new text at
   once, before the next publish. The title is the front matter `summary`. The body is the memory's text (the
   markdown section, or the front matter `body` when that section is blank, as in memories written by the tools)
   followed by an `Evidence:` list with one `- <file>:<lines>` or `- commit <id>` line per entry, for at most the
   first 10 entries (the limit the memory tools enforce on write). A missing or wrongly typed value in a
   hand-edited file is left out; a file entry without usable lines is listed as `- <file>`. A title or
   body longer than `memory_retrieval_max_body_chars` is cut there, and the marker `[...truncated]` is added after
   the cut text; the marker is not counted in the cap. A lone surrogate (an invalid Unicode escape such as
   `"\ud800"`) is returned as U+FFFD, so the answer stays valid JSON text.
6. **Cohere floor.** Only a memory that carries a `rerank_score` is judged against `memory_cohere_min_score`; one
   without it is kept. Memories are not sent to the reranker, so a search with `rerank_query` keeps its memories.
7. **Empty result.** Only if no memory survives, `relevant_memories` holds one entry with `memory_id`
   `__empty_nudge__`, `is_nudge: true`, and a body that suggests recording a memory; a response with real memories
   never carries it. The text comes from
   `packages/features/cidx-memory/src/cidx_memory/server/prompts/memory_empty_nudge.md`.

Each returned entry carries `memory_id`, `title` and `body` (step 5), and `hnsw_score` (the similarity of step 2).

When the lookup cannot run (no published `cidx-meta` snapshot, no or incomplete index, or the embedding failed),
the response has no `relevant_memories`; a WARNING is logged, except for no published snapshot, which is logged
at INFO once per reason by each access projection (see [Pipeline](#pipeline) step 1).

Memories come from the shared store; they are not partitioned by user.

## Settings

Runtime settings in the server database, the memory feature's config section `feature_settings.memory` (not
`config.json`). A `memory_retrieval_config` stored before the move is moved into the section on load:

| Setting | Default | Meaning |
|---------|---------|---------|
| `memory_retrieval_enabled` | `true` | Master switch. When `false`, no lookup runs and `relevant_memories` is absent |
| `memory_voyage_min_score` | `0.5` | Similarity floor of step 3 |
| `memory_cohere_min_score` | `0.4` | Rerank-score floor of step 6 |
| `memory_retrieval_k_multiplier` | `5` | Ranking pool multiplier of step 2 (positive integer) |
| `memory_retrieval_max_body_chars` | `2000` | Length cap of step 5, applied to the title and to the body with its evidence (positive integer) |

The settings are read on every request. They are edited in the Feature Settings block of the Web UI
Configuration page (or `PUT /api/admin/features/memory/config`) while the feature is enabled; the multiplier and
body cap must be at least 1, the floors between 0 and 1.

### Tuning the floors

- Unrelated memories appear: raise `memory_voyage_min_score`.
- Relevant memories are missing: lower it.

`memory_cohere_min_score` has an effect only through step 6 above, on memories that carry a `rerank_score`.

## Log messages

| Level | Message begins with | Meaning |
|-------|---------------------|---------|
| INFO | `Memory lookup unavailable (no published catalog snapshot)` or `(catalog pointer is not a published snapshot)` | No published `cidx-meta` snapshot yet; logged once per reason by each access projection (one per feature per worker process); no `relevant_memories` |
| WARNING | `Memory lookup unavailable` | The lookup could not run (no or incomplete index, embedding failed); no `relevant_memories` for this request |
| WARNING | `memory catalog build failed (<Type>)` | The memory list of a snapshot could not be built; see [Pipeline](#pipeline) step 1 for when it is built again |
| WARNING | `Could not renew a snapshot reader lease (<Type>)` | A held snapshot's reader lease was not renewed; retried at the next renewal, and the lease lapses 120 seconds after its last renewal |
| WARNING | `Memory retrieval: settings unreadable` | The feature settings could not be read; skipped for this request |
| WARNING | `Memory retrieval: access projection unavailable` | The core capability is missing; no `relevant_memories` |
| WARNING | `Memory <id> skipped: unreadable` | The memory file could not be read or parsed, or is over 1 MiB (`MemoryFileTooLargeError`); skipped |
