from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock

from code_indexer.server.repositories.activated_repo_manager import (
    ActivatedRepoManager,
)

TEMPORAL_PARAMETERS: List[Dict[str, Any]] = [
    {"time_range": "2024-01-01..2024-12-31"},
    {"time_range_all": True},
    {"at_commit": "abc1234"},
    {"diff_type": "added"},
    {"author": "Example"},
    {"chunk_type": "commit_diff"},
]


def temporal_parameter_id(parameter: Dict[str, Any]) -> str:
    return next(iter(parameter))


def completed_dispatch() -> Dict[str, Any]:
    return {
        "status": "completed",
        "job_id": "job-1",
        "results": [],
        "shards_completed": 1,
        "shards_total": 1,
        "unranked": True,
    }


def registered_composite_manager(tmp_path: Path, alias: str) -> ActivatedRepoManager:
    manager = ActivatedRepoManager(
        data_dir=str(tmp_path / "server-data"),
        golden_repo_manager=MagicMock(),
        background_job_manager=MagicMock(),
    )
    composite_path = Path(manager._safe_user_scoped_path("alice", alias))
    ActivatedRepoManager._create_composite_dir(composite_path, delegated=False)
    manager._save_metadata_file(
        "alice", alias, {"user_alias": alias, "is_composite": True}
    )
    return manager
