"""
Shared helper utilities for CIDX E2E tests.

These helpers wrap common operations used across all 4 E2E phases:
  - CLI invocation via subprocess
  - Authentication (login to CIDX server)
  - MCP JSON-RPC calls
  - REST API calls
  - Job polling
  - Server readiness polling

All helpers are stateless functions. Fixtures that depend on them are
defined in conftest.py.

No mocking -- all helpers exercise real subprocess, real HTTP, real CLI.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Protocol, overload

import httpx
import pytest
from fastapi.testclient import TestClient


class ClientResponse(Protocol):
    @property
    def status_code(self) -> int: ...

    @property
    def text(self) -> str: ...

    def json(self, **kwargs: Any) -> Any: ...

    def raise_for_status(self) -> ClientResponse: ...


SyncClient = httpx.Client | TestClient

#: Every feature distribution this repository ships. Each e2e server's
#: bootstrap config.json enables them all, as a deployment that offers them
#: does (``enabled_features``); without it the server would start with none
#: of the X-Ray, SCIP, wiki, memory or dependency-map tools and pages.
#: e2e-automation.sh reads the same file for the servers it starts.
E2E_ENABLED_FEATURES: list[str] = json.loads(
    (Path(__file__).parent / "enabled_features.json").read_text(encoding="utf-8")
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# CI hard-fail marker + loud skip-guard helpers (Story #1123)
#
# Policy: locally these guards call pytest.skip() with a LOUD, specific reason
# so the AC1 SKIP SUMMARY can enumerate it meaningfully.  In CI (when the env
# var CIDX_E2E_REQUIRE_ALL=true or CIDX_E2E_REQUIRE_ALL=1) they raise
# RuntimeError instead so a missing prerequisite is a hard build failure.
# ---------------------------------------------------------------------------

CI_REQUIRE_ALL_ENV_VAR = "CIDX_E2E_REQUIRE_ALL"
"""Env var that switches skip guards from soft-skip to hard-fail.

