"""
LifecycleBatchRunner — Story #876.

Implements the one-call-per-repo lifecycle detection rebuild:
  - write_meta_md: cooperative-lock writer for cidx-meta/<alias>.md
  - LifecycleLockUnavailableError: raised when write lock cannot be acquired
  - _validate_alias: path-traversal guard
  - _do_write: atomic write staged outside cidx-meta (catalog_staged_write)

The LifecycleBatchRunner class and LifecycleFleetScanner will be added in
subsequent increments.
"""

import logging as _logging
import math
import os
import re
from concurrent.futures import as_completed

from code_indexer.server.services.jittered_dispatcher import (
    DEFAULT_LIFECYCLE_DISPATCH_JITTER_SECONDS,
    dispatch_parallel_with_jitter,
)
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TypedDict, Union

import yaml

from code_indexer.global_repos.catalog_staged_write import (
    SHARED_CATALOG_FILE_MODE,
    write_catalog_file,
)
from code_indexer.global_repos.orphaned_repo_error import OrphanedRepoError
from code_indexer.server.services import cidx_meta_content
from code_indexer.utils.credential_redaction import mask_url_credentials
from code_indexer.global_repos.unified_response_parser import (
    CURRENT_LIFECYCLE_SCHEMA_VERSION,
)

# Alias character whitelist — prevents path traversal via
# directory separators, null bytes, or shell metacharacters.
_ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")


