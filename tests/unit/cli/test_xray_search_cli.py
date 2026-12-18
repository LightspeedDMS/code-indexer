"""Tests for the `cidx xray search` CLI command (Story #975).

Uses click.testing.CliRunner — no real subprocess, no external services.
Tree-sitter IS imported (xray extras boundary is respected at module level but
deliberately triggered when XRaySearchEngine is instantiated inside the command).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from tests.unit.cli import separate_stderr_runner


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def invoke_xray_search(runner: CliRunner, args: list) -> Result:
    """Import cli lazily to avoid top-level tree_sitter import during collection."""
    from code_indexer.cli import cli

    return runner.invoke(cli, ["xray", "search"] + args, catch_exceptions=False)


def make_py_fixture(tmp_path: Path, files: dict) -> Path:
    """Create Python files under tmp_path with given content, return tmp_path."""
    for name, content in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return tmp_path


# ---------------------------------------------------------------------------
# Genuine Rust evaluators (Bug #1805)
#
# The engine these CLI commands actually run against is the Rust backend
# (RustNativeBackend), so a valid evaluator MUST be Rust source containing
# `fn evaluate_node(node: &OwnedNode) -> Vec<EvalFinding>` — the legacy
# Python expression `return True` is NOT valid Rust and must be rejected.
# ---------------------------------------------------------------------------

# Unconditional match: fires once per file the Phase-1 regex already
# selected. Used where a test only cares about flag/plumbing behavior, not
# about which construct was matched.
VALID_RUST_EVALUATOR = (
    "fn evaluate_node(node: &OwnedNode) -> Vec<EvalFinding> { "
    'vec![EvalFinding { pattern: "match".to_string(), '
    "line: node.start_line, snippet: String::new() }] }"
)

# Discriminating: only fires on `password = "..."` assignments, so it
# proves the evaluator genuinely executed against real Rust semantics
# rather than passing because of a weak assertion. RHS value is a clearly
# non-sensitive placeholder — the evaluator itself does not inspect it.
HARDCODED_PASSWORD_EVALUATOR = """\
fn evaluate_node(node: &OwnedNode) -> Vec<EvalFinding> {
    let mut findings = Vec::new();
    for assign in node.descendants_of_kind("assignment") {
        if let Some(ident) = assign.child_by_kind("identifier") {
            if ident.text() == "password" && assign.has_descendant_of_kind("string") {
                findings.push(EvalFinding {
                    pattern: "hardcoded-password".to_string(),
                    line: assign.start_line,
                    snippet: assign.text().to_string(),
                });
            }
        }
    }
    findings
}
"""


# ---------------------------------------------------------------------------
# Bug #1805: genuine Rust evaluator end-to-end (RED before fix, GREEN after)
# ---------------------------------------------------------------------------


def test_xray_search_real_rust_evaluator_produces_genuine_match(tmp_path: Path):
    """Bug #1805 regression: a real Rust evaluator must be accepted and
    produce a specific real finding, not a boilerplate-satisfiable
    substring. Regex '.' selects BOTH fixture files so 'only auth.py
    matches' proves the evaluator itself discriminates, not the Phase-1
    pre-filter.
    """
    repo_dir = make_py_fixture(
        tmp_path,
        {
            "auth.py": "password = 'CHANGE_ME_NOT_REAL'\n",
            "utils.py": "# no secrets here\n",
        },
    )
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            ".",
            "--eval",
            HARDCODED_PASSWORD_EVALUATOR,
            "--json",
        ],
    )
    assert result.exit_code == 0, (
        f"Expected exit 0 with a genuine Rust evaluator, got {result.exit_code}. "
        f"Output: {result.output}"
    )
    data = json.loads(result.output)
    matches = data["matches"]
    assert len(matches) == 1, f"Expected exactly 1 match, got {len(matches)}: {matches}"
    match = matches[0]
    assert match["pattern"] == "hardcoded-password", match
    assert match["file_path"] == "auth.py", match
    assert match["line_number"] == 1, match
    file_paths = [m["file_path"] for m in matches]
    assert "utils.py" not in file_paths, (
        "utils.py has no hardcoded password assignment and must not match"
    )


def test_xray_search_legacy_python_evaluator_string_now_rejected(tmp_path: Path):
    """Bug #1805 regression: 'return True' is not valid Rust and must now
    be rejected with a Rust-meaningful reason -- never the old misleading
    Python 'syntax_error' that pointed at line 1 of valid Rust.
    """
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        ["--repo", str(tmp_path), "--regex", "x", "--eval", "return True", "--json"],
    )
    assert result.exit_code == 2, (
        f"Expected exit 2 for legacy Python evaluator, got {result.exit_code}. "
        f"Output: {result.output}"
    )
    output_lower = result.output.lower()
    assert "evaluate_node" in output_lower or "missing_entry_point" in output_lower, (
        f"Expected a Rust-meaningful rejection reason, got: {result.output}"
    )
    assert "syntax_error" not in output_lower, (
        f"Must not surface the misleading Python syntax_error: {result.output}"
    )


# ---------------------------------------------------------------------------
# Flag validation — timeout bounds
# ---------------------------------------------------------------------------


def test_xray_search_invalid_timeout_low():
    """--timeout below 10 should exit 2 with an error message."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            "/tmp",
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--timeout",
            "5",
        ],
    )
    assert result.exit_code == 2
    assert "timeout" in result.output.lower()


