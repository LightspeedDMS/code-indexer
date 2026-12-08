"""
Centralized Git command runner with dubious ownership handling.

This module provides a robust way to run git commands that properly handles
the "dubious ownership" error that occurs when running under sudo or in
environments where the repository owner differs from the current user.

Additionally provides retry logic for transient git failures with full
exception logging.
"""

import os
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from cidx_sdk.seams.git import redact_url_credentials

from code_indexer.utils.git_invoker import get_git_invoker, is_mutating_git

# The ONE bound for local metadata git calls on the push, pull and fetch
# paths (argument validation, upstream checks, remote URL resolution) --
# metadata lookups, not indexing work. Read as
# git_runner.REMOTE_RESOLVE_TIMEOUT_SECONDS at call time.
REMOTE_RESOLVE_TIMEOUT_SECONDS = 30


# Bug #2012 through the git seam: the owning job's cancel check, set for a
# block of work by ``git_cancel_scope``. Every git command that bottoms out
# here inside the block -- whichever caller or GitBackend method built it --
# runs cancellable, so a cancelled refresh stops mid-command without every
# backend method taking the check as a parameter. Context-local, so it never
# leaks into another thread's work.
_scoped_cancel_check: ContextVar[Optional[Callable[[], bool]]] = ContextVar(
    "cidx_git_cancel_check", default=None
)


_OCTAL_ESCAPE_LEN = len(b"\\303")
_C_ESCAPES = {
    ord("a"): 7,
    ord("b"): 8,
    ord("t"): 9,
    ord("n"): 10,
    ord("v"): 11,
    ord("f"): 12,
    ord("r"): 13,
}


# ^ external git C-quotes a path holding '"', '\\' or control chars even with core.quotePath=false
def read_git_quoted_path(raw: bytes) -> Tuple[bytes, bytes]:
    out = bytearray()
    index = 1
    while index < len(raw):
        byte = raw[index]
        if byte == ord('"'):
            return bytes(out), raw[index + 1 :]
        if byte == ord("\\") and index + 1 < len(raw):
            escaped = raw[index + 1]
            if ord("0") <= escaped <= ord("7"):
                out.append(int(raw[index + 1 : index + _OCTAL_ESCAPE_LEN], 8))
                index += _OCTAL_ESCAPE_LEN
                continue
            out.append(_C_ESCAPES.get(escaped, escaped))
            index += 2
            continue
        out.append(byte)
        index += 1
    raise ValueError(f"unterminated quoted path in git output: {raw!r}")


def git_path_from_text(field_text: str) -> str:
    raw = os.fsencode(field_text)
    return os.fsdecode(read_git_quoted_path(raw)[0] if raw.startswith(b'"') else raw)


@contextmanager
def git_cancel_scope(cancel_check: Optional[Callable[[], bool]]) -> Iterator[None]:
    """Make every git command run through ``run_git_command`` in this block
    cancellable by *cancel_check* (None: leave any enclosing scope as is)."""
    if cancel_check is None:
        yield
        return
    token = _scoped_cancel_check.set(cancel_check)
    try:
        yield
    finally:
        _scoped_cancel_check.reset(token)


def get_git_environment(project_dir: Path) -> Dict[str, str]:
    """
    Get environment variables for git commands to handle dubious ownership
    and prevent SSH interactive prompts.

    This is critical for running under sudo or in environments where the
    repository owner differs from the current user (e.g., Docker, CI/CD,
    claude batch server).

    Merges the non-interactive SSH env vars from build_non_interactive_git_env
    so that every remote git operation using this function fails fast instead
    of blocking on an SSH password prompt.

    Args:
        project_dir: Path to the project directory

    Returns:
        Dictionary of environment variables for git commands
    """
    from code_indexer.server.git.git_subprocess_env import build_non_interactive_git_env

    # Start with SSH-safe base (GIT_SSH_COMMAND + GIT_TERMINAL_PROMPT + os.environ)
    env: Dict[str, str] = build_non_interactive_git_env()

    # Handle dubious ownership by setting safe.directory
    # This allows git to work even when the repo is owned by a different user
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "safe.directory"
    env["GIT_CONFIG_VALUE_0"] = str(project_dir.resolve())

    # Preserve any existing GIT_CONFIG_* variables from the calling environment
    # This is important for environments like claude batch server that may set
    # their own git configuration
    config_count = 1
    for key in os.environ:
        if key.startswith("GIT_CONFIG_") and not key.startswith("GIT_CONFIG_KEY_0"):
            # Parse existing GIT_CONFIG_* variables
            if key.startswith("GIT_CONFIG_KEY_"):
                idx = key.replace("GIT_CONFIG_KEY_", "")
                if idx.isdigit() and int(idx) > 0:
                    # Shift the index to make room for our safe.directory at index 0
                    new_idx = int(idx) + 1
                    env[f"GIT_CONFIG_KEY_{new_idx}"] = os.environ[key]
                    if f"GIT_CONFIG_VALUE_{idx}" in os.environ:
                        env[f"GIT_CONFIG_VALUE_{new_idx}"] = os.environ[
                            f"GIT_CONFIG_VALUE_{idx}"
                        ]
                    config_count = max(config_count, new_idx + 1)

    # Update the count to reflect all config entries
    env["GIT_CONFIG_COUNT"] = str(config_count)

    return env


