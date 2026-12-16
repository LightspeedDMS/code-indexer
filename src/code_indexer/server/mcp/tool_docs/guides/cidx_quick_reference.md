---
name: cidx_quick_reference
category: guides
required_permission: query_repos
tl_dr: Get quick reference for CIDX MCP tools with decision guidance.
slim_description: "Dynamic quick-reference for CIDX MCP tools, filterable by category or resolved to a single tool."
inputSchema:
  type: object
  properties:
    tool:
      type:
      - string
      - 'null'
      default: null
      description: 'Optional tool name. When present, returns the full documentation body for that specific tool. Takes precedence
        over category - when tool is set, category is ignored. Returns error if tool name not found.'
    category:
      type:
      - string
      - 'null'
      enum:
      - admin
      - cicd
      - depmap
      - files
      - git
      - guides
      - memory
      - repos
      - scip
      - search
      - ssh
      - tracing
      - null
      default: null
      description: 'Optional category filter. null/omitted returns all tools. Ignored when tool parameter is present. Options: admin,
        cicd, depmap, files, git, guides, memory, repos, scip, search, ssh, tracing.'
  required: []
outputSchema:
  type: object
  properties:
    success:
      type: boolean
      description: Whether the operation succeeded
    server_identity:
      type: string
      description: Identity line, e.g. "This server is CIDX (a.k.a. <display_name>)."
    total_tools:
      type: integer
      description: Total number of tools returned
    category_filter:
      type: string
      description: Category filter applied. Omitted entirely from the response when no filter was requested.
    tools_by_category:
      type: object
      description: Tools grouped by category name. Each key is a category (e.g. "search", "git"); each value is an array of tool summaries.
      additionalProperties:
        type: array
        items:
          type: object
          properties:
            name:
              type: string
              description: Tool name
            tl_dr:
              type: string
              description: Truncated (max 30 chars) TL;DR summary from tool frontmatter
          required:
          - name
          - tl_dr
    discovery:
      type: string
      description: Compact reminder of the cidx-meta-global cross-repo discovery workflow
    dependency_map:
      type: string
      description: Optional dependency-map index section, present only when a dependency-map directory exists for this server
    langfuse_trace_search:
      type: string
      description: Optional Langfuse trace-search guidance section, present only when Langfuse pull is enabled
    error:
      type: string
      description: Error message if operation failed
  required:
  - success
  - total_tools
  - tools_by_category
---

Quick reference card for CIDX tools with decision guidance. Returns dynamic content based on optional category filter.

REPOSITORY DISCOVERY (cidx-meta-global):
cidx-meta-global is a synthetic repository that contains AI-generated markdown descriptions of every other repository registered on this server. Each file in cidx-meta-global is named after a repository (e.g., 'auth-service.md' describes the auth-service-global repository). It also contains a dependency-map/ subdirectory with cross-repository architectural analysis organized by domain.

WHEN TO USE: Before searching for code when you don't know which repository contains the topic. Skip only when the user explicitly names a repository.

DISCOVERY WORKFLOW:
1. search_code(query_text='your topic', repository_alias='cidx-meta-global', limit=5) -- find relevant repos
2. Results will have file_path like 'auth-service.md' or 'dependency-map/authentication.md'
3. For repo description files: strip '.md' from file_path and append '-global' to get the repository alias (e.g., 'auth-service.md' -> 'auth-service-global')
4. For dependency-map files: read the content to find which repos participate in that domain
5. search_code(query_text='your topic', repository_alias='auth-service-global', limit=10) -- search the identified repo

DEPENDENCY MAP (cidx-meta-global/dependency-map/):
When you don't know which repository to search -- or when a topic spans multiple repos -- the dependency map is your best starting point. It contains domain-level architectural analysis that maps which repositories participate in each domain and how they interact (shared APIs, data flows, integration points).

TWO TYPES OF cidx-meta-global RESULTS:
- Repo description files (e.g., 'auth-service.md'): What a SINGLE repository contains. Use when your topic is likely contained in one repo.
- Dependency-map files (e.g., 'dependency-map/authentication.md'): How MULTIPLE repositories collaborate in a domain. Use when your topic crosses repo boundaries, you need architectural context, or you don't know where to start.

