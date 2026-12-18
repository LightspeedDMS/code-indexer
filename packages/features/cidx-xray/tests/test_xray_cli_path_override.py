"""Unit tests for the CIDX_XRAY_CLI_PATH override (xray-cli binary location).

Why this exists: every xray-cli path in ``rust_backend`` used to be derived
from ``_find_project_root()``, which looks for a ``rust/`` directory above
``src/code_indexer/``. A packaged install (pip into site-packages, which is
what the container image does) has no such directory, so the walk fell
through to its ``parent^4`` fallback and every scan targeted a path that
could not exist. The override lets whoever PACKAGED the install point cidx
at the prebuilt binary they shipped.

Contract pinned here (see ``resolve_xray_cli_path``'s docstring):
  1. ``$CIDX_XRAY_CLI_PATH`` wins when set to a non-blank value -- whether or
     not the file it names exists.
  2. Otherwise the source-tree build output,
     ``<project root>/rust/target/release/xray-cli``.
  3. No fallback from (1) to (2): a broken override must report ITSELF.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Callable, Optional
from unittest.mock import MagicMock, patch

import pytest

from cidx_xray.rust_backend import (
    _XRAY_CLI_PATH_ENV_VAR,
    _XRAY_CLI_SOURCE_TREE_PATH,
    RustNativeBackend,
    get_graph_extractor_extensions,
    resolve_xray_cli_path,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch):
    """Start every test from a known-unset override.

    Without this, a developer (or CI image) that legitimately exports
    CIDX_XRAY_CLI_PATH would flip the "unset" cases into the "set" branch and
    the suite would quietly stop testing what it claims to test.
    """
    monkeypatch.delenv(_XRAY_CLI_PATH_ENV_VAR, raising=False)
    monkeypatch.delenv("CIDX_REPO_ROOT", raising=False)
    yield


# ---------------------------------------------------------------------------
# 1. Override set and the file exists
# ---------------------------------------------------------------------------


def test_override_pointing_at_existing_file_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CIDX_XRAY_CLI_PATH naming a real file is used verbatim."""
    binary = tmp_path / "bin" / "xray-cli"
    binary.parent.mkdir(parents=True)
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)

    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, str(binary))

    assert resolve_xray_cli_path() == binary
    assert RustNativeBackend()._xray_cli_path == binary

    # The whole point of the override: because this path EXISTS, run_batch's
    # binary pre-check PASSES and the scan proceeds to invoke it. Asserted by
    # driving run_batch with the spawn mocked out -- a BinaryNotFound here
    # would mean the pre-check rejected an override it was told to honour.
    #
    # (Asserting `_xray_cli_path.exists()` instead cannot fail: this test
    # created the file, and the `== binary` assertion above already pins the
    # only thing that could make it false.)
    mock_proc = MagicMock()
    mock_proc.communicate.return_value = (
        json.dumps(
            {
                "findings": [],
                "files_parsed": 1,
                "files_errored": 0,
                "parse_scan_ms": 0,
                "compile_ms": 0,
                "cached": True,
                "error": None,
            }
        ),
        "",
    )
    mock_proc.returncode = 0

    with patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        results = RustNativeBackend().run_batch(
            evaluator_code=(
                "fn evaluate_node(node: &OwnedNode) -> Vec<EvalFinding> { vec![] }"
            ),
            file_specs=[
                {
                    "file_path": "a.py",
                    "source": "x = 1\n",
                    "lang": "python",
                    "match_positions": [],
                }
            ],
        )

    errors = [e for _m, errs, _meta in results for e in errs]
    assert errors == [], f"an existing override must not be rejected: {errors!r}"
    mock_popen.assert_called_once()
    # ...and the process it tried to spawn is the overridden binary, argv[0].
    assert mock_popen.call_args[0][0][0] == str(binary)