Set to 'true' or '1' in CI to ensure missing prerequisites fail the build
rather than silently skipping tests.
"""


def is_ci_require_all() -> bool:
    """Return True when CIDX_E2E_REQUIRE_ALL is set to a truthy value."""
    val = os.environ.get(CI_REQUIRE_ALL_ENV_VAR, "").strip().lower()
    return val in ("true", "1", "yes")


def _guard(reason: str) -> None:
    """Shared dispatch: hard-fail in CI, soft-skip locally."""
    if is_ci_require_all():
        raise RuntimeError(
            f"{reason}  "
            f"[Hard-fail: {CI_REQUIRE_ALL_ENV_VAR}=true requires all prerequisites present]"
        )
    pytest.skip(reason)


def _xray_cli_path() -> Path:
    """Return the path the SERVER UNDER TEST will actually use for xray-cli.

    Delegates to the production resolver rather than re-deriving
    rust/target/release/xray-cli from this file's location, so the gate and
    the server can never disagree: when CIDX_XRAY_CLI_PATH points at a
    prebuilt binary (a packaged/containerised install), these tests must RUN,
    not skip because a source-tree build output happens to be absent.
    """
    from cidx_xray.rust_backend import resolve_xray_cli_path

    return resolve_xray_cli_path()


def require_voyage_key() -> None:
    """Skip (or hard-fail in CI) when no VoyageAI API key is configured.

    Checks VOYAGE_API_KEY and E2E_VOYAGE_API_KEY environment variables.
    When either is set the guard passes silently.

    Raises:
        pytest.skip.Exception: Locally when neither key variable is set.
        RuntimeError: In CI (CIDX_E2E_REQUIRE_ALL=true) when neither key is set.
    """
    if os.environ.get("VOYAGE_API_KEY") or os.environ.get("E2E_VOYAGE_API_KEY"):
        return
    _guard(
        "VoyageAI API key is not configured -- set VOYAGE_API_KEY or "
        "E2E_VOYAGE_API_KEY to enable semantic-search tests."
    )


def require_cohere_key() -> None:
    """Skip (or hard-fail in CI) when no Cohere API key is configured.

    Checks CO_API_KEY and E2E_COHERE_API_KEY environment variables.
    When either is set the guard passes silently.

    Raises:
        pytest.skip.Exception: Locally when neither key variable is set.
        RuntimeError: In CI (CIDX_E2E_REQUIRE_ALL=true) when neither key is set.
    """
    if os.environ.get("CO_API_KEY") or os.environ.get("E2E_COHERE_API_KEY"):
        return
    _guard(
        "Cohere API key is not configured -- set CO_API_KEY or "
        "E2E_COHERE_API_KEY to enable Cohere reranking / dual-provider tests."
    )


def require_xray_cli() -> None:
    """Skip (or hard-fail in CI) when the xray-cli toolchain is absent.

    Two checks run in sequence:
      1. rustc must be on PATH -- not only to BUILD xray-cli, but because
         xray-cli itself spawns rustc to compile each evaluator at query time.
      2. The binary must exist at whatever path the backend resolves
         (CIDX_XRAY_CLI_PATH, else rust/target/release/xray-cli).

    Raises:
        pytest.skip.Exception: Locally when either check fails.
        RuntimeError: In CI (CIDX_E2E_REQUIRE_ALL=true) when either check fails.
    """
    # Check 1: rustc on PATH
    try:
        subprocess.run(
            ["rustc", "--version"],
            capture_output=True,
            check=False,
            timeout=10,
        )
    except FileNotFoundError:
        _guard(
            "rustc is not on PATH -- install the Rust toolchain to enable "
            "xray-cli tests (https://rustup.rs/)."
        )
        return  # only reached if _guard called pytest.skip (not RuntimeError)

    # Check 2: xray-cli binary built
    cli_path = _xray_cli_path()
    if not cli_path.exists():
        _guard(
            f"xray-cli binary not found at {cli_path} -- run "
            "'cargo build --release -p xray-cli' inside rust/ to build it, "
            "or set CIDX_XRAY_CLI_PATH to a prebuilt binary."
        )


def require_postgres() -> None:
    """Skip (or hard-fail in CI) when PostgreSQL server utilities are absent.

    Checks that initdb (and optionally pg_ctl) are on PATH.  If initdb is
    missing the PostgreSQL server package is not installed.

    Raises:
        pytest.skip.Exception: Locally when initdb is not on PATH.
        RuntimeError: In CI (CIDX_E2E_REQUIRE_ALL=true) when initdb is absent.
    """
    try:
        subprocess.run(
            ["initdb", "--version"],
            capture_output=True,
            check=False,
            timeout=10,
        )
    except FileNotFoundError:
        _guard(
            "PostgreSQL is not installed (initdb not on PATH) -- install "
            "postgresql-server to enable cluster-mode / postgres-backend tests."
        )


# ---------------------------------------------------------------------------
# CSRF extraction (used by toggle_cidx_meta_backup and unit-testable on its own)
# ---------------------------------------------------------------------------

_CSRF_TOKEN_PATTERN = re.compile(
    r'<input[^>]*name=["\']csrf_token["\'][^>]*value=["\']([^"\']+)["\']'
    r"|"
    r'<input[^>]*value=["\']([^"\']+)["\'][^>]*name=["\']csrf_token["\']'
)


def _extract_csrf_token_from_html(html: str) -> str:
    """Extract csrf_token form field value from rendered HTML.

    Matches <input> elements with name="csrf_token" regardless of attribute
    order or quote style (single or double).

    Args:
        html: Raw HTML string from a server response.

    Returns:
        The csrf_token value string.

    Raises:
        ValueError: If no csrf_token input element is found in the HTML.
    """
    match = _CSRF_TOKEN_PATTERN.search(html)
    if not match:
        raise ValueError("CSRF token not found in HTML form")
    # Either group 1 (name-before-value) or group 2 (value-before-name) matched
    return match.group(1) or match.group(2)


# ---------------------------------------------------------------------------
# Named timeout constants (seconds) -- centralised so callers can override
# at a single location rather than hunting for scattered literals.
# ---------------------------------------------------------------------------

LOGIN_TIMEOUT: float = 15.0
"""Seconds to wait for the /auth/login endpoint to respond."""

MCP_CALL_TIMEOUT: float = 30.0
"""Seconds to wait for a single MCP JSON-RPC call."""

JOB_POLL_HTTP_TIMEOUT: float = 30.0
"""Per-request timeout when polling /jobs/{id}.