def test_xray_search_invalid_timeout_high():
    """--timeout above 600 should exit 2."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            "/tmp",
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--timeout",
            "900",
        ],
    )
    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# Flag validation — max-files
# ---------------------------------------------------------------------------


def test_xray_search_invalid_max_files_zero():
    """--max-files 0 should exit 2."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            "/tmp",
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--max-files",
            "0",
        ],
    )
    assert result.exit_code == 2
    output_text = result.output
    assert "max-files" in output_text.lower() or "max_files" in output_text.lower()


def test_xray_search_invalid_max_files_negative():
    """--max-files -1 should exit 2."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            "/tmp",
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--max-files",
            "-1",
        ],
    )
    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# Evaluator validation
# ---------------------------------------------------------------------------


def test_xray_search_bad_evaluator_import():
    """An evaluator with 'import os' should fail validation and exit 2."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            "/tmp",
            "--regex",
            "x",
            "--eval",
            "import os",
        ],
    )
    assert result.exit_code == 2
    output_lower = result.output.lower()
    assert "evaluator" in output_lower or "validation" in output_lower


def test_xray_search_bad_evaluator_from_import():
    """An evaluator with 'from os import path' should fail validation and exit 2."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            "/tmp",
            "--regex",
            "x",
            "--eval",
            "from os import path",
        ],
    )
    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# Repo path validation
# ---------------------------------------------------------------------------


def test_xray_search_invalid_repo_path():
    """A non-existent repo path should exit 2 with a clear error."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            "/nonexistent/path/that/does/not/exist",
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
        ],
    )
    assert result.exit_code == 2
    assert (
        "nonexistent" in result.output
        or "not exist" in result.output
        or "directory" in result.output.lower()
    )


# ---------------------------------------------------------------------------
# --eval-file and mutual exclusion
# ---------------------------------------------------------------------------


def test_xray_search_eval_file_loads_code(tmp_path: Path):
    """--eval-file should load evaluator code from a file and execute the search."""
    repo_dir = make_py_fixture(
        tmp_path / "repo",
        {"main.py": "password = 'secret'\n"},
    )
    eval_file = tmp_path / "eval.py"
    eval_file.write_text(VALID_RUST_EVALUATOR, encoding="utf-8")

    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            "password",
            "--eval-file",
            str(eval_file),
        ],
    )
    assert result.exit_code == 0, (
        f"Expected exit 0, got {result.exit_code}. Output: {result.output}"
    )
    assert "1" in result.output  # at least 1 match


def test_xray_search_eval_and_eval_file_mutually_exclusive(tmp_path: Path):
    """Providing both --eval and --eval-file should exit non-zero."""
    eval_file = tmp_path / "eval.py"
    eval_file.write_text(VALID_RUST_EVALUATOR, encoding="utf-8")

    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            "/tmp",
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--eval-file",
            str(eval_file),
        ],
    )
    assert result.exit_code != 0
    assert (
        "mutually exclusive" in result.output.lower()
        or "exclusive" in result.output.lower()
    )


