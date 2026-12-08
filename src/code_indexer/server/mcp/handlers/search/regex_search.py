"""Regex (FTS/ripgrep) search handlers.

Domain module for search handlers. Part of the handlers package
modularization (Story #496).

Issue #1935 Part: split out of the former flat search.py (2,498 lines)
into this package, one module per domain seam, each < 1,000 lines.
Pure move -- zero behaviour change.

NOTE: Functions in this module were extracted verbatim from _legacy.py
(via search.py). Pre-existing method lengths and duplication are
preserved intentionally to avoid behavioral changes during extraction.
Refactoring is tracked separately.
"""

import asyncio
import functools
import logging
import time
from pathlib import Path
from typing import Any, Dict, Optional

import anyio.to_thread

from cidx_sdk.tool_args import coerce_int
from code_indexer.server.auth.user_manager import User
from code_indexer.server.cache.handle_binding import reset_handle_binding
from code_indexer.server.logging_utils import format_error_log
from code_indexer.server.mcp import reranking as _mcp_reranking
from code_indexer.server.services.api_metrics_service import api_metrics_service
from code_indexer.server.services.cidx_meta_access import bind_catalog_handles
from code_indexer.server.services.cidx_meta_access.catalog_regex import (
    ADVANCED_REGEX_REFUSAL,
    caller_visible_flag,
    catalog_page,
    catalog_regex_applies,
    restrict_regex_matches,
)
from code_indexer.server.services.cidx_meta_access.catalog_search import (
    server_app_state,
)
from code_indexer.server.services.cidx_meta_access.universe_provider import (
    registry_of,
)
from code_indexer.server.services.config_service import get_config_service
from code_indexer.server.services.search_event_recording import (
    SearchOrigin,
    record_regex_search,
    recording_failure,
    writer_from_app,
)
from code_indexer.server.services.query_admission_gate import (
    check_query_admission,
    memory_pressure_mcp_payload,
)
from code_indexer.server.telemetry.correlation_bridge import (
    get_current_correlation_id as get_correlation_id,
)
from code_indexer.server.telemetry.manager import peek_telemetry_manager
from code_indexer.server.telemetry.metrics_instrumentation import (
    get_application_metrics,
)

from .. import _utils
from .._utils import (
    CapBreach,
    cap_breach_response,
    _apply_regex_payload_truncation,
    _enforce_repo_count_cap,
    _enrich_with_wiki_url,
    _expand_wildcard_patterns,
    _format_omni_response,
    _get_access_filtering_service,
    _get_golden_repos_dir,
    _get_wiki_enabled_repos,
    _has_wildcard,
    _mcp_response,
    _parse_json_string_array,
)
from ._shared import (
    _DEFAULT_REGEX_CONTEXT_LINES,
    _DEFAULT_REGEX_MAX_RESULTS,
    _MAX_REGEX_CONTEXT_LINES,
    _MAX_REGEX_MAX_RESULTS,
    _filter_errors_for_user,
    _get_legacy,
)

logger = logging.getLogger("code_indexer.server.mcp.handlers.search")

# Story #2117: the tool and door every MCP regex search event carries.
REGEX_SEARCH_ORIGIN = SearchOrigin(tool="regex_search", door="mcp")


