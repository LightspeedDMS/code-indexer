from __future__ import annotations

from types import SimpleNamespace

import pytest
from tests.unit.server.app_state_patch import patch_app_state


def _build_registry(tmp_path):
    """Construct a real, schema-initialized GlobalReposSqliteBackend."""
    from code_indexer.server.storage.database_manager import DatabaseSchema
    from code_indexer.server.storage.sqlite_backends import GlobalReposSqliteBackend

    db_path = tmp_path / "global_repos.db"
    DatabaseSchema(str(db_path)).initialize_database()
    return GlobalReposSqliteBackend(str(db_path))


def _patch_app_state(monkeypatch, golden_repos_dir, backend):
    from code_indexer.server.app import app as real_app

    patch_app_state(
        monkeypatch, real_app.state, "golden_repos_dir", str(golden_repos_dir)
    )
    patch_app_state(
        monkeypatch,
        real_app.state,
        "backend_registry",
        SimpleNamespace(global_repos=backend),
    )


# Both duplicated xray resolvers must behave identically — parametrize over them.
_XRAY_RESOLVERS = [
    "cidx_xray.server.mcp.xray",
    "cidx_xray.server.mcp.xray_batch",
]


@pytest.mark.parametrize("module_path", _XRAY_RESOLVERS)
def test_falls_back_to_index_path_when_alias_pointer_missing(
    tmp_path, monkeypatch, module_path
):
    import importlib

    resolver = importlib.import_module(module_path)._resolve_repo_path

    backend = _build_registry(tmp_path)
    index_dir = tmp_path / "index-example"
    index_dir.mkdir()
    backend.register_repo("example-repo-global", "example-repo", None, str(index_dir))

    golden_repos_dir = tmp_path / "golden-repos"
    (golden_repos_dir / "aliases").mkdir(parents=True)

    _patch_app_state(monkeypatch, golden_repos_dir, backend)

    # Before the fix this returned None → repository_not_found.
    assert resolver("example-repo-global") == str(index_dir)


@pytest.mark.parametrize("module_path", _XRAY_RESOLVERS)
def test_returns_none_when_neither_alias_nor_valid_index_path(
    tmp_path, monkeypatch, module_path
):
    import importlib

    resolver = importlib.import_module(module_path)._resolve_repo_path

    backend = _build_registry(tmp_path)
    missing_index_path = tmp_path / "does-not-exist"
    backend.register_repo("gone-global", "gone", None, str(missing_index_path))

    golden_repos_dir = tmp_path / "golden-repos"
    (golden_repos_dir / "aliases").mkdir(parents=True)

    _patch_app_state(monkeypatch, golden_repos_dir, backend)

    assert resolver("gone-global") is None


@pytest.mark.parametrize("module_path", _XRAY_RESOLVERS)
def test_alias_pointer_present_still_wins_over_index_path(
    tmp_path, monkeypatch, module_path
):
    import importlib

    from code_indexer.global_repos.alias_manager import AliasManager

    resolver = importlib.import_module(module_path)._resolve_repo_path

    backend = _build_registry(tmp_path)
    stale_index_path = tmp_path / "stale-index"
    stale_index_path.mkdir()
    current_target = tmp_path / "current-target"
    current_target.mkdir()
    backend.register_repo(
        "example-repo-global", "example-repo", None, str(stale_index_path)
    )

    golden_repos_dir = tmp_path / "golden-repos"
    aliases_dir = golden_repos_dir / "aliases"
    aliases_dir.mkdir(parents=True)
    AliasManager(str(aliases_dir)).create_alias(
        "example-repo-global", str(current_target)
    )

    _patch_app_state(monkeypatch, golden_repos_dir, backend)

    # The (current) alias pointer must win over the (possibly-stale) registry index_path.
    assert resolver("example-repo-global") == str(current_target)
