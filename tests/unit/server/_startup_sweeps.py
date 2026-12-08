"""Opt a real-app unit test out of startup work that spawns real processes."""

from __future__ import annotations

import json
from pathlib import Path


def disable_startup_fts_sweep(data_dir: Path) -> None:
    """Write *data_dir*'s bootstrap ``config.json`` with the FTS backfill
    sweep disabled: its startup tick builds missing FTS indexes with a real
    ``cidx index`` process, which the unit lanes refuse."""
    # ^ hazard dropping enabled_features => startup migration loads every installed add-on; see server/startup/enabled_features_migration.py
    (data_dir / "config.json").write_text(
        json.dumps(
            {"fts_backfill_sweep_config": {"enabled": False}, "enabled_features": []}
        ),
        encoding="utf-8",
    )