async def _omni_regex_search(args: Dict[str, Any], user: User) -> Dict[str, Any]:
    """Handle omni-regex search across multiple repositories.

    Extracted from _legacy.py lines 1957-2041.
    """
    import json as json_module

    repo_aliases = _expand_wildcard_patterns(args.get("repository_alias", []), user)
    if isinstance(repo_aliases, CapBreach):
        return cap_breach_response(repo_aliases)
    # Bug #894: enforce total fan-out cap after wildcard expansion + literal union
    _repo_count_breach = _enforce_repo_count_cap(repo_aliases)
    if _repo_count_breach is not None:
        return cap_breach_response(_repo_count_breach)

    if not repo_aliases:
        return _mcp_response(
            {
                "success": True,
                "matches": [],
                "total_matches": 0,
                "truncated": False,
                "read_capped": False,
                "search_engine": "ripgrep",
                "search_time_ms": 0,
                "repos_searched": 0,
                "errors": {},
            }
        )
    if args.get("pcre2") and await anyio.to_thread.run_sync(
        functools.partial(_catalog_regex_applies, repo_aliases, None, user)
    ):
        return _mcp_response({"success": False, "error": ADVANCED_REGEX_REFUSAL})

    start_time = time.time()
    all_matches: list = []
    errors: dict = {}
    repos_searched = 0
    truncated = False
    read_capped = False

    for repo_alias in repo_aliases:
        try:
            single_args = dict(args)
            single_args["repository_alias"] = repo_alias
            single_result = await handle_regex_search(single_args, user)

            content = single_result.get("content", [])
            if content and content[0].get("type") == "text":
                result_data = json_module.loads(content[0]["text"])
                if result_data.get("success"):
                    repos_searched += 1
                    matches = result_data.get("matches", [])
                    for m in matches:
                        m["source_repo"] = repo_alias
                    all_matches.extend(matches)
                    if result_data.get("truncated"):
                        truncated = True
                    if result_data.get("read_capped"):
                        read_capped = True
                else:
                    errors[repo_alias] = result_data.get("error", "Unknown error")
        except Exception as e:
            errors[repo_alias] = str(e)
            logger.warning(
                format_error_log(
                    "MCP-GENERAL-039",
                    f"Omni-regex failed for {repo_alias}: {e}",
                )
            )

    elapsed_ms = int((time.time() - start_time) * 1000)
    errors = _filter_errors_for_user(errors, user)

    response_format = args.get("response_format", "flat")
    formatted = _format_omni_response(
        all_results=all_matches,
        response_format=response_format,
        total_repos_searched=repos_searched,
        errors=errors,
    )
    formatted["truncated"] = truncated
    formatted["read_capped"] = read_capped
    formatted["search_engine"] = "ripgrep"
    formatted["search_time_ms"] = elapsed_ms
    if response_format == "flat":
        formatted["matches"] = formatted.pop("results")
        # Issue #1601 Priority 7 (documented deliberate deferral, not an
        # oversight): this omni-level total_matches stays len(all_matches)
        # (the sum of returned per-repo PAGES) rather than a sum of
        # per-repo lower-bound SENTINELS (Priority 7's single-repo fix
        # above). _format_omni_response is a shared helper also used by
        # non-regex omni handlers (files.py, git_read.py, semantic
        # search) with no equivalent sentinel concept, and naively
        # summing per-repo sentinels here would produce a number that
        # mixes exact counts with lower bounds inconsistently unless
        # every constituent additionally reported whether ITS OWN total
        # was itself a sentinel -- a larger protocol change out of scope
        # for this remediation. The per-repo read_capped/truncated flags
        # above are already OR-aggregated and remain the authoritative
        # "results may be incomplete" signal for the omni response.
        formatted["total_matches"] = formatted.pop("total_results")
        formatted["repos_searched"] = formatted.pop("total_repos_searched")
    return _mcp_response(formatted)