30s gives occasional event-loop stalls or connection-pool hiccups room
to recover without failing the whole fixture. Individual polls usually
respond in <100ms; this is a resilience ceiling, not an expected latency.
"""

JOB_WAIT_TIMEOUT: float = 60.0
"""Default maximum seconds to wait for a background job to reach terminal state."""

JOB_POLL_INTERVAL: float = 1.0
"""Default seconds between background-job status polls."""

SERVER_READINESS_TIMEOUT: float = 30.0
"""Default maximum seconds to wait for the server health endpoint."""

SERVER_READINESS_POLL: float = 1.0
"""Default seconds between server readiness polls."""

SERVER_HEALTH_HTTP_TIMEOUT: float = 5.0
"""Per-request timeout when hitting the /health endpoint."""

GIT_SUBPROCESS_TIMEOUT: float = 5.0
"""Maximum seconds to wait for a git subprocess call (e.g., git config, git init)."""

CONFLICT_RESOLUTION_TIMEOUT: float = 600.0
"""Maximum seconds to wait for a Claude-assisted conflict resolution refresh job (Story #926 AC8).

Conflict resolution invokes the Claude CLI subprocess which may take several minutes.
"""


# ---------------------------------------------------------------------------
# Git subprocess helper
# ---------------------------------------------------------------------------


def run_git(args: list[str], cwd: "Path") -> str:
    """Run a git command in ``cwd`` and return stdout; raise on invalid input or failure.

    Uses GIT_SUBPROCESS_TIMEOUT as the process deadline.

    Args:
        args: git sub-command and arguments (must not be None and must be non-empty).
        cwd: Working directory (must not be None and must exist on disk).

    Returns:
        Stripped stdout from the git process.

    Raises:
        ValueError: If args is None, args is empty, cwd is None, or cwd does not exist.
        RuntimeError: If the git process exits with a non-zero code.
    """
    if args is None:
        raise ValueError("run_git: args must not be None")
    if not args:
        raise ValueError("run_git: args must be a non-empty list")
    if cwd is None:
        raise ValueError("run_git: cwd must not be None")
    cwd_path = Path(cwd)
    if not cwd_path.exists():
        raise ValueError(f"run_git: cwd does not exist: {cwd_path}")
    result = subprocess.run(
        ["git"] + args,
        cwd=str(cwd_path),
        capture_output=True,
        text=True,
        timeout=GIT_SUBPROCESS_TIMEOUT,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} failed in {cwd_path}:\n{result.stdout}\n{result.stderr}"
        )
    return result.stdout.strip()


# ---------------------------------------------------------------------------
# JSON section field patcher
# ---------------------------------------------------------------------------


def patch_json_field(
    base_dir: "Path",
    json_file: "Path",
    section: str,
    field: str,
    value: str,
) -> None:
    """Read a JSON file, merge one field into a named section dict, and write back.

    Validates that ``json_file`` is located within ``base_dir`` (using
    ``Path.resolve()`` + ``relative_to``) to prevent accidental writes outside
    the intended directory.

    Args:
        base_dir: Trusted root directory (must not be None).
        json_file: Path to the JSON file (created as empty dict if absent);
                   must not be None and must be inside ``base_dir``.
        section: Top-level key in the JSON object (must not be None or empty).
        field: Key inside ``section`` to set (must not be None or empty).
        value: String value to assign to ``field`` (must not be None).

    Raises:
        ValueError: If any required parameter is None or empty, or if
                    json_file resolves outside base_dir.
    """
    if base_dir is None:
        raise ValueError("patch_json_field: base_dir must not be None")
    if json_file is None:
        raise ValueError("patch_json_field: json_file must not be None")
    if section is None:
        raise ValueError("patch_json_field: section must not be None")
    if not section:
        raise ValueError("patch_json_field: section must be a non-empty string")
    if field is None:
        raise ValueError("patch_json_field: field must not be None")
    if not field:
        raise ValueError("patch_json_field: field must be a non-empty string")
    if value is None:
        raise ValueError("patch_json_field: value must not be None")

    resolved_base = Path(base_dir).resolve()
    resolved_file = Path(json_file).resolve()
    try:
        resolved_file.relative_to(resolved_base)
    except ValueError:
        raise ValueError(
            f"patch_json_field: json_file {json_file} is not inside base_dir {base_dir}"
        )

    data: dict = json.loads(resolved_file.read_text()) if resolved_file.exists() else {}
    section_data: dict = data.get(section, {})
    if not isinstance(section_data, dict):
        section_data = {}
    section_data[field] = value
    data[section] = section_data
    resolved_file.write_text(json.dumps(data, indent=2))


# ---------------------------------------------------------------------------
# Authorization header construction (RFC 6750 Bearer scheme)
# RFC 6750 Section 2.1 defines Authorization: Bearer <token> as the ONLY
# valid form. "Bearer " is a public scheme literal, not a secret component.
# The token is a fully-formed JWT minted by the server; client-side work
# is prepending the mandatory scheme prefix required by HTTP spec.
# ---------------------------------------------------------------------------


def _auth_headers(token: str | None) -> dict[str, str]:
    """Return Authorization header dict for the given JWT token.

    If token is None (unauthenticated request), returns an empty dict.
    The Bearer prefix is the mandatory HTTP Authorization scheme defined
    by RFC 6750 Section 2.1.
    """
    if token is None:
        return {}
    scheme = "Bearer"
    return {"Authorization": f"{scheme} {token}"}


# ---------------------------------------------------------------------------
# CLI helper
# ---------------------------------------------------------------------------


def run_cidx(
    *args: str,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    stdin_input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run the cidx CLI via subprocess and return the CompletedProcess.

    Uses ``python3 -m code_indexer.cli`` so the call works regardless of
    whether cidx is installed as a console script.

    Args:
        *args: Arguments forwarded to the cidx CLI (e.g. "index", "query", ...).
               May be empty (runs cidx with no arguments).
        cwd: Working directory for the subprocess. None means inherit caller cwd.
        env: Full environment mapping for the subprocess. None means inherit
             the parent environment.
        stdin_input: Optional text fed to the subprocess on stdin. Used to
            answer interactive prompts (e.g. "y\\n" for a y/N confirmation).

    Returns:
        CompletedProcess with stdout/stderr captured as text strings.
        Never raises on non-zero exit codes -- callers decide whether a
        non-zero exit is expected or a failure.
    """
    cmd = ["python3", "-m", "code_indexer.cli"] + list(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        input=stdin_input,
    )


# ---------------------------------------------------------------------------
# CLI subprocess color-forcing env sanitization (Bug #1372)
# ---------------------------------------------------------------------------


def sanitize_cli_subprocess_env(env: dict[str, str]) -> dict[str, str]:
    """Return a copy of ``env`` with color-forcing variables neutralized.

    E2E tests spawn ``cidx`` as a real subprocess (via ``run_cidx``) and
    parse its captured plain-text stdout (e.g. the ``^N. `` result-header
    regex in ``tests/e2e/cli_standalone/test_02_query.py``). Rich (the
    CLI's console library) normally auto-disables ANSI color when stdout
    is not a TTY, but an explicit ``FORCE_COLOR`` env var in the ambient
    shell that invoked pytest overrides that auto-detection and leaks
    real ANSI escape codes into the captured output, breaking those
    plain-text assertions/regexes (Bug #1372).

    Setting ``FORCE_COLOR=0`` does NOT fix this: Rich's
    ``Console.is_terminal`` treats any *present* value (including the
    string ``"0"``) as "force terminal on" -- only an absent key or an
    explicit empty string falls through to real TTY auto-detection
    (verified against rich's ``console.py`` source and empirically). The
    only reliable fix is removing the key entirely. ``NO_COLOR`` is also
    set as a defense-in-depth signal for any other color-aware tooling
    invoked transitively by the cidx subprocess.

    This function is scoped purely to E2E test-harness subprocess
    environment construction -- it does not alter the CLI's production
    color-detection logic (``cli.py`` is untouched).

    Args:
        env: Source environment mapping. Not mutated.

    Returns:
        A new dict with FORCE_COLOR removed and NO_COLOR="1" set. All
        other keys/values are passed through unchanged.
    """
    sanitized = dict(env)
    sanitized.pop("FORCE_COLOR", None)
    sanitized["NO_COLOR"] = "1"
    return sanitized


# ---------------------------------------------------------------------------
# Authentication helper
# ---------------------------------------------------------------------------


def login(base_url: str, username: str, password: str) -> str:
    """Authenticate with the CIDX server and return a JWT access token.

    Makes a POST to /auth/login with JSON credentials as documented in
    the CIDX server E2E testing workflow (CLAUDE.md section 11).

    Args:
        base_url: Server base URL, e.g. "http://127.0.0.1:8899".
        username: Admin username.
        password: Admin password.

    Returns:
        The access_token string from the login response.

    Raises:
        ValueError: If base_url, username, or password is empty.
        httpx.HTTPStatusError: If the server returns a non-2xx response.
        KeyError: If the response JSON does not contain access_token.
    """
    if not base_url:
        raise ValueError("base_url must not be empty")
    if not username:
        raise ValueError("username must not be empty")
    if not password:
        raise ValueError("password must not be empty")

    response = httpx.post(
        f"{base_url}/auth/login",
        json={"username": username, "password": password},
        timeout=LOGIN_TIMEOUT,
    )
    response.raise_for_status()
    token = response.json()["access_token"]
    assert isinstance(token, str), (
        f"access_token must be str, got {type(token).__name__}"
    )
    return token


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def mcp_call(
    client: httpx.Client,
    method: str,
    params: dict[str, Any] | None = None,
    token: str | None = None,
    *,
    mcp_id: int = 1,
) -> Any:
    """Send an MCP JSON-RPC 2.0 request and return the result payload.

    Args:
        client: Shared httpx.Client bound to the server base URL.
        method: MCP method name, e.g. "tools/call".
        params: JSON-RPC params dict. Defaults to {}.
        token: JWT access token. When None the request is unauthenticated.
        mcp_id: JSON-RPC request id (must be >= 1, default: 1).

    Returns:
        The result field of the JSON-RPC response.

    Raises:
        ValueError: If method is empty or mcp_id < 1.
        httpx.HTTPStatusError: For HTTP-level errors.
        AssertionError: If the response contains an error field.
    """
    if not method:
        raise ValueError("method must not be empty")
    if mcp_id < 1:
        raise ValueError(f"mcp_id must be >= 1, got {mcp_id}")

    payload: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": mcp_id,
        "method": method,
        "params": params or {},
    }
    response = client.post(
        "/mcp",
        json=payload,
        headers=_auth_headers(token),
        timeout=MCP_CALL_TIMEOUT,
    )
    response.raise_for_status()
    body = response.json()
    assert "error" not in body, f"MCP error: {body['error']}"
    return body.get("result")


