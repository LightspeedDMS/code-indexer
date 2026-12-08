"""
cidx's git TOOLS on a working copy that is not on this pod.

``GitOperationsService`` (git_status, git_diff, git_log, git_stage, git_commit,
git_push, git_branch_*, git_stash_*, conflicts, ...) runs git in a user's
activated working copy and parses git's own output. Under
``content_backend='delegated'`` that copy exists only on the shared volume, so
the git runs in the git service, addressed by the copy's path (``cow_path``):

* local subcommands -> ``GitCommandRunner.run`` (the git service ``git_exec``): git's
  raw stdout, exit code and stderr, so the service's parsing is unchanged;
  commit attribution (GIT_AUTHOR_* / GIT_COMMITTER_*) travels as an identity;
* ``fetch`` / ``pull`` / ``push`` -> the backend's structured network
  operations, which carry the git service's credentials (cidx holds none);
* working-tree file reads (conflict markers) -> the content seam.

GOLDEN repositories are read-only: the history tools (blame, file history,
commit/diff search, diffs, filtered logs, commit stats) run through
:class:`GoldenGitReader`, which lets only the read-only subcommands and the
options those tools build reach ``git_exec`` (:func:`require_read_only_git`).

Under the local default :func:`delegated_git_tools` is None and the service
runs exactly the code it always has. A delegated server whose git backend
cannot run the tools refuses (:class:`GitToolsUnavailableError`) -- it never
runs git on this pod, where the copy does not exist.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

from code_indexer.server.storage.shared.git_backend import GitCommandRunner
from code_indexer.utils.subprocess_diagnostics import redact_url_credentials

#: git's commit-identity variables -> the git service ``git_exec`` identity fields.
_IDENTITY_ENV = {
    "GIT_AUTHOR_NAME": "author_name",
    "GIT_AUTHOR_EMAIL": "author_email",
    "GIT_COMMITTER_NAME": "committer_name",
    "GIT_COMMITTER_EMAIL": "committer_email",
}

#: The network subcommands, which run as the backend's structured operations.
_NETWORK = ("fetch", "pull", "push")
_END_OF_OPTIONS = "--end-of-options"

PathLike = Union[str, Path]


class GitToolsUnavailableError(RuntimeError):
    """The repository is not on this pod and the git seam cannot run the tools."""


class ReadOnlyGitViolation(ValueError):
    """A git argv a golden (read-only) repository must not run."""


# -- golden repositories: read-only git through git_exec ----------------------


class _ReadOnlyOptions:
    """The options one read-only subcommand may take (whole arguments)."""

    def __init__(
        self,
        flags: Sequence[str] = (),
        value_options: Sequence[str] = (),
        separate_value: Sequence[str] = (),
        attached: str = "",
    ) -> None:
        self.flags = frozenset(flags)
        #: ``--name=<value>``: any value (git reads it as one argument).
        self.value_options = tuple(value_options)
        #: ``--name <value>``: the next argument is a value, whatever its text.
        self.separate_value = frozenset(separate_value)
        #: Short options with their value attached (``-51``, ``-U3``, ``-S<text>``).
        self.attached = re.compile(attached, re.DOTALL) if attached else None

    def allows(self, arg: str) -> bool:
        return (
            arg in self.flags
            or arg.startswith(self.value_options)
            or bool(self.attached and self.attached.fullmatch(arg))
        )


#: Golden repositories are read-only: exactly the subcommands and options the
#: golden history tools build (global_repos/git_operations.py, and git_log /
#: git_diff in server/services/git_operations_service.py). Nothing here writes
#: a file, reads one from outside the repository, or runs a program.
_READ_ONLY_GIT = {
    "log": _ReadOnlyOptions(
        flags=(
            "--numstat",
            "--name-status",
            "--name-only",
            "--follow",
            "--extended-regexp",
            "--regexp-ignore-case",
        ),
        value_options=(
            "--format=",
            "--grep=",
            "--author=",
            "--since=",
            "--until=",
            "--skip=",
        ),
        # A count (-51, -n50) or a pickaxe term (-S<text> / -G<regex>).
        attached=r"-(\d+|n\d+|[SG].+)",
    ),
    "show": _ReadOnlyOptions(
        flags=("--numstat", "--name-status", "-M", "-p"), value_options=("--format=",)
    ),
    "diff": _ReadOnlyOptions(
        flags=("--numstat", "--name-status", "--stat"), attached=r"-U\d+"
    ),
    "blame": _ReadOnlyOptions(flags=("--porcelain",), separate_value=("-L",)),
    "rev-parse": _ReadOnlyOptions(flags=("--verify", "-q", "--git-dir")),
    "rev-list": _ReadOnlyOptions(
        flags=("--count",), separate_value=("--since", "--until", "--author")
    ),
}

_END_OF_OPTIONS = "--end-of-options"


def require_read_only_git(cmd: Sequence[str]) -> None:
    """Refuse (:class:`ReadOnlyGitViolation`) any argv but a read-only one.

    An allowlist, not a denylist: the subcommand must be one of
    ``_READ_ONLY_GIT`` and every option-shaped argument before ``--`` /
    ``--end-of-options`` one that subcommand's golden tools build. Git accepts
    unambiguous abbreviations of long options (``blame --cont=<file>`` is
    ``--contents``), so a denylist of dangerous options cannot be complete;
    matching whole arguments is.
    """
    if len(cmd) < 2 or cmd[0] != "git":
        raise ReadOnlyGitViolation("Command must start with 'git' and a subcommand")
    options = _READ_ONLY_GIT.get(cmd[1])
    if options is None:
        raise ReadOnlyGitViolation(
            f"git {cmd[1]} is not a read-only history command; golden "
            "repositories are never modified"
        )
    if any("\0" in arg for arg in cmd):
        raise ReadOnlyGitViolation("git arguments may not contain NUL")
    args = list(cmd[2:])
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("--", _END_OF_OPTIONS):
            return  # Everything after is a revision or a path, never an option.
        if arg in options.separate_value:
            if i + 1 >= len(args):
                raise ReadOnlyGitViolation(f"git option {arg} needs a value")
            i += 2
            continue
        if arg.startswith("-") and not options.allows(arg):
            raise ReadOnlyGitViolation(
                f"git {cmd[1]} option {arg.split('=')[0]!r} is not allowed on a "
                "golden repository (read-only history commands only)"
            )
        i += 1


class GoldenGitReader:
    """Read-only git on a golden repository through the git service ``git_exec``.

    ``run_git_command`` semantics -- text stdout decoded as a local run, a
    ``CalledProcessError`` for git's own non-zero exit when *check* -- so the
    history tools' parsers see exactly what local git prints. A failure to
    reach git at all (transport, the git service refusal) is NOT a git exit: it raises
    :class:`GitToolsUnavailableError`, never a ``CalledProcessError`` a caller
    could read as "no commits" / "not found". A the git service timeout raises
    ``subprocess.TimeoutExpired``, as the local run does.
    """

    def __init__(self, backend: GitCommandRunner) -> None:
        self._backend = backend

    def run(
        self,
        cmd: Sequence[str],
        cwd: PathLike,
        check: bool = True,
        timeout: Optional[float] = None,
    ) -> "subprocess.CompletedProcess[str]":
        require_read_only_git(cmd)
        try:
            result: "subprocess.CompletedProcess[str]" = self._backend.run(
                str(cwd), list(cmd[1:]), timeout=timeout
            )
        except subprocess.CalledProcessError as e:
            detail = str(e.stderr or e)
            # A typed timeout too, not only the git service's "timed out after" text:
            # the git service's own kill reads "block timeout reached" and a socket
            # timeout carries neither, and a caller with a budget (file
            # history's --follow) must see TimeoutExpired, not an outage.
            if timeout is not None and (
                "timed out after" in detail or _is_typed_timeout(e)
            ):
                raise subprocess.TimeoutExpired(list(cmd), timeout) from e
            raise GitToolsUnavailableError(
                f"the git service could not run git {cmd[1]} on {cwd}: {detail}"
            ) from e
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode,
                list(cmd),
                output=redact_url_credentials(result.stdout),
                stderr=redact_url_credentials(result.stderr),
            )
        return result


def golden_git_reader(git_backend: Any) -> GoldenGitReader:
    """The read-only reader over the server's git backend, or a refusal when
    the backend plugin cannot run git (no the git service ``git_exec``)."""
    from code_indexer.server.services.delegated_refusal import (
        DelegatedRepositoryUnsupportedError,
    )

    if not isinstance(git_backend, GitCommandRunner):
        raise DelegatedRepositoryUnsupportedError(
            "git history on golden repositories",
            "the git backend plugin cannot run git (no the git service git_exec), and "
            "this pod does not hold the repository",
        )
    return GoldenGitReader(git_backend)


class DelegatedGitTools:
    """The git tools' git, through the git backend (the git service) and the content seam."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend

    # -- git ----------------------------------------------------------------

    def run(
        self,
        cmd: Sequence[str],
        cwd: PathLike,
        *,
        check: bool = True,
        timeout: Optional[float] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> "subprocess.CompletedProcess[str]":
        """``run_git_command`` semantics: CompletedProcess, CalledProcessError
        when *check* and git failed."""
        if not cmd or cmd[0] != "git" or len(cmd) < 2:
            raise ValueError("Command must start with 'git' and name a subcommand")
        if cmd[1] in _NETWORK:
            return self._network(list(cmd), str(cwd), check=check, timeout=timeout)
        result: "subprocess.CompletedProcess[str]" = self._backend.run(
            str(cwd), list(cmd[1:]), timeout=timeout, identity=_identity(env)
        )
        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode,
                list(cmd),
                output=redact_url_credentials(result.stdout),
                stderr=redact_url_credentials(result.stderr),
            )
        return result

    def _network(
        self, cmd: List[str], repo: str, *, check: bool, timeout: Optional[float]
    ) -> "subprocess.CompletedProcess[str]":
        verb = cmd[1]
        positionals = [a for a in cmd[2:] if a != _END_OF_OPTIONS]
        if any(a.startswith("-") for a in positionals):
            raise GitToolsUnavailableError(
                f"git {verb} with options cannot run through the git seam: {cmd[2:]}"
            )
        remote = positionals[0] if positionals else "origin"
        branch = positionals[1] if len(positionals) > 1 else None
        try:
            if verb == "push":
                pushed: "subprocess.CompletedProcess[str]" = self._backend.push(
                    repo, remote, branch, timeout=timeout
                )
                return subprocess.CompletedProcess(cmd, 0, pushed.stdout or "", "")
            if verb == "pull":
                self._backend.pull(repo, remote=remote, branch=branch, timeout=timeout)
            else:
                self._backend.fetch(repo, remote, timeout=timeout)
        except subprocess.CalledProcessError as e:
            if check:
                raise
            return subprocess.CompletedProcess(
                cmd, e.returncode or 1, str(e.output or ""), str(e.stderr or "")
            )
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def merge_in_progress(self, repo_path: PathLike) -> bool:
        """Whether a merge is in progress (``.git/MERGE_HEAD`` exists)."""
        result = self.run(
            ["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
            repo_path,
            check=False,
        )
        return result.returncode == 0

    # -- working-tree files -------------------------------------------------

    @staticmethod
    def read_worktree_text(repo_path: PathLike, file_path: str) -> Optional[str]:
        """A working-tree file's text through the content seam; None if absent.

        Confinement is lexical (no local tree to resolve against): a path that
        leaves the repository raises ValueError, as the local resolver does.
        Undecodable bytes raise UnicodeDecodeError (callers treat as binary);
        an unreadable file raises OSError.
        """
        from code_indexer.server.services.file_service import (
            content_seam_source,
            fetch_one,
        )
        from code_indexer.server.storage.shared.content_backend import (
            UNREADABLE_FETCH_ERRORS,
        )
        from code_indexer.utils.path_confinement import confine_relative_path

        try:
            rel = confine_relative_path(file_path)
        except PermissionError as e:
            raise ValueError(
                f"File path escapes repository boundary: {file_path}"
            ) from e
        if not rel:
            raise ValueError(f"File path escapes repository boundary: {file_path}")
        fetched = fetch_one(content_seam_source(str(repo_path)), rel)
        if fetched.error is None:
            return bytes(fetched.data).decode("utf-8", errors="strict")
        if fetched.error in UNREADABLE_FETCH_ERRORS:
            raise OSError(f"Cannot read '{file_path}': {fetched.error}")
        return None


def _identity(env: Optional[Mapping[str, str]]) -> Optional[Dict[str, str]]:
    """The commit identity a caller's env carries. Any OTHER git variable the
    caller SET cannot cross the seam, so it is refused rather than silently
    dropped; one merely inherited from os.environ is this process's own
    environment (the git service has its own) and is not the caller's request."""
    if not env:
        return None
    identity = {
        field: env[name] for name, field in _IDENTITY_ENV.items() if env.get(name)
    }
    unsupported = sorted(
        k
        for k in env
        if k.startswith("GIT_")
        and k not in _IDENTITY_ENV
        and env.get(k)
        and env.get(k) != os.environ.get(k)
    )
    if unsupported:
        raise GitToolsUnavailableError(
            f"git environment {unsupported} cannot run through the git seam"
        )
    return identity or None


def delegated_git_tools() -> Optional[DelegatedGitTools]:
    """The delegated git tools, or None to run git on this pod (the default).

    None unless the running server's content backend is delegated. Then the
    git backend must be the delegated one AND run the tools; otherwise this
    refuses -- the repository is not on this pod.
    """
    from code_indexer.server.startup.content_backend_wiring import (
        is_content_seam_delegated,
    )
    from code_indexer.server.startup.git_backend_wiring import (
        server_delegated_git_backend,
    )

    if not is_content_seam_delegated():
        return None
    backend = server_delegated_git_backend()
    if backend is None or not isinstance(backend, GitCommandRunner):
        raise GitToolsUnavailableError(
            "Repositories are not on this server (content_backend='delegated') "
            "and the git backend cannot run cidx's git tools: set "
            "git_backend='delegated' with a the git service plugin that provides run/push "
            "(the git service git_exec)."
        )
    return DelegatedGitTools(backend)


def _is_typed_timeout(exc: BaseException) -> bool:
    """True when *exc* is a backend-typed timeout (``DelegatedGitTimeoutError``) or
    its ``__cause__`` chain contains a transport timeout. The typed check avoids
    substring matching on arbitrary error text."""
    cls_name = type(exc).__name__
    if cls_name == "DelegatedGitTimeoutError":
        return True
    cause = exc.__cause__
    while cause is not None:
        if type(cause).__name__ in (
            "DelegatedGitTimeoutError",
            "timeout",
            "TimeoutError",
        ):
            return True
        cause = cause.__cause__
    return False
