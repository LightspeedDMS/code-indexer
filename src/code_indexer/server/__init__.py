"""
Multi-User CIDX Server Package

FastAPI-based server for multi-user semantic code search with role-based access control.
"""

from code_indexer.kernel import register_host_initializer

__all__: list[str] = []


def _install_kernel_hosts() -> None:
    # ^ why import kernel_wiring on demand, not at package import; updater bootstrap runs before path dependencies are installed
    from code_indexer.server.kernel_wiring import install_kernel_hosts

    install_kernel_hosts()


register_host_initializer(_install_kernel_hosts)
