---
name: search_code
category: search
required_permission: query_repos
tl_dr: Search code using pre-built indexes.
slim_description: "Search indexed repositories using semantic, full-text, hybrid, or regex modes with multi-repo wildcards, language/path filtering, and optional reranking."
inputSchema:
  type: object
  properties:
    query_text:
      type: string
      description: 'Search query text.'
    repository_alias:
      oneOf:
      - type: string
      - type: array
        items:
          type: string
      description: 'Repository alias(es) to search. String for single repo, array for multi-repo, or a wildcard pattern
        (e.g. ''*-global'', ''backend-*-global'').'
    aggregation_mode:
      type: string
      enum:
      - global
      - per_repo
      default: global
      description: 'Multi-repo aggregation. ''global'' (default): top N by score across all repos. ''per_repo'': distributes
        N evenly across repos.'
    exclude_patterns:
      type: array
      items:
        type: string
      description: Regex patterns to exclude repositories from omni-search.
    limit:
      type: integer
      description: 'Maximum number of results.'
      default: 10
      minimum: 1
      maximum: 100
    min_score:
      type: number
      description: 'Minimum similarity score (0-1). Results scoring below it are dropped. When the field is not sent, the
        server applies 0.3 to a single-repository search and no threshold to a multi-repository search (array or wildcard
        repository_alias).'
      default: 0.5
      minimum: 0
      maximum: 1
    search_mode:
      type: string
      description: 'Search mode: ''semantic'' for conceptual queries, ''fts'' for exact text/identifiers, ''hybrid'' runs both
        in parallel and merges via Reciprocal Rank Fusion (common hits ranked highest). Default: semantic. FTS multi-term queries
        use AND semantics (all terms must match).'
      enum:
      - semantic
      - fts
      - hybrid
      default: semantic
    language:
      type: string
      description: 'Filter by programming language name or extension (e.g., ''python'', ''py'', ''js'', ''typescript'').'
    exclude_language:
      type: string
      description: Exclude files of specified language.
    path_filter:
      type: string
      description: 'Filter by file path using glob syntax (e.g., ''*/tests/*'', ''*/src/**/*.py''). Supports *, **, ?, [seq].'
    exclude_path:
      type: string
      description: 'Exclude files matching glob pattern (e.g., ''**/node_modules/**'', ''**/package-lock.json''). Comma-separate
        multiple patterns.'
    file_extensions:
      type: array
      items:
        type: string
      description: 'Keep only files with one of these extensions (a list, e.g., [''py'', ''.js'']), in semantic, fts
        and hybrid modes. Case-insensitive, leading dot optional, several values OR-ed; files without an extension
        never match; intersected with language when both are given. A non-list, an empty value, or one containing
        ''.'' or ''/'' after the optional leading dot, is rejected. Bounds: full-text search inspects at most
        50 x limit hits per repository; semantic search filters inside the vector store over the first 400
        candidates for the query (one store query per repository); once the query''s time budget (80% of the handler
        timeout) has run out, no further repository search starts. If a bound stops the search first, fewer than limit
        results may be returned (never a non-matching one; logged at INFO on the server).'
    accuracy:
      type: string
      enum:
      - fast
      - balanced
      - high
      default: balanced
      description: 'Search precision: ''fast'', ''balanced'' (default), ''high''.'
    time_range:
      type: string
      description: 'Time range filter (format: YYYY-MM-DD..YYYY-MM-DD). Requires temporal index (cidx index --index-commits).
        Check enable_temporal via repository_status.'
    time_range_all:
      type: boolean
      default: false
      description: Search all git history. Requires temporal index.
    at_commit:
      type: string
      description: 'Code state at specific commit hash or ref (e.g., ''abc123'', ''HEAD~5''). Point-in-time scoping: results
        are restricted to commits at or before the resolved commit. Requires temporal index. An unresolvable ref/hash
        returns an error.'
    case_sensitive:
      type: boolean
      default: false
      description: Case-sensitive FTS matching. Only for fts/hybrid modes.
    fuzzy:
      type: boolean
      default: false
      description: Fuzzy matching with edit distance 1 (typo tolerance). Only for fts/hybrid. Incompatible with regex=true.
    edit_distance:
      type: integer
      default: 0
      minimum: 0
      maximum: 3
      description: Fuzzy tolerance 0-3 (0=exact). Only for fts/hybrid.
    snippet_lines:
      type: integer
      default: 5
      minimum: 0
      maximum: 50
      description: Context lines around FTS matches (0=list only, 1-50). Only for fts/hybrid.
    regex:
      type: boolean
      default: false
      description: Interpret query as regex pattern. Only for fts/hybrid. Incompatible with fuzzy=true. FTS regex is term-level and case-INSENSITIVE (matches lowercased single tokens); anchors (^ $) and word boundaries (\b) are not supported and it cannot match across whitespace. Use lowercase token patterns; an unsupported construct returns HTTP 400.
    diff_type:
      type: string
      description: Filter temporal results by diff type (added/modified/deleted/renamed/binary). Comma-separate multiple.
    author:
      type: string
      description: Filter temporal results by commit author name or email.
    chunk_type:
      type: string
      enum:
      - commit_message
      - commit_diff
      description: 'Filter temporal results: ''commit_message'' or ''commit_diff''.'
    temporal_embedder:
      type: string
      description: 'Explicit temporal embedder override (e.g. ''embed-v4.0''). Omit to use temporal.active_embedder. An override
        naming an embedder with no indexed collections returns an empty/typed result -- it never silently falls back to
        active_embedder. Requires a temporal query (time_range, time_range_all, or at_commit).'
    query_strategy:
      type: string
      enum:
      - primary_only
      - failover
      - parallel
      - specific
      description: 'Query strategy: primary_only, failover (switch on failure — API error or timeout, not empty results),
        parallel (score fusion across both providers), specific (use one named provider). When both VoyageAI and Cohere
        embedding providers are configured, the default strategy is automatically ''parallel'' with ''rrf'' fusion. Pass
        query_strategy=''primary_only'' to override and use only the primary provider.'
    score_fusion:
      type: string
      enum:
      - rrf
      - multiply
      - average
      description: "Score fusion method for parallel strategy (default: rrf). 'rrf' (Reciprocal Rank Fusion): rank-position-based,\
        \ immune to score-scale differences between providers. 'multiply'/'average': raw score arithmetic."
    preferred_provider:
      type: string
      enum:
      - voyage-ai
      - cohere
      description: 'Embedding provider to use when query_strategy=''specific''. Required for specific
        strategy; ignored for all other strategies.'
    response_format:
      type: string
      enum:
      - flat
      - grouped
      default: flat
      description: 'Multi-repo result format. ''flat'' (default): single array with source_repo field per result. ''grouped'':
        results organized under results_by_repo by repository.'
    rerank_query:
      type: string
      description: 'Query for cross-encoder reranking. When set, the server overfetches additional candidates, reranks them for the selected search mode, and returns up to limit results. Leave empty to preserve the default retrieval order.'
    rerank_instruction:
      type: string
      description: 'Optional instruction prefix for the reranker (e.g. ''Find implementation, not tests''). Has no effect without rerank_query. Steers ranking only; does not widen recall.'
    no_embedding_cache_shortcut:
      type: boolean
      default: false
      description: 'When true, skip the query-embedding cache read for this request (the write still occurs so future requests benefit). Use for freshness-critical searches where a cached embedding might not reflect the current query intent.'
  required:
  - query_text