def _validate_regex_args(args: Dict[str, Any]) -> tuple:
    """Validate and normalize regex search arguments.

    Returns:
        (repository_alias, None) on success.
        (None, mcp_error_response) on validation failure.
    """
    include_patterns = args.get("include_patterns")
    if include_patterns is not None and not isinstance(include_patterns, list):
        return None, _mcp_response(
            {"success": False, "error": "include_patterns must be a list of strings"}
        )

    exclude_patterns = args.get("exclude_patterns")
    if exclude_patterns is not None and not isinstance(exclude_patterns, list):
        return None, _mcp_response(
            {"success": False, "error": "exclude_patterns must be a list of strings"}
        )

    # Bug #1876 item 4: validate and compile every pattern ONCE here, at
    # the front door -- a non-string item (e.g. exclude_patterns=[None])
    # or a malformed pattern (unbalanced brace, gitignore negation/comment
    # syntax) must never silently pass through. Previously an invalid
    # exclude pattern failed OPEN (silently widened the search) with zero
    # signal to the caller.
    from code_indexer.services.path_pattern_matcher import (
        InvalidPatternError,
        PathPatternMatcher,
    )

    matcher = PathPatternMatcher()
    for field_name, patterns in (
        ("include_patterns", include_patterns),
        ("exclude_patterns", exclude_patterns),
    ):
        try:
            matcher.compile_patterns(patterns)
        except InvalidPatternError as e:
            return None, _mcp_response(
                {
                    "success": False,
                    "error": f"invalid {field_name}: {e}",
                }
            )

    repository_alias = _parse_json_string_array(args.get("repository_alias"))
    args["repository_alias"] = repository_alias

    if not args.get("pattern"):
        return None, _mcp_response(
            {"success": False, "error": "Missing required parameter: pattern"}
        )

    if isinstance(repository_alias, list):
        if not repository_alias:
            return None, _mcp_response(
                {"success": False, "error": "repository_alias list must not be empty"}
            )
    elif not repository_alias:
        return None, _mcp_response(
            {"success": False, "error": "Missing required parameter: repository_alias"}
        )

    return repository_alias, None


def _build_and_enrich_matches(search_result, repository_alias: str) -> list:
    """Build match dicts from a RegexSearchResult and enrich with wiki URLs.

    Extracted from the former body of _execute_regex_search (Story #1586
    AC1 split) so no single function there exceeds the method-length limit.
    """
    matches = [
        {
            "file_path": m.file_path,
            "line_number": m.line_number,
            "column": m.column,
            "line_content": m.line_content,
            "context_before": m.context_before,
            "context_after": m.context_after,
        }
        for m in search_result.matches
    ]

    wiki_enabled_repos = _get_wiki_enabled_repos()
    for match in matches:
        _enrich_with_wiki_url(
            match,
            match.get("file_path", ""),
            repository_alias,
            wiki_enabled_repos,
        )

    return matches


async def _rerank_truncate_and_filter_regex_matches(
    matches: list,
    args: Dict[str, Any],
    repository_alias: str,
    user: User,
    repo_path: Path,
) -> tuple:
    """Project catalog matches for a restricted caller, then rerank, then
    truncate: the reranker and the payload cache see only projected text.

    Extracted from the former body of _execute_regex_search (Story #1586
    AC1 split).

    Returns:
        (matches, rerank_meta). rerank_meta carries an additional
        "cidx_meta_access_filtered" bool (Bug #337 regression fix) set True
        only when the catalog projection ran -- the caller
        (handle_regex_search) then reports the post-projection len(matches)
        instead of the raw engine's sr.total_matches (Issue #1601 Priority
        7's lower-bound sentinel), so the reported count covers only
        matches the caller can see.
    """
    restricted = await anyio.to_thread.run_sync(
        functools.partial(
            _restrict_catalog_matches, matches, repository_alias, user, repo_path
        )
    )
    if restricted is not None:
        matches = catalog_page(restricted, _effective_max_results(args))

    regex_limit = coerce_int(args.get("max_results"), len(matches))
    rerank_kwargs = dict(
        results=matches,
        rerank_query=args.get("rerank_query"),
        rerank_instruction=args.get("rerank_instruction"),
        content_extractor=lambda r: r.get("line_content", "") or "",
        requested_limit=regex_limit,
        config_service=get_config_service(),
    )
    matches, rerank_meta = await asyncio.get_event_loop().run_in_executor(
        None, lambda: _mcp_reranking._apply_reranking_sync(**rerank_kwargs)
    )

    matches = await anyio.to_thread.run_sync(
        functools.partial(
            _truncate_with_catalog_binding, matches, repository_alias, user
        )
    )
    rerank_meta["cidx_meta_access_filtered"] = restricted is not None
    rerank_meta["catalog_visible_count"] = (
        None if restricted is None else len(restricted)
    )

    return matches, rerank_meta


