"""Epic #1454 / Story #1461 salvage item 5.

A composite (proxy_mode=true) repository has no temporal search. A request
carrying temporal intent (time_range, time_range_all, at_commit, diff_type,
author, chunk_type) is refused as a whole with a SemanticQueryError, never
answered with non-temporal results.

Real infra: a genuine on-disk composite (proxy_mode=true) repo config, no
mocking of _is_composite_repository or the guard under test.
"""

from __future__ import annotations

import json

import pytest

from code_indexer.server.query.semantic_query_manager import (
    SemanticQueryError,
    SemanticQueryManager,
)


def _make_composite_repo(tmp_path):
    repo_dir = tmp_path / "composite-repo"
    (repo_dir / ".code-indexer").mkdir(parents=True)
    (repo_dir / ".code-indexer" / "config.json").write_text(
        json.dumps({"proxy_mode": True})
    )
    return repo_dir


def _manager(tmp_path):
    return SemanticQueryManager(data_dir=str(tmp_path / "server-data"))


class TestCompositeTemporalRejection:
    @pytest.mark.parametrize(
        "temporal_kwargs",
        [
            {"time_range": "2024-01-01..2024-12-31"},
            {"time_range_all": True},
            {"at_commit": "abc1234"},
            {"diff_type": "added"},
            {"author": "Example"},
            {"chunk_type": "commit_diff"},
        ],
        ids=lambda kwargs: next(iter(kwargs)),
    )
    def test_temporal_intent_on_composite_repo_raises_semantic_query_error(
        self, tmp_path, temporal_kwargs
    ):
        repo_dir = _make_composite_repo(tmp_path)
        manager = _manager(tmp_path)

        with pytest.raises(SemanticQueryError, match="Temporal.*composite"):
            manager._search_single_repository(
                str(repo_dir),
                "composite-repo",
                "auth logic",
                10,
                None,
                None,
                query_strategy="primary_only",
                **temporal_kwargs,
            )
