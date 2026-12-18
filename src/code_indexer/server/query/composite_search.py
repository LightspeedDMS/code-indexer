from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ...proxy.config_manager import InvalidRepositoryError, ProxyConfigManager
from ...services.multi_index_query_service import MultiIndexQueryTimeoutError
from ...storage.shared.id_mapping_cache import recording_label_map_reads
from ..models.query import SemanticQueryRequest
from ..repositories.activated_repo_manager import ActivatedRepoError
from ..services.cidx_meta_access.catalog_fulltext import InvalidFTSQuery
from ..services.composite_content import composite_seam_source, plain_member_names
from ..services.searched_scope import TargetOutcome, searching_target
from .filtered_search import extension_budget_spent
from .semantic_query_manager import (
    CompositeMemberError,
    InvalidFullTextQueryError,
    QueryResult,
    SearchFailedError,
    SearchParameterError,
    SearchRequestError,
    SemanticQueryManager,
)

# ^ coupled path:src/code_indexer/server/query/semantic_query_manager.py:_search_single_repository; same keyword arguments
MemberSearch = Callable[..., List[QueryResult]]

COMPOSITE_TEMPORAL_REFUSAL = (
    "Temporal queries are not supported for composite repositories"
)


def refuse_temporal_for_registration(registration: Any) -> None:
    if isinstance(registration, Mapping) and registration.get("is_composite"):
        raise SearchRequestError(COMPOSITE_TEMPORAL_REFUSAL)


def refuse_composite_temporal(
    alias: Any,
    username: str,
    activated_repo_manager: Optional[Any],
    *,
    global_suffix_names_activation: bool,
) -> None:
    if activated_repo_manager is None or not isinstance(alias, str):
        return
    # ^ coupled global_suffix_names_activation with src/code_indexer/server/routers/inline_query.py:_resolve_temporal_repo_path_rest; sync -global => global repo
    # ^ why async_query checks -global; query_user_repositories matches activations by literal alias
    if alias.endswith("-global") and not global_suffix_names_activation:
        return
    # ^ why registration, not index config.json or get_repository; a cold delegated pod holds no config, get_repository reads the member list
    try:
        registration = activated_repo_manager.registration(username, alias)
    # ^ why catch ActivatedRepoError, not a name pre-filter; _safe_user_scoped_path containment decides => .trash, team/composite are activations
    except ActivatedRepoError:
        return
    refuse_temporal_for_registration(registration)


def search_composite_members(
    search_member: MemberSearch,
    composite_path: Path,
    repository_alias: str,
    *,
    is_composite: Callable[[Path], bool],
    limit: int,
    search_mode: str,
    temporal: bool,
    extension_deadline: Optional[float] = None,
    **request: Any,
) -> List[QueryResult]:
    if temporal:
        raise SearchRequestError(COMPOSITE_TEMPORAL_REFUSAL)
    ranked: List[Tuple[float, int, int, QueryResult]] = []
    # ^ why serial members, not a pool; a member search waits on the shared query executor => nested waits can deadlock
    for order, (member, member_path) in enumerate(
        _members(composite_path, repository_alias, is_composite)
    ):
        if extension_budget_spent(extension_deadline):
            raise TimeoutError(
                f"Composite member '{member}' was not searched: "
                "the extension filter's time budget is spent"
            )
        rows = _search_one(
            search_member,
            member,
            member_path,
            limit=limit,
            search_mode=search_mode,
            extension_deadline=extension_deadline,
            **request,
        )
        for rank, row in enumerate(rows):
            labelled = dataclasses.replace(
                row,
                file_path=f"{member}/{row.file_path}",
                repository_alias=repository_alias,
                source_repo=member,
            )
            ranked.append((-row.similarity_score, rank, order, labelled))
    # ^ why score then rank then member order, not score alone; full-text scores are rank-based => every member ties
    ranked.sort(key=lambda entry: entry[:3])
    return [row for _, _, _, row in ranked[:limit]]


def composite_fulltext_rows(
    manager: SemanticQueryManager,
    request: SemanticQueryRequest,
    username: str,
    extension_deadline: Optional[float],
) -> List[Dict[str, Any]]:
    try:
        answer = manager.query_user_repositories(
            username=username,
            query_text=request.query_text,
            repository_alias=request.repository_alias,
            limit=request.limit,
            search_mode="fts",
            file_extensions=request.file_extensions,
            language=request.language,
            exclude_language=request.exclude_language,
            path_filter=request.path_filter,
            exclude_path=request.exclude_path,
            case_sensitive=request.case_sensitive,
            fuzzy=request.fuzzy,
            edit_distance=request.edit_distance,
            snippet_lines=request.snippet_lines,
            regex=request.regex,
            time_range=request.time_range,
            time_range_all=request.time_range_all,
            at_commit=request.at_commit,
            diff_type=request.diff_type,
            author=request.author,
            chunk_type=request.chunk_type,
            extension_deadline=extension_deadline,
        )
    except SearchParameterError as e:
        if isinstance(e.__cause__, InvalidFullTextQueryError):
            raise InvalidFTSQuery(str(e)) from e
        raise
    return [
        {
            "path": row["file_path"],
            "line_start": row["line_number"],
            "line_end": row["line_number"],
            "snippet": row["code_snippet"],
            "language": Path(row["file_path"]).suffix.lstrip(".") or "txt",
        }
        for row in answer["results"]
    ]


