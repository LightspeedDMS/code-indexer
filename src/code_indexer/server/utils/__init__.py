"""
Server utility modules for CIDX Server.
"""

from typing import TYPE_CHECKING

from .jwt_secret_manager import JWTSecretManager
from .datetime_parser import DateTimeParser
from .config_manager import ServerConfigManager, ServerConfig

if TYPE_CHECKING:
    from .registry_factory import get_server_global_registry


__all__ = [
    "JWTSecretManager",
    "DateTimeParser",
    "ServerConfigManager",
    "ServerConfig",
    "get_server_global_registry",
]


def __getattr__(name: str) -> object:
    if name == "get_server_global_registry":
        from .registry_factory import get_server_global_registry

        return get_server_global_registry
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
