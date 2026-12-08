"""Self-tests for the internal-catalog e2e harness (tests/e2e/cidx_meta_*).

The harness decides what an e2e run proves, so its own decisions are pinned
here without a server: the leak scan's request-echo handling.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Tuple
from unittest.mock import Mock

import pytest
from cidx_sdk import ToolContribution

from code_indexer.server.features.loader import LoadedFeature
from code_indexer.server.services.governed_call import (
    get_query_embedding_cache,
    set_query_embedding_cache,
)
from code_indexer.server.services.query_embedding_cache import (
    CacheQualifier,
    QueryEmbeddingCache,
)
from tests.e2e.cidx_meta_doors import search_echo
from tests.e2e.cidx_meta_suite import CatalogDoorSuite
from tests.e2e.cidx_meta_tool_recipes import (
    RECIPES,
    repository_tools,
    schema_repository_tools,
)
from tests.e2e.cidx_meta_world import (
    Reply,
    covering_catalog_refresh,
    leaks,
    run_cleanup_steps,
)
from tests.e2e.log_audit_gate import is_allowlisted
from tests.e2e.log_audit_claims import (
    LogClaim,
    LogWindow,
    exact,
    match_claims,
    pattern,
)
from tests.shared.cidx_meta_visibility_fixture import ALPHA, CANARY
from tests.utils import in_tree_features

SUBMITTED = "settlement worker standalone"


def _mcp_reply(payload: Dict[str, Any]) -> Reply:
    """A reply shaped exactly like an MCP tools/call answer carrying *payload*."""
    envelope = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
    }
    return Reply(200, payload, json.dumps(envelope), envelope, (payload,))


def _search_payload(echoed: str) -> Dict[str, Any]:
    return {
        "success": True,
        "results": {
            "results": [{"file_path": f"{ALPHA}.md", "code_snippet": "ledger"}],
            "query_metadata": {"query_text": echoed},
        },
    }


class TestLeakScanRequestEcho:
    def test_hidden_name_at_echo_path_not_matching_request_is_detected(self) -> None:
        reply = _mcp_reply(_search_payload(CANARY))
        assert leaks(reply, search_echo(SUBMITTED))

    def test_exact_echo_of_submitted_request_is_not_a_leak(self) -> None:
        submitted = f"{CANARY} {SUBMITTED}"
        reply = _mcp_reply(_search_payload(submitted))
        assert leaks(reply, search_echo(submitted)) == []

    def test_echo_value_extending_the_request_with_a_hidden_name_is_detected(
        self,
    ) -> None:
        reply = _mcp_reply(_search_payload(f"{SUBMITTED} {CANARY}"))
        assert leaks(reply, search_echo(SUBMITTED))

    def test_hidden_name_outside_echo_paths_is_detected(self) -> None:
        payload = _search_payload(SUBMITTED)
        payload["results"]["results"][0]["query_metadata"] = {"query_text": CANARY}
        assert leaks(_mcp_reply(payload), search_echo(SUBMITTED))


SOURCE = "example.catalog_service"
MESSAGE = "Failed to parse front matter, treating as plain content"
CALL_ID = "call-correlation-1"
IDENTITY = "example-sample-activation"
STARTED = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
WINDOW = LogWindow(
    after_id=10,
    started=STARTED,
    ended=STARTED + timedelta(seconds=5),
    correlation_ids=frozenset({CALL_ID}),
)


def _entry(entry_id: int = 11, **overrides: Any) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "id": entry_id,
        "source": SOURCE,
        "message": MESSAGE,
        "correlation_id": CALL_ID,
        "timestamp": (STARTED + timedelta(seconds=1)).isoformat(),
    }
    entry.update(overrides)
    return entry


def _claimed(entries: List[Dict[str, Any]], claim: LogClaim) -> List[int]:
    taken, _missing = match_claims(entries, (claim,), WINDOW, frozenset())
    return sorted(taken)


class TestLogClaimMatching:
    def test_exact_entry_of_the_call_is_claimed(self) -> None:
        assert _claimed([_entry()], exact(SOURCE, MESSAGE)) == [11]

    def test_entry_with_traceback_suffix_is_claimed(self) -> None:
        message = f"{MESSAGE}\nTraceback (most recent call last):\n  File x\nValueError"
        assert _claimed([_entry(message=message)], exact(SOURCE, MESSAGE)) == [11]

    def test_unrelated_entry_with_similar_text_is_not_claimed(self) -> None:
        unrelated = [
            _entry(12, source="example.other_service"),
            _entry(13, message=f"Retrying: {MESSAGE} for example.md"),
            _entry(14, message=f"{MESSAGE} (second attempt)"),
        ]
        assert _claimed(unrelated, exact(SOURCE, MESSAGE)) == []

    def test_entry_of_another_request_is_not_claimed(self) -> None:
        bound = f"Watch stopped for {IDENTITY}"
        assert _claimed([_entry(correlation_id="other")], exact(SOURCE, MESSAGE)) == []
        foreign = [_entry(message=bound, correlation_id="other-request")]
        assert _claimed(foreign, exact(SOURCE, bound, bound_to=IDENTITY)) == []

    def test_uncorrelated_entry_without_a_binding_is_never_claimed(self) -> None:
        background = [_entry(correlation_id=None)]
        assert _claimed(background, exact(SOURCE, MESSAGE)) == []

    def test_uncorrelated_entry_is_claimed_only_for_its_bound_identity(self) -> None:
        claim = pattern(SOURCE, r"Watch stopped for \S+", bound_to=IDENTITY)
        ours = _entry(23, message=f"Watch stopped for {IDENTITY}", correlation_id=None)
        other = _entry(
            24, message="Watch stopped for other-sample", correlation_id=None
        )
        assert _claimed([other], claim) == []
        assert _claimed([other, ours], claim) == [23]

    def test_entries_outside_the_calls_window_are_not_claimed(self) -> None:
        outside = [
            _entry(10),
            _entry(15, timestamp=(STARTED - timedelta(seconds=1)).isoformat()),
            _entry(16, timestamp=(STARTED + timedelta(seconds=6)).isoformat()),
        ]
        assert _claimed(outside, exact(SOURCE, MESSAGE)) == []

    def test_naive_and_zulu_timestamps_are_read_as_utc(self) -> None:
        inside = (STARTED + timedelta(seconds=2)).replace(tzinfo=None).isoformat()
        claim = exact(SOURCE, MESSAGE)
        assert _claimed([_entry(17, timestamp=inside)], claim) == [17]
        assert _claimed([_entry(18, timestamp=inside + "Z")], claim) == [18]

    def test_pattern_claim_must_match_the_whole_message(self) -> None:
        claim = pattern(SOURCE, r"Cache handle not found: \S+/example-repo")
        entries = [
            _entry(19, message="Cache handle not found: /x/example-repo"),
            _entry(20, message="Cache handle not found: /x/example-repo-other"),
        ]
        assert _claimed(entries, claim) == [19]

    def test_one_entry_per_expected_claim_and_claimed_ids_are_not_reused(
        self,
    ) -> None:
        claim = exact(SOURCE, MESSAGE)
        entries = [_entry(21), _entry(22)]
        taken, missing = match_claims(entries, (claim, claim), WINDOW, frozenset())
        assert sorted(taken) == [21, 22] and missing == []
        taken, missing = match_claims(entries, (claim,), WINDOW, frozenset({21, 22}))
        assert taken == {} and missing == [claim]


def _tool(properties: Dict[str, Any]) -> Dict[str, Any]:
    return {"inputSchema": {"type": "object", "properties": properties}}


SIMULATED_REGISTRY: Dict[str, Dict[str, Any]] = {
    "new_top": _tool({"repository_alias": {"type": "string"}}),
    "new_nested": _tool(
        {
            "filters": {
                "type": "object",
                "properties": {"repository_alias": {"type": "string"}},
            }
        }
    ),
    "new_repo": _tool({"repo": {"type": "string"}}),
    "new_repositories": _tool(
        {"repositories": {"type": "array", "items": {"type": "string"}}}
    ),
    "new_items": _tool(
        {
            "scans": {
                "type": "array",
                "items": {"type": "object", "properties": {"alias": {}}},
            }
        }
    ),
    "new_described": _tool(
        {"target": {"type": "string", "description": "The repository to read"}}
    ),
    "new_variant": _tool(
        {"spec": {"anyOf": [{"type": "object", "properties": {"golden_repo": {}}}]}}
    ),
    "unrelated": _tool({"query": {"type": "string", "description": "Search text"}}),
}


class TestRepositoryToolAudit:
    def test_repository_fields_are_found_at_any_depth(self) -> None:
        selected = schema_repository_tools(SIMULATED_REGISTRY)
        assert selected == frozenset(SIMULATED_REGISTRY) - {"unrelated"}

    def test_every_repository_bearing_tool_has_a_recipe(self) -> None:
        unclassified = sorted(repository_tools() - set(RECIPES))
        assert not unclassified, f"tools without a catalog recipe: {unclassified}"

    def test_in_memory_repository_tool_requires_a_recipe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        name = "example_repository_lookup"
        contribution = ToolContribution(
            name,
            lambda params, user: {},
            f"""---
