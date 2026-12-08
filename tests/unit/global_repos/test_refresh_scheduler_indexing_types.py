"""
Unit tests for Story #229: Index-Source-First Refresh Pipeline (indexing types).

Tests verify tantivy preservation, temporal/SCIP indexing on source,
and error handling for the new _index_source() / _create_snapshot() split.

Acceptance criteria covered here:
- Tantivy FTS index NOT deleted from clone in _create_snapshot() (C3)
- Tantivy FTS index IS present in clone after CoW (inherited from source)
- Temporal indexing runs on source in _index_source() (C7)
- Temporal indexing NOT called for local:// repos
- SCIP indexing runs on source in _index_source() (C7)
- SCIP indexing NOT called again in _create_snapshot()
- Indexing failure on source raises RuntimeError (abort before CoW)
- Indexing timeout on source raises RuntimeError
"""

import os
import shutil
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from code_indexer.global_repos.refresh_scheduler import RefreshScheduler
from code_indexer.global_repos.query_tracker import QueryTracker
from code_indexer.global_repos.cleanup_manager import CleanupManager
from code_indexer.global_repos.global_registry import GlobalRegistry
from code_indexer.config import ConfigManager
from code_indexer.services.progress_subprocess_runner import IndexingSubprocessError
from tests.unit.server._scip_feature import scip_pipeline_installed


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def golden_repos_dir(tmp_path):
    grd = tmp_path / "golden_repos"
    grd.mkdir(parents=True)
    return grd


@pytest.fixture
def config_mgr(tmp_path):
    return ConfigManager(tmp_path / ".code-indexer" / "config.json")


@pytest.fixture
def query_tracker():
    return QueryTracker()


@pytest.fixture
def cleanup_manager(query_tracker):
    return CleanupManager(query_tracker)


@pytest.fixture
def registry(golden_repos_dir):
    return GlobalRegistry(str(golden_repos_dir))


@pytest.fixture
def mock_snapshot_manager(golden_repos_dir):
    """Mock snapshot_manager that replicates cp --reflink=auto via shutil.copytree."""
    mgr = MagicMock()

    def _create_snapshot(repo_name, source_path):
        versioned_path = (
            golden_repos_dir / ".versioned" / repo_name / f"v_{int(time.time())}"
        )
        versioned_path.mkdir(parents=True, exist_ok=True)
        for item in Path(source_path).iterdir():
            dest = versioned_path / item.name
            if item.is_dir():
                shutil.copytree(str(item), str(dest))
            else:
                shutil.copy2(str(item), str(dest))
        # Simulate source was already indexed: index dir must exist in clone
        (versioned_path / ".code-indexer" / "index").mkdir(parents=True, exist_ok=True)
        return str(versioned_path)

    mgr.create_snapshot.side_effect = _create_snapshot
    return mgr


@pytest.fixture
def scheduler(
    golden_repos_dir,
    config_mgr,
    query_tracker,
    cleanup_manager,
    registry,
    mock_snapshot_manager,
):
    return RefreshScheduler(
        golden_repos_dir=str(golden_repos_dir),
        config_source=config_mgr,
        query_tracker=query_tracker,
        cleanup_manager=cleanup_manager,
        registry=registry,
        snapshot_manager=mock_snapshot_manager,
    )


@pytest.fixture
def source_repo(tmp_path):
    src = tmp_path / "source_repo"
    src.mkdir()
    (src / "README.md").write_text("# Test Repo")
    (src / "main.py").write_text("def main(): pass")
    (src / ".git").mkdir()
    return src


@pytest.fixture
def source_repo_with_tantivy(source_repo):
    """Source repo that already has a tantivy FTS index built on it."""
    tantivy_dir = source_repo / ".code-indexer" / "tantivy_index"
    tantivy_dir.mkdir(parents=True)
    (tantivy_dir / "meta.json").write_text('{"index_settings": {}}')
    (tantivy_dir / "0.segment").write_bytes(b"binary segment data")
    return source_repo