def _mask_url_credentials(value: Any) -> Any:
    """*value* with the userinfo of every ``scheme://user:secret@host`` URL
    masked, keeping its type: str and bytes (round-tripped losslessly through
    surrogateescape) are masked, anything else (None) is returned as is."""
    if isinstance(value, str):
        return redact_url_credentials(value)
    if isinstance(value, bytes):
        text = value.decode("utf-8", "surrogateescape")
        return redact_url_credentials(text).encode("utf-8", "surrogateescape")
    return value


_GitFailure = Union[subprocess.CalledProcessError, subprocess.TimeoutExpired]


def _without_url_credentials(error: _GitFailure) -> _GitFailure:
    """*error* with URL credentials masked in what it reports: its command
    (``str(error)`` prints it -- a ``git clone https://user:token@host/...`` (trufflehog:ignore betterleaks:allow placeholder)
    carries the token on argv), output and stderr. The command is a new list;
    the caller's argv is not touched. The ``credentials_url`` route keeps the
    credential off argv; this covers a URL that embeds one, and output git
    echoes back whichever route ran it (here or through the GitInvoker)."""
    command = (
        [_mask_url_credentials(arg) for arg in error.cmd]
        if isinstance(error.cmd, (list, tuple))
        else _mask_url_credentials(error.cmd)
    )
    output = _mask_url_credentials(error.output)
    stderr = _mask_url_credentials(error.stderr)
    if isinstance(error, subprocess.CalledProcessError):
        return subprocess.CalledProcessError(
            error.returncode, command, output=output, stderr=stderr
        )
    return subprocess.TimeoutExpired(
        command, error.timeout, output=output, stderr=stderr
    )