def test_override_is_read_at_construction_not_frozen_at_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exporting the variable AFTER importing rust_backend still takes effect.

    rust_backend is imported at the top of this module, i.e. before the
    monkeypatch below -- the import-time snapshot cannot see it. A backend
    constructed now must, or an entrypoint that configures its environment
    after importing cidx would silently get the stale source-tree path.
    """
    first = RustNativeBackend()._xray_cli_path
    assert first == _XRAY_CLI_SOURCE_TREE_PATH

    binary = tmp_path / "late-xray-cli"
    binary.write_text("")
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, str(binary))

    assert RustNativeBackend()._xray_cli_path == binary


def test_override_expands_user_home(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``~``-prefixed override is expanded rather than taken literally."""
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, "~/xray-cli")

    resolved = resolve_xray_cli_path()
    assert "~" not in str(resolved)
    assert resolved == Path(os.path.expanduser("~")) / "xray-cli"


# ---------------------------------------------------------------------------
# 2. Override set but the file is missing
# ---------------------------------------------------------------------------


def test_override_pointing_at_missing_file_does_not_fall_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken override resolves to ITSELF, never to the source-tree path.

    Falling back would hide an operator's typo behind a BinaryNotFound naming
    a path nobody configured -- the misdiagnosis this override exists to end.
    """
    missing = tmp_path / "does-not-exist" / "xray-cli"
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, str(missing))

    # PRECONDITION, not a claim under test: tmp_path is freshly created per
    # test and nothing here writes this path, so it cannot exist. Stated so a
    # reader does not mistake it for one of the three assertions below, which
    # are what this test actually pins.
    assert not missing.exists(), "precondition: tmp_path must not contain xray-cli"

    assert resolve_xray_cli_path() == missing
    assert resolve_xray_cli_path() != _XRAY_CLI_SOURCE_TREE_PATH
    assert RustNativeBackend()._xray_cli_path == missing


def test_missing_override_surfaces_binary_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_batch reports BinaryNotFound when the override points nowhere.

    Only the error TYPE is asserted here; the shape of that error (one
    batch-level tuple with file_path=="") is a separate contract, pinned in
    tests/unit/xray/test_rust_backend.py and in the handler-level tests.
    """
    missing = tmp_path / "nope" / "xray-cli"
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, str(missing))

    results = RustNativeBackend().run_batch(
        evaluator_code=(
            "fn evaluate_node(node: &OwnedNode) -> Vec<EvalFinding> { vec![] }"
        ),
        file_specs=[
            {
                "file_path": "a.py",
                "source": "x = 1\n",
                "lang": "python",
                "match_positions": [],
            }
        ],
    )

    all_errors = [e for _m, errs, _meta in results for e in errs]
    assert all_errors, "a missing binary must produce an error, not an empty result"
    assert all(e["error_type"] == "BinaryNotFound" for e in all_errors)


# ---------------------------------------------------------------------------
# 3. Override unset -- today's behaviour, unchanged
# ---------------------------------------------------------------------------


def test_unset_override_uses_source_tree_build_output() -> None:
    """With no override, resolution is the pre-existing source-tree path."""
    assert resolve_xray_cli_path() == _XRAY_CLI_SOURCE_TREE_PATH
    assert RustNativeBackend()._xray_cli_path == _XRAY_CLI_SOURCE_TREE_PATH
    assert _XRAY_CLI_SOURCE_TREE_PATH.name == "xray-cli"
    assert _XRAY_CLI_SOURCE_TREE_PATH.parent.parts[-3:] == (
        "rust",
        "target",
        "release",
    )