@overload
def rest_call(
    client: httpx.Client,
    method: str,
    path: str,
    token: str | None = None,
    **kwargs: Any,
) -> httpx.Response: ...


@overload
def rest_call(
    client: SyncClient,
    method: str,
    path: str,
    token: str | None = None,
    **kwargs: Any,
) -> ClientResponse: ...


def rest_call(
    client: SyncClient,
    method: str,
    path: str,
    token: str | None = None,
    **kwargs: Any,
) -> ClientResponse:
    """Send a REST request and return the client's raw response.

    Args:
        client: HTTP client bound to the server under test.
        method: HTTP method string ("GET", "POST", "PUT", ...).
        path: URL path relative to the client base URL.
        token: JWT access token. When None the request is unauthenticated.
        **kwargs: Extra keyword arguments forwarded to client.request
                  (e.g. json=..., params=..., timeout=...).

    Returns:
        The raw response. Callers decide whether to call
        response.raise_for_status().

    Raises:
        ValueError: If method or path is empty.
    """
    if not method:
        raise ValueError("method must not be empty")
    if not path:
        raise ValueError("path must not be empty")

    headers = kwargs.pop("headers", {})
    headers.update(_auth_headers(token))
    return client.request(method, path, headers=headers, **kwargs)


def wait_for_job(
    client: SyncClient,
    job_id: str,
    token: str | None = None,
    *,
    timeout: float = JOB_WAIT_TIMEOUT,
    poll_interval: float = JOB_POLL_INTERVAL,
) -> dict[str, Any]:
    """Poll the job status endpoint until the job reaches a terminal state.

    Polls GET /jobs/{job_id} repeatedly until the job status is one of
    completed, failed, or cancelled.

    Args:
        client: HTTP client bound to the server under test.
        job_id: The background job identifier returned by a prior API call.
        token: JWT access token.
        timeout: Maximum seconds to wait (must be > 0).
        poll_interval: Seconds between polls (must be > 0).

    Returns:
        The final job status dict from the response JSON.

    Raises:
        ValueError: If job_id is empty, timeout <= 0, or poll_interval <= 0.
        TimeoutError: If the job has not completed within timeout seconds.
        httpx.HTTPStatusError: For HTTP-level errors.
    """
    if not job_id:
        raise ValueError("job_id must not be empty")
    if timeout <= 0:
        raise ValueError(f"timeout must be > 0, got {timeout}")
    if poll_interval <= 0:
        raise ValueError(f"poll_interval must be > 0, got {poll_interval}")

    terminal_states = {"completed", "failed", "cancelled"}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = rest_call(
                client,
                "GET",
                f"/api/jobs/{job_id}",
                token,
                timeout=JOB_POLL_HTTP_TIMEOUT,
            )
            response.raise_for_status()
            status_data: dict[str, Any] = response.json()
            if status_data.get("status") in terminal_states:
                return status_data
        except (httpx.ReadTimeout, httpx.ConnectTimeout) as exc:
            logger.warning(
                "wait_for_job: transient poll timeout for job %s (%s); retrying",
                job_id,
                exc.__class__.__name__,
            )
        time.sleep(poll_interval)
    raise TimeoutError(
        f"Job {job_id!r} did not reach a terminal state within {timeout}s"
    )