def _catalog_regex_applies(alias: Any, repo_path: Optional[Path], user: User) -> bool:
    """True when the caller's request may be the catalog and is restricted
    (``catalog_regex_applies``). Reads stores synchronously: async callers
    run it on a worker thread."""
    access_service = _get_access_filtering_service()
    arm = _utils._lazy_module_attr_or_none("activated_repo_manager")
    return catalog_regex_applies(alias, repo_path, user.username, access_service, arm)


def _truncate_with_catalog_binding(
    matches: list, repository_alias: str, user: User
) -> list:
    """Payload truncation with the handles it mints bound to the caller's
    catalog view when the repository may serve the catalog. Reads stores
    synchronously: async callers run it on a worker thread."""
    token = bind_catalog_handles(
        repository_alias,
        user.username,
        _get_access_filtering_service(),
        _utils._lazy_module_attr_or_none("activated_repo_manager"),
    )
    try:
        return _apply_regex_payload_truncation(matches, owner=user.username)
    finally:
        reset_handle_binding(token)


def _restrict_catalog_matches(
    matches: list,
    repository_alias: str,
    user: User,
    repo_path: Path,
) -> Optional[list]:
    """The caller's projected matches when the served repository is the
    internal catalog, else None. Reads files and stores synchronously:
    async callers run it on a worker thread."""
    state = server_app_state()
    return restrict_regex_matches(
        matches,
        alias=repository_alias,
        repo_path=repo_path,
        username=user.username,
        access_service=_get_access_filtering_service(),
        activated_repo_manager=_utils._lazy_module_attr_or_none(
            "activated_repo_manager"
        ),
        registry=None if state is None else registry_of(state),
    )


def _effective_max_results(args: Dict[str, Any]) -> int:
    """The engine's max_results for *args*: the requested value clamped to
    1.._MAX_REGEX_MAX_RESULTS (default _DEFAULT_REGEX_MAX_RESULTS)."""
    return max(
        1,
        min(
            _MAX_REGEX_MAX_RESULTS,
            coerce_int(args.get("max_results"), _DEFAULT_REGEX_MAX_RESULTS),
        ),
    )


async def _execute_regex_search_impl(
    args: Dict[str, Any],
    repo_path: Path,
    repository_alias: str,
    user: User,
    *,
    catalog: bool = False,
) -> tuple:
    """Execute regex search, enrich, rerank, truncate, and filter results.
    A restricted catalog request (*catalog*) runs the engine at the maximum
    result count; its page is cut after projection.

    Returns:
        (matches, rerank_meta, search_result) where search_result is the
        raw RegexSearchResult dataclass.
    """
    from code_indexer.global_repos.regex_search import RegexSearchService
    from code_indexer.server.startup.ripgrep_backend_wiring import (
        server_regex_target,
    )

    config = get_config_service().get_config()
    search_limits = config.search_limits_config
    subprocess_max_workers = config.background_jobs_config.subprocess_max_workers
    max_results = _MAX_REGEX_MAX_RESULTS if catalog else _effective_max_results(args)
    context_lines = max(
        0,
        min(
            _MAX_REGEX_CONTEXT_LINES,
            coerce_int(args.get("context_lines"), _DEFAULT_REGEX_CONTEXT_LINES),
        ),
    )

    # Issue #1609: RegexSearchService.__init__ performs synchronous
    # filesystem calls (Path.resolve(), shutil.which()) that must never
    # run directly on the event-loop thread inside an `async def` (this
    # project's own Production Scale invariant). Offload the constructor
    # call itself via anyio.to_thread.run_sync, mirroring the granular
    # per-call offload pattern already established elsewhere in this
    # search path (see regex_search.py's search() method).
    def _new_service() -> RegexSearchService:
        root, backend = server_regex_target(repo_path)
        return RegexSearchService(
            root,
            subprocess_max_workers=subprocess_max_workers,
            # Issue #1601 Priority 9: thread the already-in-scope alias
            # through so the service's read-capped WARNING log surfaces the
            # real user-facing alias, not just the (possibly
            # versioned-snapshot) repo_path.
            alias=repository_alias,
            ripgrep_backend=backend,
            # The trigram index is this pod's index state for the alias
            # target, even when ripgrep runs at the golden repo's base clone.
            trigram_root=repo_path,
        )

    service = await anyio.to_thread.run_sync(_new_service)
    search_result = await service.search(
        pattern=args["pattern"],
        path=args.get("path"),
        include_patterns=args.get("include_patterns"),
        exclude_patterns=args.get("exclude_patterns"),
        case_sensitive=args.get("case_sensitive", True),
        context_lines=context_lines,
        max_results=max_results,
        timeout_seconds=search_limits.timeout_seconds,
        multiline=args.get("multiline", False),
        pcre2=args.get("pcre2", False),
    )

    matches = _build_and_enrich_matches(search_result, repository_alias)
    matches, rerank_meta = await _rerank_truncate_and_filter_regex_matches(
        matches, args, repository_alias, user, repo_path
    )

    return matches, rerank_meta, search_result


