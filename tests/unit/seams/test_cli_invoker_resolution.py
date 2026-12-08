"""Core entry-point resolution, repository source wiring, and built-in fallback."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import pytest

from cidx_sdk.entry_points import CLI_INVOKER_ENTRY_POINT_GROUP
from cidx_sdk.seams.cli_invoker import (
    REPOSITORY_SOURCE,
    RESOLVES_GOLDEN_REPOSITORIES,
    GoldenRepositorySource,
)
from cidx_sdk.seams.resolver import add_entry_points, remove_entry_points
from code_indexer.server.services import cli_invoker_plugin
from code_indexer.server.startup import content_backend_wiring


def fake_invoker_factory(model: str, timeout: Optional[int]) -> Any:
    raise AssertionError("factory must not run during resolution")


@dataclass(frozen=True)
class _Entry:
    name: str
    factory: Any

    def load(self) -> Any:
        return self.factory


@pytest.fixture
def resolved_factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setattr(cli_invoker_plugin, "entry_points", lambda **_: [])
    monkeypatch.delenv(cli_invoker_plugin.ENV_VAR, raising=False)
    monkeypatch.setattr(
        sys.modules[__name__],
        RESOLVES_GOLDEN_REPOSITORIES,
        True,
        raising=False,
    )
    add_entry_points(
        CLI_INVOKER_ENTRY_POINT_GROUP,
        [_Entry("example-provider", fake_invoker_factory)],
    )
    cli_invoker_plugin.reset_cache()
    try:
        factory = cli_invoker_plugin.get_invoker_factory()
        assert factory is fake_invoker_factory
        yield factory
    finally:
        remove_entry_points(CLI_INVOKER_ENTRY_POINT_GROUP, ["example-provider"])
        cli_invoker_plugin.reset_cache()


def test_the_published_delegate_resolves_golden_repositories(
    resolved_factory: Any,
) -> None:
    assert cli_invoker_plugin.invoker_resolves_golden_repositories() is True


def test_no_delegate_means_the_builtin_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_invoker_plugin, "entry_points", lambda **_: [])
    monkeypatch.delenv(cli_invoker_plugin.ENV_VAR, raising=False)
    cli_invoker_plugin.reset_cache()
    try:
        assert cli_invoker_plugin.get_invoker_factory() is None
    finally:
        cli_invoker_plugin.reset_cache()


def test_the_core_installs_its_repository_source_for_delegates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = REPOSITORY_SOURCE.get()
    assert isinstance(source, GoldenRepositorySource)
    seen: List[Any] = []

    def golden_repo_source(cwd: Any) -> Dict[str, str]:
        seen.append(cwd)
        return {"alias": "example"}

    monkeypatch.setattr(
        content_backend_wiring, "is_content_seam_delegated", lambda: True
    )
    monkeypatch.setattr(
        content_backend_wiring, "golden_repo_source", golden_repo_source
    )
    assert source.holds_repositories() is False
    assert source.golden_repository(tmp_path) == {"alias": "example"}
    assert seen == [tmp_path]
