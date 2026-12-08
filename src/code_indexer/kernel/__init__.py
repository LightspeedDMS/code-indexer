"""Kernel interfaces that library and feature packages depend on instead of the server.

``seam_types`` re-exports seam Protocols and DTOs from ``cidx_sdk.seams``.
``capabilities`` holds the platform interfaces used by features. The server
registers the initializer for its hosts without importing the capabilities.
"""

from threading import Lock
from typing import Callable, Optional

_host_lock = Lock()
_host_initializer: Optional[Callable[[], None]] = None
_hosts_installed = False


def register_host_initializer(initialize: Callable[[], None]) -> None:
    global _host_initializer
    _host_initializer = initialize


def _load_hosts() -> None:
    global _hosts_installed
    initialize = _host_initializer
    if _hosts_installed or initialize is None:
        return
    with _host_lock:
        if not _hosts_installed:
            initialize()
            _hosts_installed = True