def _make_snapshot_mock_run():
    """
    Build a generic subprocess mock for _create_snapshot() tests:
    - cp --reflink=auto: uses shutil.copytree, then creates .code-indexer/index
      in the destination (simulating a source already indexed by _index_source();
      _create_snapshot() does NOT run cidx index itself)
    - all others: no-op success
    """

    def mock_run(cmd, **kwargs):
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""

        if cmd[0] == "cp" and "--reflink=auto" in cmd:
            dst = cmd[-1]
            shutil.copytree(cmd[-2], dst)
            # Simulate source was already indexed before the CoW clone
            (Path(dst) / ".code-indexer" / "index").mkdir(parents=True, exist_ok=True)

        return result

    return mock_run


# ---------------------------------------------------------------------------
# Tests: tantivy FTS index preserved in clone (C3)
# ---------------------------------------------------------------------------


class TestTantivyIndexPreserved:
    """
    C3: Tantivy index deletion is REMOVED from _create_snapshot().

    The FTS index is built on the source in _index_source(), then inherited
    by the CoW clone. There is no need to delete and rebuild it.
    """

    def test_tantivy_index_not_deleted_in_create_snapshot(
        self, scheduler, registry, source_repo_with_tantivy
    ):
        """
        AC: _create_snapshot() must not call shutil.rmtree on the tantivy_index.
        """
        registry.register_global_repo(
            "tantivy-test",
            "tantivy-test-global",
            "git@github.com:org/repo.git",
            str(source_repo_with_tantivy),
        )

        rmtree_calls = []

        def mock_rmtree(path, **kwargs):
            rmtree_calls.append(str(path))

        with patch("subprocess.run", side_effect=_make_snapshot_mock_run()):
            with patch("shutil.rmtree", side_effect=mock_rmtree):
                scheduler._create_snapshot(
                    alias_name="tantivy-test-global",
                    source_path=str(source_repo_with_tantivy),
                )

        tantivy_deletes = [p for p in rmtree_calls if "tantivy_index" in p]
        assert tantivy_deletes == [], (
            f"C3: _create_snapshot() must NOT delete tantivy_index. "
            f"Found rmtree calls targeting tantivy: {tantivy_deletes}. "
            "The FTS index is built on source and inherited correctly via CoW clone."
        )

    def test_tantivy_index_present_in_clone_after_create_snapshot(
        self, scheduler, registry, source_repo_with_tantivy
    ):
        """
        AC: The tantivy_index in the clone reflects the source's indexed state.

        After _create_snapshot(), the versioned path must contain
        .code-indexer/tantivy_index/ with the inherited index files.
        """
        registry.register_global_repo(
            "tantivy-inherit-test",
            "tantivy-inherit-test-global",
            "git@github.com:org/repo.git",
            str(source_repo_with_tantivy),
        )

        with patch("subprocess.run", side_effect=_make_snapshot_mock_run()):
            result_path = scheduler._create_snapshot(
                alias_name="tantivy-inherit-test-global",
                source_path=str(source_repo_with_tantivy),
            )

        versioned_tantivy = Path(result_path) / ".code-indexer" / "tantivy_index"
        assert versioned_tantivy.exists(), (
            f"C3: tantivy_index must be present in clone at {versioned_tantivy}. "
            "The CoW clone should have inherited the index built on source."
        )


# ---------------------------------------------------------------------------
# Tests: temporal indexing in _index_source() (C7)
# ---------------------------------------------------------------------------


