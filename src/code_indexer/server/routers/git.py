"""
Git Operations REST API Router.

Provides REST endpoints for git operations with OAuth authentication
and service layer integration.
"""

import logging
import subprocess
from pathlib import Path
from typing import Any, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status

from code_indexer.server.auth.dependencies import require_permission
from code_indexer.server.auth.user_manager import User
from code_indexer.server.services.git_operations_service import git_operations_service
from code_indexer.server.services.activated_write_reindex import (
    attach_reindex_outcome,
)
from code_indexer.server.services.git_argv_safety import (
    GitArgumentValidationError,
    validate_revision,
    validate_revision_range,
)
from code_indexer.server.repositories.activated_repo_manager import ActivatedRepoManager
from code_indexer.server.routers.git_models import (
    GitStatusResponse,
    GitDiffResponse,
    GitLogResponse,
    GitStageRequest,
    GitStageResponse,
    GitUnstageRequest,
    GitUnstageResponse,
    GitCommitRequest,
    GitCommitResponse,
    GitPushRequest,
    GitPushResponse,
    GitPullRequest,
    GitPullResponse,
    GitFetchRequest,
    GitFetchResponse,
    GitResetRequest,
    GitResetResponse,
    GitCleanRequest,
    GitCleanResponse,
    GitMergeAbortResponse,
    GitCheckoutFileRequest,
    GitCheckoutFileResponse,
    GitBranchListResponse,
    GitBranchCreateRequest,
    GitBranchCreateResponse,
    GitBranchSwitchResponse,
    GitBranchDeleteResponse,
)
from code_indexer.server.logging_utils import format_error_log
from code_indexer.server.routers import repo_access_http
from code_indexer.global_repos.git_operations import (
    delegated_golden_git_backend,
    is_revision_miss,
)
from code_indexer.server.services.git_tools_seam import (
    GitToolsUnavailableError,
    golden_git_reader,
)
from code_indexer.utils.source_text_decoding import decode_source_bytes
from code_indexer.utils.subprocess_diagnostics import (
    format_called_process_error_diagnostic,
    redact_url_credentials,
)

logger = logging.getLogger(__name__)

# Create router with prefix and tags
router = APIRouter(prefix="/api/v1/repos/{alias}/git", tags=["git"])


# Bug #1699 originally fixed an import-time side effect here (a bare
# `activated_repo_manager = ActivatedRepoManager(...)` ran unconditionally
# at module import, constructing a nested GoldenRepoManager that touched
# the live server DB) by deferring construction to first call via a
# module-level double-checked-locking singleton.
#
# That fix deferred WHEN the manager was built but not WHICH instance:
# it still constructed its own node-local, unpooled ActivatedRepoManager,
# entirely separate from the DI-wired `app.state.activated_repo_manager`
# singleton built in startup/service_init.py. Bug #1692 proved this exact
# shape causes a real cluster-mode outage in file_crud_service.py: a
# node-local instance's user_has_activated_repo()/get_activated_repo_path()
# fall back to scanning local {alias}_metadata.json files that
# PostgreSQL/cluster-mode activation never writes, making every genuinely
# activated cluster repo indistinguishable from an orphan.
#
# git.py's three handlers below (git_cat, git_blame, git_file_history)
# only ever needed a WORKING manager for path resolution, not one that
# agrees with the cluster's shared registry state -- so the divergence
# never caused an observable bug here. But the duplicate instance is
# inherently fragile the moment a future change starts relying on
# agreement with the shared registry (Bug #1702).
#
# Fix: converge on the same DI-wired resolution pattern already used by
# routers/repository_health.py's _get_activated_repo_manager() and by
# file_crud_service.py's Bug #1692 fix -- resolve
# app.state.activated_repo_manager at call time, fail loud (RuntimeError)
# if the server hasn't wired it during startup. No node-local
# construction and no module-level singleton/lock remain.
def _get_activated_repo_manager() -> ActivatedRepoManager:
    """Get the DI-wired ActivatedRepoManager from app.state (Bug #1702)."""
    from code_indexer.server import app as app_module

    manager = getattr(app_module.app.state, "activated_repo_manager", None)
    if manager is None:
        raise RuntimeError(
            "activated_repo_manager not initialized. "
            "Server must set app.state.activated_repo_manager during startup."
        )
    return manager


def _require_activation_access(alias: str, user: User) -> None:
    """Every route here serves the caller's own activation *alias*: the
    catalog's history is admin-only (403); otherwise require the caller's
    grants on the activation's sources (the MCP rule), refused like an alias
    never activated. Called first in each (sync) route, outside its except."""
    repo_access_http.enforce_activated_history_access(
        _get_activated_repo_manager(), user.username, alias
    )