def _record_fts_metric(
    repository_alias: str,
    duration_seconds: float,
    matches_count: int,
    status: str,
) -> None:
    """Record a cidx.fts.* OTEL metric for one _execute_regex_search call
    (Story #1586 AC1). No-op when telemetry is disabled (ApplicationMetrics
    early-returns internally); never raises into the regex search call path.
    """
    try:
        telemetry_manager = peek_telemetry_manager()
        if telemetry_manager is None:
            return
        app_metrics = get_application_metrics(telemetry_manager)
        if not app_metrics.is_active:
            return
        app_metrics.record_fts_request(
            repository=repository_alias,
            duration_seconds=duration_seconds,
            matches_count=matches_count,
            status=status,
        )
    except Exception as e:
        logger.debug(f"Failed to record FTS metrics: {e}")


async def _execute_regex_search(
    args: Dict[str, Any],
    repo_path: Path,
    repository_alias: str,
    user: User,
    *,
    catalog: bool = False,
) -> tuple:
    """Execute regex search and record its cidx.fts.* OTEL metric (AC1).

    Thin wrapper around _execute_regex_search_impl(): times the call and
    records success/error via _record_fts_metric() in `finally`, so the
    metric is recorded exactly once regardless of outcome.
    """
    _fts_metric_start = time.monotonic()
    matches_count = 0
    fts_status = "error"
    try:
        (
            matches,
            rerank_meta,
            search_result,
        ) = await _execute_regex_search_impl(
            args, repo_path, repository_alias, user, catalog=catalog
        )
        matches_count = len(matches)
        fts_status = "success"
        return matches, rerank_meta, search_result
    finally:
        _record_fts_metric(
            repository_alias,
            time.monotonic() - _fts_metric_start,
            matches_count,
            fts_status,
        )


