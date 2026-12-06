"""Bug #2028: DeploymentExecutor.execute() runs the real `git config --global`
safe.directory self-heal, so every test here gets a throwaway HOME and global
git config (see tests/fixtures/scratch_global_git_config.py)."""

from __future__ import annotations

import pytest

from tests.fixtures.scratch_global_git_config import bind_scratch_git_home


@pytest.fixture(autouse=True)
def _scratch_global_git_config(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    bind_scratch_git_home(tmp_path_factory.mktemp("git-home"), monkeypatch)