def _members(
    composite_path: Path, repository_alias: str, is_composite: Callable[[Path], bool]
) -> List[Tuple[str, Path]]:
    proxy = ProxyConfigManager(composite_path)
    try:
        config = proxy.load_config()
    except Exception as e:
        raise SearchFailedError(
            f"The configuration of composite repository '{repository_alias}' "
            "cannot be read"
        ) from e
    listed = config.discovered_repos
    if not listed:
        raise SearchFailedError(
            f"Composite repository '{repository_alias}' has no member repositories"
        )
    # ^ security rejected name may be a disk path => logged by plain_member_names, never in the error text
    names = plain_member_names(listed, composite_path)
    if not all(_is_or_is_inside_a_member(entry, names) for entry in listed):
        raise CompositeMemberError(
            f"Composite repository '{repository_alias}' lists a member that is "
            "not a plain name"
        )
    files_on_this_pod = composite_seam_source(composite_path) is None
    members = []
    for member in names:
        member_path = composite_path / member
        try:
            # ^ external delegated content: only <member>/.code-indexer is on this pod; both checks stat the member
            if files_on_this_pod:
                proxy.validate_repositories(
                    config.model_copy(update={"discovered_repos": [member]})
                )
                # ^ security validate_repositories compares path text; composite-other passes for composite
                if composite_path.resolve() not in member_path.resolve().parents:
                    raise InvalidRepositoryError("member is outside the composite")
            nested = is_composite(member_path)
        except (InvalidRepositoryError, ValueError) as e:
            raise CompositeMemberError(
                f"Composite member '{member}' is not a usable repository"
            ) from e
        # ^ invariant a member is never a composite => the search recursion ends at depth one
        if nested:
            raise CompositeMemberError(
                f"Composite member '{member}' is itself a composite"
            )
        members.append((member, member_path))
    return members


def _is_or_is_inside_a_member(entry: str, names: List[str]) -> bool:
    # ^ external ProxyInitializer.discover_repositories also lists an indexed directory inside a member; the member's own index covers it
    # ^ security split the raw text, not Path.parts; Path drops "." and empty parts
    parts = entry.split("/")
    return parts[0] in names and not {"", ".", ".."}.intersection(parts)


def _search_one(
    search_member: MemberSearch,
    member: str,
    member_path: Path,
    *,
    search_mode: str,
    **request: Any,
) -> List[QueryResult]:
    completeness: Dict[str, Any] = {}
    try:
        with searching_target() as target, recording_label_map_reads():
            rows = search_member(
                repo_path=str(member_path),
                repository_alias=member,
                search_mode=search_mode,
                is_composite_member=True,
                _provider_completeness_out=completeness,
                **request,
            )
    except SearchParameterError:
        raise
    except InvalidFullTextQueryError as e:
        raise SearchParameterError(str(e)) from e
    except SearchRequestError as e:
        raise CompositeMemberError(f"Composite member '{member}': {e}") from e
    except MultiIndexQueryTimeoutError as e:
        indexes = [f"{member}/{index_type}" for index_type in e.index_types]
        raise MultiIndexQueryTimeoutError(indexes, e.timeout_seconds) from e
    except TimeoutError as e:
        raise TimeoutError(f"Composite member '{member}' timed out: {e}") from e
    except Exception as e:
        if completeness.get("completeness") == "providers_unavailable":
            raise CompositeMemberError(
                f"Composite member '{member}': no embedding provider answered"
            ) from e
        raise SearchFailedError(
            f"Composite member '{member}' could not be searched: {e}"
        ) from e
    if _semantic_index_missing(target, search_mode):
        raise CompositeMemberError(
            f"Composite member '{member}': no semantic index could be searched. "
            "Either it is not built or cannot be read (run 'cidx index' in the "
            "repository) or its embedding provider failed."
        )
    return rows


def _semantic_index_missing(target: TargetOutcome, search_mode: str) -> bool:
    if target.skipped:
        return True
    if search_mode == "fts" and not target.searched_indexes:
        return False
    return not any(can_answer() for can_answer in target.searched_indexes)
