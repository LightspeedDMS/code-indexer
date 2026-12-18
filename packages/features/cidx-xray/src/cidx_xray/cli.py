"""X-Ray CLI commands (Story #975).

Provides the ``cidx xray`` group and ``cidx xray search`` subcommand for
direct, blocking execution of an X-Ray two-phase AST search against a local
repository.  No server required; no async job ID.

Contributed to the core through the feature's ``cli_commands()`` hook
(``cidx_xray.feature``). Until the core consumes that hook it registers this
group itself, through ``code_indexer.cli_xray``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import click

from cidx_xray.sandbox import validate_rust_evaluator

if TYPE_CHECKING:
    from cidx_xray.search_engine import XRaySearchEngine


def _local_xray_engine() -> "XRaySearchEngine":
    """The X-Ray engine for a local ``cidx xray`` run.

    The kernel capabilities X-Ray reaches (runtime config for the cluster
    evaluator cache) are already installed: the core's CLI found this command
    through its feature loader, whose import of the server package installs
    them. Importing tree-sitter happens here, loaded by the engine.
    """
    from cidx_xray.search_engine import XRaySearchEngine

    # Local CLI: the user's own checkout -- follow symlinks wherever they
    # point (server-side callers keep the confined default).
    return XRaySearchEngine(confine_to_repo_root=False)


def xray_exit_code(result: dict) -> int:
    if result.get("partial", False):
        return 3
    for error in result.get("evaluation_errors", []):
        if error.get("file_path", "") == "":
            return 1
        if error.get("error_type") != "UnsupportedLanguage":
            return 1
    if result.get("unparsed_files", 0) > 0:
        return 1
    return 0


# ---------------------------------------------------------------------------
# xray group
# ---------------------------------------------------------------------------


@click.group("xray")
def xray_group() -> None:
    """AST-aware code search via tree-sitter."""
    pass


# ---------------------------------------------------------------------------
# xray search command
# ---------------------------------------------------------------------------


@xray_group.command("search")
@click.option(
    "--repo", "repo", required=True, help="Local path to repository to search."
)
@click.option(
    "--regex",
    "driver_regex",
    required=True,
    help="Phase 1 regex driver applied to files.",
)
@click.option(
    "--eval",
    "evaluator_code",
    default=None,
    help="Phase 2 Rust evaluator code (inline). Mutually exclusive with --eval-file.",
)
@click.option(
    "--eval-file",
    "eval_file",
    default=None,
    type=click.Path(exists=False, file_okay=True, dir_okay=False),
    help="Path to a file containing Phase 2 Rust evaluator code. Mutually exclusive with --eval.",
)
@click.option(
    "--target",
    "search_target",
    type=click.Choice(["content", "filename"]),
    default="content",
    show_default=True,
    help="What Phase 1 regex applies to: file content or filename.",
)
@click.option(
    "--include",
    "include_patterns",
    multiple=True,
    help="Glob patterns to include (repeatable). Empty = include all.",
)
@click.option(
    "--exclude",
    "exclude_patterns",
    multiple=True,
    help="Glob patterns to exclude (repeatable).",
)
@click.option(
    "--timeout",
    "timeout_seconds",
    type=int,
    default=120,
    show_default=True,
    help="Wall-clock cap in seconds (10-600).",
)
@click.option(
    "--max-files",
    "max_files",
    type=int,
    default=None,
    help="Cap number of files evaluated. Reaching cap exits 3 and marks PARTIAL.",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    default=False,
    help="Emit JSON instead of a formatted table.",
)
@click.option(
    "--quiet",
    "quiet",
    is_flag=True,
    default=False,
    help="Suppress progress output to stderr. Table/JSON still goes to stdout.",
)
def xray_search(
    repo: str,
    driver_regex: str,
    evaluator_code: Optional[str],
    eval_file: Optional[str],
    search_target: str,
    include_patterns: tuple,
    exclude_patterns: tuple,
    timeout_seconds: int,
    max_files: Optional[int],
    output_json: bool,
    quiet: bool,
) -> None:
    """Run a two-phase X-Ray search synchronously and print results.

    Phase 1: regex driver selects candidate files (by content or filename).
    Phase 2: Rust evaluator runs against each candidate's AST.

    \b
    Exit codes:
      0  -- every candidate in a supported language was evaluated (also when
            the regex selected no file); candidates in unsupported languages
            are listed, not evaluated.
      1  -- candidates were found but none is in a supported language, or a
            candidate could not be evaluated (e.g. xray-cli missing, a file
            that failed to parse).
      2  -- usage / validation error.
      3  -- partial result (timeout or max-files cap reached).
    """
    # ------------------------------------------------------------------
    # Mutual exclusion: --eval vs --eval-file
    # ------------------------------------------------------------------
    if evaluator_code is not None and eval_file is not None:
        click.echo("Error: --eval and --eval-file are mutually exclusive.", err=True)
        sys.exit(2)

    if evaluator_code is None and eval_file is None:
        click.echo("Error: one of --eval or --eval-file is required.", err=True)
        sys.exit(2)

    # ------------------------------------------------------------------
    # Load evaluator code from file if --eval-file was given
    # ------------------------------------------------------------------
    if eval_file is not None:
        eval_path = Path(eval_file)
        if not eval_path.is_file():
            click.echo(f"Error: --eval-file path does not exist: {eval_file}", err=True)
            sys.exit(2)
        evaluator_code = eval_path.read_text(encoding="utf-8")

    # mypy narrowing: evaluator_code is str from here onward
    assert evaluator_code is not None  # guaranteed by logic above

    # ------------------------------------------------------------------
    # Validate timeout
    # ------------------------------------------------------------------
    if not (10 <= timeout_seconds <= 600):
        click.echo(
            f"Error: --timeout must be between 10 and 600, got {timeout_seconds}.",
            err=True,
        )
        sys.exit(2)

    # ------------------------------------------------------------------
    # Validate max_files
    # ------------------------------------------------------------------
    if max_files is not None and max_files < 1:
        click.echo(
            f"Error: --max-files must be >= 1, got {max_files}.",
            err=True,
        )
        sys.exit(2)

    # ------------------------------------------------------------------
    # Validate repo path
    # ------------------------------------------------------------------
    repo_path = Path(repo).resolve()
    if not repo_path.is_dir():
        click.echo(
            f"Error: repository path does not exist or is not a directory: {repo}",
            err=True,
        )
        sys.exit(2)

    engine = _local_xray_engine()

    # ------------------------------------------------------------------
    # Pre-flight: validate evaluator code before touching the filesystem
    # ------------------------------------------------------------------
    validation = validate_rust_evaluator(evaluator_code)
    if not validation.ok:
        click.echo(
            f"Error: evaluator validation failed: {validation.reason}",
            err=True,
        )
        sys.exit(2)

    # ------------------------------------------------------------------
    # Progress callback (writes to stderr unless --quiet or --json)
    # JSON mode implicitly suppresses progress so stdout is parseable JSON.
    # ------------------------------------------------------------------
    suppress_progress = quiet or output_json

    def _progress(percent: int, phase: str, detail: str) -> None:
        if not suppress_progress:
            click.echo(f"[{percent:3d}%] {phase}: {detail}", err=True)

    # ------------------------------------------------------------------
    # Run the search
    # ------------------------------------------------------------------
    result = engine.run(
        repo_path=repo_path,
        driver_regex=driver_regex,
        evaluator_code=evaluator_code,
        search_target=search_target,
        include_patterns=list(include_patterns),
        exclude_patterns=list(exclude_patterns),
        timeout_seconds=timeout_seconds,
        max_files=max_files,
        progress_callback=_progress,
    )

    # ------------------------------------------------------------------
    # Determine exit code
    # ------------------------------------------------------------------
    exit_code = xray_exit_code(result)

    # ------------------------------------------------------------------
    # Output
    # ------------------------------------------------------------------
    if output_json:
        click.echo(json.dumps(result, indent=2, default=str))
    else:
        _print_table(result)

    sys.exit(exit_code)


# ---------------------------------------------------------------------------
# Table formatter (stdout only)
# ---------------------------------------------------------------------------


def _echo_partial_label(result: dict) -> None:
    if not result.get("partial", False):
        return
    if result.get("max_files_reached"):
        click.echo("[PARTIAL: max_files reached]")
    elif result.get("timeout"):
        click.echo("[PARTIAL: timeout]")
    if result.get("phase1_truncated"):
        reason = result.get("phase1_truncation_reason")
        click.echo(f"[PARTIAL: Phase 1 truncated ({reason})]")


def _files_processed_line(result: dict) -> str:
    files_total = result.get("files_total", 0)
    total = "unknown" if files_total is None else files_total
    return f"Files processed: {result.get('files_processed', 0)}/{total}"


def _print_table(result: dict) -> None:
    """Print a human-readable table of X-Ray search results to stdout."""
    matches = result.get("matches", [])
    evaluation_errors = result.get("evaluation_errors", [])
    elapsed = result.get("elapsed_seconds", 0.0)

    _echo_partial_label(result)

    click.echo(_files_processed_line(result))
    click.echo(f"Elapsed: {elapsed:.3f}s")
    click.echo(f"Matches: {len(matches)}")
    click.echo(f"Evaluation errors: {len(evaluation_errors)}")

    if matches:
        click.echo()
        click.echo("=== MATCHES ===")
        for m in matches:
            file_path = m.get("file_path", "")
            language = m.get("language", "")
            line_number = m.get("line_number")
            line_str = f"  line {line_number}" if line_number is not None else ""
            click.echo(f"  {file_path}  [{language}]{line_str}")

    if evaluation_errors:
        click.echo()
        click.echo("=== EVALUATION ERRORS ===")
        for e in evaluation_errors:
            file_path = e.get("file_path", "")
            error_type = e.get("error_type", "")
            error_message = e.get("error_message", "")
            click.echo(f"  {file_path}: {error_type}: {error_message}")


# ---------------------------------------------------------------------------
# xray explore command
# ---------------------------------------------------------------------------


@xray_group.command("explore")
@click.option(
    "--repo", "repo", required=True, help="Local path to repository to search."
)
@click.option(
    "--regex",
    "driver_regex",
    required=True,
    help="Phase 1 regex driver applied to files.",
)
@click.option(
    "--eval",
    "evaluator_code",
    default=None,
    help="Phase 2 Rust evaluator code (inline). Mutually exclusive with --eval-file.",
)
@click.option(
    "--eval-file",
    "eval_file",
    default=None,
    type=click.Path(exists=False, file_okay=True, dir_okay=False),
    help="Path to a file containing Phase 2 Rust evaluator code. Mutually exclusive with --eval.",
)
@click.option(
    "--target",
    "search_target",
    type=click.Choice(["content", "filename"]),
    default="content",
    show_default=True,
    help="What Phase 1 regex applies to: file content or filename.",
)
@click.option(
    "--include",
    "include_patterns",
    multiple=True,
    help="Glob patterns to include (repeatable). Empty = include all.",
)
@click.option(
    "--exclude",
    "exclude_patterns",
    multiple=True,
    help="Glob patterns to exclude (repeatable).",
)
@click.option(
    "--timeout",
    "timeout_seconds",
    type=int,
    default=120,
    show_default=True,
    help="Wall-clock cap in seconds (10-600).",
)
@click.option(
    "--max-files",
    "max_files",
    type=int,
    default=None,
    help="Cap number of files evaluated. Reaching cap exits 3 and marks PARTIAL.",
)
@click.option(
    "--max-debug-nodes",
    "max_debug_nodes",
    type=click.IntRange(1, 500),
    default=50,
    show_default=True,
    help="Maximum AST nodes per match in AST debug output (1-500).",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    default=False,
    help="Emit JSON instead of formatted output.",
)
@click.option(
    "--quiet",
    "quiet",
    is_flag=True,
    default=False,
    help="Suppress progress output to stderr. Table/JSON still goes to stdout.",
)
def xray_explore(
    repo: str,
    driver_regex: str,
    evaluator_code: Optional[str],
    eval_file: Optional[str],
    search_target: str,
    include_patterns: tuple,
    exclude_patterns: tuple,
    timeout_seconds: int,
    max_files: Optional[int],
    max_debug_nodes: int,
    output_json: bool,
    quiet: bool,
) -> None:
    """Explore AST node breakdowns for matches without running an evaluator.

    Runs the same two-phase X-Ray search as ``xray search`` but includes a
    verbose AST subtree below each match to help iterate on evaluator
    expressions.

    \b
    Exit codes:
      0  -- every candidate in a supported language was evaluated (also when
            the regex selected no file); candidates in unsupported languages
            are listed, not evaluated.
      1  -- candidates were found but none is in a supported language, or a
            candidate could not be evaluated (e.g. xray-cli missing, a file
            that failed to parse).
      2  -- usage / validation error.
      3  -- partial result (timeout or max-files cap reached).
    """
    # ------------------------------------------------------------------
    # Mutual exclusion: --eval vs --eval-file
    # ------------------------------------------------------------------
    if evaluator_code is not None and eval_file is not None:
        click.echo("Error: --eval and --eval-file are mutually exclusive.", err=True)
        sys.exit(2)

    if evaluator_code is None and eval_file is None:
        click.echo("Error: one of --eval or --eval-file is required.", err=True)
        sys.exit(2)

    # ------------------------------------------------------------------
    # Load evaluator code from file if --eval-file was given
    # ------------------------------------------------------------------
    if eval_file is not None:
        eval_path = Path(eval_file)
        if not eval_path.is_file():
            click.echo(f"Error: --eval-file path does not exist: {eval_file}", err=True)
            sys.exit(2)
        evaluator_code = eval_path.read_text(encoding="utf-8")

    # mypy narrowing: evaluator_code is str from here onward
    assert evaluator_code is not None  # guaranteed by logic above

    # ------------------------------------------------------------------
    # Validate timeout
    # ------------------------------------------------------------------
    if not (10 <= timeout_seconds <= 600):
        click.echo(
            f"Error: --timeout must be between 10 and 600, got {timeout_seconds}.",
            err=True,
        )
        sys.exit(2)

    # ------------------------------------------------------------------
    # Validate max_files
    # ------------------------------------------------------------------
    if max_files is not None and max_files < 1:
        click.echo(
            f"Error: --max-files must be >= 1, got {max_files}.",
            err=True,
        )
        sys.exit(2)

    # ------------------------------------------------------------------
    # Validate repo path
    # ------------------------------------------------------------------
    repo_path = Path(repo).resolve()
    if not repo_path.is_dir():
        click.echo(
            f"Error: repository path does not exist or is not a directory: {repo}",
            err=True,
        )
        sys.exit(2)

    engine = _local_xray_engine()

    # ------------------------------------------------------------------
    # Pre-flight: validate evaluator code before touching the filesystem
    # ------------------------------------------------------------------
    validation = validate_rust_evaluator(evaluator_code)
    if not validation.ok:
        click.echo(
            f"Error: evaluator validation failed: {validation.reason}",
            err=True,
        )
        sys.exit(2)

    # ------------------------------------------------------------------
    # Progress callback (writes to stderr unless --quiet or --json)
    # JSON mode implicitly suppresses progress so stdout is parseable JSON.
    # ------------------------------------------------------------------
    suppress_progress = quiet or output_json

    def _progress(percent: int, phase: str, detail: str) -> None:
        if not suppress_progress:
            click.echo(f"[{percent:3d}%] {phase}: {detail}", err=True)

    # ------------------------------------------------------------------
    # Run the search with AST debug enabled
    # ------------------------------------------------------------------
    result = engine.run(
        repo_path=repo_path,
        driver_regex=driver_regex,
        evaluator_code=evaluator_code,
        search_target=search_target,
        include_patterns=list(include_patterns),
        exclude_patterns=list(exclude_patterns),
        timeout_seconds=timeout_seconds,
        max_files=max_files,
        include_ast_debug=True,
        max_debug_nodes=max_debug_nodes,
        progress_callback=_progress,
    )

    # ------------------------------------------------------------------
    # Determine exit code
    # ------------------------------------------------------------------
    exit_code = xray_exit_code(result)

    # ------------------------------------------------------------------
    # Output
    # ------------------------------------------------------------------
    if output_json:
        click.echo(json.dumps(result, indent=2, default=str))
    else:
        _render_explore(result)

    sys.exit(exit_code)


# ---------------------------------------------------------------------------
# Explore renderer (stdout only)
# ---------------------------------------------------------------------------


def _render_explore(result: dict) -> None:
    """Print a human-readable exploration report with AST subtrees to stdout."""
    matches = result.get("matches", [])
    evaluation_errors = result.get("evaluation_errors", [])
    elapsed = result.get("elapsed_seconds", 0.0)

    _echo_partial_label(result)

    for m in matches:
        file_path = m.get("file_path", "")
        language = m.get("language", "")
        line_number = m.get("line_number")
        line_str = f"  line {line_number}" if line_number is not None else ""
        click.echo(f"  {file_path}  [{language}]{line_str}")

        ast_debug = m.get("ast_debug")
        if ast_debug:
            click.echo("  AST:")
            _print_ast(ast_debug, indent=4)
        click.echo()

    click.echo(_files_processed_line(result))
    click.echo(f"Elapsed: {elapsed:.3f}s")
    click.echo(f"Matches: {len(matches)}")
    click.echo(f"Evaluation errors: {len(evaluation_errors)}")

    if evaluation_errors:
        click.echo()
        click.echo("=== EVALUATION ERRORS ===")
        for e in evaluation_errors:
            fp = e.get("file_path", "")
            error_type = e.get("error_type", "")
            error_message = e.get("error_message", "")
            click.echo(f"  {fp}: {error_type}: {error_message}")


def _print_ast(node: dict, indent: int) -> None:
    """Recursively print an AST node dict with indentation.

    Args:
        node: Dict produced by XRaySearchEngine._serialize_ast. May contain a
            ``{"type": "...truncated"}`` sentinel child produced when the
            max_debug_nodes cap is reached.
        indent: Number of leading spaces for this node's line.
    """
    node_type = node.get("type", "")
    if node_type == "...truncated":
        click.echo(" " * indent + "...truncated")
        return

    start_point = node.get("start_point", [0, 0])
    end_point = node.get("end_point", [0, 0])
    text_preview = node.get("text_preview", "").replace("\n", "\\n")
    if len(text_preview) > 80:
        text_preview = text_preview[:80]

    click.echo(
        f"{' ' * indent}{node_type} [{start_point}..{end_point}] '{text_preview}'"
    )

    for child in node.get("children", []):
        _print_ast(child, indent + 2)