def run_git_command(
    cmd: List[str],
    cwd: Path,
    check: bool = True,
    capture_output: bool = True,
    text: bool = True,
    timeout: Optional[float] = None,
    credentials_url: Optional[str] = None,
    run_time_config: Sequence[Tuple[str, str]] = (),
    cancel_check: Optional[Callable[[], bool]] = None,
    **kwargs,
) -> subprocess.CompletedProcess:
    """
    Run a git command with proper environment handling for dubious ownership.

    ``cancel_check``: the owning job's cancel check -- this argument, else
    the enclosing ``git_cancel_scope``'s. When set, the command runs through
    ``run_with_cancel`` (its own process group, terminated on cancel with
    SubprocessCancelledError); None runs it with ``subprocess.run``. A
    delegated mutation cannot be killed mid-request: a cancelled job raises
    before it is sent.

    Args:
        cmd: Git command as a list (e.g., ["git", "status"])
        cwd: Working directory for the command
        check: Whether to raise CalledProcessError on non-zero exit
        capture_output: Whether to capture stdout and stderr
        text: Whether to decode output as text
        timeout: Optional timeout in seconds
        credentials_url: The registered repository URL for a network
            command; its credentials are supplied to git at run time
            through the environment (never on argv nor stored in the
            clone). None when the command needs none.
        run_time_config: (key, value) git configuration for this run only,
            supplied through the environment; never stored in the clone.
        **kwargs: Additional arguments to pass to subprocess.run

    Returns:
        CompletedProcess instance with the command result

    Raises:
        subprocess.CalledProcessError: If check=True and command fails
        subprocess.TimeoutExpired: If timeout is exceeded
    """
    from code_indexer.server.git.git_subprocess_env import (
        append_run_time_git_config,
        supply_remote_credentials,
    )

    if not cmd or cmd[0] != "git":
        raise ValueError("Command must start with 'git'")

    # Delegation seam (the related change Phase 2): this is the ONE chokepoint every git
    # call bottoms out at (LocalGitBackend AND GitOperationsService both reach
    # here), so a deployment that must not run git mutations in the cidx image
    # installs a GitInvoker and every mutation delegates -- with zero call-site
    # changes. Reads stay local (is_mutating_git); with no invoker installed the
    # native subprocess path below runs, exactly as today.
    if cancel_check is None:
        cancel_check = _scoped_cancel_check.get()

    invoker = get_git_invoker()
    if invoker is not None and is_mutating_git(cmd):
        if cancel_check is not None and cancel_check():
            from code_indexer.server.utils.cancellable_subprocess import (
                SubprocessCancelledError,
            )

            raise SubprocessCancelledError(
                f"git {cmd[1] if len(cmd) > 1 else ''} not sent: the job was cancelled"
            )
        completed: "subprocess.CompletedProcess[str]" = invoker.run(
            cmd, cwd, timeout=timeout
        )
        if check and completed.returncode != 0:
            raise _without_url_credentials(
                subprocess.CalledProcessError(
                    completed.returncode,
                    cmd,
                    output=completed.stdout,
                    stderr=completed.stderr,
                )
            )
        return completed

    # Get the proper environment with safe.directory configuration
    env = get_git_environment(cwd)

    # Merge any environment from kwargs if provided
    if "env" in kwargs:
        env.update(kwargs["env"])
        kwargs.pop("env")

    # Appended after the safe.directory/inherited GIT_CONFIG_* entries.
    if run_time_config:
        append_run_time_git_config(env, run_time_config)
    supply_remote_credentials(env, credentials_url)

    # Output that echoes the supplied credential is redacted before it can
    # reach any exception, log or response. (CalledProcessError and
    # TimeoutExpired both carry settable output/stderr; redact_command_output
    # returns None and other non-text values unchanged.)
    from code_indexer.server.git.git_subprocess_env import (
        supplied_credential_secret,
    )
    from code_indexer.utils.credential_redaction import redact_command_output

    # The supplied credential is known exactly: masked at every occurrence.
    secret = supplied_credential_secret(credentials_url)
    supplied = [secret] if secret is not None else []

    def redact_supplied(text: Any) -> Any:
        """The ONE redactor for this command's output: the supplied
        credential masked at every occurrence. Also handed to the
        cancellable runner, which logs lines while git is still running."""
        if not credentials_url:
            return text
        return redact_command_output(text, [credentials_url], supplied)

    try:
        if cancel_check is None:
            result = subprocess.run(
                cmd,
                cwd=cwd,
                check=check,
                capture_output=capture_output,
                text=text,
                timeout=timeout,
                env=env,
                **kwargs,
            )
        else:
            from code_indexer.server.utils.cancellable_subprocess import (
                run_with_cancel,
            )

            result = run_with_cancel(
                cmd,
                cancel_check,
                cwd=cwd,
                check=check,
                capture_output=capture_output,
                text=text,
                timeout=timeout,
                env=env,
                redact=redact_supplied,
                **kwargs,
            )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        error.output = redact_supplied(error.output)
        error.stderr = redact_supplied(error.stderr)
        raise _without_url_credentials(error) from None
    result.stdout = redact_supplied(result.stdout)
    result.stderr = redact_supplied(result.stderr)
    return result


def run_git_command_with_retry(
    cmd: List[str],
    cwd: Path,
    check: bool = True,
    capture_output: bool = True,
    text: bool = True,
    timeout: Optional[float] = None,
    **kwargs,
) -> subprocess.CompletedProcess:
    """
    Run a git command with automatic retry logic for transient failures.

    Wraps run_git_command with retry capability. If a git command fails with
    CalledProcessError, it will be retried once after a 1-second delay.
    Timeout errors are not retried as they are not transient.

    Args:
        cmd: Git command as a list (e.g., ["git", "status"])
        cwd: Working directory for the command
        check: Whether to raise CalledProcessError on non-zero exit
        capture_output: Whether to capture stdout and stderr
        text: Whether to decode output as text
        timeout: Optional timeout in seconds
        **kwargs: Additional arguments to pass to subprocess.run

    Returns:
        CompletedProcess instance with the command result

    Raises:
        subprocess.CalledProcessError: If check=True and command fails after retries
        subprocess.TimeoutExpired: If timeout is exceeded (not retried)
    """
    MAX_RETRIES = 1
    RETRY_DELAY_SECONDS = 1

    attempt = 0
    last_exception: Optional[Exception] = None

    while attempt <= MAX_RETRIES:
        try:
            # Execute via run_git_command so the git-invoker delegation seam
            # (the related change Phase 2) applies here too: network-touching mutations
            # (fetch/pull/push) run through the retry path, and delegating a git
            # command must not depend on which entry point a caller happens to
            # use. run_git_command builds the safe.directory env, merges any
            # kwargs env, and raises CalledProcessError on a non-zero exit under
            # check=True (native AND delegated paths alike), which the retry loop
            # below catches -- so retry semantics are unchanged.
            result = run_git_command(
                cmd,
                cwd,
                check=check,
                capture_output=capture_output,
                text=text,
                timeout=timeout,
                **kwargs,
            )

            # Success - return immediately
            return result

        except subprocess.CalledProcessError as e:
            last_exception = e

            # Log failure with full command details
            _log_git_failure(
                exception=e,
                cmd=cmd,
                cwd=cwd,
                attempt=attempt + 1,
                max_attempts=MAX_RETRIES + 1,
            )

            # If this was the last attempt, re-raise
            if attempt >= MAX_RETRIES:
                raise last_exception

            # Wait before retry
            time.sleep(RETRY_DELAY_SECONDS)
            attempt += 1

        except subprocess.TimeoutExpired as e:
            last_exception = e

            # Log timeout with command details
            _log_git_timeout(
                exception=e,
                cmd=cmd,
                cwd=cwd,
                timeout=timeout,
            )

            # Timeouts should not be retried (not transient)
            raise last_exception

    # Should never reach here, but safety fallback
    # Raise RuntimeError as a last resort
    raise RuntimeError(
        f"Git command failed without proper exception handling: {' '.join(cmd)}"
    )