class TestTemporalIndexingInIndexSource:
    """C7: Temporal indexing runs on source in _index_source(), not in _create_snapshot()."""

    def test_temporal_indexing_runs_on_source_when_enabled(
        self, scheduler, registry, source_repo
    ):
        """
        AC: cidx index --index-commits runs on the golden repo source path
        when enable_temporal=True and repo is NOT local://.

        In the Popen-based implementation, both semantic and temporal indexing
        use run_with_popen_progress. We track which commands are passed to it.
        """
        registry.register_global_repo(
            "temporal-test",
            "temporal-test-global",
            "git@github.com:org/repo.git",
            str(source_repo),
            enable_temporal=True,
            temporal_options={
                "max_commits": 500,
                "since_date": "2024-01-01",
                "diff_context": 3,
            },
        )
        # Bug #1414: _index_source now reads temporal_options from
        # self.golden_repo_metadata (golden_repos_metadata table, bare
        # alias), not from the registry (global_repos, -global-suffixed
        # alias) used above. The `scheduler` fixture lazily resolves
        # golden_repo_metadata to a real, empty per-test SQLite backend
        # (no row for this repo), so mirror the same temporal_options here
        # -- modeling the "at registration both tables agree" case -- to
        # keep this test's values and assertions unchanged.
        golden_meta = MagicMock()
        golden_meta.get_repo.return_value = {
            "temporal_options": {
                "max_commits": 500,
                "since_date": "2024-01-01",
                "diff_context": 3,
            }
        }
        scheduler.golden_repo_metadata = golden_meta

        temporal_calls = []
        popen_call_count = [0]

        def mock_popen_progress(**kwargs):
            popen_call_count[0] += 1
            command = kwargs.get("command", [])
            cwd = kwargs.get("cwd", "")
            if "--index-commits" in command:
                temporal_calls.append((list(command), str(cwd)))
            elif "--fts" in command:
                # semantic phase: create index dir
                (Path(cwd) / ".code-indexer" / "index").mkdir(
                    parents=True, exist_ok=True
                )
            return 50

        with patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ):
            with patch(
                "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                side_effect=mock_popen_progress,
            ):
                with patch(
                    "subprocess.run",
                    return_value=MagicMock(returncode=0, stdout="", stderr=""),
                ):
                    scheduler._index_source(
                        alias_name="temporal-test-global",
                        source_path=str(source_repo),
                    )

        assert temporal_calls, (
            "cidx index --index-commits was not called by _index_source() "
            "even though enable_temporal=True. "
            "C7: temporal indexing must run on source in _index_source()."
        )

        cmd, cwd = temporal_calls[0]
        assert cwd == str(source_repo), (
            f"cidx index --index-commits cwd={cwd} must be source_path={source_repo}."
        )
        assert "--max-commits" in cmd, "temporal option --max-commits not passed"
        assert "500" in cmd, "temporal option max_commits value 500 not passed"
        assert "--since-date" in cmd, "temporal option --since-date not passed"
        assert "2024-01-01" in cmd, "temporal option since_date value not passed"
        assert "--diff-context" in cmd, "temporal option --diff-context not passed"
        assert "3" in cmd, "temporal option diff_context value not passed"

    def test_temporal_indexing_skipped_for_local_repo(
        self, scheduler, registry, source_repo
    ):
        """
        AC: cidx index --index-commits is NOT invoked for local:// repos.
        local:// repos have no git history; temporal indexing must be skipped.
        """
        registry.register_global_repo(
            "local-temporal-test",
            "local-temporal-test-global",
            "local:///some/path",
            str(source_repo),
            enable_temporal=True,
        )

        temporal_calls = []

        def mock_popen_progress(**kwargs):
            command = kwargs.get("command", [])
            cwd = kwargs.get("cwd", "")
            if "--index-commits" in command:
                temporal_calls.append(list(command))
            elif "--fts" in command:
                (Path(cwd) / ".code-indexer" / "index").mkdir(
                    parents=True, exist_ok=True
                )
            return 50

        with patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ):
            with patch(
                "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                side_effect=mock_popen_progress,
            ):
                with patch(
                    "subprocess.run",
                    return_value=MagicMock(returncode=0, stdout="", stderr=""),
                ):
                    scheduler._index_source(
                        alias_name="local-temporal-test-global",
                        source_path=str(source_repo),
                    )

        assert temporal_calls == [], (
            "cidx index --index-commits must NOT be called for local:// repos. "
            f"Got calls: {temporal_calls}"
        )

    @pytest.mark.parametrize("backend", ["delegated", "unreadable"])
    def test_temporal_indexing_skipped_where_the_repository_is_not_on_this_pod(
        self, scheduler, registry, source_repo, monkeypatch, caplog, backend
    ):
        """
        With LOCAL git, temporal indexing runs git log on this pod; on a pod
        that does not hold the repository that fails, and the failure used to
        fail the WHOLE refresh. It is skipped -- at ERROR, a lost feature -- and
        the semantic index still runs. Not knowing the backend counts as not
        holding it; not knowing the git backend counts as local.
        """
        import logging

        from code_indexer.global_repos import refresh_scheduler as rs
        from code_indexer.server.startup import content_backend_wiring as wiring

        def unreadable() -> str:
            raise RuntimeError("config service not initialised")

        monkeypatch.setattr(
            wiring,
            "configured_content_backend_name",
            (lambda: "delegated") if backend == "delegated" else unreadable,
        )
        monkeypatch.setattr(
            rs,
            "configured_git_backend_name",
            (lambda: "local") if backend == "delegated" else unreadable,
        )
        registry.register_global_repo(
            "mountless-temporal-test",
            "mountless-temporal-test-global",
            "https://git.example/mountless.git",
            str(source_repo),
            enable_temporal=True,
        )
        calls = []

        def mock_popen_progress(**kwargs):
            command = kwargs.get("command", [])
            calls.append(list(command))
            if "--fts" in command:
                (Path(kwargs.get("cwd", "")) / ".code-indexer" / "index").mkdir(
                    parents=True, exist_ok=True
                )
            return 50

        with caplog.at_level(logging.ERROR):
            with patch(
                "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
                return_value=(0, 0),
            ):
                with patch(
                    "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                    side_effect=mock_popen_progress,
                ):
                    with patch(
                        "subprocess.run",
                        return_value=MagicMock(returncode=0, stdout="", stderr=""),
                    ):
                        scheduler._index_source(
                            alias_name="mountless-temporal-test-global",
                            source_path=str(source_repo),
                        )

        assert not [c for c in calls if "--index-commits" in c], calls
        assert [c for c in calls if "--fts" in c], "the semantic index did not run"
        assert any(
            "Skipping temporal indexing" in r.getMessage() for r in caplog.records
        )

    def test_temporal_indexing_runs_through_the_git_seam_when_git_is_delegated(
        self, scheduler, registry, source_repo, monkeypatch
    ):
        """With git delegated the temporal child reads the history through
        the git service: it runs, carrying both seam flags, instead of being skipped."""
        from code_indexer.global_repos import refresh_scheduler as rs
        from code_indexer.server.startup import content_backend_wiring as wiring
        from code_indexer.server.utils import index_command_layout as icl

        for module in (wiring, icl):
            monkeypatch.setattr(
                module, "configured_content_backend_name", lambda: "delegated"
            )
        for module in (rs, icl):
            monkeypatch.setattr(
                module, "configured_git_backend_name", lambda: "delegated"
            )
        registry.register_global_repo(
            "seam-temporal-test",
            "seam-temporal-test-global",
            "https://git.example/seam.git",
            str(source_repo),
            enable_temporal=True,
        )
        calls = []

        def mock_popen_progress(**kwargs):
            command = kwargs.get("command", [])
            calls.append(list(command))
            if "--fts" in command:
                (Path(kwargs.get("cwd", "")) / ".code-indexer" / "index").mkdir(
                    parents=True, exist_ok=True
                )
            return 50

        with patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ):
            with patch(
                "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                side_effect=mock_popen_progress,
            ):
                with patch(
                    "subprocess.run",
                    return_value=MagicMock(returncode=0, stdout="", stderr=""),
                ):
                    scheduler._index_source(
                        alias_name="seam-temporal-test-global",
                        source_path=str(source_repo),
                    )

        temporal = [c for c in calls if "--index-commits" in c]
        assert len(temporal) == 1, calls
        assert "--git-backend=delegated" in temporal[0]
        assert "--content-backend=delegated" in temporal[0]

    @pytest.mark.parametrize(
        "repo_url, delegated_flags",
        [("local:///some/path", False), ("https://git.example/r.git", True)],
    )
    def test_a_local_repo_reads_the_pods_disk_on_a_delegated_server(
        self, scheduler, registry, source_repo, monkeypatch, repo_url, delegated_flags
    ):
        """cidx-meta and other local:// repositories are written on this pod;
        under --content-backend=delegated their refresh failed (seen on Kubernetes)."""
        from code_indexer.server.utils import index_command_layout as icl

        monkeypatch.setattr(icl, "configured_content_backend_name", lambda: "delegated")
        monkeypatch.setattr(icl, "configured_git_backend_name", lambda: "delegated")
        registry.register_global_repo(
            "podlocal-test", "podlocal-test-global", repo_url, str(source_repo)
        )
        commands = []

        def mock_popen_progress(**kwargs):
            command = kwargs.get("command", [])
            commands.append(list(command))
            if "--fts" in command:
                (Path(kwargs.get("cwd", "")) / ".code-indexer" / "index").mkdir(
                    parents=True, exist_ok=True
                )
            return 50

        with patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ):
            with patch(
                "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                side_effect=mock_popen_progress,
            ):
                with patch(
                    "subprocess.run",
                    return_value=MagicMock(returncode=0, stdout="", stderr=""),
                ):
                    scheduler._index_source(
                        alias_name="podlocal-test-global",
                        source_path=str(source_repo),
                    )

        semantic = next(c for c in commands if "--fts" in c)
        assert ("--content-backend=delegated" in semantic) is delegated_flags
        assert ("--git-backend=delegated" in semantic) is delegated_flags


