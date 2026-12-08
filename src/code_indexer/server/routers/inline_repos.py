"""
Repository route handlers extracted from inline_routes.py.

Part of the inline_routes.py modularization effort. Contains 14 route handlers:
- GET  /api/repos
- POST /api/repos/activate
- DELETE /api/repos/{user_alias}
- GET  /api/repos/activation/{job_id}/progress
- PUT  /api/repos/{user_alias}/branch
- GET  /api/repos/discover
- PUT  /api/repos/{user_alias}/sync
- POST /api/repos/sync
- GET  /api/repos/{user_alias}/branches
- GET  /api/repos/golden/{alias}
- GET  /api/repos/golden/{alias}/branches
- GET  /api/repos/available
- GET  /api/repos/status
- GET  /api/repos/{user_alias}

Zero behavior change: same paths, methods, response models, and handler logic.
Large method sizes are pre-existing in the source inline_routes.py (3221 lines).
"""

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, Optional

from ..repositories.activated_repo_manager import (  # noqa: E402
    ActivatedRepoError,
    ActivatedRepoManager,  # noqa: F401  -- patch target in unit tests
)
from ..repositories.background_jobs import DuplicateJobError  # noqa: E402
from ..repositories.repository_listing_manager import (
    RepositoryListingError,
    RepositoryStatisticsUnavailableError,
)  # noqa: E402
from ..services.repository_discovery_service import (
    RepositoryDiscoveryError,
)  # noqa: E402
from . import repo_access_http
from ..validators.composite_repo_validator import CompositeRepoValidator  # noqa: E402
from ..services.activated_copy_content import (
    CopyContentUnavailableError,
    CopyPathError,
    delegated_copy_source,
    list_copy_directory,
    recent_commits,
    storage_info_mb,
)
from code_indexer.utils.path_confinement import confine_relative_path
from ..logging_utils import mask_url_credentials  # noqa: E402
from code_indexer.utils.path_confinement import (  # noqa: E402
    has_git_segment,
    is_readable_within_root,
)
from ..repositories.golden_repo_manager import GitOperationError  # noqa: E402

from fastapi import (
    FastAPI,
    HTTPException,
    status,
    Depends,
    Query,
)
from fastapi.responses import JSONResponse

from ..models.auth import MessageResponse
from ..models.repos import (
    ActivateRepositoryRequest,
    ActivatedRepositoryInfo,
    SwitchBranchRequest,
    RepositoryInfo,
    RepositoryDetailsResponse,
    RepositoryListResponse,
    AvailableRepositoryListResponse,
    RepositorySyncResponse,
    BranchInfo,
    RepositoryBranchesResponse,
    SyncProgress,
    SyncJobOptions,
    RepositorySyncJobResponse,
    GeneralRepositorySyncRequest,
)
from ..models.jobs import JobResponse
from ..models.api_models import (
    RepositoryStatusSummary,
    ActivatedRepositorySummary,
    AvailableRepositorySummary,
    RecentActivity,
)
from ..models.repository_discovery import RepositoryDiscoveryResponse

from ..auth import dependencies
from ..auth.user_manager import UserRole
from ..services.cidx_meta_access.file_doors import judge_app_request
from ..app_helpers import (
    _execute_repository_sync,
    build_sync_progress_webhook_callback,
)

# Module-level logger
logger = logging.getLogger(__name__)


def _load_copy_index_config(repo_path: str) -> Any:
    """The copy's own config, from its index state on THIS pod.

    Under a delegated content backend the copy's working tree is on
    content-service. ``load_verified_config`` (and ``ConfigManager.load``)
    resolve -- stat -- the copy's directory, backtrack through its ancestors
    and look for an override file in the working tree, none of which this pod
    holds. So the config is read where the IndexStore keeps it and verified
    lexically: it must describe this very copy. Raises
    ``ConfigVerificationError`` otherwise, as ``load_verified_config`` does.
    """
    from ...config import Config, ConfigVerificationError
    from code_indexer.utils.index_store import index_root

    config_path = index_root(repo_path) / "config.json"
    data = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or Path(str(data.get("codebase_dir"))) != Path(
        repo_path
    ):
        raise ConfigVerificationError(
            f"Index config at {config_path} does not describe '{repo_path}'"
        )
    return Config(**data)


def _check_filesystem_backend_health(repo_path: str) -> Dict[str, Any]:
    """Determine filesystem-backend health/status fields for a single
    activated repo (extracted from get_repository_info's inline health
    check for testability; Bug #1690).

    Bug #1690: this used to blind-trust
    ConfigManager.create_with_backtrack(repo_path).get_config() without
    verifying the resolved config genuinely describes repo_path itself.
    repo_path comes from activated_repo_manager.get_activated_repo_path(),
    which should always carry its own .code-indexer/config.json -- but
    when that invariant is violated (a dangling registry entry, a
    partially-failed activation), create_with_backtrack silently
    backtracks onto an unrelated ANCESTOR's config instead of failing
    loud, and is_filesystem would then report container_status/query_ready
    for the WRONG repository's configuration.

    ConfigManager.load_verified_config() closes that gap by raising
    ConfigVerificationError (a ValueError subclass) instead -- caught by
    the except Exception below, which preserves the exact original
    fail-open display semantics ("Unable to determine container status")
    rather than crashing the whole health/status response, but now logs
    a warning so the fallback is observable instead of fully silent.

    Returns:
        Partial health_info field updates: container_status, query_ready,
        services, issues, recommendations.
    """
    updates: Dict[str, Any] = {
        "container_status": "unknown",
        "query_ready": False,
        "services": {},
        "issues": [],
        "recommendations": [],
    }

    # Container status check removed (Story #506: container management deprecated)
    # Filesystem backend is always ready
    try:
        from ...config import ConfigManager
        from code_indexer.server.startup.content_backend_wiring import (
            is_content_seam_delegated,
        )

        if is_content_seam_delegated():
            config = _load_copy_index_config(repo_path)
        else:
            config = ConfigManager.load_verified_config(Path(repo_path))

        # Check if using filesystem backend
        is_filesystem = (
            hasattr(config, "vector_store")
            and config.vector_store
            and config.vector_store.provider == "filesystem"
        )

        if is_filesystem:
            updates["container_status"] = "not_applicable"
            updates["query_ready"] = True

            # Filesystem backend doesn't have service dependencies
            updates["services"]["vector_store"] = {
                "status": "healthy",
                "type": "filesystem",
            }
        else:
            updates["container_status"] = "stopped"
            updates["recommendations"].append(
                "Containers are stopped. Query operations will auto-start them."
            )

    except Exception as e:
        logger.warning(
            "Unable to determine filesystem backend health for %s: %s",
            repo_path,
            e,
        )
        updates["issues"].append("Unable to determine container status")

    return updates