# Every route below is gated by Depends(require_permission("...")) on its
# `user` parameter, mirroring this route's MCP twin's `required_permission`
# (mcp/tool_docs/git/*.md). Depends(get_current_user) alone verifies
# identity only, not authorization -- require_permission() itself depends
# on get_current_user, so wiring it directly on `user` provides both
# authentication and authorization in one Depends(...) -- and, since it
# raises HTTPException from a FastAPI dependency (resolved before the
# route body runs), it can never be re-caught by the route's own inner
# `except Exception as e:` fallback and turned into a 500.


# Git Status/Inspection Endpoints


@router.get(
    "/status",
    status_code=status.HTTP_200_OK,
    response_model=GitStatusResponse,
    responses={
        200: {"description": "Git status retrieved successfully"},
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing repository:read permission"},
        404: {"description": "Repository not found"},
    },
    summary="Get git status",
    description="Get the git status of the activated repository",
)
def git_status(
    alias: str, user: User = Depends(require_permission("repository:read"))
) -> GitStatusResponse:
    """Get git status of the repository."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.get_status(repo_alias=alias, username=user.username)
        return GitStatusResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "SVC-GENERAL-006",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "SVC-GENERAL-007",
                f"Git status failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.get(
    "/diff",
    status_code=status.HTTP_200_OK,
    response_model=GitDiffResponse,
    responses={
        200: {"description": "Git diff retrieved successfully"},
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing query_repos permission"},
        404: {"description": "Repository not found"},
    },
    summary="Get git diff",
    description="Get the git diff for the activated repository",
)
def git_diff(
    alias: str,
    context_lines: Optional[int] = Query(
        None, description="Number of context lines to show"
    ),
    from_revision: Optional[str] = Query(
        None, description="Starting revision for diff"
    ),
    to_revision: Optional[str] = Query(None, description="Ending revision for diff"),
    path: Optional[str] = Query(None, description="Specific path to diff"),
    stat_only: Optional[bool] = Query(None, description="Show only file statistics"),
    limit: Optional[int] = Query(
        None, description="Maximum number of diff lines to return (default 500)"
    ),
    offset: Optional[int] = Query(
        None, description="Number of lines to skip for pagination"
    ),
    user: User = Depends(require_permission("query_repos")),
) -> GitDiffResponse:
    """Get git diff of the repository."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        # Build kwargs for optional parameters
        kwargs: dict[str, Any] = {}
        if context_lines is not None:
            kwargs["context_lines"] = context_lines
        if from_revision is not None:
            kwargs["from_revision"] = from_revision
        if to_revision is not None:
            kwargs["to_revision"] = to_revision
        if path is not None:
            kwargs["path"] = path
        if stat_only is not None:
            kwargs["stat_only"] = stat_only
        if limit is not None:
            kwargs["limit"] = limit
        if offset is not None:
            kwargs["offset"] = offset

        result = service.get_diff(repo_alias=alias, username=user.username, **kwargs)
        return GitDiffResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "SVC-GENERAL-008",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except GitArgumentValidationError as e:
        logger.warning(
            format_error_log(
                "SVC-GENERAL-040",
                f"Invalid git diff request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "SVC-GENERAL-009",
                f"Git diff failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.get(
    "/log",
    status_code=status.HTTP_200_OK,
    response_model=GitLogResponse,
    responses={
        200: {"description": "Git log retrieved successfully"},
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing query_repos permission"},
        404: {"description": "Repository not found"},
    },
    summary="Get git log",
    description="Get the git commit log for the activated repository",
)
def git_log(
    alias: str,
    limit: Optional[int] = Query(
        None, description="Maximum number of commits to return"
    ),
    offset: Optional[int] = Query(
        None, description="Number of commits to skip for pagination"
    ),
    path: Optional[str] = Query(None, description="Filter commits affecting this path"),
    author: Optional[str] = Query(None, description="Filter commits by author"),
    since: Optional[str] = Query(
        None, description="Include only commits after this date"
    ),
    until: Optional[str] = Query(
        None, description="Include only commits before this date"
    ),
    branch: Optional[str] = Query(None, description="Branch to get log from"),
    aggregation_mode: Optional[str] = Query(
        None, description="How to aggregate results across repos"
    ),
    response_format: Optional[str] = Query(
        None, description="Response format (flat or grouped)"
    ),
    user: User = Depends(require_permission("query_repos")),
) -> GitLogResponse:
    """Get git log of the repository."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        # Build kwargs for optional parameters
        kwargs: dict[str, Any] = {}
        if limit is not None:
            kwargs["limit"] = limit
        if offset is not None:
            kwargs["offset"] = offset
        if path is not None:
            kwargs["path"] = path
        if author is not None:
            kwargs["author"] = author
        if since is not None:
            kwargs["since"] = since
        if until is not None:
            kwargs["until"] = until
        if branch is not None:
            kwargs["branch"] = branch
        if aggregation_mode is not None:
            kwargs["aggregation_mode"] = aggregation_mode
        if response_format is not None:
            kwargs["response_format"] = response_format

        result = service.get_log(repo_alias=alias, username=user.username, **kwargs)
        return GitLogResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "SVC-GENERAL-010",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except GitArgumentValidationError as e:
        logger.warning(
            format_error_log(
                "SVC-GENERAL-041",
                f"Invalid git log request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "SVC-GENERAL-011",
                f"Git log failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


# Git Staging/Commit Endpoints


@router.post(
    "/stage",
    status_code=status.HTTP_200_OK,
    response_model=GitStageResponse,
    responses={
        200: {"description": "Files staged successfully"},
        400: {"description": "Invalid parameters"},
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing repository:write permission"},
        404: {"description": "Repository not found"},
    },
    summary="Stage files",
    description="Stage files for commit in the activated repository",
)
def git_stage(
    alias: str,
    request: GitStageRequest,
    user: User = Depends(require_permission("repository:write")),
) -> GitStageResponse:
    """Stage files for commit."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.stage_files(
            repo_alias=alias, file_paths=request.file_paths, username=user.username
        )
        return GitStageResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "SVC-GENERAL-012",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        logger.warning(
            format_error_log(
                "SVC-GENERAL-013",
                f"Invalid request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "SVC-GENERAL-014",
                f"Git stage failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.post(
    "/unstage",
    status_code=status.HTTP_200_OK,
    response_model=GitUnstageResponse,
    responses={
        200: {"description": "Files unstaged successfully"},
        400: {"description": "Invalid parameters"},
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing repository:write permission"},
        404: {"description": "Repository not found"},
    },
    summary="Unstage files",
    description="Unstage files in the activated repository",
)
def git_unstage(
    alias: str,
    request: GitUnstageRequest,
    user: User = Depends(require_permission("repository:write")),
) -> GitUnstageResponse:
    """Unstage files."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.unstage_files(
            repo_alias=alias, file_paths=request.file_paths, username=user.username
        )
        return GitUnstageResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "TELEM-GENERAL-001",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except GitArgumentValidationError as e:
        logger.warning(
            format_error_log(
                "TELEM-GENERAL-030",
                f"Invalid file_paths for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "TELEM-GENERAL-002",
                f"Git unstage failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.post(
    "/commit",
    status_code=status.HTTP_201_CREATED,
    response_model=GitCommitResponse,
    responses={
        201: {"description": "Commit created successfully"},
        400: {"description": "Invalid parameters"},
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing repository:write permission"},
        404: {"description": "Repository not found"},
    },
    summary="Create commit",
    description="Create a git commit in the activated repository",
)
def git_commit(
    alias: str,
    request: GitCommitRequest,
    user: User = Depends(require_permission("repository:write")),
) -> GitCommitResponse:
    """Create a git commit."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.create_commit(
            repo_alias=alias,
            message=request.message,
            author_name=request.author_name,
            author_email=request.author_email,
            username=user.username,
        )
        return GitCommitResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "TELEM-GENERAL-003",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        logger.warning(
            format_error_log(
                "TELEM-GENERAL-004",
                f"Invalid request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "TELEM-GENERAL-005",
                f"Git commit failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


# Git Remote Endpoints


@router.post(
    "/push",
    status_code=status.HTTP_200_OK,
    response_model=GitPushResponse,
    responses={
        200: {"description": "Push completed successfully"},
        400: {
            "description": (
                "Invalid remote/branch, or set_upstream with no branch on a "
                "branch without an upstream"
            )
        },
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing repository:write permission"},
        404: {"description": "Repository not found"},
        500: {"description": "Network error or push failed"},
    },
    summary="Push commits",
    description="Push commits to remote repository",
)
def git_push(
    alias: str,
    request: GitPushRequest,
    user: User = Depends(require_permission("repository:write")),
) -> GitPushResponse:
    """Push commits to remote."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.push_to_remote(
            repo_alias=alias,
            username=user.username,
            remote=request.remote,
            branch=request.branch,
            set_upstream=request.set_upstream,
        )
        # The service reports {"success", "pushed_commits"}; the REST
        # response names the remote and branch as requested.
        return GitPushResponse(
            success=result["success"],
            remote=request.remote,
            branch=request.branch,
            commits_pushed=result["pushed_commits"],
        )
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "TELEM-GENERAL-006",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except GitArgumentValidationError as e:
        logger.warning(
            format_error_log(
                "TELEM-GENERAL-029",
                f"Invalid git push request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "TELEM-GENERAL-007",
                f"Git push failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.post(
    "/pull",
    status_code=status.HTTP_200_OK,
    response_model=GitPullResponse,
    responses={
        200: {"description": "Pull completed successfully"},
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing repository:write permission"},
        404: {"description": "Repository not found"},
        409: {"description": "Merge conflicts"},
        500: {"description": "Network error or pull failed"},
    },
    summary="Pull commits",
    description="Pull commits from remote repository",
)
def git_pull(
    alias: str,
    request: GitPullRequest,
    user: User = Depends(require_permission("repository:write")),
) -> GitPullResponse:
    """Pull commits from remote."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.pull_from_remote(
            repo_alias=alias,
            username=user.username,
            remote=request.remote,
            branch=request.branch,
        )
        attach_reindex_outcome(result, user.username, alias, None)
        return GitPullResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "TELEM-GENERAL-008",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except GitArgumentValidationError as e:
        logger.warning(
            format_error_log(
                "VALID-GENERAL-034",
                f"Invalid git pull request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "VALID-GENERAL-001",
                f"Git pull failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.post(
    "/fetch",
    status_code=status.HTTP_200_OK,
    response_model=GitFetchResponse,
    responses={
        200: {"description": "Fetch completed successfully"},
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing repository:write permission"},
        404: {"description": "Repository not found"},
        500: {"description": "Network error or fetch failed"},
    },
    summary="Fetch from remote",
    description="Fetch refs and objects from remote repository",
)
def git_fetch(
    alias: str,
    request: GitFetchRequest,
    user: User = Depends(require_permission("repository:write")),
) -> GitFetchResponse:
    """Fetch from remote."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.fetch_from_remote(
            repo_alias=alias, username=user.username, remote=request.remote
        )
        return GitFetchResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "VALID-GENERAL-002",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except GitArgumentValidationError as e:
        logger.warning(
            format_error_log(
                "VALID-GENERAL-035",
                f"Invalid git fetch request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "VALID-GENERAL-003",
                f"Git fetch failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


# Git Recovery Endpoints


@router.post(
    "/reset",
    status_code=status.HTTP_200_OK,
    response_model=GitResetResponse,
    responses={
        200: {"description": "Reset completed successfully"},
        400: {"description": "Invalid parameters"},
        401: {"description": "Missing or invalid authentication"},
        403: {
            "description": "Missing confirmation token or missing repository:admin permission"
        },
        404: {"description": "Repository not found"},
    },
    summary="Reset repository",
    description="Reset repository to a specific commit (requires confirmation for hard reset)",
)
def git_reset(
    alias: str,
    request: GitResetRequest,
    user: User = Depends(require_permission("repository:admin")),
) -> GitResetResponse:
    """Reset repository to a specific state."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.reset_repository(
            repo_alias=alias,
            username=user.username,
            mode=request.mode,
            commit_hash=request.commit_hash,
            confirmation_token=request.confirmation_token,
        )
        attach_reindex_outcome(result, user.username, alias, None)
        return GitResetResponse(**result)
    except PermissionError as e:
        logger.warning(
            format_error_log(
                "VALID-GENERAL-004",
                f"Confirmation required for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "VALID-GENERAL-005",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        logger.warning(
            format_error_log(
                "VALID-GENERAL-006",
                f"Invalid request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "VALID-GENERAL-007",
                f"Git reset failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.post(
    "/clean",
    status_code=status.HTTP_200_OK,
    response_model=GitCleanResponse,
    responses={
        200: {"description": "Clean completed successfully"},
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing confirmation token"},
        404: {"description": "Repository not found"},
    },
    summary="Clean untracked files",
    description="Remove untracked files from repository (requires confirmation)",
)
def git_clean(
    alias: str,
    request: GitCleanRequest = GitCleanRequest(),
    user: User = Depends(require_permission("repository:admin")),
) -> GitCleanResponse:
    """Clean untracked files from repository."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.clean_repository(
            repo_alias=alias,
            username=user.username,
            confirmation_token=request.confirmation_token,
        )
        attach_reindex_outcome(result, user.username, alias, None)
        return GitCleanResponse(**result)
    except PermissionError as e:
        logger.warning(
            format_error_log(
                "VALID-GENERAL-008",
                f"Confirmation required for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "VALID-GENERAL-009",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "VALID-GENERAL-010",
                f"Git clean failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.post(
    "/merge-abort",
    status_code=status.HTTP_200_OK,
    response_model=GitMergeAbortResponse,
    responses={
        200: {"description": "Merge aborted successfully"},
        401: {"description": "Missing or invalid authentication"},
        404: {"description": "Repository not found or no merge in progress"},
    },
    summary="Abort merge",
    description="Abort an in-progress merge operation",
)
def git_merge_abort(
    alias: str, user: User = Depends(require_permission("repository:write"))
) -> GitMergeAbortResponse:
    """Abort an in-progress merge."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.abort_merge(repo_alias=alias, username=user.username)
        attach_reindex_outcome(result, user.username, alias, None)
        return GitMergeAbortResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "VALID-GENERAL-011",
                f"Repository not found or no merge in progress: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "WEB-GENERAL-001",
                f"Git merge abort failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.post(
    "/checkout-file",
    status_code=status.HTTP_200_OK,
    response_model=GitCheckoutFileResponse,
    responses={
        200: {"description": "File restored successfully"},
        401: {"description": "Missing or invalid authentication"},
        404: {"description": "Repository or file not found"},
    },
    summary="Restore file",
    description="Restore a file to its last committed state",
)
def git_checkout_file(
    alias: str,
    request: GitCheckoutFileRequest,
    user: User = Depends(require_permission("repository:write")),
) -> GitCheckoutFileResponse:
    """Restore a file to its last committed state."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.checkout_file(
            repo_alias=alias, file_path=request.file_path, username=user.username
        )
        attach_reindex_outcome(result, user.username, alias, [request.file_path])
        return GitCheckoutFileResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "WEB-GENERAL-002",
                f"Repository or file not found: {alias}/{request.file_path}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "WEB-GENERAL-003",
                f"Git checkout file failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


# Git Branch Endpoints


@router.get(
    "/branches",
    status_code=status.HTTP_200_OK,
    response_model=GitBranchListResponse,
    responses={
        200: {"description": "Branch list retrieved successfully"},
        401: {"description": "Missing or invalid authentication"},
        404: {"description": "Repository not found"},
    },
    summary="List branches",
    description="List all local and remote branches in the repository",
)
def git_branch_list(
    alias: str, user: User = Depends(require_permission("repository:read"))
) -> GitBranchListResponse:
    """List all branches."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.list_branches(repo_alias=alias, username=user.username)
        return GitBranchListResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "WEB-GENERAL-004",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "WEB-GENERAL-005",
                f"Git branch list failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.post(
    "/branches",
    status_code=status.HTTP_201_CREATED,
    response_model=GitBranchCreateResponse,
    responses={
        201: {"description": "Branch created successfully"},
        400: {"description": "Invalid parameters"},
        401: {"description": "Missing or invalid authentication"},
        404: {"description": "Repository not found"},
        409: {"description": "Branch already exists"},
    },
    summary="Create branch",
    description="Create a new branch in the repository",
)
def git_branch_create(
    alias: str,
    request: GitBranchCreateRequest,
    user: User = Depends(require_permission("repository:write")),
) -> GitBranchCreateResponse:
    """Create a new branch."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.create_branch(
            repo_alias=alias, branch_name=request.branch_name, username=user.username
        )
        return GitBranchCreateResponse(**result)
    except FileExistsError as e:
        logger.warning(
            format_error_log(
                "WEB-GENERAL-006",
                f"Branch already exists: {alias}/{request.branch_name}",
            )
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "WEB-GENERAL-007",
                f"Repository not found: {alias}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ValueError as e:
        logger.warning(
            format_error_log(
                "WEB-GENERAL-008",
                f"Invalid request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "WEB-GENERAL-009",
                f"Git branch create failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.post(
    "/branches/{name}/switch",
    status_code=status.HTTP_200_OK,
    response_model=GitBranchSwitchResponse,
    responses={
        200: {"description": "Branch switched successfully"},
        401: {"description": "Missing or invalid authentication"},
        404: {"description": "Repository or branch not found"},
    },
    summary="Switch branch",
    description="Switch to a different branch",
)
def git_branch_switch(
    alias: str, name: str, user: User = Depends(require_permission("repository:write"))
) -> GitBranchSwitchResponse:
    """Switch to a different branch."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.switch_branch(
            repo_alias=alias, branch_name=name, username=user.username
        )
        attach_reindex_outcome(result, user.username, alias, None)
        return GitBranchSwitchResponse(**result)
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "WEB-GENERAL-010",
                f"Repository or branch not found: {alias}/{name}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except GitArgumentValidationError as e:
        logger.warning(
            format_error_log(
                "WEB-GENERAL-068",
                f"Invalid request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "WEB-GENERAL-011",
                f"Git branch switch failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.delete(
    "/branches/{name:path}",
    status_code=status.HTTP_200_OK,
    response_model=GitBranchDeleteResponse,
    responses={
        200: {"description": "Branch deleted successfully"},
        401: {"description": "Missing or invalid authentication"},
        403: {"description": "Missing confirmation token"},
        404: {"description": "Repository or branch not found"},
    },
    summary="Delete branch",
    description="Delete a branch (requires confirmation)",
)
def git_branch_delete(
    alias: str,
    name: str,
    confirmation_token: Optional[str] = Query(
        None,
        description=(
            "Deprecated, kept for compatibility: send the token in the "
            "X-Confirmation-Token header instead"
        ),
    ),
    x_confirmation_token: Optional[str] = Header(
        None, alias="X-Confirmation-Token", description="Confirmation token"
    ),
    user: User = Depends(require_permission("repository:admin")),
) -> GitBranchDeleteResponse:
    """Delete a branch."""
    _require_activation_access(alias, user)
    try:
        service = git_operations_service
        result = service.delete_branch(
            repo_alias=alias,
            branch_name=name,
            confirmation_token=x_confirmation_token or confirmation_token,
            username=user.username,
        )
        return GitBranchDeleteResponse(**result)
    except PermissionError as e:
        logger.warning(
            format_error_log(
                "WEB-GENERAL-012",
                f"Confirmation required for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    except FileNotFoundError as e:
        logger.warning(
            format_error_log(
                "WEB-GENERAL-013",
                f"Repository or branch not found: {alias}/{name}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except GitArgumentValidationError as e:
        logger.warning(
            format_error_log(
                "WEB-GENERAL-069",
                f"Invalid request for {alias}: {e}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        logger.error(
            format_error_log(
                "WEB-GENERAL-014",
                f"Git branch delete failed for {alias}: {e}",
            ),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error: {str(e)}",
        )


@router.get(
    "/cat",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "File content retrieved successfully"},
        400: {"description": "Invalid path (traversal or absolute)"},
        401: {"description": "Missing or invalid authentication"},
        404: {"description": "Repository or file/revision not found"},
    },
    summary="Get file content at a revision",
    description="Return utf-8 decoded content of a file at a given git revision",
)
def git_cat(
    alias: str,
    path: str = Query(..., description="Relative file path within the repository"),
    rev: str = Query("HEAD", description="Git revision (branch, tag, or commit SHA)"),
    user: User = Depends(require_permission("query_repos")),
) -> dict:
    """Return the content of a file at the given revision."""
    # MCP twin: git_file_at_revision (mcp/tool_docs/git/git_file_at_revision.md)
    if ".." in path or path.startswith("/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid path: must be a relative path with no traversal components",
        )

    _require_activation_access(alias, user)
    try:
        repo_path = _get_activated_repo_manager().get_activated_repo_path(
            user.username, alias
        )
    except FileNotFoundError as exc:
        logger.warning(
            format_error_log(
                "GIT-CAT-001",
                f"Repository not found for alias '{alias}': {exc}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))

    # rev is a free-form revision expression (branch, tag, or commit SHA);
    # it must not start with '-' or contain a control character, validated
    # before any git subprocess runs. `rev` is a plain `str` here (the
    # Query default is the literal "HEAD", never None), so an empty
    # string reaches the validator unchanged and must be KEPT unchanged
    # (not coerced to "HEAD"): this route's own subsequent `git
    # rev-parse`/`git show` calls resolve or reject the value exactly as
    # they would with no validation at all, and `git rev-parse ""` itself
    # fails. See git_argv_safety module docstring for the invariant.
    try:
        rev = validate_revision(rev, Path(repo_path), param_name="rev")
    except GitArgumentValidationError as exc:
        logger.warning(
            format_error_log(
                "GIT-CAT-003",
                f"Invalid rev for '{alias}': {exc}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    try:
        git_backend = delegated_golden_git_backend()
        if git_backend is not None:
            # The copy is not on this pod: the same two commands through the
            # git seam (git-service), git's own bytes for the blob.
            resolved_sha, blob = _cat_through_git_backend(
                git_backend, str(repo_path), rev, path
            )
        else:
            rev_result = subprocess.run(
                ["git", "rev-parse", rev],
                cwd=repo_path,
                capture_output=True,
                check=True,
            )
            resolved_sha = rev_result.stdout.decode("utf-8", errors="replace").strip()

            show_result = subprocess.run(
                ["git", "show", f"{rev}:{path}"],
                cwd=repo_path,
                capture_output=True,
                check=True,
            )
            blob = show_result.stdout
        # Bug #1991: decode like indexing does (Latin-1/CP1252 files return
        # their text, not U+FFFD); valid UTF-8 output is unchanged.
        content = decode_source_bytes(blob)
        return {
            "content": content,
            "path": path,
            "size": len(blob),
            "rev": resolved_sha,
        }
    except subprocess.CalledProcessError as exc:
        logger.warning(
            format_error_log(
                "GIT-CAT-002",
                f"git show/rev-parse failed for '{alias}' path='{path}' rev='{rev}': {exc}",
            )
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File or revision not found: {path}@{rev}",
        )


def _cat_through_git_backend(
    git_backend: Any, repo_path: str, rev: str, path: str
) -> "tuple[str, bytes]":
    """``git rev-parse <rev>`` and ``git show <rev>:<path>`` of a copy this pod
    does not hold, through the git seam: (resolved sha, blob bytes).

    Only git saying the revision or file does not exist is a
    ``CalledProcessError`` (the route's 404, as the local ``check=True`` runs
    give); any other failure to reach git is ``GitToolsUnavailableError`` --
    an error, never "not found"."""
    try:
        resolved_sha = str(git_backend.rev_parse(repo_path, rev)).strip()
    except subprocess.CalledProcessError as exc:
        if is_revision_miss(exc):
            raise
        raise GitToolsUnavailableError(
            f"git-service could not run git rev-parse on {repo_path}: "
            f"{format_called_process_error_diagnostic(exc)}"
        ) from exc
    try:
        # git-service's git_show_objects takes object ids only (hex): show the
        # commit rev-parse just resolved, never the caller's symbolic rev.
        shown = git_backend.show_objects(repo_path, [(resolved_sha, path)])
    except subprocess.CalledProcessError as exc:
        raise GitToolsUnavailableError(
            f"git-service could not run git show on {repo_path}: "
            f"{format_called_process_error_diagnostic(exc)}"
        ) from exc
    if len(shown) != 1:
        raise RuntimeError(
            f"git backend returned {len(shown)} results for one show_objects spec"
        )
    if shown[0].returncode != 0:
        raise subprocess.CalledProcessError(
            shown[0].returncode,
            ["git", "show", f"{rev}:{path}"],
            stderr=redact_url_credentials(shown[0].stderr),
        )
    return resolved_sha, bytes(shown[0].stdout)


# Length of a full Git SHA-1 hex string (40 lowercase hex characters)
_GIT_SHA_HEX_LENGTH = 40


def _parse_git_blame_porcelain(stdout: str) -> list:
    """Parse output of `git blame --porcelain` into a list of line dicts.

    Porcelain block structure per line of the blamed file:
      <sha40> <orig_lineno> <final_lineno> [<group_count>]
      author <name>
      author-time <unix_epoch>
      ... (other headers) ...
      \t<content>   (TAB prefix marks the content line, ends the block)

    Returns list of dicts: line_number, commit_hash, author, date, content.
    """
    from datetime import datetime, timezone

    lines = []
    line_number = 0
    current: dict = {}

    for raw in stdout.splitlines():
        if not raw:
            continue
        if raw[0] == "\t":
            # TAB-prefixed content line ends the current block
            line_number += 1
            lines.append(
                {
                    "line_number": line_number,
                    "commit_hash": current.get("commit_hash", ""),
                    "author": current.get("author", ""),
                    "date": current.get("date", ""),
                    "content": raw[1:],  # strip leading TAB
                }
            )
            current = {}
        elif raw.startswith("author "):
            current["author"] = raw[len("author ") :]
        elif raw.startswith("author-time "):
            epoch = int(raw[len("author-time ") :])
            dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
            current["date"] = dt.isoformat()
        else:
            # Header line: first token is the 40-char commit SHA
            parts = raw.split()
            if parts and len(parts[0]) == _GIT_SHA_HEX_LENGTH:
                current["commit_hash"] = parts[0]

    return lines


@router.get(
    "/blame",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Blame output retrieved successfully"},
        400: {"description": "Invalid path (traversal or absolute)"},
        401: {"description": "Missing or invalid authentication"},
        404: {"description": "Repository or file not found"},
    },
    summary="Get git blame for a file",
    description="Return per-line blame information for a file at a given revision",
)
def git_blame(
    alias: str,
    path: str = Query(..., description="Relative file path within the repository"),
    rev: str = Query("HEAD", description="Git revision (branch, tag, or commit SHA)"),
    user: User = Depends(require_permission("query_repos")),
) -> dict:
    """Return blame information for each line of a file."""
    # MCP twin: git_blame (mcp/tool_docs/git/git_blame.md)
    if ".." in path or path.startswith("/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid path: must be a relative path with no traversal components",
        )

    _require_activation_access(alias, user)
    try:
        repo_path = _get_activated_repo_manager().get_activated_repo_path(
            user.username, alias
        )
    except FileNotFoundError as exc:
        logger.warning(
            format_error_log(
                "GIT-BLAME-001",
                f"Repository not found for alias '{alias}': {exc}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))

    # rev is a free-form revision expression (branch, tag, or commit SHA),
    # and `git blame` itself also accepts a two-dot/three-dot range
    # (restricting the blame to that range, with boundary commits marked
    # `^`); it must not start with '-' or contain a control character,
    # validated before any git subprocess runs. `rev` is a plain `str`
    # here (the Query default is the literal "HEAD", never None), so an
    # empty string reaches the validator unchanged and must be KEPT
    # unchanged (not coerced to "HEAD"): git itself resolves or rejects
    # the value exactly as it would with no validation at all, and `git
    # blame --porcelain ""` itself fails. See git_argv_safety module
    # docstring for the invariant.
    try:
        rev = validate_revision_range(rev, Path(repo_path), param_name="rev")
    except GitArgumentValidationError as exc:
        logger.warning(
            format_error_log(
                "GIT-BLAME-003",
                f"Invalid rev for '{alias}': {exc}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    try:
        blame_cmd = ["git", "blame", "--porcelain", rev, "--", path]
        git_backend = delegated_golden_git_backend()
        if git_backend is not None:
            # The copy is not on this pod: read-only git through git-service.
            stdout = golden_git_reader(git_backend).run(blame_cmd, repo_path).stdout
        else:
            result = subprocess.run(
                blame_cmd,
                cwd=repo_path,
                capture_output=True,
                check=True,
            )
            stdout = result.stdout.decode("utf-8", errors="replace")
        blame_lines = _parse_git_blame_porcelain(stdout)
        return {"lines": blame_lines}
    except subprocess.CalledProcessError as exc:
        logger.warning(
            format_error_log(
                "GIT-BLAME-002",
                f"git blame failed for '{alias}' path='{path}' rev='{rev}': {exc}",
            )
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File or revision not found: {path}@{rev}",
        )


# ---------------------------------------------------------------------------
# git/file-history — commit history for a single file (Bug #824)
# ---------------------------------------------------------------------------


_FILE_HISTORY_DEFAULT_LIMIT = 50
_FILE_HISTORY_MAX_LIMIT = 500


def _parse_unit_separated_commits(stdout: str) -> list[dict]:
    """Parse git log output formatted with "%H\\x1f%an\\x1f%ai\\x1f%s".

    Each non-blank line is split on ASCII Unit Separator (\\x1f) with
    maxsplit=3 into 4 fields: commit_hash, author, date, message.
    Malformed lines (shouldn't occur with this format) are logged at
    WARNING and skipped.  Mirrors Bug #825 fix in git_operations_service.
    """
    commits: list[dict] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\x1f", 3)
        if len(parts) != 4:
            logger.warning(
                "git log produced malformed line (expected 4 unit-separated "
                "fields, got %d): %r",
                len(parts),
                line,
            )
            continue
        commit_hash, commit_author, commit_date, commit_message = parts
        commits.append(
            {
                "commit_hash": commit_hash,
                "author": commit_author,
                "date": commit_date,
                "message": commit_message,
            }
        )
    return commits


@router.get(
    "/file-history",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "File commit history retrieved successfully"},
        400: {"description": "Invalid path (traversal or absolute)"},
        401: {"description": "Missing or invalid authentication"},
        404: {"description": "Repository not found"},
    },
    summary="Get commit history for a file",
    description=(
        "Return the commit history for a single file within the repository, "
        "following renames via --follow."
    ),
)
def git_file_history(
    alias: str,
    path: str = Query(..., description="Relative file path within the repository"),
    rev: Optional[str] = Query(None, description="Optional git revision to start from"),
    limit: int = Query(
        _FILE_HISTORY_DEFAULT_LIMIT,
        ge=1,
        le=_FILE_HISTORY_MAX_LIMIT,
        description="Maximum commits to return (1..500)",
    ),
    user: User = Depends(require_permission("query_repos")),
) -> dict:
    """Return commit history for a single file (follows renames)."""
    # MCP twin: git_file_history (mcp/tool_docs/git/git_file_history.md)
    if ".." in path or path.startswith("/"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid path: must be a relative path with no traversal components",
        )

    _require_activation_access(alias, user)
    try:
        repo_path = _get_activated_repo_manager().get_activated_repo_path(
            user.username, alias
        )
    except FileNotFoundError as exc:
        logger.warning(
            format_error_log(
                "GIT-FILE-HISTORY-001",
                f"Repository not found for alias '{alias}': {exc}",
            )
        )
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))

    # rev is an optional free-form revision expression (branch, tag,
    # commit SHA, or a two-dot/three-dot range such as "main..feature",
    # since it flows straight into `git log <rev> -- path` below); it must
    # not start with '-' or contain a control character, validated before
    # any git subprocess runs. Beyond that, git itself resolves or
    # rejects the value exactly as it would with no validation at all.
    # See git_argv_safety module docstring for the invariant.
    try:
        rev = validate_revision_range(rev, Path(repo_path), param_name="rev")
    except GitArgumentValidationError as exc:
        logger.warning(
            format_error_log(
                "GIT-FILE-HISTORY-003",
                f"Invalid rev for '{alias}': {exc}",
            )
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    cmd: list[str] = [
        "git",
        "log",
        "--follow",
        "--format=%H\x1f%an\x1f%ai\x1f%s",
        f"-n{limit}",
    ]
    if rev:
        cmd.append(rev)
    cmd.extend(["--", path])

    try:
        git_backend = delegated_golden_git_backend()
        if git_backend is not None:
            # The copy is not on this pod: read-only git through git-service.
            stdout = golden_git_reader(git_backend).run(cmd, repo_path).stdout
        else:
            result = subprocess.run(
                cmd,
                cwd=repo_path,
                capture_output=True,
                check=True,
            )
            stdout = result.stdout.decode("utf-8", errors="replace")
    except subprocess.CalledProcessError as exc:
        logger.warning(
            format_error_log(
                "GIT-FILE-HISTORY-002",
                f"git log --follow failed for '{alias}' path='{path}': {exc}",
            )
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"File or revision not found: {path}",
        )

    return {"commits": _parse_unit_separated_commits(stdout)}