name: {name}
category: repos
required_permission: query_repos
tl_dr: Read the test repository
inputSchema:
  type: object
  properties:
    repository_alias:
      type: string
---
A synthetic repository lookup.
""",
        )
        features = in_tree_features.loaded_in_tree_features()
        index = next(i for i, f in enumerate(features) if f.manifest.name == "depmap")
        feature = features[index]
        features[index] = replace(
            feature,
            contributions=replace(
                feature.contributions,
                tools=(*feature.contributions.tools, contribution),
            ),
        )
        monkeypatch.setattr(
            in_tree_features, "loaded_in_tree_features", lambda: features
        )

        assert repository_tools() - set(RECIPES) == {name}

    def test_every_recipe_matches_a_repository_bearing_tool(self) -> None:
        stale = sorted(set(RECIPES) - repository_tools())
        assert not stale, f"recipes for tools that take no repository: {stale}"

    def test_inventory_preserves_concurrent_cache_flush(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        features = in_tree_features.loaded_in_tree_features()
        backend = Mock()
        cache = QueryEmbeddingCache(backend=backend)
        qualifier = CacheQualifier("voyage-ai", "sample-model", 3)
        cache.record_hit("before-inventory", qualifier)

        def flush_and_record_hit() -> None:
            cache._flush_touches()
            cache.record_hit("during-inventory", qualifier)

        with ThreadPoolExecutor(max_workers=1) as worker:

            def load_features() -> List[LoadedFeature]:
                worker.submit(flush_and_record_hit).result(timeout=10)
                backend.touch_last_used_batch.assert_called_once()
                return features

            monkeypatch.setattr(
                in_tree_features, "loaded_in_tree_features", load_features
            )
            previous_cache = get_query_embedding_cache()
            set_query_embedding_cache(cache)
            try:
                CatalogDoorSuite().test_every_repository_tool_has_a_catalog_recipe()
            finally:
                set_query_embedding_cache(previous_cache)

        cache._flush_touches()
        batches = backend.touch_last_used_batch.call_args_list
        assert [[touch[0] for touch in batch.args[0]] for batch in batches] == [
            ["before-inventory"],
            ["during-inventory"],
        ]

    def test_every_may_succeed_recipe_carries_a_control(self) -> None:
        vacuous = sorted(
            tool
            for tool, recipe in RECIPES.items()
            if recipe.may_succeed and not (recipe.shows or recipe.same_as_admin)
        )
        assert not vacuous, f"may_succeed recipes without a control: {vacuous}"

    def test_every_same_as_admin_recipe_names_its_expected_answer(self) -> None:
        unpinned = sorted(
            tool for tool, r in RECIPES.items() if r.same_as_admin and not r.expect
        )
        assert not unpinned, f"same_as_admin recipes without expect: {unpinned}"


_GIT_CONFIG_STDERR = "stderr='fatal: not in a git directory\\n'"
# (logger, exact full message, a different message from the same logger)
EXACT_ALLOWLISTED: List[Tuple[str, str, str]] = [
    (
        "cidx_wiki.server.wiki_service",
        "Failed to parse front matter, treating as plain content",
        "Failed to parse front matter for /x/example.md: bad yaml",
    ),
    (
        "code_indexer.services.temporal.temporal_fusion_dispatch",
        "No temporal indexes available. Run cidx index --index-commits to "
        "create temporal indexes.",
        "Temporal embedder 'example' has no indexed collections.",
    ),
    (
        "code_indexer.server.repositories.activated_repo_manager",
        "Failed to set git config user.email: command='git config user.email "
        f"cidx-default@example.com' exit_code=128 stdout='' {_GIT_CONFIG_STDERR}",
        "Failed to set git config user.email: command='git config user.email "
        "cidx-default@example.com' exit_code=1 stdout='' stderr='permission denied'",
    ),
    (
        "code_indexer.server.repositories.activated_repo_manager",
        "Failed to set git config user.name: command='git config user.name "
        f"CIDX User' exit_code=128 stdout='' {_GIT_CONFIG_STDERR}",
        "Failed to set git config user.email: command='git config user.name "
        f"CIDX User' exit_code=128 stdout='' {_GIT_CONFIG_STDERR}",
    ),
    (
        "code_indexer.services.git_aware_watch_handler",
        "Git not available - proceeding with file-only monitoring",
        "Git monitoring stopped unexpectedly",
    ),
]


class TestExactLogAllowlist:
    def test_each_entry_allowlists_its_full_message_from_its_logger(self) -> None:
        for source, message, _other in EXACT_ALLOWLISTED:
            assert is_allowlisted({"source": source, "message": message}), message

    def test_each_entry_rejects_other_messages_and_other_loggers(self) -> None:
        for source, message, other in EXACT_ALLOWLISTED:
            assert not is_allowlisted({"source": source, "message": other}), other
            assert not is_allowlisted(
                {"source": source, "message": f"{message} (extra)"}
            ), message
            assert not is_allowlisted(
                {"source": "example.other_logger", "message": message}
            ), message

    def test_stuck_watch_thread_is_not_excused(self) -> None:
        """A normal watch stop no longer times out, so this warning means a
        genuinely stuck worker and must fail the audit."""
        assert not is_allowlisted(
            {
                "source": "code_indexer.daemon.watch_manager",
                "message": "Watch thread did not stop within 5 seconds",
            }
        )


class TestCleanupSteps:
    def test_every_step_runs_and_every_failure_is_reported(self) -> None:
        ran: List[str] = []

        def failing(name: str) -> Any:
            def step() -> None:
                ran.append(name)
                raise AssertionError(f"{name} refused")

            return step

        failures = run_cleanup_steps(
            (
                ("delete user", failing("delete user")),
                ("delete group", lambda: ran.append("delete group")),
                ("remove repo", failing("remove repo")),
                ("restore catalog", lambda: ran.append("restore catalog")),
            )
        )
        assert ran == ["delete user", "delete group", "remove repo", "restore catalog"]
        assert failures == [
            "delete user: AssertionError: delete user refused",
            "remove repo: AssertionError: remove repo refused",
        ]

    def test_clean_run_reports_nothing(self) -> None:
        assert run_cleanup_steps((("noop", lambda: None),)) == []


_SINCE = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def _refresh_job(
    message: str,
    covered: bool,
    created: datetime = _SINCE + timedelta(seconds=1),
    alias: str = "cidx-meta-global",
    operation_type: str = "global_repo_refresh",
) -> Dict[str, Any]:
    """A completed job exactly as GET /api/jobs lists it."""
    result: Dict[str, Any] = {"success": True, "alias": alias, "message": message}
    if covered:
        result["covered_source"] = True
    return {
        "job_id": "job-1",
        "operation_type": operation_type,
        "status": "completed",
        "created_at": created.isoformat(),
        "result": result,
    }


class TestCoveringCatalogRefresh:
    """A write that leaves the catalog as published (create, edit, delete
    of one memory) publishes nothing, so the wait keys on the refresh that
    covered the source, not on the catalog's last publish time."""

    def test_no_change_refresh_covering_the_source_counts(self) -> None:
        assert covering_catalog_refresh(
            [_refresh_job("No changes detected", covered=True)], _SINCE
        )

    def test_lock_held_skip_does_not_count(self) -> None:
        jobs = [_refresh_job("Skipped, write lock held", covered=False)]
        assert not covering_catalog_refresh(jobs, _SINCE)

    def test_refresh_created_before_since_does_not_count(self) -> None:
        early = _SINCE - timedelta(seconds=1)
        jobs = [_refresh_job("Refresh complete", covered=True, created=early)]
        assert not covering_catalog_refresh(jobs, _SINCE)

    def test_refresh_of_another_alias_does_not_count(self) -> None:
        jobs = [_refresh_job("Refresh complete", covered=True, alias="other-global")]
        assert not covering_catalog_refresh(jobs, _SINCE)

    def test_other_operation_type_does_not_count(self) -> None:
        jobs = [
            _refresh_job(
                "Refresh complete", covered=True, operation_type="add_golden_repo"
            )
        ]
        assert not covering_catalog_refresh(jobs, _SINCE)