def test_xray_search_eval_file_nonexistent(tmp_path: Path):
    """--eval-file pointing to a non-existent file should exit 2."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            "/tmp",
            "--regex",
            "x",
            "--eval-file",
            str(tmp_path / "missing.py"),
        ],
    )
    assert result.exit_code == 2


# ---------------------------------------------------------------------------
# End-to-end: table output
# ---------------------------------------------------------------------------


def test_xray_search_runs_against_real_fixture(tmp_path: Path):
    """Search with a real repo fixture should exit 0 and report matches."""
    repo_dir = make_py_fixture(
        tmp_path,
        {
            "auth.py": "password = 'hunter2'\n",
            "utils.py": "# no secrets here\n",
        },
    )
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            "password",
            "--eval",
            VALID_RUST_EVALUATOR,
        ],
    )
    assert result.exit_code == 0, f"Output: {result.output}"
    # Table output should mention file count and matches
    assert "matches" in result.output.lower() or "1" in result.output


def test_xray_search_table_shows_files_and_elapsed(tmp_path: Path):
    """Table output should include files_processed and elapsed_seconds lines."""
    repo_dir = make_py_fixture(
        tmp_path,
        {"main.py": "x = 1\n"},
    )
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
        ],
    )
    assert result.exit_code == 0
    assert "files" in result.output.lower()
    assert "elapsed" in result.output.lower() or "s" in result.output


def test_xray_search_no_matches_exits_zero(tmp_path: Path):
    """Search with no matches should still exit 0 (not an error condition)."""
    repo_dir = make_py_fixture(
        tmp_path,
        {"main.py": "x = 1\n"},
    )
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            "ZZZNOTFOUND",
            "--eval",
            VALID_RUST_EVALUATOR,
        ],
    )
    assert result.exit_code == 0
    assert "0" in result.output  # 0 matches


# ---------------------------------------------------------------------------
# JSON output
# ---------------------------------------------------------------------------


def test_xray_search_json_output(tmp_path: Path):
    """--json flag should emit valid JSON with required top-level keys."""
    repo_dir = make_py_fixture(
        tmp_path,
        {"main.py": "password = 'secret'\n"},
    )
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            "password",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--json",
        ],
    )
    assert result.exit_code == 0, f"Output: {result.output}"
    data = json.loads(result.output)
    for key in (
        "matches",
        "evaluation_errors",
        "files_processed",
        "files_total",
        "elapsed_seconds",
    ):
        assert key in data, f"Missing key '{key}' in JSON output"
    assert isinstance(data["matches"], list)
    assert isinstance(data["evaluation_errors"], list)
    assert isinstance(data["files_processed"], int)
    assert isinstance(data["elapsed_seconds"], float)


def test_xray_search_json_includes_partial_key_on_cap(tmp_path: Path):
    """--json with --max-files reaching cap should include partial=true."""
    repo_dir = make_py_fixture(
        tmp_path,
        {
            "a.py": "x = 1\n",
            "b.py": "x = 2\n",
            "c.py": "x = 3\n",
        },
    )
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--max-files",
            "1",
            "--json",
        ],
    )
    # Exit 3 = partial
    assert result.exit_code == 3, (
        f"Expected exit 3, got {result.exit_code}. Output: {result.output}"
    )
    data = json.loads(result.output)
    assert data.get("partial") is True
    assert data.get("max_files_reached") is True


# ---------------------------------------------------------------------------
# max-files cap
# ---------------------------------------------------------------------------


def test_xray_search_max_files_cap_shows_partial(tmp_path: Path):
    """Table output with max-files cap should show PARTIAL indicator, exit 3."""
    repo_dir = make_py_fixture(
        tmp_path,
        {
            "a.py": "x = 1\n",
            "b.py": "x = 2\n",
            "c.py": "x = 3\n",
            "d.py": "x = 4\n",
            "e.py": "x = 5\n",
        },
    )
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--max-files",
            "2",
        ],
    )
    assert result.exit_code == 3, (
        f"Expected exit 3, got {result.exit_code}. Output: {result.output}"
    )
    assert "partial" in result.output.lower()


# ---------------------------------------------------------------------------
# --target flag
# ---------------------------------------------------------------------------


def test_xray_search_target_filename(tmp_path: Path):
    """--target filename should apply regex to file paths, not content."""
    repo_dir = make_py_fixture(
        tmp_path,
        {
            "auth_handler.py": "x = 1\n",
            "utils.py": "auth = True\n",  # content has 'auth' but filename doesn't match Test*.java
        },
    )
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            r"auth.*\.py$",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--target",
            "filename",
        ],
    )
    assert result.exit_code == 0
    # auth_handler.py matches the filename regex; utils.py does not
    assert "auth_handler.py" in result.output


def test_xray_search_invalid_target_value():
    """--target xml should be rejected by Click as an invalid choice."""
    runner = CliRunner()
    result = runner.invoke(
        __import__("code_indexer.cli", fromlist=["cli"]).cli,
        [
            "xray",
            "search",
            "--repo",
            "/tmp",
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--target",
            "xml",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code != 0
    assert (
        "xml" in result.output
        or "invalid" in result.output.lower()
        or "choice" in result.output.lower()
    )


# ---------------------------------------------------------------------------
# --include / --exclude patterns
# ---------------------------------------------------------------------------


def test_xray_search_include_pattern_filters_files(tmp_path: Path):
    """--include '*.py' should only search Python files."""
    repo_dir = make_py_fixture(
        tmp_path,
        {
            "main.py": "password = 'secret'\n",
            "readme.md": "password info here\n",
        },
    )
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            "password",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--include",
            "*.py",
            "--json",
        ],
    )
    assert result.exit_code == 0
    data = json.loads(result.output)
    file_paths = [m["file_path"] for m in data["matches"]]
    # Only .py files should appear
    assert all(p.endswith(".py") for p in file_paths)


def test_xray_search_exclude_pattern_filters_files(tmp_path: Path):
    """--exclude '*/test/*' should skip test directory files."""
    repo_dir = make_py_fixture(
        tmp_path,
        {
            "main.py": "password = 'secret'\n",
            "test/test_main.py": "password = 'test'\n",
        },
    )
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            "password",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--exclude",
            "test/*",
            "--json",
        ],
    )
    assert result.exit_code == 0
    data = json.loads(result.output)
    file_paths = [m["file_path"] for m in data["matches"]]
    assert not any("test" in Path(p).parts for p in file_paths)


# ---------------------------------------------------------------------------
# --quiet flag
# ---------------------------------------------------------------------------


def test_xray_search_quiet_suppresses_progress(tmp_path: Path):
    """--quiet should suppress progress output; table still goes to stdout."""
    repo_dir = make_py_fixture(
        tmp_path,
        {"main.py": "x = 1\n"},
    )
    runner = separate_stderr_runner()
    result = invoke_xray_search(
        runner,
        [
            "--repo",
            str(repo_dir),
            "--regex",
            "x",
            "--eval",
            VALID_RUST_EVALUATOR,
            "--quiet",
        ],
    )
    assert result.exit_code == 0
    # stdout should still have table output
    assert (
        "files" in result.stdout.lower()
        or "matches" in result.stdout.lower()
        or "elapsed" in result.stdout.lower()
    )


# ---------------------------------------------------------------------------
# Missing required flags
# ---------------------------------------------------------------------------


def test_xray_search_missing_repo_flag():
    """Omitting --repo should show a usage error from Click."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        ["--regex", "x", "--eval", VALID_RUST_EVALUATOR],
    )
    assert result.exit_code != 0


