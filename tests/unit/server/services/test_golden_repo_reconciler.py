import os
import tempfile
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from code_indexer.server.repositories.background_jobs import BackgroundJobManager
from code_indexer.server.repositories.golden_repo_manager import (
    GoldenRepo,
    GoldenRepoManager,
)
from code_indexer.server.services.golden_repo_reconciler import (
    reconcile_golden_repo_registry,
)
from code_indexer.server.storage.sqlite_backends import GlobalReposSqliteBackend


@pytest.mark.e2e
class TestGoldenRepoReconcilerRegistry:
    @pytest.fixture
    def temp_data_dir(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            yield temp_dir

    @pytest.fixture
    def manager(self, temp_data_dir):
        mgr = GoldenRepoManager(data_dir=temp_data_dir)
        from code_indexer.server.storage.database_manager import DatabaseSchema

        DatabaseSchema(mgr.db_path).initialize_database()

        mock_bjm = MagicMock(spec=BackgroundJobManager)
        mock_bjm.submit_job.side_effect = lambda **kwargs: (
            f"job-{kwargs.get('repo_alias', 'x')}"
        )
        mgr.background_job_manager = mock_bjm
        return mgr

    def _register_repo(self, manager: GoldenRepoManager, alias: str) -> str:
        clone_path = os.path.join(manager.golden_repos_dir, alias)
        os.makedirs(clone_path, exist_ok=True)
        golden_repo = GoldenRepo(
            alias=alias,
            repo_url=f"https://github.com/test/{alias}.git",
            default_branch="main",
            clone_path=clone_path,
            created_at=datetime.now(timezone.utc).isoformat(),
            enable_temporal=False,
            temporal_options=None,
        )
        manager.golden_repos[alias] = golden_repo
        manager._sqlite_backend.add_repo(
            alias=golden_repo.alias,
            repo_url=golden_repo.repo_url,
            default_branch=golden_repo.default_branch,
            clone_path=golden_repo.clone_path,
            created_at=golden_repo.created_at,
            enable_temporal=golden_repo.enable_temporal,
            temporal_options=golden_repo.temporal_options,
        )
        return clone_path

    def _make_globally_active(
        self, manager: GoldenRepoManager, alias: str, index_path: str
    ) -> None:
        """Register a `{alias}-global` row with an explicit index_path (no alias
        pointer file), so is_globally_active() is True and the row's index_path
        is exactly what we set."""
        golden_repo = manager.golden_repos[alias]
        GlobalReposSqliteBackend(manager.db_path).register_repo(
            alias_name=f"{alias}-global",
            repo_name=alias,
            repo_url=golden_repo.repo_url,
            index_path=index_path,
        )

    def test_reconcile_repoints_stale_index_path_to_the_live_clone(self, manager):
        clone_path = self._register_repo(manager, "example-repo")
        stale = "/example/old-data/golden-repos/example-repo"
        assert not os.path.exists(stale)
        self._make_globally_active(manager, "example-repo", stale)

        result = reconcile_golden_repo_registry(manager)

        assert result.aborted is False
        assert result.index_paths_repaired == ["example-repo"]
        assert result.index_paths_repair_failed == []
        row = GlobalReposSqliteBackend(manager.db_path).get_repo("example-repo-global")
        assert row is not None
        assert row["index_path"] == clone_path

    def test_reconcile_leaves_a_valid_index_path_untouched(self, manager):
        clone_path = self._register_repo(manager, "valid-repo")
        # index_path already points at the live clone -> nothing to repair.
        self._make_globally_active(manager, "valid-repo", clone_path)

        result = reconcile_golden_repo_registry(manager)

        assert result.aborted is False
        assert result.index_paths_repaired == []
        row = GlobalReposSqliteBackend(manager.db_path).get_repo("valid-repo-global")
        assert row is not None
        assert row["index_path"] == clone_path

    def test_index_path_repair_preserves_other_registry_fields(self, manager):
        """The targeted update must NOT reset enable_temporal / enable_scip /
        temporal_options as a full register_repo upsert would."""
        clone_path = self._register_repo(manager, "flags-repo")
        backend = GlobalReposSqliteBackend(manager.db_path)
        backend.register_repo(
            alias_name="flags-repo-global",
            repo_name="flags-repo",
            repo_url="https://github.com/test/flags-repo.git",
            index_path="/opt/old/golden-repos/flags-repo",
            enable_temporal=True,
            enable_scip=True,
        )

        result = reconcile_golden_repo_registry(manager)

        assert result.index_paths_repaired == ["flags-repo"]
        row = backend.get_repo("flags-repo-global")
        assert row is not None
        assert row["index_path"] == clone_path
        assert bool(row["enable_temporal"]) is True
        assert bool(row["enable_scip"]) is True

    def test_one_repos_active_check_failure_does_not_abort_the_others(
        self, manager: GoldenRepoManager, monkeypatch: pytest.MonkeyPatch
    ):
        good_clone = self._register_repo(manager, "good-repo")
        self._register_repo(manager, "bad-repo")
        self._make_globally_active(
            manager, "good-repo", "/opt/old/golden-repos/good-repo"
        )
        self._make_globally_active(
            manager, "bad-repo", "/opt/old/golden-repos/bad-repo"
        )

        real_is_active = manager.is_globally_active

        def flaky(alias: str) -> bool:
            if alias == "bad-repo":
                raise RuntimeError("simulated transient registry read failure")
            return real_is_active(alias)

        monkeypatch.setattr(manager, "is_globally_active", flaky)

        result = reconcile_golden_repo_registry(manager)

        # Sweep did NOT abort; the good repo was still repaired, the bad one recorded.
        assert result.aborted is False
        assert result.index_paths_repaired == ["good-repo"]
        assert "bad-repo" in result.pointers_repair_failed
        row = GlobalReposSqliteBackend(manager.db_path).get_repo("good-repo-global")
        assert row is not None
        assert row["index_path"] == good_clone