def test_server_checkout_binary_and_explicit_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cidx_xray.feature import make_feature

    binary = tmp_path / "checkout" / "rust" / "target" / "release" / "xray-cli"
    binary.parent.mkdir(parents=True)
    binary.touch()
    binary.chmod(0o700)
    monkeypatch.setenv("CIDX_REPO_ROOT", str(tmp_path / "checkout"))

    assert resolve_xray_cli_path() == binary
    assert make_feature().health()[0].status == "healthy"

    missing = tmp_path / "missing" / "xray-cli"
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, str(missing))
    assert resolve_xray_cli_path() == missing
    assert make_feature().health()[0].status == "degraded"

    monkeypatch.delenv(_XRAY_CLI_PATH_ENV_VAR)
    monkeypatch.setenv("CIDX_REPO_ROOT", str(tmp_path / "missing"))
    assert resolve_xray_cli_path() == missing.parent / "rust/target/release/xray-cli"
    assert make_feature().health()[0].status == "degraded"


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_override_is_treated_as_unset(
    blank: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exported-but-empty variable must not resolve to Path('') / cwd.

    ``Path("")`` is ``Path(".")``, which silently turns "operator cleared the
    variable" into "look for a binary named '.' in the working directory".
    """
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, blank)

    assert resolve_xray_cli_path() == _XRAY_CLI_SOURCE_TREE_PATH
    assert RustNativeBackend()._xray_cli_path == _XRAY_CLI_SOURCE_TREE_PATH


# ---------------------------------------------------------------------------
# 4. get_graph_extractor_extensions() resolves the SAME way run_batch does
#
# The lookup has its own binary-path resolution, separate from
# RustNativeBackend's. It must call resolve_xray_cli_path() per invocation,
# NOT read the import-time _XRAY_CLI_DEFAULT snapshot: a packaged install
# exports CIDX_XRAY_CLI_PATH, and anything that reads the snapshot instead
# would report "xray-cli binary not found at <source-tree path nobody
# configured>" for a perfectly well-configured install -- and, worse, make
# _collect_graph_candidate_files unable to tell whether an excluded file's
# language would have contributed call edges, which is exactly the
# false-completeness failure that function exists to prevent.
#
# Swapping `resolve_xray_cli_path()` for `_XRAY_CLI_DEFAULT` in that function
# leaves the rest of the suite green; these two tests are what kills it.
# ---------------------------------------------------------------------------


def _write_extensions_stub(path: Path, payload: str) -> Path:
    """Write an executable stand-in for xray-cli that prints `payload`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\ncat <<'JSON'\n{payload}\nJSON\n")
    path.chmod(0o755)
    return path


def test_graph_extractor_extensions_invokes_the_overridden_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The override's binary is the one actually executed for the lookup.

    The stub answers with a registry no real xray-cli could return
    (`ZZ -> Zeta`), so a passing assertion can only mean THIS binary ran --
    reading the import-time snapshot would either fail with "not found" or,
    on a developer machine with a built source-tree binary, return the real
    java/kotlin registry. Either way the mapping below cannot match.
    """
    stub = _write_extensions_stub(
        tmp_path / "pkg" / "xray-cli",
        '{"extensions": [{"extension": "ZZ", "language": "Zeta"}]}',
    )
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, str(stub))

    mapping, error = get_graph_extractor_extensions()

    assert error is None, f"expected success from the overridden binary: {error!r}"
    # Lower-cased, leading dot stripped -- the documented key shape.
    assert mapping == {"zz": "Zeta"}


def test_graph_extractor_extensions_error_names_the_overridden_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken override is reported against ITSELF, not the source tree.

    Same anti-misdiagnosis contract resolve_xray_cli_path() pins for
    run_batch: the message an operator reads must name the path they
    configured. Reading the import-time snapshot would name
    _XRAY_CLI_SOURCE_TREE_PATH instead.
    """
    missing = tmp_path / "absent" / "xray-cli"
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, str(missing))

    mapping, error = get_graph_extractor_extensions()

    assert mapping is None
    assert error is not None
    assert str(missing) in error, (
        f"the error must name the configured override path: {error!r}"
    )
    assert str(_XRAY_CLI_SOURCE_TREE_PATH) not in error, (
        "a broken override must never be reported against the source-tree "
        f"path nobody configured: {error!r}"
    )


# ---------------------------------------------------------------------------
# 5. A packaged install is not a warning when the override names the binary
# ---------------------------------------------------------------------------


def _packaged_layout(tmp_path: Path) -> str:
    """A site-packages style module path with no rust/ directory above it."""
    module = tmp_path / "site-packages" / "cidx_xray" / "rust_backend.py"
    module.parent.mkdir(parents=True)
    module.write_text("")
    return str(module)


