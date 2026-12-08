from code_indexer.server.services.cidx_meta_access.visibility import unrestricted_caller
from tests.unit.server.services.test_golden_repo_writes_through_content_writer import (
    USER,
    _ADMIN_ACCESS,
)


def test_catalog_write_gate_recognizes_the_fixture_admin() -> None:
    assert unrestricted_caller(USER, _ADMIN_ACCESS)
