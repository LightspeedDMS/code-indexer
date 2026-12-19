"""Async semantic job on a listed activation: answer not found without server
paths when its repository config cannot be read; other failures stay distinct.

Real route (POST /api/query async_query), real SemanticQueryManager, real
BackgroundJobManager, real activation; the job is read through every reader:
GET /api/jobs/{id}, GET /api/query/result/{id} and MCP poll_search_job.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple
from unittest.mock import patch

import pytest
from fastapi import FastAPI

from code_indexer.server.services.search_event_log_writer import (
    SearchEventLogSqliteBackend,
    SearchEventLogWriter,
)
from tests.unit.server.query.query_repo_access_env import (
    GRANTED_REPO,
    OWN_ACTIVATION,
    USER,
    QueryAccessEnv,
    build_server_db_template,
)
from tests.unit.server.routers.test_inline_query_repo_access import (
    NON_ADMIN,
    _client,
)
from tests.utils.repository_config import (
    SCHEMA_INVALID_CONFIG,
    SYNTHETIC_CONFIG_PATH,
    write_repository_config,
)

_NOT_FOUND = f"Repository '{OWN_ACTIVATION}' not found"


@pytest.fixture(scope="module")
def server_db_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_server_db_template(tmp_path_factory.mktemp("server_db_template"))


@pytest.fixture
def env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server_db_template: Path
) -> Iterator[QueryAccessEnv]:
    monkeypatch.delenv("CO_API_KEY", raising=False)
    monkeypatch.delenv("VOYAGE_API_KEY", raising=False)
    monkeypatch.setenv("CIDX_SERVER_DATA_DIR", str(tmp_path))
    e = QueryAccessEnv(tmp_path, server_db_template)
    try:
        yield e
    finally:
        e.close()


def _activated_copy(env: QueryAccessEnv, alias: str = OWN_ACTIVATION) -> Path:
    env.activate_for(USER, GRANTED_REPO, alias)
    return Path(env.activated_repo_manager.get_activated_repo_path(USER, alias))


def _poll_search_job_text(env: QueryAccessEnv, job_id: str) -> str:
    from code_indexer.server.mcp.handlers.search.cached_content import (
        handle_poll_search_job,
    )

    app_module = SimpleNamespace(
        background_job_manager=env.job_manager,
        app=SimpleNamespace(state=SimpleNamespace(payload_cache=env.payload_cache)),
    )
    with patch("code_indexer.server.mcp.handlers._utils.app_module", app_module):
        response = handle_poll_search_job({"job_id": job_id}, NON_ADMIN)
    return str(response["content"][0]["text"])


def _run_job(
    env: QueryAccessEnv, strategy: Optional[str] = None
) -> Tuple[str, Dict[str, Any]]:
    # ^ hazard waiting outside the client context => job runs without the search boundary
    with _client(env, NON_ADMIN, None) as client:
        if strategy is None:
            submit = client.post(
                "/api/query",
                json={
                    "query_text": "find",
                    "repository_alias": OWN_ACTIVATION,
                    "async_query": True,
                },
            )
            assert submit.status_code == 202, submit.text
            job_id = str(submit.json()["job_id"])
        else:
            job_id = env.query_manager.submit_query_job(
                username=USER,
                query_text="find",
                repository_alias=OWN_ACTIVATION,
                limit=10,
                query_strategy=strategy,
            )
        return job_id, env.wait_for_job(job_id, USER)


def _reader_texts(env: QueryAccessEnv, job_id: str) -> List[str]:
    with _client(env, NON_ADMIN, None) as client:
        texts = [
            client.get(f"/api/jobs/{job_id}").text,
            client.get(f"/api/query/result/{job_id}").text,
        ]
    return texts + [_poll_search_job_text(env, job_id)]


def _failed_job_texts(env: QueryAccessEnv) -> List[str]:
    job_id, status = _run_job(env)
    assert status["status"] == "failed"
    return _reader_texts(env, job_id)


class TestAsyncSemanticJobAnswersNotFoundWithoutServerPaths:
    @pytest.mark.parametrize(
        "config_text, mode",
        [
            ("{}", 0),
            ("{not json", 0o644),
            (SCHEMA_INVALID_CONFIG, 0o644),
            ('{"proxy_mode": "invalid"}', 0o644),
        ],
        ids=[
            "unreadable-config",
            "corrupt-config",
            "schema-invalid-config",
            "invalid-proxy-mode-config",
        ],
    )
    def test_failed_job_names_only_the_alias_on_every_reader(
        self, env, config_text, mode
    ):
        if mode == 0 and os.geteuid() == 0:
            pytest.skip("root reads a mode-000 file")
        config = write_repository_config(_activated_copy(env), config_text)
        config.chmod(mode)
        try:
            job_id, status = _run_job(env)
        finally:
            config.chmod(0o644)

        assert (status["status"], status["error"]) == ("failed", _NOT_FOUND)
        for text in _reader_texts(env, job_id):
            assert _NOT_FOUND in text, text
            assert str(env.data_dir) not in text, text
            assert f"{os.sep}{USER}{os.sep}" not in text, text

    def test_backend_failure_stays_distinct_from_not_found(self, env):
        env.failing_repos.add(_activated_copy(env).name)

        for text in _failed_job_texts(env):
            assert "index unreadable" in text, text
            assert _NOT_FOUND not in text, text


@pytest.fixture
def both_providers(
    env: QueryAccessEnv, monkeypatch: pytest.MonkeyPatch
) -> QueryAccessEnv:
    monkeypatch.setenv("CO_API_KEY", "example-cohere-key")
    monkeypatch.setenv("VOYAGE_API_KEY", "example-voyage-key")
    # ^ why a closed loopback port, not a network guard; a provider call fails fast and offline
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    return env


class TestBothProvidersConfigured:
    @pytest.mark.parametrize(
        "strategy, config_text",
        [(None, "{not json"), ("failover", SCHEMA_INVALID_CONFIG)],
        ids=["parallel-corrupt-config", "failover-schema-invalid-config"],
    )
    def test_unusable_config_fails_not_found_before_any_provider(
        self, both_providers, strategy, config_text
    ):
        env = both_providers
        write_repository_config(_activated_copy(env), config_text)

        job_id, status = _run_job(env, strategy)

        assert (status["status"], status["error"]) == ("failed", _NOT_FOUND)
        for text in _reader_texts(env, job_id):
            assert _NOT_FOUND in text, text
            assert str(env.data_dir) not in text, text
            assert SYNTHETIC_CONFIG_PATH not in text, text

    def test_readable_config_reaches_the_provider_strategies(self, both_providers):
        env = both_providers
        write_repository_config(_activated_copy(env), "{}")

        job_id, status = _run_job(env)

        assert status["status"] == "completed", status
        for text in _reader_texts(env, job_id):
            assert _NOT_FOUND not in text, text


def _sync_query(
    env: QueryAccessEnv, tmp_path: Path, body: Dict[str, Any]
) -> Tuple[Any, List[Dict[str, Any]]]:
    events = SearchEventLogSqliteBackend(str(tmp_path / "search_events.db"))
    writer = SearchEventLogWriter(events)
    writer.start()
    try:
        with _client(env, NON_ADMIN, env.access_service) as client:
            app = client.app
            assert isinstance(app, FastAPI)
            app.state.search_event_log_writer = writer
            response = client.post("/api/query", json=body)
    finally:
        writer.stop()
    rows, _total = events.query()
    return response, rows


class TestSyncSemanticAnswersNotFoundWithoutServerPaths:
    @pytest.mark.parametrize(
        "alias, config_text",
        [
            (OWN_ACTIVATION, "{not json"),
            (OWN_ACTIVATION, "[]"),
            ("timeout-demo", "{not json"),
        ],
        ids=["corrupt-config", "list-config", "timeout-in-alias"],
    )
    def test_single_activation_answers_not_found_and_records_no_event(
        self, env, tmp_path, alias, config_text
    ):
        write_repository_config(_activated_copy(env, alias), config_text)

        response, rows = _sync_query(
            env, tmp_path, {"query_text": "find", "repository_alias": alias}
        )

        assert response.status_code == 404, response.text
        assert response.json() == {"detail": f"Repository '{alias}' not found"}
        assert rows == []

    def test_partial_multi_repository_results_still_return(self, env, tmp_path):
        write_repository_config(_activated_copy(env), "{not json")

        response, rows = _sync_query(env, tmp_path, {"query_text": "find"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["results"], body
        assert OWN_ACTIVATION not in {r["repository_alias"] for r in body["results"]}
        assert body["query_metadata"]["degraded_repos"] == [OWN_ACTIVATION]
        assert rows, "the searched repositories are recorded"