def wait_for_repo_activation(
    client: httpx.Client,
    alias: str,
    token: str | None = None,
    *,
    timeout: float = 90.0,
    poll_interval: float = JOB_POLL_INTERVAL,
) -> None:
    """Poll GET /api/repos/<alias> until the repo shows as activated (HTTP 200).

    After ``cidx repos activate`` returns rc=0 the activation job may still
    be running server-side.  This helper blocks until the repo appears in the
    user's activated repository list (200) or raises TimeoutError.

    Args:
        client: Shared httpx.Client bound to the server base URL.
        alias: User-facing alias of the activated repository to wait for.
        token: JWT access token.
        timeout: Maximum seconds to wait (must be > 0).
        poll_interval: Seconds between polls (must be > 0).

    Raises:
        ValueError: If alias is empty, timeout <= 0, or poll_interval <= 0.
        TimeoutError: If the repo is not activated within timeout seconds.
    """
    if not alias:
        raise ValueError("alias must not be empty")
    if timeout <= 0:
        raise ValueError(f"timeout must be > 0, got {timeout}")
    if poll_interval <= 0:
        raise ValueError(f"poll_interval must be > 0, got {poll_interval}")

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.request(
            "GET",
            f"/api/repos/{alias}",
            headers=_auth_headers(token),
            timeout=JOB_POLL_HTTP_TIMEOUT,
        )
        if response.status_code == 200:
            return
        time.sleep(poll_interval)
    raise TimeoutError(
        f"Repository '{alias}' did not appear as activated within {timeout}s"
    )