def test_xray_search_missing_regex_flag():
    """Omitting --regex should show a usage error from Click."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        ["--repo", "/tmp", "--eval", VALID_RUST_EVALUATOR],
    )
    assert result.exit_code != 0


def test_xray_search_missing_eval_and_eval_file():
    """Omitting both --eval and --eval-file should show a usage error."""
    runner = CliRunner()
    result = invoke_xray_search(
        runner,
        ["--repo", "/tmp", "--regex", "x"],
    )
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# Help smoke test
# ---------------------------------------------------------------------------


def test_xray_search_help():
    """cidx xray search --help should exit 0 and list all key flags."""
    runner = CliRunner()
    from code_indexer.cli import cli

    result = runner.invoke(cli, ["xray", "search", "--help"], catch_exceptions=False)
    assert result.exit_code == 0
    output = result.output
    assert "--repo" in output
    assert "--regex" in output
    assert "--eval" in output
    assert "--target" in output
    assert "--timeout" in output
    assert "--json" in output


def test_xray_group_help():
    """cidx xray --help should exit 0 and list search subcommand."""
    runner = CliRunner()
    from code_indexer.cli import cli

    result = runner.invoke(cli, ["xray", "--help"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "search" in result.output


# ---------------------------------------------------------------------------
# DEFECT 1 regression: errors must go to stderr, not stdout
# ---------------------------------------------------------------------------


def test_xray_search_errors_go_to_stderr_not_stdout():
    """In --json mode, stdout MUST remain JSON-clean; errors go to stderr."""
    runner = separate_stderr_runner()
    from code_indexer.cli import cli

    result = runner.invoke(
        cli,
        [
            "xray",
            "search",
            "--repo",
            "/tmp",
            "--regex",
            "x",
            "--eval",
            "import os",  # bad evaluator → validation_failed error
            "--json",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 2
    # stdout must be empty (JSON-clean) — no error text on stdout
    assert result.stdout.strip() == "", (
        f"Expected empty stdout in --json mode, got: {repr(result.stdout)}"
    )
    # error must appear on stderr
    assert "evaluator validation failed" in result.stderr.lower(), (
        f"Expected 'evaluator validation failed' in stderr, got: {repr(result.stderr)}"
    )


# ---------------------------------------------------------------------------
# Exit codes of `xray search` and `xray explore` (issue 2397)
# ---------------------------------------------------------------------------


def _invoke_xray(command: str, repo_dir: Path, *extra: str) -> Result:
    from code_indexer.cli import cli

    return CliRunner().invoke(
        cli,
        ["xray", command, "--repo", str(repo_dir), "--regex", "password"]
        + ["--eval", VALID_RUST_EVALUATOR, *extra],
        catch_exceptions=False,
    )


@pytest.mark.parametrize("command", ["search", "explore"])
def test_xray_exits_1_when_the_binary_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    repo_dir = make_py_fixture(tmp_path / "repo", {"auth.py": "password = 'x'\n"})
    monkeypatch.setenv("CIDX_XRAY_CLI_PATH", str(tmp_path / "absent" / "xray-cli"))

    result = _invoke_xray(command, repo_dir, "--json")

    assert result.exit_code == 1, result.output
    errors = json.loads(result.output)["evaluation_errors"]
    assert [e["error_type"] for e in errors] == ["BinaryNotFound"]


@pytest.mark.parametrize("command", ["search", "explore"])
@pytest.mark.parametrize(
    ("files", "expected_exit"),
    [
        ({"auth.py": "password = 'x'\n", "README.md": "password\n"}, 0),
        ({"README.md": "password\n"}, 1),
    ],
    ids=["unsupported-beside-evaluated", "nothing-evaluable"],
)
def test_xray_unsupported_candidates_fail_only_a_run_with_nothing_evaluated(
    tmp_path: Path, command: str, files: dict, expected_exit: int
) -> None:
    repo_dir = make_py_fixture(tmp_path, files)

    result = _invoke_xray(command, repo_dir)

    assert result.exit_code == expected_exit, result.output


@pytest.mark.parametrize("command", ["search", "explore"])
def test_xray_help_documents_exit_1_and_the_rust_evaluator(command: str) -> None:
    from code_indexer.cli import cli

    result = CliRunner().invoke(cli, ["xray", command, "--help"])

    assert result.exit_code == 0
    assert "1  -- " in result.output
    assert "Rust evaluator" in result.output
    assert "Python evaluator" not in result.output
    help_text = " ".join(result.output.split())
    assert "all files evaluated" not in help_text
    assert "in unsupported languages are listed, not evaluated" in help_text
    assert "(also when the regex selected no file)" in help_text
    assert "candidates were found but none is in a supported language" in help_text


@pytest.mark.parametrize(
    ("result", "expected_exit"),
    [
        ({"partial": True, "evaluation_errors": [{"file_path": ""}]}, 3),
        ({"evaluation_errors": []}, 0),
        (
            {
                "evaluation_errors": [
                    {"file_path": "a.rb", "error_type": "UnsupportedLanguage"}
                ]
            },
            0,
        ),
        (
            {"evaluation_errors": [{"file_path": "a.py", "error_type": "Timeout"}]},
            1,
        ),
        ({"evaluation_errors": [], "unparsed_files": 2}, 1),
    ],
    ids=[
        "partial-wins",
        "clean",
        "per-file-unsupported",
        "per-file-error",
        "unparsed-files",
    ],
)
def test_xray_exit_code_classification(result: dict, expected_exit: int) -> None:
    from cidx_xray.cli import xray_exit_code

    assert xray_exit_code(result) == expected_exit
