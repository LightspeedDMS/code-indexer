from typing import List

from code_indexer.server.managers.composite_file_listing import (
    list_composite_components,
)
from code_indexer.server.models.activated_repository import ActivatedRepository
from code_indexer.server.models.composite_file_models import FileInfo
from code_indexer.server.services.cidx_meta_access.file_doors import (
    UNRESTRICTED,
    visible_composite_entries,
)


def visible_listing(
    repo: ActivatedRepository, path: str = "", recursive: bool = False
) -> List[FileInfo]:
    return visible_composite_entries(
        list_composite_components(repo, path, recursive), lambda _name: UNRESTRICTED
    )