def _log_git_failure(
    exception: subprocess.CalledProcessError,
    cmd: List[str],
    cwd: Path,
    attempt: int,
    max_attempts: int,
) -> None:
    """Log a git command failure with full context.

    Args:
        exception: The CalledProcessError that occurred
        cmd: Git command that failed
        cwd: Working directory
        attempt: Current attempt number (1-indexed)
        max_attempts: Maximum number of attempts
    """
    from .exception_logger import ExceptionLogger

    logger = ExceptionLogger.get_instance()
    if logger:
        context = {
            "git_command": " ".join(cmd),
            "cwd": str(cwd),
            "returncode": exception.returncode,
            "stdout": getattr(exception, "stdout", ""),
            "stderr": getattr(exception, "stderr", ""),
            "attempt": f"{attempt}/{max_attempts}",
        }

        # Create a descriptive exception message
        failure_msg = (
            f"Git command failed (attempt {attempt}/{max_attempts}): {' '.join(cmd)}"
        )

        # Create a new exception with context for logging
        logged_exception = Exception(failure_msg)
        logger.log_exception(logged_exception, context=context)


def _log_git_timeout(
    exception: subprocess.TimeoutExpired,
    cmd: List[str],
    cwd: Path,
    timeout: Optional[float],
) -> None:
    """Log a git command timeout with full context.

    Args:
        exception: The TimeoutExpired that occurred
        cmd: Git command that timed out
        cwd: Working directory
        timeout: Timeout value in seconds
    """
    from .exception_logger import ExceptionLogger

    logger = ExceptionLogger.get_instance()
    if logger:
        context = {
            "git_command": " ".join(cmd),
            "cwd": str(cwd),
            "timeout": timeout,
        }

        timeout_msg = f"Git command timeout: {' '.join(cmd)}"
        logged_exception = Exception(timeout_msg)
        logger.log_exception(logged_exception, context=context)


def is_git_repository(project_dir: Path) -> bool:
    """
    Check if a directory is a git repository.

    This properly handles dubious ownership errors.

    Args:
        project_dir: Path to check

    Returns:
        True if the directory is a git repository, False otherwise
    """
    try:
        run_git_command(
            ["git", "rev-parse", "--git-dir"],
            cwd=project_dir,
            check=True,
        )
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def get_current_branch(project_dir: Path) -> Optional[str]:
    """
    Get the current git branch name.

    Args:
        project_dir: Path to the git repository

    Returns:
        Branch name or None if not in a git repo or on detached HEAD
    """
    try:
        result = run_git_command(
            ["git", "branch", "--show-current"],
            cwd=project_dir,
            check=True,
        )
        branch = result.stdout.strip()

        if not branch:
            # Handle detached HEAD
            try:
                result = run_git_command(
                    ["git", "rev-parse", "--short", "HEAD"],
                    cwd=project_dir,
                    check=True,
                )
                return f"detached-{result.stdout.strip()}"
            except subprocess.CalledProcessError:
                return None

        return str(branch)
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def get_current_commit(project_dir: Path, short: bool = False) -> Optional[str]:
    """
    Get the current commit hash.

    Args:
        project_dir: Path to the git repository
        short: Whether to return short hash (7 chars) or full hash

    Returns:
        Commit hash or None if not in a git repo
    """
    try:
        cmd = ["git", "rev-parse"]
        if short:
            cmd.append("--short")
        cmd.append("HEAD")

        result = run_git_command(
            cmd,
            cwd=project_dir,
            check=True,
        )
        return str(result.stdout.strip())
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
