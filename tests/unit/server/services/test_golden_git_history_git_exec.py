"""Golden Git history, read-only dispatch, and repository visibility."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import pytest

from cidx_testkit.fakes.delegated_git import (
    FakeDelegatedGit,
    FakeDelegatedGitGitBackend,
)
from code_indexer.global_repos import git_operations as golden_git
from code_indexer.global_repos.git_operations import GitOperationsService as Golden
from code_indexer.server.mcp.handlers import _legacy, git_read
from code_indexer.server.services.git_tools_seam import (
    GitToolsUnavailableError,
    GoldenGitReader,
    ReadOnlyGitViolation,
    _is_typed_timeout,
    require_read_only_git,
)
from code_indexer.server.services import git_operations_service as user_git_module
from code_indexer.server.startup import content_backend_wiring, git_backend_wiring


def _git(repo: Path, *args: str, when: Optional[str] = None, who: str = "Ada") -> str:
    env = dict(os.environ)
    env.update(
        GIT_AUTHOR_NAME=who,
        GIT_AUTHOR_EMAIL=f"{who.lower()}@example.com",
        GIT_COMMITTER_NAME=who,
        GIT_COMMITTER_EMAIL=f"{who.lower()}@example.com",
    )
    if when:
        env.update(GIT_AUTHOR_DATE=when, GIT_COMMITTER_DATE=when)
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, env=env
    ).stdout


def _commit(repo: Path, message: str, when: str, who: str = "Ada") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message, when=when, who=who)


def build_history_repo(root: Path) -> Path:
    """A repository at *root* with renames, binary files, unicode, CRLF, a
    merge, several timezones and an undecodable (latin-1) branch."""
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "a.txt").write_text("one\ntwo\nthree\n")
    (root / "bin.dat").write_bytes(b"\x00\x01\xff\xfe binary\n")
    (root / "ünï cödé.txt").write_text("grüße – 日本語\n")
    (root / "crlf.txt").write_bytes(b"x\r\ny\r\n")
    _commit(root, "first", "2024-01-02T03:04:05+0000")
    _git(root, "mv", "a.txt", "renamed.txt")
    (root / "renamed.txt").write_text("one\ntwo\nthree\nfour\n")
    (root / "bin.dat").write_bytes(b"\x00\x02\xff\xfe binary v2\n")
    _commit(
        root,
        "rename a -> renamed\n\nbody line\nsecond body",
        "2024-02-03T04:05:06+0530",
    )
    _git(root, "checkout", "-q", "-b", "feature")
    (root / "feature.txt").write_text("the needle is here\n")
    _commit(root, "Fix ✓ émoji 🚀 needle", "2024-03-04T05:06:07-0800", who="Bob")
    _git(root, "checkout", "-q", "main")
    (root / "crlf.txt").write_bytes(b"x\r\nz\r\n")
    (root / "renamed.txt").write_text("zero\none\ntwo\nthree\nfour\n")
    _commit(
        root, 'main: subject with "quotes" and \\ backslash', "2024-04-05T06:07:08+0200"
    )
    _git(
        root,
        "merge",
        "-q",
        "--no-ff",
        "-m",
        "Merge feature\n\nmulti-line merge body",
        "feature",
        when="2024-05-06T07:08:09-0500",
    )
    _git(root, "checkout", "-q", "-b", "latin")
    (root / "latin.txt").write_bytes(b"caf\xe9\n")
    _commit(root, "latin-1 content", "2024-06-07T08:09:10+0900")
    _git(root, "checkout", "-q", "main")
    return root


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_history_repo(tmp_path_factory.mktemp("golden") / "repo")


class GitServiceError(subprocess.CalledProcessError):
    def __str__(self) -> str:
        return str(self.stderr)


class RecordingGitService(FakeDelegatedGit):
    unreachable = False
    timed_out = False
    socket_timed_out = False
    follow_killed = False

    @property
    def calls(self) -> List[tuple[tuple[str, ...], str]]:
        return self.requests

    def git_exec(
        self,
        cmd: Sequence[str],
        cwd: Any,
        timeout: Optional[float] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> subprocess.CompletedProcess[str]:
        if self.unreachable or self.timed_out or self.socket_timed_out:
            self.requests.append((tuple(cmd), os.fspath(cwd)))
            if self.socket_timed_out:
                raise GitServiceError(1, cmd, stderr="timed out") from TimeoutError(
                    "timed out"
                )
            detail = (
                "git blame timed out after 30s"
                if self.timed_out
                else "git-service could not run the command: connection refused"
            )
            raise GitServiceError(1, cmd, stderr=detail)
        if self.follow_killed and "--follow" in cmd:
            self.requests.append((tuple(cmd), os.fspath(cwd)))
            raise GitServiceError(
                1, cmd, stderr="block timeout reached"
            ) from TimeoutError("deadline expired")
        return super().git_exec(cmd, cwd, timeout, env)


class RecordingGitBackend(FakeDelegatedGitGitBackend):
    def __init__(self, service: RecordingGitService) -> None:
        super().__init__(service)
        self.executions: List[tuple[tuple[str, ...], Optional[float]]] = []

    def run(
        self,
        repo_path: str,
        args: Sequence[str],
        timeout: Optional[float] = None,
        identity: Optional[Dict[str, str]] = None,
    ) -> subprocess.CompletedProcess[str]:
        self.executions.append((tuple(args), timeout))
        return super().run(repo_path, args, timeout=timeout, identity=identity)


@pytest.fixture
def pod(tmp_path: Path) -> Path:
    path = tmp_path / "pod" / "golden-repos" / "repo"
    assert not path.exists()
    return path


@pytest.fixture
def delegated_git(repo: Path, pod: Path) -> RecordingGitService:
    return RecordingGitService(roots={str(pod): repo})


@pytest.fixture
def backend(delegated_git: RecordingGitService) -> RecordingGitBackend:
    return RecordingGitBackend(delegated_git)


def _forbid_local_git(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"local git ran: {args[:1]}")

    monkeypatch.setattr(golden_git, "run_git_command", forbidden)
    monkeypatch.setattr(user_git_module, "run_git_command", forbidden)


def _timeless(result: Any) -> Any:
    if hasattr(result, "search_time_ms"):
        result.search_time_ms = 0.0
    return result


GOLDEN_CALLS = [
    lambda s: s.get_blame("renamed.txt"),
    lambda s: s.get_blame("renamed.txt", start_line=2, end_line=4),
    lambda s: s.get_blame("renamed.txt", start_line=3),
    lambda s: s.get_blame("renamed.txt", revision="HEAD~1"),
    lambda s: s.get_blame("ünï cödé.txt"),
    lambda s: s.get_blame("crlf.txt"),
    lambda s: s.get_file_history("renamed.txt"),
    lambda s: s.get_file_history("renamed.txt", follow_renames=False),
    lambda s: s.get_file_history("renamed.txt", limit=1),
    lambda s: s.get_file_history("bin.dat"),
    lambda s: s.search_commits("needle"),
    lambda s: s.search_commits("F.x|merge", is_regex=True),
    lambda s: s.search_commits("e", author="Bob"),
    lambda s: s.search_commits("e", since="2024-02-01", until="2024-04-30"),
    lambda s: s.search_commits("no such text anywhere"),
    lambda s: s.search_diffs(search_string="needle"),
    lambda s: s.search_diffs(search_pattern="ne+dle"),
    lambda s: s.search_diffs(search_string="four", path="renamed.txt"),
    lambda s: s.search_diffs(search_string="one", since="2024-01-10"),
    lambda s: s.get_diff("HEAD~2", "HEAD"),
    lambda s: s.get_diff("HEAD~3", "HEAD", stat_only=True),
    lambda s: s.get_diff("HEAD~3", "HEAD", path="crlf.txt", context_lines=0),
    lambda s: s.get_diff("HEAD~3"),
    lambda s: s.get_log(path="renamed.txt"),
    lambda s: s.get_log(author="Bob"),
    lambda s: s.get_log(until="2024-03-01"),
    lambda s: s.get_log(branch="feature", path="feature.txt", limit=1),
    lambda s: s.show_commit("HEAD"),
    lambda s: s.show_commit("HEAD", include_diff=True),
    lambda s: s.show_commit("HEAD~1", include_stats=True, include_diff=True),
    lambda s: s.show_commit("HEAD^2", include_diff=True),
    lambda s: s.show_commit(":/rename", include_stats=True, include_diff=True),
]


@pytest.mark.parametrize("call", GOLDEN_CALLS)
def test_golden_history_matches_local_byte_for_byte(
    repo: Path,
    pod: Path,
    backend: RecordingGitBackend,
    delegated_git: RecordingGitService,
    monkeypatch: pytest.MonkeyPatch,
    call: Any,
) -> None:
    expected = _timeless(call(Golden(repo)))
    _forbid_local_git(monkeypatch)
    actual = _timeless(call(Golden(pod, git_backend=backend)))
    assert actual == expected
    assert delegated_git.calls, "the seam answered"


def test_the_fixture_exercises_what_it_claims(repo: Path) -> None:
    service = Golden(repo)
    log = service.get_log(limit=20)
    assert {c.author_date[-6:] for c in log.commits} >= {"+05:30", "-08:00", "+02:00"}
    merge = service.show_commit("HEAD", include_stats=False)
    assert len(merge.parents) == 2
    renamed = service.show_commit(":/rename", include_stats=True)
    assert {s.status for s in renamed.stats or []} >= {"renamed"}
    binary = [
        f for f in service.get_diff("HEAD~3", "HEAD").files if f.path == "bin.dat"
    ]
    assert binary and (binary[0].insertions, binary[0].deletions) == (0, 0)
    blame = service.get_blame("crlf.txt")
    assert isinstance(blame, golden_git.BlameResult)
    assert blame.lines[0].content == "x"


def test_undecodable_output_raises_as_local_does(
    repo: Path, pod: Path, backend: RecordingGitBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(UnicodeDecodeError) as local:
        Golden(repo).get_diff("main", "latin")
    _forbid_local_git(monkeypatch)
    with pytest.raises(UnicodeDecodeError) as remote:
        Golden(pod, git_backend=backend).get_diff("main", "latin")
    assert str(remote.value) == str(local.value)


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.get_blame("missing.txt"),
        lambda s: s.get_blame("renamed.txt", revision="no-such-rev"),
        lambda s: s.show_commit("no-such-rev"),
    ],
)
def test_golden_git_errors_match_local(
    repo: Path,
    pod: Path,
    backend: RecordingGitBackend,
    monkeypatch: pytest.MonkeyPatch,
    call: Any,
) -> None:
    with pytest.raises(ValueError) as local:
        call(Golden(repo))
    _forbid_local_git(monkeypatch)
    with pytest.raises(ValueError) as remote:
        call(Golden(pod, git_backend=backend))
    assert str(remote.value) == str(local.value)


def test_golden_blame_timeout_is_the_local_timeout_result(
    pod: Path, backend: RecordingGitBackend, delegated_git: RecordingGitService
) -> None:
    delegated_git.timed_out = True
    result = Golden(pod, git_backend=backend).get_blame("renamed.txt")
    assert isinstance(result, golden_git.BlameErrorResult)
    assert result.error == "Git blame timed out after 30 seconds"
    assert backend.executions[-1][1] == 30


@pytest.fixture
def user_service() -> Any:
    from code_indexer.server.utils.config_manager import (
        ApiLimitsConfig,
        GitTimeoutsConfig,
    )

    service = user_git_module.GitOperationsService()
    service._git_timeouts = GitTimeoutsConfig(git_local_timeout=30)
    service._api_limits = ApiLimitsConfig(max_log_commits=500)
    return service


USER_CALLS = [
    lambda s, p, kw: s.git_log(p, since_date="2024-02-01", **kw),
    lambda s, p, kw: s.git_log(p, until="2024-04-01", author="Ada", **kw),
    lambda s, p, kw: s.git_log(p, path="renamed.txt", limit=1, offset=1, **kw),
    lambda s, p, kw: s.git_log(p, branch="feature", author="Bob", **kw),
    lambda s, p, kw: s.git_diff(p, from_revision="HEAD~2", to_revision="HEAD", **kw),
    lambda s, p, kw: s.git_diff(p, from_revision="HEAD~3", stat_only=True, **kw),
    lambda s, p, kw: s.git_diff(
        p, from_revision="HEAD~3", path="ünï cödé.txt", context_lines=1, **kw
    ),
    lambda s, p, kw: s.git_diff(p, from_revision="HEAD~3", limit=3, offset=2, **kw),
]


@pytest.mark.parametrize("call", USER_CALLS)
def test_server_git_log_and_diff_match_local(
    repo: Path,
    pod: Path,
    backend: RecordingGitBackend,
    user_service: Any,
    monkeypatch: pytest.MonkeyPatch,
    call: Any,
) -> None:
    expected = call(user_service, repo, {})
    _forbid_local_git(monkeypatch)
    assert call(user_service, pod, {"git_backend": backend}) == expected


def test_local_default_calls_run_git_command_exactly_as_before(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: List[Any] = []
    real = golden_git.run_git_command

    def spy(cmd: Any, **kwargs: Any) -> Any:
        seen.append((list(cmd), kwargs))
        return real(cmd, **kwargs)

    monkeypatch.setattr(golden_git, "run_git_command", spy)
    service = Golden(repo)
    service.get_blame("renamed.txt")
    service.search_commits("needle")
    assert seen[0] == (
        ["git", "blame", "--porcelain", "--", "renamed.txt"],
        {"cwd": repo, "check": True, "timeout": golden_git.BLAME_TIMEOUT_SECONDS},
    )
    assert seen[1][1] == {"cwd": repo, "check": True}


FAIL_CALLS = [
    lambda s: s.get_blame("renamed.txt"),
    lambda s: s.get_file_history("renamed.txt"),
    lambda s: s.search_commits("needle"),
    lambda s: s.search_diffs(search_string="needle"),
    lambda s: s.get_diff("HEAD~1", "HEAD"),
    lambda s: s.get_log(path="renamed.txt"),
]


@pytest.mark.parametrize("call", FAIL_CALLS)
def test_a_backend_failure_is_an_error_not_an_empty_answer(
    pod: Path,
    backend: RecordingGitBackend,
    delegated_git: RecordingGitService,
    call: Any,
) -> None:
    delegated_git.unreachable = True
    with pytest.raises(GitToolsUnavailableError, match="git-service could not run"):
        call(Golden(pod, git_backend=backend))


def test_commit_stats_failure_is_an_error_not_empty_stats(
    pod: Path,
    backend: RecordingGitBackend,
    delegated_git: RecordingGitService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = Golden(pod, git_backend=backend)
    monkeypatch.setattr(service, "_backend_log", lambda *a, **k: "")
    delegated_git.unreachable = True
    with pytest.raises(GitToolsUnavailableError):
        service._get_commit_stats("HEAD")


def test_server_git_log_failure_is_an_error(
    pod: Path,
    backend: RecordingGitBackend,
    delegated_git: RecordingGitService,
    user_service: Any,
) -> None:
    delegated_git.unreachable = True
    with pytest.raises(GitToolsUnavailableError):
        user_service.git_log(pod, author="Ada", git_backend=backend)
    with pytest.raises(GitToolsUnavailableError):
        user_service.git_diff(pod, from_revision="HEAD~1", git_backend=backend)


@pytest.mark.parametrize(
    "cmd",
    [
        ["git", "commit", "-m", "x"],
        ["git", "push", "origin"],
        ["git", "checkout", "main"],
        ["git", "reset", "--hard"],
        ["git", "config", "--get", "user.name"],
        ["git", "-c", "core.pager=sh", "log"],
        ["git", "blame", "--contents", "/etc/passwd", "--", "a"],
        ["git", "blame", "--cont=/etc/passwd", "--", "a"],
        ["git", "blame", "-S/etc/passwd", "--", "a"],
        ["git", "blame", "--ignore-revs-file=/etc/passwd", "--", "a"],
        ["git", "log", "--output=/tmp/x"],
        ["git", "log", "--outp=/tmp/x"],
        ["git", "log", "-p", "--ext-diff"],
        ["git", "show", "--textconv", "HEAD"],
        ["git", "diff", "-O/etc/passwd"],
        ["git", "diff", "--no-index", "/etc/passwd", "a"],
        ["git", "log", "--exec-path"],
        ["git", "rev-parse", "--git-path", "x"],
        ["git", "log", "--git-dir=/tmp"],
        ["git", "log", "-"],
        ["git", "log", "x\0y"],
        ["git", "blame", "-L"],
        ["git"],
    ],
)
def test_anything_but_a_read_only_history_argv_is_refused(cmd: List[str]) -> None:
    with pytest.raises(ReadOnlyGitViolation):
        require_read_only_git(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        ["git", "log", "--format=%H", "-51", "--author=--output=/x", "--", "-p"],
        ["git", "log", "-S--output=x", "-G.*", "-n5", "--skip=2", "main"],
        ["git", "rev-list", "--count", "HEAD", "--author", "--output=x"],
        ["git", "diff", "-U0", "--stat", "--end-of-options", "a..b", "--", "x"],
        ["git", "blame", "--porcelain", "-L", "1,5", "HEAD", "--", "f"],
        ["git", "show", "abc", "--numstat", "-M", "--format="],
    ],
)
def test_the_history_tools_argvs_are_allowed(cmd: List[str]) -> None:
    require_read_only_git(cmd)


def test_a_refused_argv_never_reaches_delegated_git(
    pod: Path, backend: FakeDelegatedGitGitBackend, delegated_git: RecordingGitService
) -> None:
    with pytest.raises(ReadOnlyGitViolation):
        GoldenGitReader(backend).run(["git", "commit", "-m", "x"], pod)
    assert delegated_git.calls == []


@pytest.fixture
def delegated(
    monkeypatch: pytest.MonkeyPatch, backend: FakeDelegatedGitGitBackend, pod: Path
) -> ModuleType:
    monkeypatch.setattr(
        content_backend_wiring,
        "server_content_backend",
        lambda: SimpleNamespace(is_local=False),
    )
    monkeypatch.setattr(
        git_backend_wiring, "server_delegated_git_backend", lambda: backend
    )
    monkeypatch.setattr(_legacy, "_get_golden_repos_dir", lambda: str(pod.parent))
    monkeypatch.setattr(
        _legacy, "_get_global_repo", lambda alias: {"repo_url": "git@x:r.git"}
    )
    monkeypatch.setattr(_legacy, "_resolve_repo_path", lambda alias, d: str(pod))
    monkeypatch.setattr(
        _legacy,
        "_get_access_filtering_service",
        lambda: SimpleNamespace(get_accessible_repos=lambda user: {"repo"}),
    )
    return git_read


def _payload(response: Any) -> Any:
    return json.loads(response["content"][0]["text"])


def test_git_diff_handler_reads_a_golden_repo_read_only_through_the_seam(
    delegated: ModuleType,
    delegated_git: RecordingGitService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from code_indexer.server.services import git_tools_seam

    checked: List[List[str]] = []
    real_check = git_tools_seam.require_read_only_git

    def check(cmd: Any) -> None:
        checked.append(list(cmd))
        real_check(cmd)

    monkeypatch.setattr(git_tools_seam, "require_read_only_git", check)
    _forbid_local_git(monkeypatch)
    user = SimpleNamespace(username="u")
    data = _payload(
        delegated.git_diff(
            {"repository_alias": "repo-global", "from_revision": "HEAD~1"}, user
        )
    )
    assert data["success"] is True, data
    assert "diff --git" in data["diff_text"]
    # The golden read-only reader ran it -- never the activated-copy funnel,
    # which lets writes through.
    assert checked == [["git", "diff", "--end-of-options", "HEAD~1"]]


@pytest.mark.parametrize(
    "tool, args",
    [
        ("git_diff", {"from_revision": "HEAD~1"}),
        ("handle_git_blame", {"path": "renamed.txt"}),
        ("handle_git_file_history", {"path": "renamed.txt"}),
        ("handle_git_search_commits", {"query": "needle"}),
        ("handle_git_search_diffs", {"search_string": "needle"}),
    ],
)
def test_an_invisible_golden_repo_is_not_found_before_any_backend_call(
    delegated: ModuleType,
    delegated_git: RecordingGitService,
    tool: str,
    args: Dict[str, Any],
) -> None:
    user = SimpleNamespace(username="u")
    data = _payload(
        getattr(delegated, tool)({"repository_alias": "other-global", **args}, user)
    )
    assert data["success"] is False
    assert data["error"] == "Repository 'other-global' not found."
    assert delegated_git.calls == []


@pytest.mark.parametrize(
    "tool, args",
    [
        ("handle_git_blame", {"path": "renamed.txt"}),
        ("handle_git_file_history", {"path": "renamed.txt"}),
        ("handle_git_search_commits", {"query": "needle"}),
        ("handle_git_search_diffs", {"search_string": "needle"}),
        ("git_diff", {"from_revision": "HEAD~1"}),
    ],
)
def test_handlers_report_a_backend_failure_as_an_error(
    delegated: ModuleType,
    delegated_git: RecordingGitService,
    tool: str,
    args: Dict[str, Any],
) -> None:
    delegated_git.unreachable = True
    user = SimpleNamespace(username="u")
    data = _payload(
        getattr(delegated, tool)({"repository_alias": "repo-global", **args}, user)
    )
    assert data["success"] is False
    assert "git-service" in data["error"]


def test_connect_failure_is_not_misclassified_as_timeout(
    pod: Path, backend: RecordingGitBackend, delegated_git: RecordingGitService
) -> None:
    """A non-timeout transport error must raise GitToolsUnavailableError, not TimeoutExpired."""
    delegated_git.unreachable = True
    with pytest.raises(GitToolsUnavailableError, match="git-service could not run"):
        Golden(pod, git_backend=backend).get_blame("renamed.txt")


def test_golden_blame_socket_timeout_is_the_local_timeout_result(
    pod: Path, backend: RecordingGitBackend, delegated_git: RecordingGitService
) -> None:
    """A backend error caused by a socket timeout maps to TimeoutExpired."""
    delegated_git.socket_timed_out = True
    result = Golden(pod, git_backend=backend).get_blame("renamed.txt")
    assert isinstance(result, golden_git.BlameErrorResult)
    assert result.error == "Git blame timed out after 30 seconds"


def test_typed_timeout_detection_from_backend() -> None:
    class DelegatedGitTimeoutError(subprocess.CalledProcessError):
        pass

    timeout_err = DelegatedGitTimeoutError(1, "git", stderr="timed out")
    assert _is_typed_timeout(timeout_err)
    plain_err = subprocess.CalledProcessError(1, "git", stderr="connection refused")
    assert not _is_typed_timeout(plain_err)


def test_file_history_follows_a_rename_through_the_seam(
    pod: Path, backend: RecordingGitBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plain log, the single-commit rename probe, then --follow -- all git_exec,
    all within the read-only allowlist, with --follow bounded."""
    monkeypatch.setattr(golden_git, "time", SimpleNamespace(monotonic=lambda: 0.0))
    result = Golden(pod, git_backend=backend).get_file_history("renamed.txt")
    assert result.follow_mode == golden_git.FOLLOW_MODE_FOLLOW
    assert result.renamed_from == "a.txt"
    assert [args[0] for args, _ in backend.executions] == ["log", "show", "log"]
    assert "--follow" not in backend.executions[0][0]
    assert "--follow" in backend.executions[2][0]
    assert backend.executions[2][1] == int(golden_git.FOLLOW_BUDGET_SECONDS)


def test_file_history_follow_killed_by_delegated_git_returns_plain_history(
    pod: Path, backend: RecordingGitBackend, delegated_git: RecordingGitService
) -> None:
    """git-service killing --follow at its deadline is the budget running out,
    not an outage: the plain history since the rename is the answer."""
    delegated_git.follow_killed = True
    result = Golden(pod, git_backend=backend).get_file_history("renamed.txt")
    assert result.follow_mode == golden_git.FOLLOW_MODE_PLAIN_FOLLOW_TIMED_OUT
    assert [c.subject for c in result.commits][-1].startswith("rename a -> renamed")