def wait_for_server(
    url: str,
    *,
    timeout: float = SERVER_READINESS_TIMEOUT,
    poll_interval: float = SERVER_READINESS_POLL,
) -> None:
    """Poll the server health endpoint until it responds successfully.

    Connection-level failures (refused connections, DNS errors) are expected
    while the server is starting up and are logged at DEBUG level so the
    polling loop continues without noise. Only when the deadline is exceeded
    does this raise TimeoutError.

    Args:
        url: Full health-check URL, e.g. "http://127.0.0.1:8899/health".
        timeout: Maximum seconds to wait (must be > 0).
        poll_interval: Seconds between polls (must be > 0).

    Raises:
        ValueError: If url is empty, timeout <= 0, or poll_interval <= 0.
        TimeoutError: If the server has not responded within timeout seconds.
    """
    if not url:
        raise ValueError("url must not be empty")
    if timeout <= 0:
        raise ValueError(f"timeout must be > 0, got {timeout}")
    if poll_interval <= 0:
        raise ValueError(f"poll_interval must be > 0, got {poll_interval}")

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=SERVER_HEALTH_HTTP_TIMEOUT)
            if response.status_code < 500:
                return
            logger.debug(
                "wait_for_server: %s returned status %d, retrying",
                url,
                response.status_code,
            )
        except httpx.TransportError as exc:
            # Expected during server startup (connection refused, etc.)
            logger.debug("wait_for_server: transport error polling %s: %s", url, exc)
        time.sleep(poll_interval)


