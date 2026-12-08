"""
Git synchronization and pull operations for CIDX Server.
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .git_sync_executor import GitSyncExecutor, GitSyncResult, GitSyncError

__all__ = [
    "GitSyncExecutor",
    "GitSyncResult",
    "GitSyncError",
]


def __getattr__(name: str) -> object:
    if name in __all__:
        return getattr(import_module(".git_sync_executor", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
