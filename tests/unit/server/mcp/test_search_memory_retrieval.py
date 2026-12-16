"""Tests for Story #883 — MemoryRetrievalPipeline."""

import pytest


def _make_pipeline(cohere_min_score: float = 0.4, max_body_chars: int = 2000):
    from cidx_memory.server.memory_retrieval_pipeline import (
        MemoryRetrievalPipeline,
        MemoryRetrievalPipelineConfig,
    )

    return MemoryRetrievalPipeline(
        MemoryRetrievalPipelineConfig(
            memory_cohere_min_score=cohere_min_score,
            memory_retrieval_max_body_chars=max_body_chars,
        )
    )


class TestCohereFloorFilter:
    def test_cohere_floor_excludes_low_rerank_score(self):
        pipeline = _make_pipeline(cohere_min_score=0.4)
        pool_item = {"memory_id": "mem-1", "rerank_score": 0.31}

        assert pipeline.apply_cohere_floor([pool_item], "success") == []

    def test_cohere_floor_not_applied_when_reranker_disabled(self):
        pipeline = _make_pipeline(cohere_min_score=0.4)
        pool_item = {"memory_id": "mem-2", "rerank_score": 0.31}

        filtered = pipeline.apply_cohere_floor([pool_item], "disabled")

        assert [item["memory_id"] for item in filtered] == ["mem-2"]

    @pytest.mark.parametrize("reranker_status", ["success", "failed", "skipped"])
    def test_unreranked_items_survive_every_rerank_status(self, reranker_status):
        # ^ invariant memories never reach the reranker => no rerank_score; #2386
        pipeline = _make_pipeline(cohere_min_score=0.4)
        pool_items = [
            {"memory_id": "mem-b", "hnsw_score": 0.85},
            {"memory_id": "mem-a", "hnsw_score": 0.61},
        ]

        kept = pipeline.apply_cohere_floor(pool_items, reranker_status)

        assert [item["memory_id"] for item in kept] == ["mem-b", "mem-a"]


class TestBodyTruncation:
    def test_body_truncated_with_marker(self):
        pipeline = _make_pipeline(max_body_chars=100)

        truncated = pipeline.truncate_body("x" * 200)

        assert truncated.startswith("x" * 100)
        assert truncated.endswith("[...truncated]")