# ---------------------------------------------------------------------------
# cidx-meta backup config toggle (Story #926)
# ---------------------------------------------------------------------------


def _fetch_csrf_from_page(client: "httpx.Client", path: str) -> str:
    """GET *path* and return the csrf_token value from the rendered HTML form.

    Private helper: caller (toggle_cidx_meta_backup) has already validated inputs.

    Raises:
        httpx.HTTPStatusError: On non-2xx response.
        ValueError: If no csrf_token input is found in the page HTML.
    """
    page = client.get(path, timeout=LOGIN_TIMEOUT)
    page.raise_for_status()
    return _extract_csrf_token_from_html(page.text)


def _post_and_assert_status(
    client: "httpx.Client",
    path: str,
    data: dict,
    expected_status: int,
) -> None:
    """POST form *data* to *path* and assert the response has *expected_status*.

    Private helper: caller (toggle_cidx_meta_backup) has already validated inputs.
    Raises on 4xx/5xx immediately; raises AssertionError when status is otherwise
    unexpected (e.g. login re-renders 200 instead of 303 redirect on success).

    Raises:
        httpx.HTTPStatusError: On 4xx/5xx response.
        AssertionError: If the response status does not equal *expected_status*.
    """
    resp = client.post(path, data=data, timeout=LOGIN_TIMEOUT, follow_redirects=False)
    if resp.status_code >= httpx.codes.BAD_REQUEST:
        resp.raise_for_status()
    assert resp.status_code == expected_status, (
        f"POST {path}: expected {expected_status}, got {resp.status_code}"
    )