# ---------------------------------------------------------------------------
# Tests: SCIP indexing in _index_source() (C7)
# ---------------------------------------------------------------------------


@pytest.fixture
def scip_index_type():
    """The scip index type, as the enabled cidx-scip feature contributes it
    (modular phase 4d: the pipeline builds SCIP only through its builder)."""
    with scip_pipeline_installed():
        yield


class TestScipIndexingInIndexSource:
    """C7: SCIP indexing runs on source in _index_source(), not in _create_snapshot()."""

    def test_scip_skipped_without_the_scip_feature(
        self, scheduler, registry, source_repo
    ):
        """No enabled feature builds SCIP indexes: enable_scip runs nothing."""
        registry.register_global_repo(
            "scip-absent",
            "scip-absent-global",
            "git@github.com:org/repo.git",
            str(source_repo),
            enable_scip=True,
        )
        scip_calls = []

        def mock_run(cmd, **kwargs):
            if cmd[:2] == ["cidx", "scip"]:
                scip_calls.append(list(cmd))
            result = MagicMock()
            result.returncode = 0
            result.stdout = ""
            result.stderr = ""
            return result

        def mock_popen_progress(**kwargs):
            cwd = kwargs.get("cwd", "")
            (Path(cwd) / ".code-indexer" / "index").mkdir(parents=True, exist_ok=True)
            return 50

        with patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ):
            with patch(
                "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                side_effect=mock_popen_progress,
            ):
                with patch("subprocess.run", side_effect=mock_run):
                    scheduler._index_source(
                        alias_name="scip-absent-global",
                        source_path=str(source_repo),
                    )
        assert scip_calls == []

    def test_scip_runs_on_source_when_enabled(
        self, scheduler, registry, source_repo, scip_index_type
    ):
        """
        AC: cidx scip generate runs on source path when enable_scip=True.

        cidx scip generate uses subprocess.run directly (not Popen).
        We mock subprocess.run to capture the cidx scip call,
        and mock run_with_popen_progress for the semantic phase.
        """
        registry.register_global_repo(
            "scip-test",
            "scip-test-global",
            "git@github.com:org/repo.git",
            str(source_repo),
            enable_scip=True,
        )

        scip_calls = []

        def mock_run(cmd, **kwargs):
            cwd = kwargs.get("cwd", "")
            result = MagicMock()
            result.returncode = 0
            result.stdout = ""
            result.stderr = ""

            if cmd[:2] == ["cidx", "scip"] and "generate" in cmd:
                scip_calls.append((list(cmd), str(cwd)))

            return result

        def mock_popen_progress(**kwargs):
            cwd = kwargs.get("cwd", "")
            (Path(cwd) / ".code-indexer" / "index").mkdir(parents=True, exist_ok=True)
            return 50

        with patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ):
            with patch(
                "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                side_effect=mock_popen_progress,
            ):
                with patch("subprocess.run", side_effect=mock_run):
                    scheduler._index_source(
                        alias_name="scip-test-global",
                        source_path=str(source_repo),
                    )

        assert scip_calls, (
            "cidx scip generate was not called by _index_source() even though enable_scip=True. "
            "C7: SCIP indexing must run on source in _index_source()."
        )
        cmd, cwd = scip_calls[0]
        assert cwd == str(source_repo), (
            f"cidx scip generate cwd={cwd} must be source_path={source_repo}."
        )

    def test_scip_not_called_in_create_snapshot(self, scheduler, registry, source_repo):
        """
        AC: cidx scip generate does NOT run in _create_snapshot().
        The clone inherits the SCIP index from the source via CoW.
        """
        registry.register_global_repo(
            "scip-snapshot-test",
            "scip-snapshot-test-global",
            "git@github.com:org/repo.git",
            str(source_repo),
            enable_scip=True,
        )

        scip_calls = []

        def mock_run(cmd, **kwargs):
            cwd = kwargs.get("cwd", "")
            result = MagicMock()
            result.returncode = 0
            result.stdout = ""
            result.stderr = ""

            if cmd[0] == "cp" and "--reflink=auto" in cmd:
                dst = cmd[-1]
                shutil.copytree(cmd[-2], dst)
                # Simulate source was already indexed before the CoW clone
                (Path(dst) / ".code-indexer" / "index").mkdir(
                    parents=True, exist_ok=True
                )
            elif cmd[:2] == ["cidx", "scip"] and "generate" in cmd:
                scip_calls.append((list(cmd), str(cwd)))

            return result

        with patch("subprocess.run", side_effect=mock_run):
            scheduler._create_snapshot(
                alias_name="scip-snapshot-test-global",
                source_path=str(source_repo),
            )

        assert scip_calls == [], (
            "cidx scip generate must NOT be called from _create_snapshot(). "
            f"Got calls: {scip_calls}"
        )

    def test_scip_failure_surfaces_command_exit_code_and_stdout(
        self, scheduler, registry, source_repo, tmp_path, monkeypatch, scip_index_type
    ):
        """A real failing SCIP child must retain all of its diagnostics."""
        registry.register_global_repo(
            "scip-failure-test",
            "scip-failure-test-global",
            "git@github.com:org/repo.git",
            str(source_repo),
            enable_scip=True,
        )

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        cidx = bin_dir / "cidx"
        cidx.write_text(
            "#!/bin/sh\nprintf 'real scip child diagnostic on stdout\\n'\nexit 17\n"
        )
        cidx.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        def mock_popen_progress(**kwargs):
            (source_repo / ".code-indexer" / "index").mkdir(parents=True, exist_ok=True)
            return 50

        with patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ):
            with patch(
                "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                side_effect=mock_popen_progress,
            ):
                with pytest.raises(
                    RuntimeError,
                    match=(
                        r"cidx scip generate.*17.*real scip child diagnostic on stdout"
                    ),
                ):
                    scheduler._index_source(
                        alias_name="scip-failure-test-global",
                        source_path=str(source_repo),
                    )

    def test_fix_config_failure_surfaces_command_and_output(
        self, scheduler, source_repo, tmp_path, monkeypatch
    ):
        """Refresh snapshot failures must retain fix-config diagnostics too.

        Uses a real failing child process (a fake `cidx` executable on PATH),
        not a hand-crafted CalledProcessError, so this proves the real
        subprocess.run(capture_output=True) plumbing actually captures
        stdout/stderr for this call site -- not just that the message
        formatter is correct given a fabricated exception object.
        """
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        cidx = bin_dir / "cidx"
        cidx.write_text(
            "#!/bin/sh\n"
            'if [ "$1 $2" = "fix-config --force" ]; then\n'
            "  printf 'fix-config stdout diagnostic\\n'\n"
            "  exit 23\n"
            "fi\n"
            "exit 0\n"
        )
        cidx.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

        with pytest.raises(
            RuntimeError,
            match=r"cidx fix-config --force.*23.*fix-config stdout diagnostic",
        ):
            scheduler._create_snapshot(
                alias_name="fix-config-failure-global",
                source_path=str(source_repo),
            )