async def handle_regex_search(args: Dict[str, Any], user: User) -> Dict[str, Any]:
    """Handler for regex_search tool - pattern matching with timeout protection.

    Extracted from _legacy.py lines 2044-2220.
    """
    _admission = check_query_admission()
    if not _admission.allowed:
        return _mcp_response(memory_pressure_mcp_payload(_admission))
    # Story #2108: the recorded search event's total latency starts here.
    regex_started = time.monotonic()

    from code_indexer.server.services.search_error_formatter import SearchErrorFormatter
    from code_indexer.server.services.activated_copy_content import (
        activated_copy_present,
    )

    repository_alias, err = _validate_regex_args(args)
    if err is not None:
        return err  # type: ignore[no-any-return]  # err is dict from _mcp_response

    # Bug #1119: a wildcard string like "*" or "fastapi-?" must be routed to the
    # omni/expansion path, not to the single-repo path. Wrap the wildcard string as
    # a one-element list so the routing below sends it to _omni_regex_search where
    # _expand_wildcard_patterns can expand it properly.
    if (
        isinstance(repository_alias, str)
        and repository_alias
        and _has_wildcard(repository_alias)
    ):
        repository_alias = [repository_alias]
        args["repository_alias"] = repository_alias

    if isinstance(repository_alias, list):
        return await _omni_regex_search(args, user)

    # Bug #721: regex_search is in _SELF_TRACKING_TOOLS, so handler must track itself.
    # Placed after the omni branch: _omni_regex_search recurses into handle_regex_search
    # once per repo with a single alias, so each recursive call increments here —
    # giving exactly N increments for N repos, with no double-count at the omni entry.
    api_metrics_service.increment_regex_search(username=user.username)

    # Story #1039: bare-to-global alias fallback (read-only handler).
    # Bug #1770: regex_search's single-repo resolution previously ALWAYS fell
    # through to the golden-repo-only legacy resolver (_resolve_repo_path),
    # which has no knowledge of user-activated repositories. search_code
    # never hits this because it delegates activated-repo resolution to
    # query_user_repositories (via ActivatedRepoManager) internally. Track
    # whether the user genuinely has this alias activated here -- reusing the
    # SAME user_has_activated_repo() check that already gates the fallback --
    # so the resolution step below can route to ActivatedRepoManager directly
    # for activated repos, exactly like _resolve_temporal_repo_path already
    # does, instead of reinventing a third resolution mechanism. This check
    # depends ONLY on activated_repo_manager being available -- it must not
    # be skipped merely because golden_repo_manager (needed only for the
    # global-fallback promotion below) happens to be unavailable.
    _user_has_activated_repo = False
    _arm = getattr(_utils.app_module, "activated_repo_manager", None)
    if isinstance(repository_alias, str) and not repository_alias.endswith("-global"):
        if _arm is not None:
            _user_has_activated_repo = _arm.user_has_activated_repo(
                user.username, repository_alias
            )
        if not _user_has_activated_repo:
            _grm = getattr(_utils.app_module, "golden_repo_manager", None)
            if _arm is not None and _grm is not None:
                from .._global_fallback import try_global_fallback

                _promoted = try_global_fallback(repository_alias, _grm)
                if _promoted is not None:
                    logger.info(
                        "bare-alias fallback: %r -> %r for user %r",
                        repository_alias,
                        _promoted,
                        user.username,
                    )
                    args["repository_alias"] = _promoted
                    repository_alias = _promoted

    try:
        if (
            _user_has_activated_repo
            and isinstance(repository_alias, str)
            and not repository_alias.endswith("-global")
            and _arm is not None
        ):
            resolved = _arm.get_activated_repo_path(user.username, repository_alias)
            # Content seam: a copy on content-service is searched there at this
            # path (a missing copy fails there, loudly); this pod has nothing
            # to stat, so the registry's record answers.
            if resolved and not activated_copy_present(
                _arm, user.username, repository_alias, resolved
            ):
                resolved = None
        else:
            golden_repos_dir = _get_golden_repos_dir()
            resolved = _get_legacy()._resolve_repo_path(
                repository_alias, golden_repos_dir
            )
        if not resolved:
            return _mcp_response(
                {
                    "success": False,
                    "error": f"Repository '{repository_alias}' not found",
                }
            )

        catalog = await anyio.to_thread.run_sync(
            functools.partial(
                _catalog_regex_applies, repository_alias, Path(resolved), user
            )
        )
        if catalog and args.get("pcre2"):
            return _mcp_response({"success": False, "error": ADVANCED_REGEX_REFUSAL})

        # Story #2117: the repository resolved; a search that raises from
        # here is one failure row.
        with recording_failure(
            writer_from_app(_utils._lazy_module_attr_or_none("app")),
            origin=REGEX_SEARCH_ORIGIN,
            search_type="regex",
            username=user.username,
            repo_alias=repository_alias,
            query_text=str(args["pattern"]),
            started_monotonic=regex_started,
            correlation_id=get_correlation_id(),
        ):
            matches, rerank_meta, sr = await _execute_regex_search(
                args, Path(resolved), repository_alias, user, catalog=catalog
            )
        # Bug #337 regression fix: when cidx-meta access filtering actually
        # ran (rerank_meta["cidx_meta_access_filtered"], set in
        # _rerank_truncate_and_filter_regex_matches), sr.total_matches is
        # the PRE-filter raw engine count -- reporting it would both be
        # factually wrong for the user and leak the existence-count of
        # files they are not authorized to see. Fall back to the
        # post-filter len(matches) in that case. Otherwise (non-cidx-meta
        # repos, or no filtering applied), Issue #1601 Priority 7's
        # original behavior is preserved: propagate the service's own
        # total_matches (a deliberate lower-bound SENTINEL, e.g.
        # max_results + 1, once truncated/read_capped stopped the scan
        # early) -- never recompute via len(matches), which would silently
        # discard that signal.
        total_matches = (
            len(matches)
            if rerank_meta.get("cidx_meta_access_filtered")
            else sr.total_matches
        )
        record_regex_search(
            writer_from_app(_utils._lazy_module_attr_or_none("app")),
            origin=REGEX_SEARCH_ORIGIN,
            username=user.username,
            repo_alias=repository_alias,
            pattern=args["pattern"],
            result_count=len(matches),
            started_monotonic=regex_started,
            correlation_id=get_correlation_id(),
        )
        visible = rerank_meta.get("catalog_visible_count")
        max_results = _effective_max_results(args)
        return _mcp_response(
            {
                "success": True,
                "matches": matches,
                "total_matches": total_matches,
                "truncated": caller_visible_flag(sr.truncated, visible, max_results),
                "read_capped": caller_visible_flag(
                    sr.read_capped, visible, max_results
                ),
                "search_engine": sr.search_engine,
                "search_time_ms": sr.search_time_ms,
                "query_metadata": {
                    "reranker_used": rerank_meta["reranker_used"],
                    "reranker_provider": rerank_meta["reranker_provider"],
                    "rerank_time_ms": rerank_meta["rerank_time_ms"],
                },
            }
        )
    except TimeoutError as e:
        logger.warning(
            format_error_log(
                "MCP-GENERAL-040",
                f"Search timeout in regex_search: {e}",
            )
        )
        error_formatter = SearchErrorFormatter()
        search_limits = get_config_service().get_config().search_limits_config
        error_data = error_formatter.format_timeout_error(
            timeout_seconds=search_limits.timeout_seconds,
            partial_results=None,
        )
        return _mcp_response({"success": False, **error_data})
    except Exception as e:
        logger.exception(
            f"Error in regex_search: {e}",
            extra={"correlation_id": get_correlation_id()},
        )
        return _mcp_response({"success": False, "error": str(e)})