def _web_login(
    client: "httpx.Client",
    admin_user: str,
    admin_pass: str,
    login_csrf: str,
) -> None:
    """POST /login form and assert 303 redirect (successful authentication).

    Private helper: caller (toggle_cidx_meta_backup) has already validated inputs.

    Raises:
        AssertionError: If the server does not redirect (login failed or CSRF rejected).
        httpx.HTTPStatusError: On 4xx/5xx response.
    """
    _post_and_assert_status(
        client,
        "/login",
        {"username": admin_user, "password": admin_pass, "csrf_token": login_csrf},
        expected_status=httpx.codes.SEE_OTHER,
    )


def _post_cidx_meta_backup_form(
    client: "httpx.Client", enabled: bool, remote_url: str, form_csrf: str
) -> None:
    """POST /admin/config/cidx_meta_backup and assert 200 success response.

    Private helper: caller (toggle_cidx_meta_backup) has already validated inputs.

    Raises:
        AssertionError: If the server does not return 200 (config not saved).
        httpx.HTTPStatusError: On 4xx/5xx response.
    """
    _post_and_assert_status(
        client,
        "/admin/config/cidx_meta_backup",
        {
            "enabled": "true" if enabled else "false",
            "remote_url": remote_url,
            "csrf_token": form_csrf,
        },
        expected_status=httpx.codes.OK,
    )


def toggle_cidx_meta_backup(
    client: "httpx.Client",
    *,
    admin_user: str,
    admin_pass: str,
    enabled: bool,
    remote_url: str,
) -> None:
    """Enable/disable cidx-meta backup via the admin web form.

    Performs the real admin login flow (GET /login -> POST /login ->
    GET /admin/config -> POST /admin/config/cidx_meta_backup) so session
    cookie and CSRF token are carried correctly. The same httpx.Client is
    used end-to-end so cookies persist across requests automatically.

    Story #926 AC1: configure backup via Web UI Config Screen.

    Raises:
        ValueError: If client is None, admin_user/admin_pass is empty, or
                    remote_url is None.
        httpx.HTTPStatusError: If any step returns a 4xx/5xx response.
    """
    if client is None:
        raise ValueError("toggle_cidx_meta_backup: client must not be None")
    if not admin_user:
        raise ValueError("toggle_cidx_meta_backup: admin_user must be non-empty")
    if not admin_pass:
        raise ValueError("toggle_cidx_meta_backup: admin_pass must be non-empty")
    if remote_url is None:
        raise ValueError("toggle_cidx_meta_backup: remote_url must not be None")

    login_csrf = _fetch_csrf_from_page(client, "/login")
    _web_login(client, admin_user, admin_pass, login_csrf)
    form_csrf = _fetch_csrf_from_page(client, "/admin/config")
    _post_cidx_meta_backup_form(client, enabled, remote_url, form_csrf)


def set_self_registration_enabled(
    client: "httpx.Client",
    *,
    admin_user: str,
    admin_pass: str,
    enabled: bool,
) -> None:
    """Enable/disable POST /auth/register via the admin Web UI Config screen.

    Performs the real admin login flow (GET /login -> POST /login ->
    GET /admin/config -> POST /admin/config/web_security) on one httpx.Client
    so the session cookie and CSRF token carry across requests.

    Self-registration defaults to DISABLED (403); tests that exercise the
    registration flow must enable it explicitly through this front door.

    Raises:
        ValueError: If client is None or admin_user/admin_pass is empty.
        httpx.HTTPStatusError: If any step returns a 4xx/5xx response.
    """
    if client is None:
        raise ValueError("set_self_registration_enabled: client must not be None")
    if not admin_user:
        raise ValueError("set_self_registration_enabled: admin_user must be non-empty")
    if not admin_pass:
        raise ValueError("set_self_registration_enabled: admin_pass must be non-empty")

    login_csrf = _fetch_csrf_from_page(client, "/login")
    _web_login(client, admin_user, admin_pass, login_csrf)
    form_csrf = _fetch_csrf_from_page(client, "/admin/config")
    _post_and_assert_status(
        client,
        "/admin/config/web_security",
        {
            "self_registration_enabled": "true" if enabled else "false",
            "csrf_token": form_csrf,
        },
        expected_status=httpx.codes.OK,
    )