def register_repo_routes(
    app: FastAPI,
    *,
    activated_repo_manager,
    golden_repo_manager,
    repository_listing_manager,
    background_job_manager,
) -> None:
    """
    Register repository route handlers onto the FastAPI app.

    Each handler is defined as a closure over the function parameters,
    exactly as they were closures over create_app() locals before extraction.
    No handler logic is changed.

    Args:
        app: The FastAPI application instance
        activated_repo_manager: ActivatedRepoManager instance
        golden_repo_manager: GoldenRepoManager instance
        repository_listing_manager: RepositoryListingManager instance
        background_job_manager: BackgroundJobManager instance
    """

    def _access_service():
        return getattr(app.state, "access_filtering_service", None)

    def _enforce_repo_access(username: str, aliases: Any) -> None:
        """Require group access to every golden repository in *aliases*
        (shared guard; 403 access_denied, 500 when the service is
        unavailable; admins bypass)."""
        repo_access_http.enforce_repo_access(_access_service(), username, aliases)

    def _enforce_activation_access(
        username: str, user_alias: str, refusal: Optional[HTTPException] = None
    ) -> None:
        """Require the caller's grants on the source golden repositories of
        their own activation *user_alias* (the MCP rule); *refusal* (default
        404 not found or not activated) is the route's answer for an alias
        the caller never activated. Called from sync routes, outside their
        broad except."""
        repo_access_http.enforce_activated_repo_access(
            _access_service(), username, user_alias, refusal
        )

    # Protected endpoints (require authentication)
    @app.get("/api/repos", response_model=RepositoryListResponse)
    def list_repositories(
        filter: Optional[str] = None,
        include_sync_status: bool = Query(
            False,
            description="Bug #1743 perf: computing sync_status costs up to a "
            "few git subprocesses per repo (worse under cluster NFS "
            "cow-storage) -- opt in explicitly rather than paying that cost "
            "on every listing.",
        ),
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        List activated repositories for current user.

        Args:
            filter: Optional filter pattern for repository aliases
            include_sync_status: When True, compute and inline a real
                per-repo sync_status (Bug #1740). Defaults to False so the
                listing stays a cheap metadata read.
            current_user: Current authenticated user

        Returns:
            List of activated repositories for the user
        """
        # One access lookup per request (fails closed before any listing).
        access = repo_access_http.activation_access(
            _access_service(), current_user.username
        )
        try:
            repos = activated_repo_manager.list_activated_repositories(
                current_user.username
            )

            # Apply filter if provided
            if filter:
                filtered_repos = []
                for repo in repos:
                    if filter.lower() in repo["user_alias"].lower():
                        filtered_repos.append(repo)
                repos = filtered_repos

            # An activation whose source grants the caller lost stays listed
            # (so it can be found and deactivated) as its alias only. The
            # string fields released CLI clients require are "" (never null),
            # so their listing keeps parsing.
            repos = [
                (
                    repo
                    if access.allows(repo.get("user_alias", ""))
                    else {
                        "user_alias": repo.get("user_alias", ""),
                        "access_revoked": True,
                        "current_branch": "",
                        "activated_at": "",
                        "last_accessed": "",
                    }
                )
                for repo in repos
            ]

            # AC4: Build per-repo deactivation_job lookup from in-flight jobs.
            # Limit chosen to cover all typical activated repo counts per server.
            _DEACT_JOB_LOOKUP_LIMIT = 500
            deact_map: dict = {}
            try:
                is_admin = current_user.role == UserRole.ADMIN
                jobs_result = background_job_manager.list_jobs(
                    username=current_user.username,
                    is_admin=is_admin,
                    status_filter=None,
                    limit=_DEACT_JOB_LOOKUP_LIMIT,
                    offset=0,
                )
                for job in jobs_result.get("jobs", []):
                    if job.get("operation_type") != "deactivate_repository":
                        continue
                    if job.get("status") not in ("pending", "running"):
                        continue
                    repo_alias = job.get("repo_alias") or ""
                    if repo_alias:
                        deact_map[repo_alias] = {
                            "job_id": job["job_id"],
                            "status": job["status"],
                        }
            except Exception as e:
                logger.warning(
                    "Failed to fetch deactivation jobs for repo listing: %s", e
                )
                # deact_map remains empty; deactivation_job fields degrade to None

            # Annotate each repo with its in-flight deactivation job (or None)
            # and, when opted in, its REAL sync status (Bug #1740). sync_status
            # computation is gated behind include_sync_status (Bug #1743 perf
            # finding #4) since it costs real git subprocesses per repo.
            # Any failure -- including an unexpected exception, not just
            # ActivatedRepoError -- degrades that one repo's sync_status to
            # None rather than failing the whole listing (Bug #1743 finding
            # #1: an optional display column must never take down GET
            # /api/repos for every user because one golden repo is
            # registry-orphaned or one lookup misbehaves).
            for repo in repos:
                if repo.get("access_revoked"):
                    continue
                repo["deactivation_job"] = deact_map.get(repo.get("user_alias", ""))
                if not include_sync_status:
                    continue
                alias = repo.get("user_alias", "")
                try:
                    status_info = activated_repo_manager.compute_sync_status(
                        current_user.username, alias
                    )
                    repo["sync_status"] = status_info["sync_status"]
                except Exception as e:
                    logger.warning(
                        "Failed to compute sync status for '%s'/'%s' during "
                        "repo listing: %s",
                        current_user.username,
                        alias,
                        e,
                    )
                    repo["sync_status"] = None

            # Return wrapped in RepositoryListResponse for consistency
            return RepositoryListResponse(
                repositories=[ActivatedRepositoryInfo(**repo) for repo in repos],
                total=len(repos),
            )

        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to list repositories: {str(e)}",
            )

    @app.post("/api/repos/activate", response_model=JobResponse, status_code=202)
    def activate_repository(
        request: ActivateRepositoryRequest,
        current_user: dependencies.User = Depends(dependencies.get_current_power_user),
    ):
        """
        Activate repository for querying (power user or admin only) - async operation.

        Supports both single repository and composite repository activation.

        Args:
            request: Repository activation request data
            current_user: Current authenticated power user or admin

        Returns:
            Job ID and message for tracking the async operation

        Raises:
            HTTPException 403: caller lacks group access to a requested
                golden repository.
            HTTPException 500: access_filtering_service unavailable (fails
                closed).
            HTTPException: If golden repository not found or already activated
        """
        # Activation requires group access to EVERY golden repository named
        # in the request (single, composite, or with a branch), checked with
        # the shared guard before any activation job is submitted. The
        # request's user_alias names the new activation, not an existing
        # repository, so it is not checked (same as the MCP door).
        _enforce_repo_access(
            current_user.username,
            request.golden_repo_aliases or request.golden_repo_alias,
        )
        repo_access_http.enforce_activation_allowed(
            _access_service(),
            current_user.username,
            [
                alias
                for alias in [
                    *(request.golden_repo_aliases or []),
                    request.golden_repo_alias,
                    request.user_alias,
                ]
                if alias
            ],
        )

        try:
            job_id = activated_repo_manager.activate_repository(
                username=current_user.username,
                golden_repo_alias=request.golden_repo_alias,
                golden_repo_aliases=request.golden_repo_aliases,
                branch_name=request.branch_name,
                user_alias=request.user_alias,
            )

            # Determine appropriate user_alias for response message
            if request.golden_repo_aliases:
                # Composite activation
                user_alias_str: str = request.user_alias or "composite_repository"
                repo_count = len(request.golden_repo_aliases)
                return JobResponse(
                    job_id=job_id,
                    message=f"Composite repository '{user_alias_str}' activation started for user '{current_user.username}' ({repo_count} repositories)",
                )
            else:
                # Single repository activation
                user_alias_str = (
                    request.user_alias or request.golden_repo_alias or "repository"
                )
                return JobResponse(
                    job_id=job_id,
                    message=f"Repository '{user_alias_str}' activation started for user '{current_user.username}'",
                )

        except DuplicateJobError as e:
            # Idempotent: same user/alias activation already in progress.
            # Return 200 with the existing job_id so the caller can poll.
            # JSONResponse is used to override the route decorator's default 202.
            inflight_alias: Optional[str] = (
                request.user_alias or request.golden_repo_alias
            )
            return JSONResponse(
                status_code=200,
                content={
                    "job_id": e.existing_job_id,
                    "message": (
                        f"Repository '{inflight_alias}' activation already in progress "
                        f"for user '{current_user.username}'"
                    ),
                },
            )
        except ActivatedRepoError as e:
            error_msg = str(e)

            if "not found" in error_msg:
                # Suggestions name only repositories the caller has access
                # to (admins see all).
                available_repos = golden_repo_manager.list_golden_repos()
                suggestions = repo_access_http.accessible_repo_names(
                    _access_service(),
                    current_user.username,
                    [repo.get("alias", "") for repo in available_repos],
                )[:5]

                detail: Dict[str, Any] = {
                    "error": error_msg,
                    "available_repositories": suggestions,
                    "guidance": "Use 'GET /api/repos/golden' to see all available repositories",
                }

                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=detail,
                )
            elif "already activated" in error_msg:
                # Idempotent: same user/alias already activated (job completed).
                # Return 200 with job_id="" sentinel (no pending job to poll).
                # JSONResponse is used to override the route decorator's default 202.
                user_alias_conflict: str = (
                    request.user_alias or request.golden_repo_alias or "repository"
                )
                return JSONResponse(
                    status_code=200,
                    content={
                        "job_id": "",
                        "message": (
                            f"Repository '{user_alias_conflict}' already activated "
                            f"for user '{current_user.username}'"
                        ),
                    },
                )
            else:
                # Generic bad request with troubleshooting guidance
                troubleshoot_detail: Dict[str, Any] = {
                    "error": error_msg,
                    "troubleshooting": {
                        "common_causes": [
                            "Invalid branch name specified",
                            "Insufficient permissions",
                            "Repository corruption in golden repository",
                        ],
                        "recommended_actions": [
                            "Verify the golden repository exists: GET /api/repos/golden",
                            "Check available branches: GET /api/repos/golden/{alias}/branches",
                            "Ensure you have power user privileges",
                        ],
                    },
                }

                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=troubleshoot_detail,
                )
        except Exception as e:
            # Log the error for administrative review
            logging.error(
                f"Repository activation failed for user '{current_user.username}': {str(e)}",
                extra={
                    "username": current_user.username,
                    "golden_repo_alias": request.golden_repo_alias,
                    "branch_name": request.branch_name,
                    "user_alias": request.user_alias,
                    "error_type": type(e).__name__,
                },
            )

            detail = {
                "error": f"Internal error during repository activation: {str(e)}",
                "administrative_guidance": "This error has been logged for administrator review",
                "user_actions": [
                    "Try again in a few minutes",
                    "Contact administrator if problem persists",
                    "Check system status at /api/health",
                ],
            }

            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=detail,
            )

    @app.delete("/api/repos/{user_alias}", response_model=JobResponse, status_code=202)
    def deactivate_repository(
        user_alias: str,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Deactivate repository for current user - async operation.

        Args:
            user_alias: User's alias for the repository to deactivate
            current_user: Current authenticated user

        Returns:
            Job ID and message for tracking the async operation

        Raises:
            HTTPException: If repository not found
        """
        try:
            job_id = activated_repo_manager.deactivate_repository(
                username=current_user.username,
                user_alias=user_alias,
                actor_username=current_user.username,  # AC12: same as owner for REST self-service
            )

            return JobResponse(
                job_id=job_id,
                message=f"Repository '{user_alias}' deactivation started for user '{current_user.username}'",
            )

        except ActivatedRepoError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e),
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to deactivate repository: {str(e)}",
            )

    @app.get("/api/repos/activation/{job_id}/progress")
    def get_activation_progress(
        job_id: str,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Get real-time activation progress for monitoring.

        Args:
            job_id: Job ID returned from activation request
            current_user: Current authenticated user

        Returns:
            Real-time progress information including step details

        Raises:
            HTTPException: If job not found or access denied
        """
        try:
            # Get job status from background job manager
            job_status = activated_repo_manager.background_job_manager.get_job_status(
                job_id, current_user.username
            )

            if not job_status:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={
                        "error": f"Activation job '{job_id}' not found",
                        "guidance": "Job may have expired or you may not have permission to view it",
                        "troubleshooting": [
                            "Verify the job ID is correct",
                            "Check if the job belongs to your user account",
                            "Jobs older than 24 hours may be automatically cleaned up",
                        ],
                    },
                )

            # Enhance job status with activation-specific details
            enhanced_status = {
                "job_id": job_status["job_id"],
                "status": job_status["status"],
                "progress_percentage": job_status["progress"],
                "created_at": job_status["created_at"],
                "started_at": job_status["started_at"],
                "completed_at": job_status["completed_at"],
                "operation_type": job_status["operation_type"],
                "error": job_status.get("error"),
                "result": job_status.get("result"),
            }

            # Add progress interpretation for activation jobs
            if job_status["operation_type"] == "activate_repository":
                progress = job_status["progress"]
                if progress == 0 and job_status["status"] == "pending":
                    enhanced_status["current_step"] = "Queued for processing"
                    enhanced_status["next_step"] = "Validation and setup"
                elif progress <= 20:
                    enhanced_status["current_step"] = "Validating golden repository"
                    enhanced_status["next_step"] = "Creating user directory structure"
                elif progress <= 40:
                    enhanced_status["current_step"] = "Setting up workspace"
                    enhanced_status["next_step"] = "Cloning repository"
                elif progress <= 60:
                    enhanced_status["current_step"] = "Cloning repository data"
                    enhanced_status["next_step"] = "Configuring branches"
                elif progress <= 80:
                    enhanced_status["current_step"] = "Configuring repository branches"
                    enhanced_status["next_step"] = "Creating metadata"
                elif progress <= 95:
                    enhanced_status["current_step"] = "Finalizing setup"
                    enhanced_status["next_step"] = "Completing activation"
                elif progress == 100:
                    enhanced_status["current_step"] = (
                        "Activation completed successfully"
                    )
                    enhanced_status["next_step"] = "Repository ready for use"
                else:
                    enhanced_status["current_step"] = "Processing"
                    enhanced_status["next_step"] = "Please wait"

                # Add time estimation
                if job_status["started_at"] and job_status["status"] == "running":
                    from datetime import datetime, timezone

                    started_at_raw = job_status["started_at"]
                    if isinstance(started_at_raw, datetime):
                        started = started_at_raw
                    else:
                        started = datetime.fromisoformat(
                            started_at_raw.replace("Z", "+00:00")
                        )
                    elapsed = (datetime.now(timezone.utc) - started).total_seconds()

                    # Estimate total time based on progress (typical activation: 30-120 seconds)
                    if progress > 0:
                        estimated_total = (elapsed / progress) * 100
                        estimated_remaining = max(0, estimated_total - elapsed)
                        enhanced_status["time_estimates"] = {
                            "elapsed_seconds": round(elapsed),
                            "estimated_remaining_seconds": round(estimated_remaining),
                            "estimated_total_seconds": round(estimated_total),
                        }

            return enhanced_status

        except HTTPException:
            raise
        except Exception as e:
            logging.error(
                f"Failed to get activation progress for job '{job_id}': {str(e)}",
                extra={
                    "job_id": job_id,
                    "username": current_user.username,
                    "error_type": type(e).__name__,
                },
            )

            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "error": f"Failed to retrieve activation progress: {str(e)}",
                    "guidance": "This error has been logged for administrator review",
                },
            )

    @app.put("/api/repos/{user_alias}/branch", response_model=MessageResponse)
    def switch_repository_branch(
        user_alias: str,
        request: SwitchBranchRequest,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Switch branch for an activated repository.

        Args:
            user_alias: User's alias for the repository
            request: Branch switching request data
            current_user: Current authenticated user

        Returns:
            Success message

        Raises:
            HTTPException: If repository not found or branch switch fails
        """
        _enforce_activation_access(current_user.username, user_alias)
        repo_access_http.refuse_catalog_history(
            _access_service(), activated_repo_manager, current_user.username, user_alias
        )
        try:
            # Get repository path and validate it's not a composite repository
            repo_path = activated_repo_manager.get_activated_repo_path(
                username=current_user.username,
                user_alias=user_alias,
            )
            CompositeRepoValidator.check_operation(Path(repo_path), "branch_switch")

            result = activated_repo_manager.switch_branch(
                username=current_user.username,
                user_alias=user_alias,
                branch_name=request.branch_name,
                create=request.create,
            )

            return MessageResponse(message=result["message"])

        except ActivatedRepoError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e),
            )
        except GitOperationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to switch branch: {str(e)}",
            )

    # Repository Discovery Endpoint
    @app.get("/api/repos/discover", response_model=RepositoryDiscoveryResponse)
    def discover_repositories(
        source: str,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Discover matching repositories by git origin URL or source pattern.

        Finds matching golden and activated repositories based on the provided
        source pattern, returning repository candidates for intelligent client linking.

        Args:
            source: Git repository URL or source pattern to search for
            current_user: Current authenticated user

        Returns:
            Repository discovery response with matching repositories

        Raises:
            HTTPException: 400 if invalid URL, 401 if unauthorized, 500 if server error
        """
        # Golden matches are returned only for repositories the caller has
        # group access to (admins see all); fails closed without the
        # access service.
        _enforce_repo_access(current_user.username, None)
        try:
            # Initialize repository discovery service
            from ..services.repository_discovery_service import (
                RepositoryDiscoveryService,
            )

            discovery_service = RepositoryDiscoveryService(
                golden_repo_manager=golden_repo_manager,
                activated_repo_manager=activated_repo_manager,
            )

            # Discover matching repositories
            discovered = discovery_service.discover_repositories(
                repo_url=source,
                user=current_user,
            )
            accessible = set(
                repo_access_http.accessible_repo_names(
                    _access_service(),
                    current_user.username,
                    [m.alias for m in discovered.golden_repositories],
                )
            )
            golden = [
                m for m in discovered.golden_repositories if m.alias in accessible
            ]
            discovery_response = RepositoryDiscoveryResponse(
                query_url=discovered.query_url,
                normalized_url=discovered.normalized_url,
                golden_repositories=golden,
                activated_repositories=discovered.activated_repositories,
                total_matches=len(golden) + len(discovered.activated_repositories),
            )

            logging.info(
                f"Repository discovery for {mask_url_credentials(source)} "
                f"by {current_user.username}: "
                f"{discovery_response.total_matches} matches found"
            )

            return discovery_response

        except RepositoryDiscoveryError as e:
            # Handle known discovery errors with appropriate status codes
            if "Invalid git URL" in str(e):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid git URL format: {str(e)}",
                )
            else:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"Repository discovery failed: {str(e)}",
                )

        except Exception as e:
            logging.error(f"Unexpected error in repository discovery: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Repository discovery operation failed: {str(e)}",
            )

    # NOTE: Moved generic {user_alias} route after specific routes to avoid path conflicts

    @app.put("/api/repos/{user_alias}/sync", response_model=RepositorySyncResponse)
    def sync_repository(
        user_alias: str,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Sync activated repository with its golden repository.

        Fetches latest changes from the golden repository and merges them
        into the activated repository's current branch.

        Args:
            user_alias: User's alias for the repository
            current_user: Current authenticated user

        Returns:
            Sync operation result with details about changes applied

        Raises:
            HTTPException: If repository not found or sync operation fails
        """
        _enforce_activation_access(current_user.username, user_alias)
        try:
            # Get repository path and validate it's not a composite repository
            repo_path = activated_repo_manager.get_activated_repo_path(
                username=current_user.username,
                user_alias=user_alias,
            )
            CompositeRepoValidator.check_operation(Path(repo_path), "sync")

            result = activated_repo_manager.sync_with_golden_repository(
                username=current_user.username,
                user_alias=user_alias,
            )

            return RepositorySyncResponse(
                message=result["message"],
                changes_applied=result["changes_applied"],
                files_changed=result.get("files_changed"),
                changed_files=result.get("changed_files"),
            )

        except ActivatedRepoError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e),
            )
        except GitOperationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to sync repository: {str(e)}",
            )

    @app.post(
        "/api/repos/sync", response_model=RepositorySyncJobResponse, status_code=202
    )
    def sync_repository_general(
        sync_request: GeneralRepositorySyncRequest,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Trigger manual repository synchronization with repository alias in request body.

        This endpoint provides a general sync API that accepts the repository alias
        in the request body instead of the URL path, matching the format expected
        by manual testing and external API consumers.

        This endpoint supports the same functionality as POST /api/repositories/{repo_id}/sync
        but with a more convenient request format for general usage.

        Args:
            sync_request: Repository sync configuration including repository alias
            current_user: Current authenticated user

        Returns:
            Sync job details with tracking information

        Raises:
            HTTPException: 404 if repository not found, 409 if sync in progress, 500 for errors
        """
        try:
            # Extract repository alias from request body
            input_alias = sync_request.repository_alias

            # Clean and validate repository alias
            cleaned_input_alias = input_alias.strip()
            if not cleaned_input_alias:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Repository alias cannot be empty",
                )

            def resolve_repository_alias_to_id(alias: str, username: str) -> str:
                """
                Resolve repository alias to actual repository ID.

                Args:
                    alias: Input alias from user request
                    username: Current user's username

                Returns:
                    Resolved repository ID

                Raises:
                    HTTPException: If alias cannot be resolved or access denied
                """
                try:
                    activated_repos = (
                        activated_repo_manager.list_activated_repositories(username)
                    )

                    # Strategy 1: exact user_alias match; Strategy 2:
                    # golden_repo_alias match; Strategy 3: the alias is
                    # already an activation's repository ID.
                    activation = None
                    for key in ("user_alias", "golden_repo_alias", "actual_repo_id"):
                        activation = next(
                            (r for r in activated_repos if r.get(key) == alias), None
                        )
                        if activation is not None:
                            break
                    if activation is not None:
                        # Syncing the caller's activation requires grants on
                        # its source golden repositories; refused exactly as
                        # strategy 4 refuses an unknown or ungranted alias.
                        _enforce_activation_access(
                            username,
                            str(activation["user_alias"]),
                            repo_access_http.access_denied_error(alias, username),
                        )
                        # The actual repository ID if available, otherwise
                        # the user_alias.
                        return str(
                            activation.get("actual_repo_id", activation["user_alias"])
                        )

                    # Strategy 4: Fall back to repository listing manager for discovery.
                    # The alias names no activation of the caller, so it names a
                    # golden repository: syncing it requires group access to it,
                    # checked before the golden lookup and before any job work,
                    # so an unknown and an ungranted alias are refused alike.
                    _enforce_repo_access(username, alias)
                    try:
                        repository_listing_manager.get_repository_details(
                            alias, username
                        )
                        # If this succeeds, the alias exists but might not be activated
                        # Return the alias as the ID for now
                        return alias
                    except RepositoryStatisticsUnavailableError:
                        # The content backend failed: an error, not "not found".
                        raise
                    except Exception:
                        pass

                    # If all strategies fail, raise not found error
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=(
                            f"Repository alias '{alias}' could not be resolved to a valid "
                            f"repository ID for user '{username}'"
                        ),
                    )

                except HTTPException:
                    raise  # Re-raise HTTP exceptions
                except Exception as e:
                    raise HTTPException(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        detail=f"Error resolving repository alias '{alias}': {str(e)}",
                    )

            # Resolve the alias to actual repository ID
            resolved_repo_id = resolve_repository_alias_to_id(
                cleaned_input_alias, current_user.username
            )

            # Use resolved repository ID for all subsequent operations
            cleaned_repo_id = resolved_repo_id

            # Check for existing sync jobs if force=False
            if not sync_request.force:
                existing_jobs = background_job_manager.get_jobs_by_operation_and_params(
                    operation_types=["sync_repository"],
                    params_filter={"repo_id": cleaned_repo_id},
                )

                if existing_jobs:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Repository '{cleaned_repo_id}' sync already in progress. Use force=true to cancel existing sync.",
                    )

            # Cancel existing sync jobs if force=True
            if sync_request.force:
                existing_jobs = background_job_manager.get_jobs_by_operation_and_params(
                    operation_types=["sync_repository"],
                    params_filter={"repo_id": cleaned_repo_id},
                )

                critical_cancellation_failures = []
                minor_cancellation_failures = []

                for job in existing_jobs:
                    try:
                        background_job_manager.cancel_job(
                            job["job_id"], current_user.username
                        )
                        logging.info(
                            f"Cancelled existing sync job {job['job_id']} for repository {cleaned_repo_id}"
                        )
                    except Exception as e:
                        error_message = str(e).lower()
                        job_id = job["job_id"]

                        # Categorize failure types
                        if any(
                            critical_keyword in error_message
                            for critical_keyword in [
                                "locked",
                                "permission denied",
                                "access denied",
                                "critical",
                                "in progress",
                            ]
                        ):
                            critical_cancellation_failures.append(
                                {"job_id": job_id, "error": str(e), "type": "critical"}
                            )
                            logging.error(
                                f"Critical cancellation failure for job {job_id}: {str(e)}"
                            )
                        else:
                            minor_cancellation_failures.append(
                                {"job_id": job_id, "error": str(e), "type": "minor"}
                            )
                            logging.warning(
                                f"Minor cancellation failure for job {job_id}: {str(e)}"
                            )

                # If there are critical cancellation failures, abort the new sync
                if critical_cancellation_failures:
                    failed_jobs = [
                        f"job {f['job_id']}: {f['error']}"
                        for f in critical_cancellation_failures
                    ]
                    error_details = "; ".join(failed_jobs)
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=(
                            f"Cannot proceed with sync - critical cancellation failures: "
                            f"{error_details}. Some existing jobs could not be safely cancelled."
                        ),
                    )

                # Log minor failures but proceed with sync
                if minor_cancellation_failures:
                    failed_jobs = [
                        f"job {f['job_id']}" for f in minor_cancellation_failures
                    ]
                    logging.info(
                        f"Proceeding with sync despite minor cancellation failures: "
                        f"{', '.join(failed_jobs)}"
                    )

            # Submit background job for repository sync
            sync_options = {
                "incremental": sync_request.incremental,
                "force": sync_request.force,
                "full_reindex": sync_request.full_reindex,
                "pull_remote": sync_request.pull_remote,
                "remote": sync_request.remote,
                "ignore_patterns": sync_request.ignore_patterns,
                "progress_webhook": sync_request.progress_webhook,
            }

            def sync_job_wrapper():
                # Build the client webhook callback (if a URL was provided) via
                # the shared helper -- the SAME builder the pod-pull executing
                # node uses, so the webhook-POST logic lives in one place.
                webhook_url: Optional[str] = sync_options.get("progress_webhook")  # type: ignore[assignment]
                webhook_callback = build_sync_progress_webhook_callback(
                    webhook_url, cleaned_repo_id, current_user.username
                )

                return _execute_repository_sync(
                    repo_id=cleaned_repo_id,
                    username=current_user.username,
                    options=sync_options,
                    activated_repo_manager=activated_repo_manager,
                    progress_callback=webhook_callback,
                )

            job_id = background_job_manager.submit_job(
                "sync_repository",
                sync_job_wrapper,
                submitter_username=current_user.username,
                repo_alias=cleaned_repo_id,  # AC5: Fix unknown repo bug
                # Pod-pull: reconstruction params for
                # _execute_repository_sync. options carries the (optional)
                # progress_webhook; a work-stolen sync completes without pushing
                # incremental webhook progress (progress_callback rebuilt as None).
                metadata={
                    "repo_id": cleaned_repo_id,
                    "username": current_user.username,
                    "options": sync_options,
                },
            )

            # Return job details
            return RepositorySyncJobResponse(
                job_id=job_id,
                status="queued",
                repository_id=cleaned_repo_id,
                created_at=datetime.now(timezone.utc).isoformat(),
                estimated_completion=None,
                progress=SyncProgress(
                    percentage=0, files_processed=0, files_total=0, current_file=None
                ),
                options=SyncJobOptions(
                    force=sync_request.force,
                    full_reindex=sync_request.full_reindex,
                    incremental=sync_request.incremental,
                ),
            )

        except HTTPException:
            # Re-raise HTTPExceptions as-is
            raise
        except Exception as e:
            logging.error(f"Failed to submit general repository sync job: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to submit sync job: {str(e)}",
            )

    @app.get(
        "/api/repos/{user_alias}/branches", response_model=RepositoryBranchesResponse
    )
    def list_repository_branches(
        user_alias: str,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        List all branches in an activated repository.

        Returns both local and remote branches with detailed information
        including commit details and current branch indicator.

        Args:
            user_alias: User's alias for the repository
            current_user: Current authenticated user

        Returns:
            Branch listing with detailed information

        Raises:
            HTTPException: If repository not found or branch listing fails
        """
        _enforce_activation_access(current_user.username, user_alias)
        repo_access_http.refuse_catalog_history(
            _access_service(), activated_repo_manager, current_user.username, user_alias
        )
        try:
            result = activated_repo_manager.list_repository_branches(
                username=current_user.username,
                user_alias=user_alias,
            )

            # Convert the result to the response model
            branches = [
                BranchInfo(
                    name=branch["name"],
                    type=branch["type"],
                    is_current=branch["is_current"],
                    remote_ref=branch.get("remote_ref"),
                    last_commit_hash=branch.get("last_commit_hash"),
                    last_commit_message=branch.get("last_commit_message"),
                    last_commit_date=branch.get("last_commit_date"),
                )
                for branch in result["branches"]
            ]

            return RepositoryBranchesResponse(
                branches=branches,
                current_branch=result["current_branch"],
                total_branches=result["total_branches"],
                local_branches=result["local_branches"],
                remote_branches=result["remote_branches"],
            )

        except ActivatedRepoError as e:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(e),
            )
        except GitOperationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to list repository branches: {str(e)}",
            )

    # NOTE: Routes moved before generic {user_alias} route to avoid path conflicts

    # NOTE: Routes moved before generic {user_alias} route to avoid path conflicts

    @app.get("/api/repos/golden/{alias}", response_model=RepositoryDetailsResponse)
    def get_golden_repository_details(
        alias: str,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Get detailed information about a specific golden repository.

        Args:
            alias: Repository alias to get details for
            current_user: Current authenticated user

        Returns:
            Detailed repository information including activation status

        Raises:
            HTTPException 403: caller lacks group access to the repository.
            HTTPException 500: access service unavailable (fails closed).
            HTTPException: If repository not found
        """
        # Reading a golden repository requires group access to it, checked
        # before its existence is looked up.
        _enforce_repo_access(current_user.username, alias)
        try:
            details = repository_listing_manager.get_repository_details(
                alias=alias, username=current_user.username
            )

            return RepositoryDetailsResponse(**details)

        except RepositoryListingError as e:
            if "not found" in str(e):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=str(e),
                )
            else:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(e),
                )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to get repository details: {str(e)}",
            )

    @app.get("/api/repos/golden/{alias}/branches")
    def list_golden_repository_branches(
        alias: str,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        List all branches for a golden repository.

        Args:
            alias: Repository alias to list branches for
            current_user: Current authenticated user

        Returns:
            GoldenRepositoryBranchesResponse with branch information

        Raises:
            HTTPException: 404 if repository not found, 403 if access denied, 500 for errors
        """
        # Reading a golden repository requires group access to it, checked
        # before its existence is looked up.
        _enforce_repo_access(current_user.username, alias)
        repo_access_http.refuse_golden_catalog_history(
            app.state, current_user.username, alias
        )
        try:
            # Check if golden repository exists
            if not golden_repo_manager.golden_repo_exists(alias):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Golden repository '{alias}' not found",
                )

            # Get branch information
            branches = golden_repo_manager.get_golden_repo_branches(alias)

            # Find default branch
            default_branch = None
            for branch in branches:
                if branch.is_default:
                    default_branch = branch.name
                    break

            # Create response
            from code_indexer.server.models.golden_repo_branch_models import (
                GoldenRepositoryBranchesResponse,
            )

            response = GoldenRepositoryBranchesResponse(
                repository_alias=alias,
                total_branches=len(branches),
                default_branch=default_branch,
                branches=branches,
                retrieved_at=datetime.now(timezone.utc),
            )

            return response

        except HTTPException:
            # Re-raise HTTP exceptions as-is
            raise
        except GitOperationError as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Git operation failed: {str(e)}",
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to list repository branches: {str(e)}",
            )

    # Repository Available Endpoint - must be defined BEFORE generic {user_alias} route
    @app.get("/api/repos/available", response_model=AvailableRepositoryListResponse)
    def list_available_repositories(
        search: Optional[str] = None,
        repo_status: Optional[str] = None,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        List available golden repositories for current user.

        Args:
            search: Optional search term to filter repositories
            repo_status: Optional status filter ("available" or "activated")
            current_user: Current authenticated user

        Returns:
            List of available repositories

        Raises:
            HTTPException: If query parameters are invalid
            HTTPException 500: access service unavailable (fails closed).
        """
        # The listing holds only repositories the caller has group access
        # to (admins see all); fails closed without the access service.
        _enforce_repo_access(current_user.username, None)
        try:
            result = repository_listing_manager.list_available_repositories(
                username=current_user.username,
                search_term=search,
                status_filter=repo_status,
            )

            accessible_aliases = set(
                repo_access_http.accessible_repo_names(
                    _access_service(),
                    current_user.username,
                    [repo["alias"] for repo in result["repositories"]],
                )
            )
            filtered_repos = [
                repo
                for repo in result["repositories"]
                if repo["alias"] in accessible_aliases
            ]

            # Convert to response model
            repositories = [
                RepositoryInfo(
                    alias=repo["alias"],
                    # Never expose embedded clone credentials (e.g. an oauth2 PAT)
                    # in the listing response.
                    repo_url=mask_url_credentials(repo["repo_url"]),
                    default_branch=repo["default_branch"],
                    created_at=repo["created_at"],
                )
                for repo in filtered_repos
            ]

            return AvailableRepositoryListResponse(
                repositories=repositories,
                total=len(repositories),
            )

        except RepositoryListingError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )
        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to list repositories: {str(e)}",
            )

    # Repository Status Endpoint - must be defined BEFORE generic {user_alias} route
    @app.get("/api/repos/status", response_model=RepositoryStatusSummary)
    def get_repository_status_summary(
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Get comprehensive repository status summary.

        Provides an overview of:
        - Activated repositories with sync status
        - Available repositories for activation
        - Recent activity and recommendations
        """
        # Available-repository counts cover only repositories the caller has
        # group access to (admins see all); fails closed without the access
        # service.
        _enforce_repo_access(current_user.username, None)
        # One access lookup per request (fails closed before any work).
        access = repo_access_http.activation_access(
            _access_service(), current_user.username
        )
        try:
            # Get activated repository manager
            activated_manager = activated_repo_manager

            # Get golden repository manager
            golden_manager = golden_repo_manager

            # Get activated repositories for current user
            all_activated = activated_manager.list_activated_repositories(
                current_user.username
            )
            # An activation whose source grants the caller lost is listed by
            # alias only (so it can be found and deactivated); its dates and
            # status never enter the summary.
            activated_repos = [
                r for r in all_activated if access.allows(r.get("user_alias", ""))
            ]
            revoked_activations = [
                {"user_alias": r.get("user_alias", ""), "access_revoked": True}
                for r in all_activated
                if not access.allows(r.get("user_alias", ""))
            ]

            # Calculate activated repository statistics
            total_activated = len(all_activated)
            synced_count = 0
            needs_sync_count = 0
            conflict_count = 0
            recent_activations = []

            for repo in activated_repos:
                if repo.get("sync_status") == "synced":
                    synced_count += 1
                elif repo.get("sync_status") == "needs_sync":
                    needs_sync_count += 1
                elif repo.get("sync_status") == "conflict":
                    conflict_count += 1

                # Add to recent activations if activated within last 7 days
                from datetime import datetime, timezone, timedelta

                try:
                    activation_date_str = repo.get("activated_at")
                    if activation_date_str:
                        if isinstance(activation_date_str, datetime):
                            activation_date = activation_date_str
                        else:
                            activation_date = datetime.fromisoformat(
                                activation_date_str.replace("Z", "+00:00")
                            )
                        if activation_date > datetime.now(timezone.utc) - timedelta(
                            days=7
                        ):
                            recent_activations.append(
                                {
                                    "alias": repo.get("user_alias"),
                                    "activation_date": activation_date_str,
                                }
                            )
                except (ValueError, AttributeError):
                    pass

            # Get available repositories (golden repositories the caller can access)
            golden_repos = golden_manager.list_golden_repos()
            accessible_aliases = set(
                repo_access_http.accessible_repo_names(
                    _access_service(),
                    current_user.username,
                    [repo.get("alias", "") for repo in golden_repos],
                )
            )
            available_repos = [
                repo for repo in golden_repos if repo.get("alias") in accessible_aliases
            ]
            total_available = len(available_repos)

            # Count not activated repositories
            activated_aliases = {
                repo.get("user_alias")
                for repo in all_activated
                if repo.get("user_alias")
            }
            not_activated_count = sum(
                1
                for repo in available_repos
                if repo.get("alias") not in activated_aliases
            )

            # Get recent activity (recent syncs)
            recent_syncs = []
            for repo in activated_repos:
                try:
                    last_sync_str = repo.get("last_accessed")
                    if last_sync_str:
                        if isinstance(last_sync_str, datetime):
                            last_sync = last_sync_str
                        else:
                            last_sync = datetime.fromisoformat(
                                last_sync_str.replace("Z", "+00:00")
                            )
                        if last_sync > datetime.now(timezone.utc) - timedelta(days=7):
                            sync_status = (
                                "success"
                                if repo.get("sync_status") == "synced"
                                else "failed"
                            )
                            recent_syncs.append(
                                {
                                    "alias": repo.get("user_alias"),
                                    "sync_date": last_sync_str,
                                    "status": sync_status,
                                }
                            )
                except (ValueError, AttributeError):
                    pass

            # Generate recommendations
            recommendations = []
            if total_activated == 0:
                recommendations.append(
                    "No repositories activated yet. Use 'cidx repos available' to browse and activate repositories."
                )
            else:
                if needs_sync_count > 0:
                    recommendations.append(
                        f"{needs_sync_count} repositories need synchronization. Use 'cidx repos sync' to update them."
                    )
                if conflict_count > 0:
                    recommendations.append(
                        f"{conflict_count} repositories have conflicts that need manual resolution."
                    )
                if not_activated_count > 0:
                    recommendations.append(
                        f"{not_activated_count} repositories are available for activation."
                    )

            # Create response
            return RepositoryStatusSummary(
                activated_repositories=ActivatedRepositorySummary(
                    total_count=total_activated,
                    synced_count=synced_count,
                    needs_sync_count=needs_sync_count,
                    conflict_count=conflict_count,
                    recent_activations=recent_activations[
                        -5:
                    ],  # Last 5 recent activations
                    revoked_activations=revoked_activations,
                ),
                available_repositories=AvailableRepositorySummary(
                    total_count=total_available, not_activated_count=not_activated_count
                ),
                recent_activity=RecentActivity(
                    recent_syncs=recent_syncs[-10:]  # Last 10 recent syncs
                ),
                recommendations=recommendations,
            )

        except Exception as e:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to get repository status: {str(e)}",
            )

    # Bug #1743: bulk sync-status route. MUST be registered BEFORE the
    # generic /api/repos/{user_alias} route below -- Starlette/FastAPI
    # match registered routes in order, so a literal "/api/repos/sync-status"
    # request would otherwise be captured by /api/repos/{user_alias} with
    # user_alias="sync-status" (that route existed; this one previously did
    # not, producing a live 404 "Repository 'sync-status' not found or not
    # activated" for every caller of the "all repositories" branch of
    # `cidx repos sync-status`).
    @app.get("/api/repos/sync-status")
    def get_all_repository_sync_status(
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Return REAL sync status for all of the current user's activated
        repositories in one call (Bug #1743).

        Reuses ActivatedRepoManager.compute_sync_status() per repo -- the
        same computation backing GET /api/repos/{user_alias}/sync-status
        (Bug #1740) -- so there is no duplicated sync-status logic.

        Returns:
            JSON dict mapping user_alias -> {current_branch, sync_status,
            last_sync_time, has_conflicts, conflict_details}. A repo whose
            status cannot be computed (e.g. a race with deactivation, or
            any other unexpected failure) is omitted rather than failing
            the whole request.
        """
        arm = activated_repo_manager
        repos = arm.list_activated_repositories(current_user.username)
        # One access lookup per request: an activation whose source grants
        # the caller no longer holds is omitted (never computed).
        access = repo_access_http.activation_access(
            _access_service(), current_user.username
        )

        result: Dict[str, Any] = {}
        for repo in repos:
            alias = repo.get("user_alias")
            if not alias or not access.allows(alias):
                continue
            try:
                status_info = arm.compute_sync_status(current_user.username, alias)
            except Exception as e:
                logger.warning(
                    "Skipping repo '%s' for user '%s' in bulk sync-status: %s",
                    alias,
                    current_user.username,
                    e,
                )
                continue
            result[alias] = {
                "current_branch": status_info["current_branch"],
                "sync_status": status_info["sync_status"],
                "last_sync_time": status_info["last_sync_time"],
                "has_conflicts": status_info["has_conflicts"],
                "conflict_details": status_info["conflict_details"],
            }

        return result

    # Repository Information Endpoint (Story 6) - generic route MUST be last
    @app.get("/api/repos/{user_alias}")
    def get_repository_info(
        user_alias: str,
        branches: Optional[bool] = Query(
            False, description="Include branch information"
        ),
        health: Optional[bool] = Query(False, description="Include health monitoring"),
        activity: Optional[bool] = Query(
            False, description="Include activity tracking"
        ),
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Get comprehensive repository information with optional detailed sections.

        Supports query parameters for selective information retrieval:
        - ?branches=true: Include detailed branch information
        - ?health=true: Include health monitoring information
        - ?activity=true: Include activity tracking information

        Following CLAUDE.md Foundation #1: No mocks - real repository data.
        """
        try:
            # Validate user_alias format
            if not user_alias or not user_alias.strip():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Repository alias cannot be empty",
                )

            cleaned_alias = user_alias.strip()
            _enforce_activation_access(current_user.username, cleaned_alias)

            # Check if repository exists in user's activated repositories
            activated_repos = activated_repo_manager.list_activated_repositories(
                current_user.username
            )

            repo_found = None
            for repo in activated_repos:
                if repo["user_alias"] == cleaned_alias:
                    repo_found = repo
                    break

            if not repo_found:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Repository '{cleaned_alias}' not found or not activated",
                )

            # Get repository path
            repo_path = activated_repo_manager.get_activated_repo_path(
                current_user.username, cleaned_alias
            )

            # Build basic repository information
            result = {
                "alias": cleaned_alias,
                "git_url": repo_found.get("git_url", ""),
                "activation_date": repo_found.get("activation_date", ""),
                "sync_status": repo_found.get("sync_status", "unknown"),
                "last_sync": repo_found.get("last_sync"),
                "golden_repository": repo_found.get("golden_repository", ""),
            }

            # Get current branch
            try:
                current_branch = activated_repo_manager.get_current_branch(
                    current_user.username, cleaned_alias
                )
                result["current_branch"] = current_branch
            except Exception:
                from code_indexer.server.startup.content_backend_wiring import (
                    is_content_seam_delegated,
                )

                if is_content_seam_delegated():
                    # delegated Git backend failed: the route's 500, never "unknown".
                    raise
                result["current_branch"] = "unknown"

            # Add basic status information
            result["container_status"] = "unknown"
            result["index_status"] = "unknown"
            result["query_ready"] = False

            # Add storage information
            storage_info = {}
            copy_source = delegated_copy_source(repo_path)
            if copy_source is not None:
                # Content seam: the copy is on delegated content backend, its index state
                # on this pod. A backend failure is the route's 500, never 0.
                storage_info = storage_info_mb(copy_source, repo_path)
            elif os.path.exists(repo_path):
                try:
                    # Calculate repository size
                    total_size = 0
                    for root, dirs, files in os.walk(repo_path):
                        if ".git" in dirs:
                            dirs.remove(".git")
                        for file in files:
                            if not file.startswith("."):
                                file_path = os.path.join(root, file)
                                try:
                                    total_size += os.path.getsize(file_path)
                                except (OSError, IOError):
                                    continue

                    storage_info["disk_usage_mb"] = round(total_size / (1024 * 1024), 2)

                    # Calculate index size if exists
                    index_path = os.path.join(repo_path, ".code-indexer")
                    if os.path.exists(index_path):
                        index_size = 0
                        for root, dirs, files in os.walk(index_path):
                            for file in files:
                                try:
                                    index_size += os.path.getsize(
                                        os.path.join(root, file)
                                    )
                                except (OSError, IOError):
                                    continue
                        storage_info["index_size_mb"] = round(
                            index_size / (1024 * 1024), 2
                        )
                except Exception as exc:
                    logger.warning(
                        "get_repository_info: swallowed %s: %s",
                        type(exc).__name__,
                        exc,
                        exc_info=True,
                    )
                    storage_info["disk_usage_mb"] = 0
                    storage_info["index_size_mb"] = 0

            result["storage_info"] = storage_info

            # Add detailed sections based on query parameters
            if branches:
                try:
                    branch_info = activated_repo_manager.list_repository_branches(
                        current_user.username, cleaned_alias
                    )

                    # Format branches for client
                    formatted_branches = []
                    for branch_name in branch_info.get("branches", []):
                        is_current = branch_name == result.get("current_branch")
                        formatted_branches.append(
                            {
                                "name": branch_name,
                                "is_current": is_current,
                                "last_commit": {
                                    "message": "commit message unavailable",
                                    "timestamp": "unknown",
                                    "author": "unknown",
                                },
                            }
                        )

                    result["branches"] = formatted_branches
                except Exception as exc:
                    from code_indexer.server.startup.content_backend_wiring import (
                        is_content_seam_delegated,
                    )

                    if is_content_seam_delegated():
                        # delegated Git backend failed: the route's 500, never no branches.
                        raise
                    logger.warning(
                        "get_repository_info: swallowed %s: %s",
                        type(exc).__name__,
                        exc,
                        exc_info=True,
                    )
                    result["branches"] = []

            if health:
                health_info: Dict[str, Any] = {
                    "container_status": "unknown",
                    "services": {},
                    "index_status": "unknown",
                    "query_ready": False,
                    "storage": storage_info,
                    "issues": [],
                    "recommendations": [],
                }

                # Container status check removed (Story #506: container management deprecated)
                # Filesystem backend is always ready.
                # Bug #1690: delegated to the standalone
                # _check_filesystem_backend_health() helper, which verifies
                # the resolved config genuinely describes repo_path itself
                # before trusting it (see the helper's own docstring). The
                # helper already wraps its own body in try/except and never
                # raises; this outer try/except is a defensive belt so the
                # route handler stays resilient even if that contract ever
                # changes.
                try:
                    fs_health = _check_filesystem_backend_health(repo_path)
                    health_info["container_status"] = fs_health["container_status"]
                    health_info["query_ready"] = fs_health["query_ready"]
                    health_info["services"].update(fs_health["services"])
                    health_info["issues"].extend(fs_health["issues"])
                    health_info["recommendations"].extend(fs_health["recommendations"])
                except Exception:
                    logger.warning(
                        "Unexpected failure computing filesystem backend health for %s",
                        repo_path,
                        exc_info=True,
                    )
                    health_info["issues"].append("Unable to determine container status")

                result["health"] = health_info

            if activity:
                activity_info: Dict[str, Any] = {
                    "recent_commits": [],
                    "sync_history": [],
                    "query_activity": {"recent_queries": 0, "last_query": None},
                    "branch_operations": [],
                }

                # Try to get real git commit history
                if copy_source is not None:
                    # Git seam: delegated Git backend holds the copy. Its failure is the
                    # route's 500, never an empty history.
                    activity_info["recent_commits"] = [
                        {
                            "commit_hash": commit_hash,
                            "message": message,
                            "author": "unknown",
                            "timestamp": "unknown",
                        }
                        for commit_hash, message in recent_commits(repo_path, 5)
                    ]
                else:
                    try:
                        import subprocess

                        git_log = subprocess.run(
                            ["git", "log", "--oneline", "-5"],
                            cwd=repo_path,
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )

                        if git_log.returncode == 0:
                            for line in git_log.stdout.strip().split("\n"):
                                if line.strip():
                                    parts = line.split(" ", 1)
                                    if len(parts) >= 2:
                                        commit_hash = parts[0]
                                        message = parts[1]
                                        activity_info["recent_commits"].append(
                                            {
                                                "commit_hash": commit_hash,
                                                "message": message,
                                                "author": "unknown",
                                                "timestamp": "unknown",
                                            }
                                        )
                    except Exception as exc:
                        logger.warning(
                            "get_repository_info: swallowed %s: %s",
                            type(exc).__name__,
                            exc,
                            exc_info=True,
                        )
                        pass  # Git history unavailable

                # Add sync history from repository metadata
                if repo_found.get("last_sync"):
                    activity_info["sync_history"].append(
                        {
                            "timestamp": repo_found["last_sync"],
                            "status": "success",
                            "changes": "sync details unavailable",
                        }
                    )

                result["activity"] = activity_info

            return result

        except HTTPException:
            raise
        except Exception as e:
            logging.error(f"Failed to get repository info for {user_alias}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to retrieve repository information: {str(e)}",
            )

    @app.get("/api/repos/{user_alias}/files")
    def list_repository_files(
        user_alias: str,
        path: Optional[str] = Query(None, description="Subdirectory path to list"),
        recursive: bool = Query(
            False,
            description="Walk the full subtree in one response instead of one level",
        ),
        max_depth: Optional[int] = Query(
            None,
            ge=1,
            description="When recursive, limit descent to this many levels below path",
        ),
        limit: int = Query(
            10000,
            ge=1,
            le=100000,
            description="When recursive, cap total entries returned (sets truncated)",
        ),
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        List files in an activated repository.

        By default lists a single directory level (root, or ``path``). With
        ``recursive=true`` the whole subtree is returned in ONE response, which
        avoids the thousands of sequential per-directory calls a client would
        otherwise need to build a tree (a 12k-directory repo took ~59s that way).

        Args:
            user_alias: User's alias for the repository
            path: Optional relative subdirectory to scope the listing
            recursive: Return the full subtree in one response
            max_depth: When recursive, max levels to descend (None = unlimited)
            limit: When recursive, max entries before truncating
            current_user: Current authenticated user

        Returns:
            JSON dict with ``files`` list; each item has name, path, type, size.
            When ``recursive`` is set, also returns ``truncated`` (bool) and
            ``count`` (int).

        Raises:
            HTTPException 400: path escapes repo root (traversal) or is not a directory
            HTTPException 404: alias not activated, or scoped path does not exist
            HTTPException 500: unexpected filesystem error during scan
        """
        _enforce_activation_access(current_user.username, user_alias)
        arm = activated_repo_manager
        metadata = arm._load_metadata(current_user.username, user_alias)
        if metadata is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Repository '{user_alias}' not found or not activated",
            )

        repo_path = Path(arm.get_activated_repo_path(current_user.username, user_alias))
        copy_source = delegated_copy_source(repo_path)
        if copy_source is not None:
            # Content seam: the copy is on delegated content backend, listed from its
            # manifest. Confinement is lexical (nothing here to resolve).
            try:
                rel_dir = confine_relative_path(path) if path else ""
            except PermissionError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid path: must be a relative path within the repository",
                )
            # Judged as the local walk below is: a directory the caller may
            # not see is a missing path, and every entry is filtered.
            seam_access = judge_app_request(
                app.state, user_alias, str(repo_path), current_user.username, arm
            )
            if not seam_access.lists(rel_dir, True):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Path '{path}' does not exist in repository '{user_alias}'",
                )
            try:
                return list_copy_directory(
                    copy_source,
                    rel_dir,
                    recursive=recursive,
                    max_depth=max_depth,
                    limit=limit,
                    lists=seam_access.lists,
                )
            except CopyPathError as e:
                if e.kind == "missing":
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Path '{path}' does not exist in repository '{user_alias}'",
                    )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Path '{path}' is not a directory",
                )
            except CopyContentUnavailableError as e:
                logger.error("Failed to list files for %s: %s", user_alias, e)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"Failed to list files: {str(e)}",
                )
        repo_resolved = repo_path.resolve()
        scan_root = (repo_path / path).resolve() if path else repo_resolved

        # Reject any path that escapes the repository root
        try:
            scan_root.relative_to(repo_resolved)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid path: must be a relative path within the repository",
            )

        access = judge_app_request(
            app.state, user_alias, str(repo_path), current_user.username, arm
        )
        base = scan_root.relative_to(repo_resolved)
        # A path inside .git, or one the caller may not see, is a missing path.
        if (
            has_git_segment(base.parts)
            or not access.lists(base.as_posix(), True)
            or not scan_root.exists()
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Path '{path}' does not exist in repository '{user_alias}'",
            )

        if not scan_root.is_dir():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Path '{path}' is not a directory",
            )

        def _listable(candidate: Path) -> bool:
            # A symlink is listed only when it resolves inside the repository
            # and outside its .git -- the same rule every file read applies.
            rel = candidate.relative_to(repo_resolved).as_posix()
            return (
                not candidate.is_symlink()
                or is_readable_within_root(candidate, repo_resolved)
            ) and access.lists(rel, candidate.is_dir())

        try:
            if not recursive:
                entries = []
                with os.scandir(scan_root) as it:
                    for entry in it:
                        if has_git_segment((entry.name,)) or not _listable(
                            Path(entry.path)
                        ):
                            continue
                        rel = Path(entry.path).relative_to(repo_resolved)
                        entries.append(
                            {
                                "name": entry.name,
                                "path": str(rel),
                                "type": "dir" if entry.is_dir() else "file",
                                "size": entry.stat().st_size if entry.is_file() else 0,
                            }
                        )
                return {"files": entries}

            # Recursive: walk the subtree once, depth-bounded and count-capped.
            entries = []
            truncated = False
            base_depth = len(scan_root.parts)
            # topdown so we can prune directories in-place at max_depth and stop
            # descending once the entry cap is hit; followlinks=False avoids
            # cycles and escaping the repo via symlinks.
            for dirpath, dirnames, filenames in os.walk(scan_root, followlinks=False):
                current = Path(dirpath)
                # The repository's .git is neither listed nor descended into,
                # nor is any symlink resolving into it.
                dirnames[:] = [
                    d
                    for d in dirnames
                    if not has_git_segment((d,)) and _listable(current / d)
                ]
                filenames = [
                    f
                    for f in filenames
                    if not has_git_segment((f,)) and _listable(current / f)
                ]
                # depth of this directory relative to scan_root (root == 0); its
                # children sit at depth+1. Skip emitting a directory's children
                # once they would exceed max_depth, and prune descent so os.walk
                # does not visit levels we would only discard.
                depth = len(current.parts) - base_depth
                if max_depth is not None and depth >= max_depth:
                    dirnames[:] = []
                    continue
                for name in sorted(dirnames):  # sorted -> deterministic output
                    if len(entries) >= limit:
                        truncated = True
                        break
                    rel = (current / name).relative_to(repo_resolved)
                    entries.append(
                        {"name": name, "path": str(rel), "type": "dir", "size": 0}
                    )
                if truncated:
                    break
                for name in sorted(filenames):
                    if len(entries) >= limit:
                        truncated = True
                        break
                    fp = current / name
                    try:
                        size = fp.stat().st_size
                    except OSError:
                        size = 0
                    rel = fp.relative_to(repo_resolved)
                    entries.append(
                        {"name": name, "path": str(rel), "type": "file", "size": size}
                    )
                if truncated:
                    break
                # We have listed this directory's immediate children; if they are
                # at the depth ceiling, do not descend into them.
                if max_depth is not None and depth + 1 >= max_depth:
                    dirnames[:] = []
            return {"files": entries, "count": len(entries), "truncated": truncated}

        except OSError as e:
            logger.error(
                "Failed to list files for %s at %s: %s", user_alias, scan_root, e
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to list files: {str(e)}",
            )

    @app.get("/api/repos/{user_alias}/sync-status")
    def get_repository_sync_status(
        user_alias: str,
        current_user: dependencies.User = Depends(dependencies.get_current_user),
    ):
        """
        Return REAL sync status for an activated repository (Bug #1740).

        Backed by ActivatedRepoManager.compute_sync_status(), a git-based
        comparison between the activated repo's HEAD and its golden
        repository's HEAD on the tracked branch (plus real merge-conflict
        detection). Previously this read metadata.get("sync_status"), a
        key nothing in the codebase ever wrote, so it always fell through
        to a hardcoded "synced" default regardless of actual state.

        Returns:
            JSON dict with current_branch, sync_status, last_sync_time,
            has_conflicts, conflict_details.

        Raises:
            HTTPException 404: alias not activated or not found
            HTTPException 500: sync status could not be computed for any
                other reason
        """
        _enforce_activation_access(current_user.username, user_alias)
        arm = activated_repo_manager
        try:
            result = arm.compute_sync_status(current_user.username, user_alias)
        except ActivatedRepoError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Repository '{user_alias}' not found or not activated",
            )
        except Exception as e:
            logger.warning(
                "Failed to compute sync status for '%s'/'%s': %s",
                current_user.username,
                user_alias,
                e,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to compute sync status: {str(e)}",
            )

        return {
            "current_branch": result["current_branch"],
            "sync_status": result["sync_status"],
            "last_sync_time": result["last_sync_time"],
            "has_conflicts": result["has_conflicts"],
            "conflict_details": result["conflict_details"],
        }