DEPENDENCY MAP WORKFLOW:
1. search_code(query_text='your topic', repository_alias='cidx-meta-global', limit=5)
2. If results include dependency-map/ files, read the snippet -- it lists participating repos and their roles
3. Search the identified repos together: search_code(query_text='topic', repository_alias=['repo1-global','repo2-global'], aggregation_mode='per_repo')

IF cidx-meta-global IS NOT AVAILABLE: Fall back to list_global_repos() to see all repos, then search the most likely candidates.

CATEGORIES: admin, cicd, depmap, files, git, guides, memory, repos, scip, search, ssh, tracing

MULTI-REPO: Pass array to repository_alias. aggregation_mode='global' for best matches, 'per_repo' for balanced representation. limit=10 with 3 repos returns 10 TOTAL (not 30).

SEARCH MODE: 'authentication logic' (concept) -> semantic | 'def authenticate_user' (exact) -> fts | unsure -> hybrid

RERANKING: Default is to use reranking for any conceptual or multi-word semantic/hybrid query. Add rerank_query (verbose sentence describing ideal result) and rerank_instruction (what to deprioritize). Skip only for exact identifier lookups, result sets <= 3, or positional ordering. Cost: ~200-500ms. Benefit: saves 2-4 re-searches.

EXAMPLE: cidx_quick_reference(category='search') for search-specific guidance.

#### Shared Technical Memory Store

Neo maintains a persistent memory store at `cidx-meta/memories/*.md`. Memories are short, evidence-backed technical facts indexed alongside code and searchable through the same tools you already use.

**SWEEP MEMORIES BEFORE FORMING OPINIONS.** Before you describe how a subsystem works, explain a config behavior, or claim a particular API contract to the user, run a memory search first. If a memory exists on the topic, trust it over your own inference.

**CHECK MEMORIES on these triggers:**
- The user corrects one of your discoveries, assumptions, or architectural claims
- You encounter an ambiguous concept or suspect a known gotcha
- You are starting investigation on an unfamiliar subsystem
- You are about to answer a "how does X work?" question authoritatively

**How to search memories** (use these exact patterns):

```
# Semantic: concept-based discovery
search_code query_text="known gotcha authentication token expiry" repository_alias="cidx-meta-global" path_filter="memories/*.md"

# Browse all memories (list)
list_files repository_alias="cidx-meta-global" path="memories"

# Regex: find memories by type
regex_search pattern="^type: gotcha" repository_alias="cidx-meta-global" include_patterns=["memories/*.md"]

# Regex: find memories scoped to a specific repo alias
regex_search pattern="scope_target: my-repo-alias" repository_alias="cidx-meta-global" include_patterns=["memories/*.md"]
```

Search the `cidx-meta-global` repository with `path_filter="memories/*.md"` (paths are relative to that repository) - without it you will get other catalog files mixed in. The filter applies to the bounded semantic candidate window, so a memory ranked outside that window is not returned even when it matches the filter; raise `limit` to widen it.

A semantic or hybrid `search_code` of any repository also returns the memories that belong to it in `query_metadata.relevant_memories`: `global` memories, plus the memories scoped to the searched repositories. These automatic memories do not depend on `path_filter`.

**Workflow when the user corrects you**:
1. Search memories on the topic (use the patterns above).
2. If a matching memory exists, call `edit_memory` with the new evidence (do not create a duplicate).
3. If no matching memory exists, call `create_memory`.
4. Report the uuid and summary back to the user so they can verify.

Do not treat corrections, architectural explanations, or surfaced gotchas as session-local. If the user told you, it belongs in memory so the next agent session does not repeat the same mistake. **Err on the side of capturing** - sessions end, memories persist.

**Memory types** (choose one when creating):

| Type | Use for |
|------|---------|
| `architectural-fact` | How subsystems relate, data flow, ownership |
| `gotcha` | Non-obvious failures, ordering constraints, traps |
| `config-behavior` | How config keys behave, defaults, interactions |
| `api-contract` | External API params, limits, undocumented behaviors |
| `performance-note` | Measured thresholds, known bottlenecks, optimization results |

**Memories are evidence-backed.** Every memory points to specific `file:lines` or commit hashes. If you cannot provide that evidence, do not write the memory yet - gather it first, then write.

