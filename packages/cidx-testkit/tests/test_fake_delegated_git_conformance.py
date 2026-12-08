"""The fake git-service's invoker passes the git invoker suite."""

from __future__ import annotations

from pathlib import Path

import pytest

from cidx_sdk.seams.git_invoker import GitInvoker
from cidx_testkit.conformance.git_invoker import GitInvokerContract
from cidx_testkit.fakes.delegated_git import FakeDelegatedGit, FakeDelegatedGitInvoker


class TestFakeDelegatedGitInvoker(GitInvokerContract):
    @pytest.fixture
    def git_invoker(self) -> GitInvoker:
        return FakeDelegatedGitInvoker(FakeDelegatedGit())


def test_requests_are_recorded(tmp_path: Path) -> None:
    service = FakeDelegatedGit()
    FakeDelegatedGitInvoker(service).run(["git", "--version"], tmp_path)
    assert service.requests == [(("git", "--version"), str(tmp_path))]
