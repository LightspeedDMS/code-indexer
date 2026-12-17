"""THE per-provider indexing metadata file of a repository: used by
`cidx index` (every provider) and the server's watch (#2093)."""

import shutil
from pathlib import Path
from typing import Optional

# ^ see src/code_indexer/daemon/service.py; the daemon writes this file, standalone `cidx index` the provider file
_BARE_FILE_NAME = "metadata.json"


def _provider_file(config_dir: Path, provider_name: str) -> Path:
    return config_dir / f"metadata-{provider_name}.json"


def provider_metadata_path(config_dir: Path, provider_name: str) -> Path:
    """Return per-provider metadata path with backward-compat migration.

    Returns config_dir / f"metadata-{provider_name}.json".

    Migration for voyage-ai: if metadata-voyage-ai.json does not exist but
    metadata.json does, the legacy file is copied (byte-for-byte) to the
    provider path so existing incremental state is preserved. New
    providers always receive a fresh metadata file, which forces a full
    index on first use.

    The copy carries the legacy status unchanged (Bug #1624 reverted,
    Story #2121): a stored in_progress/failed status routes the next run to
    a reconcile of the store against disk, so normalizing it would skip
    that recovery.
    """
    provider_metadata = _provider_file(config_dir, provider_name)
    if provider_metadata.exists():
        return provider_metadata

    legacy_metadata = config_dir / _BARE_FILE_NAME
    if provider_name == "voyage-ai" and legacy_metadata.exists():
        shutil.copy2(str(legacy_metadata), str(provider_metadata))
        return provider_metadata

    return provider_metadata


def last_run_metadata_path(config_dir: Path, provider_name: str) -> Optional[Path]:
    # ^ order provider file before bare file; `>` keeps the first on an mtime tie, which the copy2 migration creates
    candidates = (
        _provider_file(config_dir, provider_name),
        config_dir / _BARE_FILE_NAME,
    )
    newest: Optional[Path] = None
    newest_mtime_ns = 0
    for path in candidates:
        try:
            mtime_ns = path.stat().st_mtime_ns
        except FileNotFoundError:
            continue
        if newest is None or mtime_ns > newest_mtime_ns:
            newest, newest_mtime_ns = path, mtime_ns
    return newest
