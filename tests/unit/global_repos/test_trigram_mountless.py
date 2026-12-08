"""No trigram pre-filter where the repository is not on this disk.

The trigram index is built by listing and reading every file on THIS disk. On
a pod that holds only the repository's index state (content_backend
'delegated') that listing is empty. An empty index reads as absent (exists()
wants a populated one), so searches full-scan -- but every refresh and every
lazy self-heal (each 5 minutes) rebuilds it, empty, for nothing. And an index
built while the files WERE here (before the pod went mount-less) would still
be consulted, steering every search at paths this pod cannot read. Pinned:

* the rule: with delegated content, NOT available unless ripgrep is delegated
  too (then refresh builds it through the backends -- see
  test_trigram_delegated_build.py), and not when the setting cannot be read (a
  missing pre-filter costs time, a wrong one results);
* refresh does not build it, and removes one an earlier build left;
* the lazy self-heal does not build it;
* regex search does not consult a populated one.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, List

import pytest

from code_indexer.global_repos import regex_search as rs
from code_indexer.global_repos import trigram_index_manager as tim
from code_indexer.server.startup import content_backend_wiring as wiring


@pytest.fixture
def delegated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiring, "configured_content_backend_name", lambda: "delegated")


@pytest.fixture
def index_state_only(tmp_path: Path) -> Path:
    """The repo dir on a mount-less pod, holding an index built while the
    files were still here -- populated, so it would be consulted."""
    repo = tmp_path / "golden-repos" / "example-router"
    (repo / ".code-indexer").mkdir(parents=True)
    (repo / "router.py").write_text("def route_request():\n    pass\n")
    # file_list given explicitly: the build must not depend on ripgrep being
    # installed where the tests run (the CI smoke image has none).
    index = tim.TrigramIndexManager(tim.trigram_index_dir(repo))
    assert index.build(repo, file_list=["router.py"]) == 1
    (repo / "router.py").unlink()  # the files are with delegated content backend now
    return repo


def _recording_build(calls: List[Path]) -> Any:
    def build(self: object, repo_path: Path, file_list: object = None) -> int:
        calls.append(repo_path)
        return 0

    return build


@pytest.fixture(autouse=True)
def _reset_lazy_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CIDX_TRIGRAM_LAZY_BUILD", raising=False)
    rs._lazy_build_in_progress.clear()
    rs._lazy_build_last_attempt.clear()


def test_the_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiring, "configured_content_backend_name", lambda: "local")
    assert tim.trigram_prefilter_available() is True
    monkeypatch.setattr(wiring, "configured_content_backend_name", lambda: "delegated")
    assert tim.trigram_prefilter_available() is False

    def unreadable() -> str:
        raise RuntimeError("config service not initialised")

    monkeypatch.setattr(wiring, "configured_content_backend_name", unreadable)
    assert tim.trigram_prefilter_available() is False


def test_refresh_removes_the_empty_index_and_builds_none(
    delegated: None, index_state_only: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from code_indexer.global_repos.refresh_scheduler import _build_source_trigram_index

    built: List[Path] = []
    monkeypatch.setattr(
        tim.TrigramIndexManager,
        "build",
        _recording_build(built),
    )

    _build_source_trigram_index("example-router-global", str(index_state_only))

    assert built == []
    assert not tim.trigram_index_dir(index_state_only).exists()


def test_an_unreadable_setting_skips_the_build_but_never_deletes(
    index_state_only: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not knowing is no reason to delete a valid -- and, in a cluster,
    shared -- index; only a confirmed delegated backend removes it."""
    from code_indexer.global_repos.refresh_scheduler import _build_source_trigram_index

    def unreadable() -> str:
        raise RuntimeError("config service not initialised")

    monkeypatch.setattr(wiring, "configured_content_backend_name", unreadable)
    built: List[Path] = []
    monkeypatch.setattr(
        tim.TrigramIndexManager,
        "build",
        _recording_build(built),
    )

    _build_source_trigram_index("example-router-global", str(index_state_only))

    assert built == []
    assert tim.TrigramIndexManager(tim.trigram_index_dir(index_state_only)).exists()


def test_an_unreadable_setting_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def unreadable() -> str:
        raise RuntimeError("config service not initialised")

    monkeypatch.setattr(wiring, "configured_content_backend_name", unreadable)
    monkeypatch.setattr(wiring, "_unknown_backend_logged", False)
    for _ in range(5):
        assert tim.trigram_prefilter_available() is False
    assert sum("unreadable" in r.getMessage() for r in caplog.records) == 1


def test_the_lazy_self_heal_builds_nothing(
    delegated: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: List[Path] = []
    done = threading.Event()

    def fake_build(self: object, repo_path: Path, file_list: object = None) -> int:
        calls.append(repo_path)
        done.set()
        return 0

    monkeypatch.setattr(tim.TrigramIndexManager, "build", fake_build)
    rs._maybe_trigger_lazy_index_build(tmp_path)
    assert not done.wait(0.5)
    assert calls == []


def test_regex_search_does_not_consult_a_populated_index(
    delegated: None, index_state_only: Path
) -> None:
    """Consulting it would hand back router.py, which is not on this pod. Not
    consulting it means a full scan (None)."""
    assert tim.TrigramIndexManager(tim.trigram_index_dir(index_state_only)).exists()
    svc = rs.RegexSearchService(index_state_only)

    candidates = svc._prefilter_candidate_files(
        "route_request", index_state_only, None, True, deadline=time.monotonic() + 30
    )

    assert candidates is None


def test_refresh_treats_an_unknown_backend_as_elsewhere(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Refresh skips local-disk work (temporal indexing) on the same answer, and
    an unreadable setting is logged once, not on every repository's refresh."""
    from code_indexer.global_repos.refresh_scheduler import _repository_is_elsewhere

    monkeypatch.setattr(wiring, "configured_content_backend_name", lambda: "local")
    assert _repository_is_elsewhere() is False
    monkeypatch.setattr(wiring, "configured_content_backend_name", lambda: "delegated")
    assert _repository_is_elsewhere() is True

    def unreadable() -> str:
        raise RuntimeError("config service not initialised")

    monkeypatch.setattr(wiring, "configured_content_backend_name", unreadable)
    monkeypatch.setattr(wiring, "_unknown_backend_logged", False)
    assert all(_repository_is_elsewhere() for _ in range(5))
    assert sum("unreadable" in r.getMessage() for r in caplog.records) == 1