outputSchema:
  type: object
  properties:
    success:
      type: boolean
      description: Whether the search operation succeeded
    results:
      type: object
      description: Search results (present when success=True)
      properties:
        results:
          type: array
          description: Array of code search results
          items:
            type: object
            properties:
              file_path:
                type: string
                description: Relative path to file. For a composite repository it is '<component>/<path>', while path_filter
                  and exclude_path stay relative to each component.
              line_number:
                type: integer
                description: Line number where match found
              code_snippet:
                type: string
                description: Code snippet containing match
              similarity_score:
                type: number
                description: Semantic similarity score (0.0-1.0)
              repository_alias:
                type: string
                description: Repository where result found
              source_repo:
                type:
                - string
                - 'null'
                description: Component repository name for composite repositories. Null for single repositories. Indicates
                  which repo in a composite this result came from.
              source_provider:
                type: string
                description: 'Embedding provider that served this result. Values: ''voyage-ai'', ''cohere'',
                  ''fused'' (parallel strategy), ''primary'' (primary_only default). Always present.'
              fusion_score:
                type:
                - number
                - 'null'
                description: 'Fused score computed by the score fusion algorithm (e.g., RRF). Present when
                  query_strategy=''parallel''. Reflects ranking order; do not compare directly to similarity_score.'
              contributing_providers:
                type:
                - array
                - 'null'
                description: 'Sorted list of embedding providers that contributed this result (e.g., [''cohere'',
                  ''voyage-ai'']). Present when query_strategy=''parallel''. A result from only one provider
                  will list just that provider.'
                items:
                  type: string
              match_text:
                type:
                - string
                - 'null'
                description: Exact matched text from FTS engine. Only present in FTS and hybrid search modes for
                  FTS-originated results. Null or absent for pure semantic results.
              content_unavailable:
                type: boolean
                description: Present and true only when the matched chunk's content could not be read from the
                  working tree or git (code_snippet is then empty). Absent for normal results.
              file_last_modified:
                type:
                - number
                - 'null'
                description: Unix timestamp when file last modified (null if stat failed)
              indexed_timestamp:
                type:
                - number
                - 'null'
                description: Unix timestamp when file was indexed (null if not available)
              temporal_context:
                type:
                - object
                - 'null'
                description: Temporal metadata for time-range queries (null for non-temporal queries)
                properties:
                  first_seen:
                    type: string
                    description: ISO timestamp when code first appeared
                  last_seen:
                    type: string
                    description: ISO timestamp when code last modified
                  commit_count:
                    type: integer
                    description: Number of commits affecting this code
                  commits:
                    type: array
                    description: List of commits affecting this code
                    items:
                      type: object
        total_results:
          type: integer
          description: Total number of results returned
        query_metadata:
          type: object
          description: Query execution metadata
          properties:
            query_text:
              type: string
              description: Original query text
            execution_time_ms:
              type: integer
              description: Query execution time in milliseconds
            repositories_searched:
              type: integer
              description: Number of repositories searched
            timeout_occurred:
              type: boolean
              description: Whether query timed out
            reranker_used:
              type: boolean
              description: Whether cross-encoder reranking was actually applied
            reranker_provider:
              type:
              - string
              - 'null'
              description: Provider that performed reranking ('voyage', 'cohere'), or null when reranking was not used
            rerank_time_ms:
              type: integer
              description: Time spent in the reranking stage in milliseconds
            effective_search_mode:
              type: string
              description: "AC7 (Bug #1202): The search mode that actually ran for this request (e.g. 'fts', 'semantic', 'hybrid'). Echoes the requested search_mode. Present on all non-omni single-repo requests."
            effective_query_strategy:
              type: string
              description: "AC7 (Bug #1202): The query strategy that actually ran (e.g. 'primary_only', 'parallel', 'failover'). On dual-provider repos with search_mode='fts' or 'hybrid', this will be 'primary_only' (the auto-parallel default does NOT fire for non-semantic modes). Present on all non-omni single-repo requests."
            preview_size_chars:
              type: integer
              description: "AC4 (Bug #1202): The payload preview threshold in characters applied to fts/hybrid results. Code snippets and match_text fields larger than this value are stored in the payload cache and replaced with snippet_preview + snippet_cache_handle. Use snippet_lines=0 for list-first mode to avoid large snippet payloads. Only present for fts/hybrid search modes when payload cache is active."
            rows_capped:
              type: integer
              description: "AC4 (Bug #1202): Number of result rows where at least one field (code_snippet or match_text) exceeded preview_size_chars and was truncated. 0 means all fields fit within the threshold. Only present for fts/hybrid search modes when payload cache is active."
            relevant_memories:
              type: array
              description: "Shared memories relevant to the query (semantic and hybrid modes only): memories you may see that are scope 'global' or name a repository this search answered, highest similarity first, each with memory_id, hnsw_score, title (the memory's summary) and body (its text, then its evidence as file:lines, file or commit entries); title and body are capped. When none qualifies, one entry with memory_id '__empty_nudge__' and is_nudge true invites you to create one. Omitted when memory retrieval is disabled or the memory lookup is unavailable (no published catalog index); FTS, regex and temporal searches never carry it."
              items:
                type: object
    error:
      type: string
      description: Error message (present when success=False)
  required:
  - success
