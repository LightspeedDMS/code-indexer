import logging
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from code_indexer.config import Config, ConfigManager
from code_indexer.server.query.semantic_query_manager import (
    SearchRepositoryNotFoundError,
)
from code_indexer.utils.index_store import index_root

if TYPE_CHECKING:
    from code_indexer.server.repositories.activated_repo_manager import (
        ActivatedRepoManager,
    )

logger = logging.getLogger(__name__)


# ^ security detail may hold server paths => log only; the error names only the caller's alias
def repository_not_found(
    alias: str, detail: object, *, level: int = logging.WARNING
) -> SearchRepositoryNotFoundError:
    logger.log(level, "Repository %r not found: %s", alias, detail)
    return SearchRepositoryNotFoundError(alias)


def load_repository_config(alias: str, repo_path: Path) -> Config:
    try:
        return ConfigManager.load_verified_config(repo_path)
    # ^ security any failure of this one load (decode, schema, I/O) => alias-only not-found; test:test_unknown_repository_fails_not_found_without_server_paths
    except Exception as exc:
        raise repository_not_found(alias, f"{type(exc).__name__}: {exc}") from exc


# ^ security config.json present but unloadable => alias-only not-found; absent => index skip; test:test_unusable_config_fails_not_found_before_any_provider
def unreadable_config_error(
    alias: str, repo_path: str
) -> Optional[SearchRepositoryNotFoundError]:
    if not (index_root(Path(repo_path)) / "config.json").exists():
        return None
    # ^ why the search's own cached load, not a second disk read; the primary search reads it next
    from code_indexer.server.services.search_service import _load_repo_config

    try:
        _load_repo_config(repo_path)
    except Exception as exc:
        return repository_not_found(alias, f"{type(exc).__name__}: {exc}")
    return None


# ^ why skip when delegated; a stateless pod has no local checkout and dispatch answers TEMPORAL_NOT_DELEGATED; test:test_delegated_backend_keeps_temporal_not_delegated
def require_served_repository_config(
    alias: str, repo_path: str, serve: Optional[Callable[[], None]] = None
) -> None:
    from code_indexer.server.services.temporal_live_dispatch import (
        temporal_search_delegated,
    )

    if temporal_search_delegated():
        return
    # ^ order serve before the config load; checkout/store errors propagate, never not-found; test:test_cold_published_activation_resolves_as_served
    if serve is not None:
        serve()
    load_repository_config(alias, Path(repo_path))


def require_activated_repository(
    activated_repo_manager: "ActivatedRepoManager",
    username: str,
    alias: str,
    repo_path: str,
) -> None:
    if not activated_repo_manager.user_has_activated_repo(username, alias):
        raise repository_not_found(
            alias, f"not activated for user {username!r}", level=logging.INFO
        )
    from code_indexer.server.services.activated_index_store import (
        serve_activated_index,
    )

    require_served_repository_config(
        alias,
        repo_path,
        serve=lambda: serve_activated_index(activated_repo_manager, username, alias),
    )