# ---------------------------------------------------------------------------
# Tests: error handling -- indexing failure aborts before CoW clone
# ---------------------------------------------------------------------------


class TestIndexingFailureAbortsPipeline:
    """
    AC: Indexing failure on source raises RuntimeError and no CoW clone occurs.
    """

    def test_index_source_failure_raises_runtime_error(
        self, scheduler, registry, source_repo
    ):
        """
        AC: When cidx index fails, _index_source() raises RuntimeError.
        """
        registry.register_global_repo(
            "fail-test",
            "fail-test-global",
            "git@github.com:org/repo.git",
            str(source_repo),
        )

        with patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ):
            with patch(
                "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                side_effect=IndexingSubprocessError("indexing failed"),
            ):
                with pytest.raises(RuntimeError, match="(?i)index"):
                    scheduler._index_source(
                        alias_name="fail-test-global",
                        source_path=str(source_repo),
                    )

    def test_index_source_failure_does_not_trigger_cow_clone(
        self, scheduler, registry, source_repo
    ):
        """
        AC: When _index_source() fails, the CoW clone (cp --reflink=auto) is
        never invoked -- because _create_snapshot() is never called.
        """
        registry.register_global_repo(
            "abort-test",
            "abort-test-global",
            "git@github.com:org/repo.git",
            str(source_repo),
        )

        cow_called = []

        def mock_run(cmd, **kwargs):
            if cmd[0] == "cp" and "--reflink=auto" in cmd:
                cow_called.append(True)
            result = MagicMock()
            result.returncode = 0
            result.stdout = ""
            result.stderr = ""
            return result

        with patch(
            "code_indexer.services.progress_subprocess_runner.gather_repo_metrics",
            return_value=(0, 0),
        ):
            with patch(
                "code_indexer.services.progress_subprocess_runner.run_with_popen_progress",
                side_effect=IndexingSubprocessError("indexing failed"),
            ):
                with patch("subprocess.run", side_effect=mock_run):
                    try:
                        scheduler._index_source(
                            alias_name="abort-test-global",
                            source_path=str(source_repo),
                        )
                        pytest.fail(
                            "_index_source() must raise RuntimeError on indexing failure"
                        )
                    except RuntimeError:
                        pass  # expected

        assert cow_called == [], (
            "CoW clone must NOT be called when _index_source() fails. "
            "The caller aborts before calling _create_snapshot()."
        )