---

MANDATORY REPOSITORY DISCOVERY - READ THIS FIRST:
If user does NOT explicitly specify a repository, you MUST:
1. ALWAYS search cidx-meta-global FIRST: search_code('topic', repository_alias='cidx-meta-global', limit=5)
2. cidx-meta-global contains AI-generated descriptions of every other repository on this server
3. INTERPRETING RESULTS: file_path='auth-service.md' means auth-service-global is relevant. Rule: strip '.md', append '-global' to get the searchable alias
4. DEPENDENCY MAP RESULTS: file_path='dependency-map/authentication.md' describes cross-repo relationships in that domain. These results are especially valuable when the topic spans multiple repos or you need architectural context. Read the snippet -- it lists participating repos, their roles, and how they interact. Then search those repos together using repository_alias as an array
5. THEN search the identified repo(s) for actual code: search_code('topic', repository_alias='auth-service-global', limit=10)
6. IF cidx-meta-global NOT FOUND: fall back to list_global_repos() and search candidates directly

Skip discovery ONLY when user explicitly names a repository (e.g., "search in backend-global").

REPOSITORY SELECTION:
1. User specified exact repo? -> Search directly
2. User mentioned topic WITHOUT repo? -> cidx-meta-global discovery (MANDATORY)
3. Cross-repo comparison? -> repository_alias as array + aggregation_mode='per_repo'
4. Best matches anywhere? -> repository_alias as array + aggregation_mode='global'