def handle_regex_search_sync(args: Dict[str, Any], user: User) -> Dict[str, Any]:
    """Sync-dispatched entry point for the regex_search MCP tool (AC2).

    Story #1491 AC2 (report Finding B2): ``handle_regex_search`` is async, so
    ``protocol.py``'s dispatcher took the ``await handler(...)`` branch and ran
    the handler's SYNCHRONOUS sections directly on the event loop -- the SQLite
    trigram prefilter, up to ``_MAX_PREFILTER_CANDIDATES`` (8000)
    ``Path.resolve()`` calls, the whole multi-MB ripgrep JSON output read, and
    the per-line ``json.loads`` plus per-match resolve. An omni (``*``) search
    multiplies all of it by the repo count.

    Registering this plain ``def`` instead sends the tool down the dispatcher's
    sync branch (``run_in_executor``), so the entire handler -- awaitable and
    synchronous parts alike -- runs on a worker thread and the loop stays free.

    Deliberate, documented consequence for the Issue #1398 sync/async dispatch
    distinction: ``regex_search`` is now SYNC-dispatched. Its MCP-layer timeout
    semantics are unchanged nonetheless -- ``regex_search`` is a member of
    ``_ASYNC_DISPATCH_TIMEOUT_EXEMPT_TOOLS``, which the dispatcher honours on
    BOTH branches, so the tool remains governed solely by its own configured
    ``search_limits_config.timeout_seconds`` plus its ripgrep subprocess
    timeout (Issue #1398 Group A), never by a handler-level deadline.

    The coroutine runs on a private loop owned by this worker thread. Nothing
    it awaits is shared across loops: ``RegexSearchService`` is constructed per
    request and its ``SubprocessExecutor`` owns a per-call thread pool.
    """
    return asyncio.run(handle_regex_search(args, user))