_REFRESH_JOB = "a1861217-845e-4cc7-8ea7-0405006e8d04"
_REFUSAL = (
    "Failed to activate repository 'cidx-meta' for user 'admin': Cannot "
    "activate golden repository 'cidx-meta': a refresh is currently in "
    "progress for it (Duplicate job: global_repo_refresh for "
    f"cidx-meta-global (existing: {_REFRESH_JOB})). Retry activation once "
    "the refresh completes."
)


class TestCatalogRefreshRefusal:
    """The one activation failure the suite retries: the server's documented
    refusal while a catalog refresh runs (a debounced catalog refresh the
    job listing cannot show in advance may start at any time)."""

    def test_refusal_names_the_blocking_refresh_job(self) -> None:
        from tests.e2e.cidx_meta_world import refresh_in_progress_refusal

        assert refresh_in_progress_refusal(_REFUSAL) == _REFRESH_JOB

    def test_other_activation_failure_is_not_retried(self) -> None:
        from tests.e2e.cidx_meta_world import refresh_in_progress_refusal

        other = (
            "Failed to activate repository 'cidx-meta' for user 'admin': "
            "Cannot clone golden repository 'cidx-meta': write lock is already "
            "held by another writer. Retry activation once it completes."
        )
        assert refresh_in_progress_refusal(other) is None

    def test_empty_error_is_not_retried(self) -> None:
        from tests.e2e.cidx_meta_world import refresh_in_progress_refusal

        assert refresh_in_progress_refusal("") is None