SEARCH MODE: 'authentication logic' (concept) -> semantic | 'def authenticate_user' (exact) -> fts | unsure -> hybrid (runs both, merges via RRF - common hits ranked highest)

FTS MULTI-TERM: a multi-term fts query (e.g. 'authenticate user') requires ALL terms to match (AND semantics); single-term queries match normally. For OR semantics, use separate queries or regex mode with the '|' operator (e.g. 'term1|term2').

RERANKING SMELL TEST: query_text is 2+ words and search_mode is semantic or hybrid? Add rerank_query. Write query_text short for retrieval, write rerank_query long for precision. Skipping reranking on a conceptual query typically costs 2-4 additional searches to find the right result; reranking adds ~200-500ms but is almost always cheaper than re-searching.

SKIP RERANKING ONLY WHEN: exact single-identifier lookup (e.g., fts for 'def authenticate_user') | result set <= 3 | chronological/positional order matters more than relevance

STANDARD CALL TEMPLATE:
  query_text:          [short: 1-4 keywords for retrieval]
  search_mode:         [semantic|fts|hybrid]
  repository_alias:    [target repo]
  limit:               [start at 5]
  rerank_query:        [FILL THIS IN — verbose sentence describing your ideal result]
  rerank_instruction:  [FILL THIS IN — what to deprioritize, e.g., "Focus on implementation, not tests"]

CRITICAL: Semantic search finds code by MEANING, not exact text. Results are APPROXIMATE. For exhaustive exact-text results, use FTS mode or regex_search tool.

LIMIT BEHAVIOR: limit=10 with 3 repos in 'global' mode may return 7+3+0=10. In 'per_repo' mode returns 4+3+3=10 (NOT 30 - per_repo does NOT multiply the limit).

PERFORMANCE: Start with limit=5. Each result consumes tokens proportional to code snippet size. Large fields may be truncated to snippet_preview + snippet_cache_handle (use get_cached_content to retrieve full content). Only increase limit if initial results are insufficient -- high limits (>20) can rapidly consume the context window.

PARALLEL QUERY STRATEGY: with query_strategy='parallel', each result additionally carries contributing_providers (list of providers that ranked it) and fusion_score (rank-derived combined score) alongside the raw similarity_score. 'rrf' score_fusion is the recommended default because VoyageAI and Cohere calibrate scores differently; 'multiply'/'average' are only meaningful when both providers produce comparably calibrated scores on the same corpus.

EXAMPLE (standard call with reranking):
search_code('authentication logic', repository_alias='backend-global', search_mode='semantic', limit=5,
            rerank_query='production code implementing user authentication flow',
            rerank_instruction='Focus on implementation, not tests or config')

### Reranking

DEFAULT: Use reranking. Skip it only for exact identifier lookups, result sets <= 3, or when retrieval order already matches intent.

**Mental model — two-query pattern**: Use `query_text` (short, 1-4 keywords) to retrieve candidates; use `rerank_query` (verbose natural language sentence) to pick the best ordering. These serve different purposes and should be written differently.

- **rerank_query** = WHAT you want ranked highest. Write a detailed sentence describing your ideal result. The cross-encoder reads both this and each result snippet to score relevance. Cost: ~200-500ms latency. Benefit: saves 2-4 follow-up searches when the query is conceptual.
- **rerank_instruction** = WHAT to deprioritize. Steer the reranker away from noise. Example: "Focus on production implementation, not test fixtures or mock helpers". Has no effect without rerank_query.

Add rerank_query proactively (even without explicit user request) when:
- The user's intent is conceptual or multi-faceted (not a simple identifier lookup)
- The result set will likely be >5 candidates where ordering matters
- The base retrieval order does not match what the user actually wants on top

What reranking does NOT do: Reranking only reorders the candidate set already retrieved. It cannot recover a file the base query missed. Quality depends on the initial candidate pool.

Returned telemetry: reranker_used, reranker_provider, rerank_time_ms. If providers are unavailable or all attempts fail, the tool falls back to base retrieval order.

#### Examples

**Finding login implementation:**
```json
{
  "query_text": "login authentication",
  "rerank_query": "function that validates user credentials and creates a session on successful login",
  "rerank_instruction": "Focus on implementation, not test fixtures",
  "repository_alias": "backend-global",
  "limit": 10
}
```

**Hybrid/FTS with semantic prioritization:**
```json
{
  "query_text": "authenticate session token",
  "search_mode": "hybrid",
  "rerank_query": "production code that validates a session token and rejects expired or malformed credentials",
  "repository_alias": "backend-global",
  "limit": 10
}
```

**Intentional opt-out (exact identifier lookup):**
```json
{
  "query_text": "authenticate_user",
  "search_mode": "fts",
  "repository_alias": "backend-global",
  "limit": 10
}
```