def test_packaged_install_with_override_does_not_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """the container image ships the binary and sets the override, so
    the missing rust/ directory is the expected layout, not a warning."""
    import logging

    from cidx_xray import rust_backend

    monkeypatch.setattr(rust_backend, "__file__", _packaged_layout(tmp_path))
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, "/usr/local/bin/xray-cli")

    with caplog.at_level(logging.WARNING, logger=rust_backend.logger.name):
        rust_backend._find_project_root()

    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_packaged_install_without_override_still_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Without the override nothing tells cidx where the binary is, so the
    missing rust/ directory stays a warning."""
    import logging

    from cidx_xray import rust_backend

    monkeypatch.setattr(rust_backend, "__file__", _packaged_layout(tmp_path))

    with caplog.at_level(logging.WARNING, logger=rust_backend.logger.name):
        rust_backend._find_project_root()

    assert any("could not find rust/ directory" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# 6. A non-editable install finds its checkout through pip's direct_url.json
# ---------------------------------------------------------------------------


def _checkout(root: Path) -> Path:
    (root / "rust" / "xray-cli").mkdir(parents=True)
    (root / "rust" / "xray-cli" / "Cargo.toml").write_text("[package]\n")
    (root / "packages" / "features" / "cidx-xray").mkdir(parents=True)
    return root


def _installed_distribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, direct_url: Optional[str]
) -> None:
    from cidx_xray import rust_backend

    site = tmp_path / "venv" / "site-packages"
    module_path = _packaged_layout(tmp_path / "venv")
    dist_info = site / "cidx_xray-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: cidx-xray\nVersion: 1.0\n"
    )
    if direct_url is not None:
        (dist_info / "direct_url.json").write_text(direct_url)
    monkeypatch.syspath_prepend(str(site))
    monkeypatch.setattr(rust_backend, "__file__", module_path)


def _file_url(path: Path) -> str:
    return json.dumps({"dir_info": {}, "url": path.as_uri()})


@pytest.mark.parametrize("checkout_name", ["checkout", "check out%"])
def test_non_editable_install_finds_its_checkout_through_direct_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    checkout_name: str,
) -> None:
    import logging

    from cidx_xray import rust_backend

    root = _checkout(tmp_path / checkout_name)
    _installed_distribution(
        tmp_path,
        monkeypatch,
        _file_url(root / "packages" / "features" / "cidx-xray"),
    )

    with caplog.at_level(logging.WARNING, logger=rust_backend.logger.name):
        found = rust_backend._find_project_root()

    assert found == root
    assert rust_backend._source_tree_xray_cli_path(found) == (
        root / "rust" / "target" / "release" / "xray-cli"
    )
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def _bare_rust_dir(tmp_path: Path, _mp: pytest.MonkeyPatch) -> str:
    (tmp_path / "rust").mkdir()
    source = tmp_path / "packages" / "features" / "cidx-xray"
    source.mkdir(parents=True)
    return _file_url(source)


def _wheel_in_another_checkout(tmp_path: Path, _mp: pytest.MonkeyPatch) -> str:
    wheel = _checkout(tmp_path / "other") / "wheelhouse" / "cidx_xray-1.0.whl"
    wheel.parent.mkdir()
    wheel.write_bytes(b"")
    return json.dumps({"archive_info": {}, "url": wheel.as_uri()})


def _vcs_install(tmp_path: Path, _mp: pytest.MonkeyPatch) -> str:
    source = _checkout(tmp_path / "other") / "packages" / "features" / "cidx-xray"
    return json.dumps({"vcs_info": {"vcs": "git"}, "url": source.as_uri()})


def _record_without_dir_info(tmp_path: Path, _mp: pytest.MonkeyPatch) -> str:
    source = _checkout(tmp_path / "other") / "packages" / "features" / "cidx-xray"
    return json.dumps({"url": source.as_uri()})


def _moved_source(tmp_path: Path, _mp: pytest.MonkeyPatch) -> str:
    gone = _checkout(tmp_path / "other") / "packages" / "features" / "gone"
    return _file_url(gone)


def _relative_file_url(tmp_path: Path, mp: pytest.MonkeyPatch) -> str:
    mp.chdir(_checkout(tmp_path / "other"))
    return json.dumps({"dir_info": {}, "url": "file:packages/features/cidx-xray"})


def _overlong_component(tmp_path: Path, _mp: pytest.MonkeyPatch) -> str:
    return _file_url(_checkout(tmp_path / "other") / ("x" * 300))


def _dir_info_of(value: object) -> Callable[[Path, pytest.MonkeyPatch], str]:
    def build(tmp_path: Path, _mp: pytest.MonkeyPatch) -> str:
        source = _checkout(tmp_path / "other") / "packages" / "features" / "cidx-xray"
        return json.dumps({"dir_info": value, "url": source.as_uri()})

    return build


def _symlink_loop(tmp_path: Path, _mp: pytest.MonkeyPatch) -> str:
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    return _file_url(loop)


def _skip_as_root() -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")


def _unreadable_rust_in_recorded_checkout(
    tmp_path: Path, _mp: pytest.MonkeyPatch
) -> str:
    _skip_as_root()
    root = _checkout(tmp_path / "other")
    (root / "rust").chmod(0)
    return _file_url(root / "packages" / "features" / "cidx-xray")


def _unreadable_rust_above_package(
    tmp_path: Path, _mp: pytest.MonkeyPatch
) -> Optional[str]:
    _skip_as_root()
    rust = tmp_path / "venv" / "rust"
    rust.mkdir(parents=True)
    rust.chmod(0)
    return None


@pytest.mark.parametrize(
    "build_record",
    [
        pytest.param(lambda _t, _m: None, id="no-direct-url-record"),
        pytest.param(lambda _t, _m: "{not json", id="malformed-record"),
        pytest.param(lambda _t, _m: '["a list"]', id="record-not-an-object"),
        pytest.param(
            lambda _t, _m: json.dumps(
                {"dir_info": {}, "url": "https://example.com/cidx-xray.tar.gz"}
            ),
            id="non-file-url",
        ),
        pytest.param(
            lambda _t, _m: json.dumps({"dir_info": {}, "url": "file://[x/"}),
            id="url-urlparse-rejects",
        ),
        pytest.param(_bare_rust_dir, id="checkout-without-the-xray-cli-crate"),
        pytest.param(_wheel_in_another_checkout, id="wheel-under-a-checkout"),
        pytest.param(_vcs_install, id="vcs-install"),
        pytest.param(_record_without_dir_info, id="no-dir-info"),
        pytest.param(_moved_source, id="moved-source-dir"),
        pytest.param(_relative_file_url, id="relative-file-url"),
        pytest.param(_overlong_component, id="overlong-path-component"),
        pytest.param(
            lambda _t, _m: "[" * 100_000 + "]" * 100_000, id="deeply-nested-record"
        ),
        pytest.param(_dir_info_of(None), id="dir-info-null"),
        pytest.param(_dir_info_of([]), id="dir-info-list"),
        pytest.param(_dir_info_of("dir"), id="dir-info-string"),
        pytest.param(_symlink_loop, id="symlink-loop-source"),
        pytest.param(
            _unreadable_rust_in_recorded_checkout,
            id="unreadable-rust-in-recorded-checkout",
        ),
        pytest.param(
            _unreadable_rust_above_package, id="unreadable-rust-above-package"
        ),
    ],
)
def test_install_without_a_recognisable_checkout_derives_no_outside_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    build_record: Callable[[Path, pytest.MonkeyPatch], Optional[str]],
) -> None:
    import logging

    from cidx_xray import rust_backend

    _installed_distribution(tmp_path, monkeypatch, build_record(tmp_path, monkeypatch))
    package_dir = Path(rust_backend.__file__).resolve().parent

    with caplog.at_level(logging.WARNING, logger=rust_backend.logger.name):
        found = rust_backend._find_project_root()

    assert found is None
    assert rust_backend._source_tree_xray_cli_path(None) == package_dir / "xray-cli"
    assert any("could not find rust/ directory" in r.message for r in caplog.records)


@pytest.mark.parametrize(
    "build_record",
    [
        pytest.param(_symlink_loop, id="symlink-loop-source"),
        pytest.param(
            _unreadable_rust_in_recorded_checkout,
            id="unreadable-rust-in-recorded-checkout",
        ),
        pytest.param(
            _unreadable_rust_above_package, id="unreadable-rust-above-package"
        ),
    ],
)
def test_import_with_a_broken_install_still_honours_the_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    build_record: Callable[[Path, pytest.MonkeyPatch], Optional[str]],
) -> None:
    import importlib.util
    import sys

    from cidx_xray import rust_backend

    real_source = Path(rust_backend.__file__)
    override = tmp_path / "bin" / "xray-cli"
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, str(override))
    _installed_distribution(tmp_path, monkeypatch, build_record(tmp_path, monkeypatch))
    packaged = tmp_path / "venv" / "site-packages" / "cidx_xray" / "rust_backend.py"
    assert str(packaged) == rust_backend.__file__
    packaged.write_text(real_source.read_text())
    name = "cidx_xray._rust_backend_fresh_import"
    spec = importlib.util.spec_from_file_location(name, packaged)
    assert spec is not None and spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, fresh)

    spec.loader.exec_module(fresh)

    assert fresh.resolve_xray_cli_path() == override


def test_symlinked_source_dir_selects_the_checkout_it_lives_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cidx_xray import rust_backend

    real = _checkout(tmp_path / "real")
    lexical = _checkout(tmp_path / "lexical") / "packages" / "features" / "link"
    lexical.symlink_to(real / "packages" / "features" / "cidx-xray")
    _installed_distribution(tmp_path, monkeypatch, _file_url(lexical))

    assert rust_backend._find_project_root() == real


def test_direct_url_of_another_install_is_not_this_modules_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cidx_xray import rust_backend

    root = _checkout(tmp_path / "checkout")
    _installed_distribution(
        tmp_path,
        monkeypatch,
        _file_url(root / "packages" / "features" / "cidx-xray"),
    )
    monkeypatch.setattr(rust_backend, "__file__", _packaged_layout(tmp_path / "other"))

    assert rust_backend._find_project_root() is None


def _missing_binary_message(surface: str) -> str:
    evaluator = "fn evaluate_node(node: &OwnedNode) -> Vec<EvalFinding> { vec![] }"
    if surface == "extensions":
        _mapping, error = get_graph_extractor_extensions()
        assert error is not None
        return error
    backend = RustNativeBackend()
    if surface == "scan":
        results = backend.run_batch(
            evaluator_code=evaluator,
            file_specs=[{"file_path": "a.py", "lang": "python", "match_positions": []}],
        )
        errors = [e for _m, errs, _meta in results for e in errs]
    else:
        from cidx_sdk.seams.xray import XrayGraphRequest

        result = backend.execute_graph_analysis(
            XrayGraphRequest(
                evaluator_code=evaluator,
                repo_root="/repo",
                file_paths=["a.java"],
                timeout_seconds=30,
            )
        )
        errors = [result["error"]]
    assert [e["error_type"] for e in errors] == ["BinaryNotFound"]
    return str(errors[0]["error_message"])


def _without_a_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cidx_xray import rust_backend

    _installed_distribution(tmp_path, monkeypatch, None)
    monkeypatch.setattr(rust_backend, "_PROJECT_ROOT", None)
    monkeypatch.setattr(
        rust_backend,
        "_XRAY_CLI_SOURCE_TREE_PATH",
        rust_backend._source_tree_xray_cli_path(None),
    )


@pytest.mark.parametrize("surface", ["scan", "graph", "extensions"])
def test_missing_binary_without_a_checkout_names_how_to_configure_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    _without_a_checkout(tmp_path, monkeypatch)

    message = _missing_binary_message(surface)

    assert "no source checkout was found" in message
    assert _XRAY_CLI_PATH_ENV_VAR in message
    assert "CIDX_REPO_ROOT" in message


@pytest.mark.parametrize("surface", ["scan", "graph", "extensions"])
def test_missing_binary_with_a_checkout_names_the_path_and_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str
) -> None:
    # ^ why relative path, not absolute; `_sanitize_error_message` redacts an absolute temp path
    monkeypatch.chdir(tmp_path)
    missing = "absent/xray-cli"
    monkeypatch.setenv(_XRAY_CLI_PATH_ENV_VAR, missing)

    message = _missing_binary_message(surface)

    assert missing in message
    assert "cargo build --release -p xray-cli" in message
    assert _XRAY_CLI_PATH_ENV_VAR in message


def test_test_helper_never_builds_without_a_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cidx_xray.testing import require_xray_cli_binary

    _without_a_checkout(tmp_path, monkeypatch)

    with pytest.raises(pytest.fail.Exception, match="no source checkout"):
        require_xray_cli_binary()