def _merge_lifecycle_dict(
    existing: Dict[str, Any], new_lifecycle: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Preserve-by-default merge for the lifecycle sub-dict (Bug #1101).

    Contract:
      - All keys from existing are preserved in the result.
      - A key from new_lifecycle overwrites an existing key ONLY when the new
        value is present (not None) AND non-empty (not "" and not empty list/dict).
      - Keys present only in new_lifecycle with a present, non-empty value are
        added to the result (new analysis findings are never suppressed).
      - For sub-dict values (e.g. ci, branching): applied recursively so that
        nested keys follow the same preserve-by-default contract.
      - For list values (e.g. ci.required_checks): the existing list is preserved
        unless the new list is strictly a superset or a genuinely different list.
        Specifically: if the new list would LOSE items that exist in the current
        list (subset degradation), the existing list is preserved.

    Args:
        existing: The pre-existing lifecycle dict from cidx-meta/<alias>.md.
        new_lifecycle: The lifecycle dict returned by the model on this refresh.

    Returns:
        Merged dict that is a superset of both inputs with preserve-by-default
        semantics: existing values survive unless new analysis positively
        contradicts them with a present, non-empty, non-degrading value.
    """
    result: Dict[str, Any] = dict(existing)

    for key, new_val in new_lifecycle.items():
        existing_val = existing.get(key)

        # Rule 1: If new value is None or empty scalar — preserve existing.
        if new_val is None:
            continue
        if isinstance(new_val, str) and not new_val.strip():
            continue

        # Rule 2: Both are dicts — recurse for nested keys.
        if isinstance(new_val, dict) and isinstance(existing_val, dict):
            result[key] = _merge_lifecycle_dict(existing_val, new_val)
            continue

        # Rule 3: Both are lists — preserve existing when new is a strict subset
        # (model degradation: new list contains fewer items than existing).
        if isinstance(new_val, list) and isinstance(existing_val, list):
            # Convert to sets for subset check (order-independent).
            existing_set = set(str(x) for x in existing_val)
            new_set = set(str(x) for x in new_val)
            if new_set < existing_set:
                # New list is a strict subset — model dropped items; preserve existing.
                continue
            # New list adds items or is equal/different — new wins.
            result[key] = new_val
            continue

        # Rule 4: Scalar — check for substring-subset degradation before accepting.
        # If both values are non-empty strings and the new value is a strict
        # substring of the existing value (e.g. "hatchling" ⊂ "uv/hatchling"),
        # the model has DEGRADED the existing richer value; preserve existing.
        # When neither is a substring of the other (e.g. "setuptools" vs
        # "hatchling"), the new value is genuinely contradicting — new wins.
        if (
            isinstance(new_val, str)
            and isinstance(existing_val, str)
            and existing_val  # existing is non-empty
            and new_val in existing_val  # new is a substring of existing
            and new_val != existing_val  # strictly shorter (not identical)
        ):
            continue  # degradation — preserve the richer existing value

        result[key] = new_val

    return result


def _merge_frontmatter(
    existing: Dict[str, Any], new_lifecycle: Dict[str, Any]
) -> Dict[str, Any]:
    """
    Merge existing frontmatter with new lifecycle keys.

    Contract:
      - All keys from existing are preserved in the result.
      - All keys from new_lifecycle are present in the result.
      - On key collision, new_lifecycle wins (lifecycle data is the source of truth)
        EXCEPT for the 'lifecycle' sub-dict which uses preserve-by-default deep
        merge via _merge_lifecycle_dict (Bug #1101).
      - Result is a superset of both input dicts — no key is silently dropped.

    Args:
        existing: The pre-existing frontmatter dict (may be empty for new files).
        new_lifecycle: The new lifecycle keys to write (e.g. {'lifecycle': ...,
                       'lifecycle_schema_version': 4}).

    Returns:
        Merged dict with existing keys preserved and new_lifecycle keys overwriting
        on collision.
    """
    merged = {**existing, **new_lifecycle}

    # Bug #1101: the lifecycle sub-dict must use preserve-by-default deep merge
    # so existing sub-keys are not silently dropped when the model omits or
    # degrades them.  Apply only when both sides have a dict-shaped lifecycle.
    existing_lc = existing.get("lifecycle")
    new_lc = new_lifecycle.get("lifecycle")
    if isinstance(existing_lc, dict) and isinstance(new_lc, dict):
        merged["lifecycle"] = _merge_lifecycle_dict(existing_lc, new_lc)

    return merged


# ---------------------------------------------------------------------------
# Public exceptions
# ---------------------------------------------------------------------------


class LifecycleLockUnavailableError(Exception):
    """
    Raised when write_meta_md cannot acquire the cidx-meta write lock
    because another writer already holds it.

    Callers must treat this as a transient condition and retry later.
    """


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _validate_alias(alias: str) -> None:
    """
    Reject alias values that could escape the cidx-meta directory.

    Raises:
        ValueError: if alias is empty, contains path separators, or contains
                    characters outside [A-Za-z0-9._-].
    """
    if not alias:
        raise ValueError("alias must be a non-empty string")
    if not _ALIAS_PATTERN.match(alias):
        raise ValueError(
            f"alias contains invalid characters (only [A-Za-z0-9._-] allowed): {alias!r}"
        )


def _do_write(
    meta_md_path: Path,
    cidx_meta_path: Path,
    description_body: str,
    lifecycle_frontmatter: Dict[str, Any],
) -> None:
    """
    Atomically write a YAML-frontmatter Markdown file to *meta_md_path*.

    Algorithm:
      1. Render YAML frontmatter from *lifecycle_frontmatter*.
      2. Put it in place through catalog_staged_write.write_catalog_file:
         staged outside cidx-meta, fsync'd, moved in whole at mode 0644.

    Raises:
        yaml.YAMLError: if lifecycle_frontmatter cannot be serialised to YAML.
        OSError: on I/O failures during write or rename.
    """
    # Descriptions are indexed and globally queryable: repository URLs are
    # written with their userinfo redacted, in the frontmatter ``url`` and
    # anywhere in the body (so a refresh rewrites an older description too).
    frontmatter = dict(lifecycle_frontmatter)
    if "url" in frontmatter:
        frontmatter["url"] = mask_url_credentials(frontmatter["url"])
    body = mask_url_credentials(description_body)

    # Fail-closed: re-raise yaml serialisation errors rather than silently
    # writing a corrupt file (Messi Rule #13 — Anti-Silent-Failure).
    frontmatter_yaml = yaml.dump(
        frontmatter, default_flow_style=False, allow_unicode=True
    )

    content = f"---\n{frontmatter_yaml}---\n\n{body}\n"

    # Delegated content backend: cidx-meta's shared content, replaced
    # atomically by the content writer; this pod's disk is not touched.
    shared = cidx_meta_content.shared_cidx_meta(cidx_meta_path)
    if shared is not None:
        shared.put_text(meta_md_path, content)
        return

    if not write_catalog_file(
        cidx_meta_path, meta_md_path, content, mode=SHARED_CATALOG_FILE_MODE
    ):
        _logger.warning(f"Description {meta_md_path} written, not yet durable")
    from code_indexer.global_repos.catalog_pending_changes import discard_pending

    # ^ invariant the new content is in place (the writer raises otherwise), so it supersedes any parked change
    discard_pending(cidx_meta_path.parent, meta_md_path.stem)


def _read_meta_md(meta_md_path: Path, *, required: bool = False) -> Optional[str]:
    """The text of cidx-meta/<alias>.md, or None when it does not exist.

    Read from cidx-meta's shared content under a delegated content backend,
    else from this disk exactly as before. *required* raises
    FileNotFoundError instead of returning None.
    """
    shared = cidx_meta_content.shared_cidx_meta_for(meta_md_path)
    if shared is not None:
        try:
            return shared.read_text(meta_md_path)
        except FileNotFoundError:
            if required:
                raise
            return None
    if not required and not meta_md_path.exists():
        return None
    return meta_md_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

# Lock owner name used by write_meta_md when acquiring cidx-meta write lock.
LIFECYCLE_WRITER_LOCK_OWNER: str = "lifecycle_writer"


def write_meta_md(
    *,
    alias: str,
    description_body: str,
    lifecycle_frontmatter: Dict[str, Any],
    already_locked: bool,
    refresh_scheduler: Any,
    golden_repos_dir: Union[str, os.PathLike],
) -> None:
    """
    Write *cidx-meta/<alias>.md* with YAML frontmatter.

    Cooperative-lock contract:
      - already_locked=False: acquires the cidx-meta write lock before
        writing; releases it after. Raises LifecycleLockUnavailableError
        if acquire_write_lock returns False.
      - already_locked=True: assumes the caller already holds the lock;
        neither acquires nor releases it.

    Atomic write: staged outside cidx-meta and moved in whole
    (catalog_staged_write), so readers never see a partial or temp file.

    Does NOT call cidx_meta_refresh_debouncer.signal_dirty — that is the
    caller's responsibility (Messi Rule #12 — Anti-Orphan-Code: the signal
    belongs to the orchestrator, not the leaf writer).

    Args:
        alias: Repository alias. Must match [A-Za-z0-9._-]+.
        description_body: Markdown body text (description paragraph).
        lifecycle_frontmatter: Dict serialised as YAML frontmatter. Must
            contain at minimum the 'lifecycle' and 'lifecycle_schema_version'
            keys required by the cidx-meta contract.
        already_locked: When True, skip lock acquisition/release.
        refresh_scheduler: Object with acquire_write_lock / release_write_lock
            methods (protocol: RefreshScheduler).
        golden_repos_dir: Path to the golden_repos root directory. The
            cidx-meta subdirectory is resolved as golden_repos_dir/cidx-meta/.

    Raises:
        ValueError: on invalid alias, golden_repos_dir type, description_body
            type, lifecycle_frontmatter type, or refresh_scheduler missing
            required methods.
        LifecycleLockUnavailableError: when already_locked=False and the
            write lock cannot be acquired.
        yaml.YAMLError: if lifecycle_frontmatter cannot be serialised.
        OSError: on I/O failure.
    """
    # -- Input validation ---------------------------------------------------
    _validate_alias(alias)

    if not isinstance(description_body, str):
        raise ValueError(
            f"description_body must be a str, got {type(description_body).__name__}"
        )
    if not isinstance(lifecycle_frontmatter, dict):
        raise ValueError(
            f"lifecycle_frontmatter must be a dict, got {type(lifecycle_frontmatter).__name__}"
        )
    if not isinstance(golden_repos_dir, (str, os.PathLike)):
        raise ValueError(
            f"golden_repos_dir must be a str or path-like object, got {type(golden_repos_dir).__name__}"
        )
    if not hasattr(refresh_scheduler, "acquire_write_lock") or not hasattr(
        refresh_scheduler, "release_write_lock"
    ):
        raise ValueError(
            "refresh_scheduler must have acquire_write_lock and release_write_lock methods"
        )

    cidx_meta_path = Path(golden_repos_dir) / "cidx-meta"
    # INVARIANT: cidx-meta filenames use SHORT alias ({alias}.md), NOT {alias}-global.md
    meta_md_path = cidx_meta_path / f"{alias}.md"

    # -- Cooperative lock ---------------------------------------------------
    _LOCK_OWNER = LIFECYCLE_WRITER_LOCK_OWNER
    _LOCK_KEY = "cidx-meta"

    if not already_locked:
        acquired = refresh_scheduler.acquire_write_lock(
            _LOCK_KEY, owner_name=_LOCK_OWNER
        )
        if not acquired:
            raise LifecycleLockUnavailableError(
                f"Could not acquire write lock for {_LOCK_KEY!r} (owner={_LOCK_OWNER!r}); "
                "another writer holds it — retry later"
            )

    try:
        _do_write(meta_md_path, cidx_meta_path, description_body, lifecycle_frontmatter)
    finally:
        if not already_locked:
            refresh_scheduler.release_write_lock(_LOCK_KEY, owner_name=_LOCK_OWNER)


# ---------------------------------------------------------------------------
# Self-alias guard
# ---------------------------------------------------------------------------

# The cidx-meta directory alias must never be scanned for lifecycle health —
# it is the metadata store itself, not a golden repo clone.
_CIDX_META_SELF_ALIAS: str = "cidx-meta"


# ---------------------------------------------------------------------------
# LifecycleFleetScanner
# ---------------------------------------------------------------------------


class LifecycleFleetScanner:
    """
    Scans the cidx-meta store and returns aliases whose lifecycle metadata is
    missing, incomplete, outdated, or poisoned.

    Flags an alias when any of the following is true:
      - cidx-meta/<alias>.md does not exist
      - frontmatter is absent or malformed (split_frontmatter_and_body returns {})
      - 'lifecycle' key is absent from frontmatter
      - lifecycle_schema_version is missing, non-integer, or < CURRENT_LIFECYCLE_SCHEMA_VERSION
      - lifecycle.confidence == 'unknown' (poison row from old fallback path)

    Never flags the 'cidx-meta' self-alias (the metadata store directory).

    Args:
        golden_repos_dir: Path to the golden_repos root (contains cidx-meta/).
        repo_aliases: List of repository alias strings to inspect.

    Raises:
        ValueError: if golden_repos_dir is not a path-like, or if repo_aliases
                    is None or contains non-string elements.
    """

    def __init__(
        self,
        golden_repos_dir: Union[str, os.PathLike],
        repo_aliases: List[str],
    ) -> None:
        if not isinstance(golden_repos_dir, (str, os.PathLike)):
            raise ValueError(
                f"golden_repos_dir must be str or path-like, got {type(golden_repos_dir).__name__}"
            )
        if repo_aliases is None:
            raise ValueError("repo_aliases must not be None")
        if not all(isinstance(a, str) for a in repo_aliases):
            raise ValueError("all elements of repo_aliases must be strings")

        self._cidx_meta_dir: Path = Path(golden_repos_dir) / "cidx-meta"
        self._repo_aliases: List[str] = list(repo_aliases)

    def find_broken_or_missing(self) -> List[str]:
        """
        Return aliases whose lifecycle metadata is missing or broken.

        Each alias is validated with _validate_alias() before path construction
        to prevent directory traversal. lifecycle_schema_version is coerced to
        int safely — a non-integer value is treated as broken rather than crashing.

        Returns:
            List of alias strings that need lifecycle (re-)detection.
            Order matches the order of repo_aliases provided at construction.
        """
        from code_indexer.global_repos.repo_analyzer import split_frontmatter_and_body

        broken: List[str] = []
        for alias in self._repo_aliases:
            if alias == _CIDX_META_SELF_ALIAS:
                continue  # Never scan the metadata store directory itself

            # Validate alias characters before constructing any path.
            try:
                _validate_alias(alias)
            except ValueError:
                broken.append(alias)
                continue

            # INVARIANT: cidx-meta filenames use SHORT alias ({alias}.md), NOT {alias}-global.md
            meta_path = self._cidx_meta_dir / f"{alias}.md"

            content = _read_meta_md(meta_path)
            if content is None:
                broken.append(alias)
                continue

            frontmatter, _ = split_frontmatter_and_body(content)

            if not frontmatter:
                # Malformed or absent frontmatter
                broken.append(alias)
                continue

            lifecycle = frontmatter.get("lifecycle")
            if lifecycle is None:
                broken.append(alias)
                continue

            # Coerce schema_version to int — external file data may be a string.
            raw_version = frontmatter.get("lifecycle_schema_version")
            try:
                schema_version = int(raw_version) if raw_version is not None else 0
            except (TypeError, ValueError):
                broken.append(alias)
                continue

            if schema_version < CURRENT_LIFECYCLE_SCHEMA_VERSION:
                broken.append(alias)
                continue

            confidence = (
                lifecycle.get("confidence") if isinstance(lifecycle, dict) else None
            )
            if confidence == "unknown":
                broken.append(alias)

        return broken


# ---------------------------------------------------------------------------
# LifecycleBatchRunner
# ---------------------------------------------------------------------------

_logger = _logging.getLogger(__name__)

# Default write-lock TTL matching WriteLockManager.acquire's default (seconds).
_DEFAULT_TTL_SECONDS: int = 3600

# Amortized wall-clock estimate per Claude CLI call (seconds).
_DEFAULT_ESTIMATED_SECONDS_PER_REPO: int = 30

# Lock owner name used by the batch runner when acquiring cidx-meta write lock.
BATCH_RUNNER_LOCK_OWNER: str = "lifecycle_batch_runner"


class LifecycleFailure(TypedDict):
    error_class: str
    message: str


class LifecycleBatchRunner:
    """
    Runs one unified Claude CLI call per repo to populate cidx-meta/<alias>.md
    with lifecycle metadata and description.

    Sub-batch pattern:
      - Computes sub_batch_size = max(1, floor(0.5 * ttl * concurrency / est_secs))
        so each sub-batch's worst-case wall time stays within the lock TTL.
      - Acquires the cidx-meta write lock once per sub-batch; releases it in
        a try/finally so other cidx-meta consumers can interleave between batches.
      - Runs repos within a sub-batch in a thread pool (concurrency workers).
      - Per-repo failures are logged at ERROR level and do not abort the sub-batch
        (other repos in the same sub-batch continue). The job completes after all
        sub-batches regardless of per-repo failures.
      - Signals the debouncer exactly once after all sub-batches complete.
      - Calls job_tracker.complete_job exactly once after all sub-batches join.

    Lock acquisition failure is fatal for the entire batch:
      - If acquire_write_lock returns False for any sub-batch, run() raises
        LifecycleLockUnavailableError immediately. complete_job and signal_dirty
        are NOT called.

    All external dependencies are injected so the class is fully testable
    without a running server.

    Args:
        golden_repos_dir: Root directory containing cidx-meta/.
        job_tracker: Object with update_status / complete_job / fail_job methods.
        refresh_scheduler: Object with acquire_write_lock / release_write_lock.
        debouncer: Object with signal_dirty().
        claude_cli_invoker: Callable(alias, repo_path) -> UnifiedResult.
        concurrency: Thread pool size (reuse max_concurrent_claude_cli).
        ttl_seconds: Write-lock TTL (default 3600 = WriteLockManager default).
        estimated_seconds_per_repo: Amortized Claude CLI time per repo (default 30).
        sub_batch_size_override: If set, bypasses the formula — used in tests.

    Raises:
        ValueError: on invalid constructor arguments.
    """

    def __init__(
        self,
        golden_repos_dir: Union[str, os.PathLike],
        job_tracker: Any,
        refresh_scheduler: Any,
        debouncer: Any,
        claude_cli_invoker: Callable,
        concurrency: int = 2,
        ttl_seconds: int = _DEFAULT_TTL_SECONDS,
        estimated_seconds_per_repo: int = _DEFAULT_ESTIMATED_SECONDS_PER_REPO,
        sub_batch_size_override: Optional[int] = None,
        tracking_backend: Optional[Any] = None,
        journal_callback: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        if not isinstance(golden_repos_dir, (str, os.PathLike)):
            raise ValueError(
                f"golden_repos_dir must be str or path-like, got {type(golden_repos_dir).__name__}"
            )
        if concurrency < 1:
            raise ValueError(f"concurrency must be >= 1, got {concurrency}")
        if ttl_seconds < 1:
            raise ValueError(f"ttl_seconds must be >= 1, got {ttl_seconds}")
        if estimated_seconds_per_repo < 1:
            raise ValueError(
                f"estimated_seconds_per_repo must be >= 1, got {estimated_seconds_per_repo}"
            )
        if sub_batch_size_override is not None and sub_batch_size_override < 1:
            raise ValueError(
                f"sub_batch_size_override must be >= 1, got {sub_batch_size_override}"
            )
        if not callable(claude_cli_invoker):
            raise ValueError("claude_cli_invoker must be callable")
        for attr_name, obj in (
            ("job_tracker", job_tracker),
            ("refresh_scheduler", refresh_scheduler),
            ("debouncer", debouncer),
        ):
            if obj is None:
                raise ValueError(f"{attr_name} must not be None")

        self._golden_repos_dir: Path = Path(golden_repos_dir)
        self._job_tracker = job_tracker
        self._refresh_scheduler = refresh_scheduler
        self._debouncer = debouncer
        self._claude_cli_invoker = claude_cli_invoker
        self._concurrency: int = concurrency
        self._ttl_seconds: int = ttl_seconds
        self._estimated_seconds_per_repo: int = estimated_seconds_per_repo
        self._sub_batch_size_override: Optional[int] = sub_batch_size_override
        self._tracking_backend: Optional[Any] = tracking_backend
        self._journal_callback: Optional[Callable[[str, str], None]] = journal_callback

    @staticmethod
    def compute_sub_batch_size(
        ttl_seconds: int,
        concurrency: int,
        estimated_seconds_per_repo: int,
    ) -> int:
        """
        Compute the sub-batch size that keeps each sub-batch's worst-case
        wall time within 0.5 * ttl_seconds.

        Formula: max(1, floor(0.5 * ttl_seconds * concurrency / estimated_seconds_per_repo))

        Returns at least 1 so the runner always makes forward progress.
        """
        return max(
            1,
            math.floor(0.5 * ttl_seconds * concurrency / estimated_seconds_per_repo),
        )

    def run(
        self,
        repo_aliases: List[str],
        parent_job_id: Optional[str],
    ) -> Dict[str, str]:
        """Run lifecycle detection and return human-readable errors by alias."""
        return {
            alias: failure["message"]
            for alias, failure in self.run_with_failure_details(
                repo_aliases, parent_job_id
            ).items()
        }

    def run_with_failure_details(
        self,
        repo_aliases: List[str],
        parent_job_id: Optional[str],
    ) -> Dict[str, LifecycleFailure]:
        """
        Run lifecycle detection for all aliases, sub-batching to stay within
        the write-lock TTL.

        Per-repo failures are logged at ERROR level and do not abort the batch.
        Per-repo lock acquisition failures are reported like other per-repo failures.

        Args:
            repo_aliases: Aliases to process.
            parent_job_id: Job identifier for progress/completion reporting, if any.

        Returns:
            Mapping of failed alias to its exception class and error message. Successful
            aliases are absent from the mapping.
        """
        total = len(repo_aliases)
        failed: Dict[str, LifecycleFailure] = {}

        if parent_job_id is not None:
            self._job_tracker.update_status(
                job_id=parent_job_id,
                status="running",
                progress=0,
            )

        sub_batch_size = (
            self._sub_batch_size_override
            if self._sub_batch_size_override is not None
            else self.compute_sub_batch_size(
                self._ttl_seconds, self._concurrency, self._estimated_seconds_per_repo
            )
        )

        sub_batches: List[List[str]] = (
            [
                repo_aliases[i : i + sub_batch_size]
                for i in range(0, total, sub_batch_size)
            ]
            if total > 0
            else []
        )

        for sub_batch in sub_batches:
            failed.update(self._run_sub_batch(sub_batch, parent_job_id))

        # Signal debouncer ONCE after all sub-batches have been released.
        self._debouncer.signal_dirty()

        if parent_job_id is None:
            return failed
        if total > 0 and failed and len(failed) == total:
            error_summary = "; ".join(
                f"{alias}: {failure['message']}" for alias, failure in failed.items()
            )
            self._job_tracker.fail_job(parent_job_id, error=error_summary)
        else:
            # Terminal transition — complete_job, not update_status("completed").
            self._job_tracker.complete_job(
                job_id=parent_job_id,
                result={
                    "phase": "lifecycle",
                    "done": total,
                    "total": total,
                    "failed_aliases": list(failed.keys()),
                },
            )

        return failed

    def _run_sub_batch(
        self, sub_batch: List[str], parent_job_id: Optional[str]
    ) -> Dict[str, LifecycleFailure]:
        """
        Process all aliases in sub_batch concurrently under an already-held lock.

        Per-repo exceptions are logged at ERROR level and do not abort the
        sub-batch — all repos in the batch are attempted. Only BaseException
        subclasses that are not Exception (e.g. KeyboardInterrupt) propagate.
        """
        failed: Dict[str, LifecycleFailure] = {}
        futures_list = dispatch_parallel_with_jitter(
            sub_batch,
            concurrency=self._concurrency,
            base_jitter_seconds=DEFAULT_LIFECYCLE_DISPATCH_JITTER_SECONDS,
            worker_fn=lambda alias: self._process_one_repo(alias, parent_job_id),
        )
        futures_to_alias = dict(zip(futures_list, sub_batch))
        for future in as_completed(futures_list):
            alias = futures_to_alias[future]
            exc = future.exception()
            if exc is not None:
                if isinstance(exc, Exception):
                    error_class = type(exc).__name__
                    error_message = f"{error_class}: {exc}"
                    failed[alias] = {
                        "error_class": error_class,
                        "message": error_message,
                    }
                    # Log the failure; the sub-batch continues for other repos.
                    _logger.error(
                        "lifecycle-runner: failed to process alias %r: %s: %s",
                        alias,
                        type(exc).__name__,
                        exc,
                    )
                    if self._journal_callback is not None:
                        try:
                            self._journal_callback(
                                alias,
                                f"failed: {error_message}",
                            )
                        except Exception as cb_exc:
                            _logger.debug(
                                "lifecycle-runner: journal_callback raised (non-fatal): %s",
                                cb_exc,
                            )
                else:
                    # BaseException (e.g. KeyboardInterrupt) — re-raise immediately.
                    raise exc
            else:
                if self._journal_callback is not None:
                    try:
                        self._journal_callback(alias, "succeeded")
                    except Exception as cb_exc:
                        _logger.debug(
                            "lifecycle-runner: journal_callback raised (non-fatal): %s",
                            cb_exc,
                        )
        return failed

    def _process_one_repo(self, alias: str, parent_job_id: Optional[str]) -> None:
        """
        Run one unified Claude CLI call for alias and write cidx-meta/<alias>.md.

        Lock contract (Bug #876 fix):
          Acquires a per-alias lock key f"lifecycle:{alias}" before the file
          write, so concurrent jobs for DIFFERENT aliases never contend.
          Raises LifecycleLockUnavailableError if acquire returns False (same
          alias already in-flight on another thread or node).

        On success:
          - Writes metadata atomically under the per-alias lock.
          - Releases the per-alias lock.
          - Updates tracking_backend with lifecycle_schema_version and status
            'completed' if tracking_backend was injected.

        On failure: does NOT write a partial file; exception propagates to
        _run_sub_batch which logs it at ERROR level (fail-closed per file,
        Messi Rule #13).
        """
        from code_indexer.global_repos.repo_analyzer import split_frontmatter_and_body

        repo_path = self._golden_repos_dir / alias
        meta_md_path = Path(self._golden_repos_dir) / "cidx-meta" / f"{alias}.md"

        # #1094 refresh-awareness: read the existing description (if any) BEFORE
        # invoking the CLI so the LLM can REFINE it instead of replacing it from
        # scratch.  A corrupt frontmatter is detected here so we raise WITHOUT
        # burning a Claude invocation (Messi Rule #13 — fail-closed, fail-fast).
        existing_description: Optional[str] = None
        existing_last_analyzed: Optional[str] = None
        pre_raw = _read_meta_md(meta_md_path)
        if pre_raw is not None:
            pre_fm, pre_body = split_frontmatter_and_body(pre_raw)
            if not pre_fm and pre_raw.startswith("---"):
                raise ValueError(
                    f"Corrupt frontmatter in {meta_md_path}: file starts with "
                    "'---' but YAML could not be parsed. Manual inspection required."
                )
            if pre_body and pre_body.strip():
                # The model receives repository URLs with userinfo redacted.
                existing_description = mask_url_credentials(pre_body)
            la = pre_fm.get("last_analyzed") if pre_fm else None
            existing_last_analyzed = str(la) if la is not None else None

        from code_indexer.server.startup.content_backend_wiring import (
            GoldenRepoEmptyError,
        )

        try:
            result = self._claude_cli_invoker(
                alias,
                repo_path,
                existing_description=existing_description,
                last_analyzed=existing_last_analyzed,
            )
        except GoldenRepoEmptyError as empty_exc:
            # an empty repository (no commit) has nothing to
            # describe. A state, not a failure: skip it without counting a
            # per-alias failure; the next run looks again once it has commits.
            _logger.info("lifecycle-runner: skipping %r: %s", alias, empty_exc)
            return
        except OrphanedRepoError as orphan_exc:
            # Bug #1336 (hardened by #1338): an orphaned golden alias
            # (registry row present, on-disk clone directory absent at
            # repo_path) makes LifecycleClaudeCliInvoker._validate_repo_inputs()
            # raise the typed OrphanedRepoError. Before #1336, this exception
            # propagated as a per-alias failure -- when ALL aliases in a
            # sub-batch/run() call are orphaned (the common startup-sweep
            # case), run()'s all-failed threshold fired job_tracker.fail_job(),
            # failing the whole lifecycle_backfill/description_refresh job.
            # Skip gracefully instead: log a WARNING, write nothing, do not
            # re-raise. Orphan CLEANUP (removing the stale registry row) is
            # delegated to the #1317 reconciler -- this runner only skips.
            #
            # #1338: caught by TYPE (OrphanedRepoError, a ValueError
            # subclass), never by message-substring matching -- any OTHER
            # ValueError (e.g. a genuine Claude CLI/parsing failure) is a
            # plain ValueError, not this type, so it is unaffected by this
            # except clause and still propagates as a real per-alias failure.
            _logger.warning(
                "lifecycle-runner: alias %r appears orphaned (registry row "
                "present, clone missing at %s): %s; skipping",
                alias,
                repo_path,
                orphan_exc,
            )
            return

        # Bug #940: acquire the per-alias write lock BEFORE reading the existing
        # frontmatter so the entire read-merge-write sequence is atomic.
        per_alias_lock_key = f"lifecycle:{alias}"
        acquired = self._refresh_scheduler.acquire_write_lock(
            per_alias_lock_key, owner_name=BATCH_RUNNER_LOCK_OWNER
        )
        if not acquired:
            raise LifecycleLockUnavailableError(
                f"per-alias write lock for {alias!r} held by another worker; "
                "lifecycle write aborted"
            )
        try:
            # #1094: stamp a FRESH last_analyzed on every successful write so the
            # next refresh has an accurate `git log --since` change-scoping anchor.
            # Placed in new_lifecycle_fm so it WINS over any stale existing value
            # during _merge_frontmatter (new_lifecycle_fm overrides on collision).
            new_lifecycle_fm: Dict[str, Any] = {
                "lifecycle": result.lifecycle,
                "lifecycle_schema_version": CURRENT_LIFECYCLE_SCHEMA_VERSION,
                "last_analyzed": datetime.now(timezone.utc).isoformat(),
            }
            raw_content = _read_meta_md(meta_md_path)
            if raw_content is not None:
                existing_fm, _ = split_frontmatter_and_body(raw_content)
                # Detect corrupt frontmatter: file starts with '---' but parsing
                # returned empty dict (split_frontmatter_and_body swallows YAMLError
                # silently). Per Messi Rule #13 (Anti-Silent-Failure), raise here
                # rather than silently overwriting — the caller logs and skips.
                if not existing_fm and raw_content.startswith("---"):
                    raise ValueError(
                        f"Corrupt frontmatter in {meta_md_path}: file starts with "
                        "'---' but YAML could not be parsed. Manual inspection required."
                    )
                merged_fm = _merge_frontmatter(existing_fm, new_lifecycle_fm)
            else:
                # First write: no prior frontmatter to merge.
                merged_fm = new_lifecycle_fm

            from code_indexer.global_repos.catalog_lock_holder import (
                CatalogLockedExclusively,
                admitted_catalog_write,
            )

            try:
                with admitted_catalog_write(
                    self._refresh_scheduler, LIFECYCLE_WRITER_LOCK_OWNER
                ):
                    write_meta_md(
                        alias=alias,
                        description_body=result.description,
                        lifecycle_frontmatter=merged_fm,
                        already_locked=True,
                        refresh_scheduler=self._refresh_scheduler,
                        golden_repos_dir=self._golden_repos_dir,
                    )
            except CatalogLockedExclusively as exc:
                # ^ why the alias fails and nothing is written; the caller's next run retries it
                raise LifecycleLockUnavailableError(str(exc)) from exc
            # MESSI Rule 15 defensive invariant: post-write frontmatter must be a
            # superset of merged_fm (no key loss). Both re-read and assert are
            # skipped under python -O via the __debug__ guard.
            if __debug__:
                post_fm, _ = split_frontmatter_and_body(
                    _read_meta_md(meta_md_path, required=True) or ""
                )
                assert post_fm.keys() >= merged_fm.keys(), (
                    f"Frontmatter key loss after write_meta_md: "
                    f"pre={list(merged_fm.keys())}, post={list(post_fm.keys())}"
                )
        finally:
            self._refresh_scheduler.release_write_lock(
                per_alias_lock_key, owner_name=BATCH_RUNNER_LOCK_OWNER
            )

        # Update tracking DB with lifecycle schema version after successful write.
        # Only when tracking_backend was injected (optional collaborator).
        if self._tracking_backend is not None:
            now_iso = datetime.now(timezone.utc).isoformat()
            self._tracking_backend.upsert_tracking(
                repo_alias=alias,
                lifecycle_schema_version=CURRENT_LIFECYCLE_SCHEMA_VERSION,
                status="completed",
                updated_at=now_iso,
            )
