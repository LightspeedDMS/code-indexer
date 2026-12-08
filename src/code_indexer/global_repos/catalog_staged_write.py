"""Put a cidx-meta catalog file in place atomically.

The content is staged in a temp file in ``STAGING_DIR_NAME``, a hidden
sibling of the catalog root (same filesystem, outside the catalog tree),
fsync'd, then moved over the destination with ``os.replace``: a snapshot
copy or the backup sync's ``git add -A`` of the catalog sees the previous
file or the new one, never a partial file and never a temp file.
"""

from __future__ import annotations

import logging
import os
import stat
import tempfile
import time
from pathlib import Path
from typing import NamedTuple, Optional, Tuple, Union

from code_indexer.utils.file_locking import nfs_safe_link_exclusive

logger = logging.getLogger(__name__)

#: Hidden staging directory beside the real catalog root (same filesystem,
#: outside the catalog tree) for catalog temp files.
STAGING_DIR_NAME = ".cidx-meta-staging"
#: A staging temp file older than this was left by a crashed writer.
STALE_STAGING_SECONDS = 15 * 60
#: Names the description fact-check input staged here
#: (``.<alias>.verify.<random>.md``, written by meta_description_hook).
VERIFY_TEMP_MARKER = ".verify."
# ^ why one verification pass is bounded by the dependency-map pass timeout (default 600 s), so a day exceeds any realistic pass; sweeping a live input only degrades that pass to unverified content
STALE_VERIFY_SECONDS = 24 * 60 * 60
#: Descriptions and X-Ray patterns: a snapshot copy made as another OS user
#: must be able to read them.
SHARED_CATALOG_FILE_MODE = 0o644


def _sweep_stale_staging(staging_dir: Path) -> None:
    """Remove a crashed writer's leftovers: staging temp files (``.*.tmp``)
    older than ``STALE_STAGING_SECONDS`` and fact-check inputs
    (``.*.verify.*.md``) older than ``STALE_VERIFY_SECONDS``. Only the
    staging directory is scanned (the destination lives in the catalog), and
    a file another writer removes concurrently is tolerated. Cleanup never
    blocks the write: any other filesystem error ends the sweep with a
    WARNING."""
    now = time.time()
    try:
        with os.scandir(staging_dir) as entries:
            for entry in entries:
                name = entry.name
                if not name.startswith("."):
                    continue
                if name.endswith(".tmp"):
                    cutoff = now - STALE_STAGING_SECONDS
                elif VERIFY_TEMP_MARKER in name and name.endswith(".md"):
                    cutoff = now - STALE_VERIFY_SECONDS
                else:
                    continue
                try:
                    if entry.is_file(follow_symlinks=False) and (
                        entry.stat(follow_symlinks=False).st_mtime < cutoff
                    ):
                        os.unlink(entry.path)
                        logger.info("Removed stale catalog staging file %s", entry.path)
                except FileNotFoundError:
                    continue
    except OSError as exc:
        logger.warning(
            "Catalog staging sweep of %s stopped (%s: %s); the write proceeds",
            staging_dir,
            type(exc).__name__,
            getattr(exc, "filename", None) or staging_dir,
        )


def _drop_staged_name(tmp_path: str) -> None:
    """Remove the staged name of a file already linked into the catalog."""
    try:
        os.unlink(tmp_path)
    except OSError as exc:
        # ^ why the target is in place; the staging sweep removes the leftover
        logger.debug("write_catalog_file: staged name not removed: %s", exc)


class CatalogPublish(NamedTuple):
    """*durable*: the directory was fsync'd too; *identity*: (st_dev,
    st_ino) of the published file, taken from the staged file itself."""

    durable: bool
    identity: Tuple[int, int]


def regular_catalog_file_identity(path: Path) -> Optional[Tuple[int, int]]:
    """(st_dev, st_ino) of *path* when it is a regular file, else None."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino


def write_catalog_file(
    catalog_root: Path,
    target_path: Path,
    content: Union[str, bytes],
    *,
    mode: int,
    exclusive: bool = False,
) -> bool:
    """Stage *content* outside *catalog_root*, fsync, and move it over
    *target_path* (a file inside the catalog; missing parents are created)
    with exactly *mode* -- each writer states its own, e.g. owner-only for
    memories, SHARED_CATALOG_FILE_MODE for descriptions and X-Ray patterns.
    With *exclusive* the file is linked in instead and never replaces an
    existing target: FileExistsError is raised and nothing is written.

    Returns False when the content is in place but its directory could not
    be fsync'd (logged): the caller then owes the refresh. Any failure before
    the move removes the temp file and propagates."""
    return publish_catalog_file(
        catalog_root, target_path, content, mode=mode, exclusive=exclusive
    ).durable


def publish_catalog_file(
    catalog_root: Path,
    target_path: Path,
    content: Union[str, bytes],
    *,
    mode: int,
    exclusive: bool = False,
) -> CatalogPublish:
    """``write_catalog_file``, also returning the published file's identity."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_dir = Path(os.path.realpath(target_path.parent))
    staging_dir = Path(os.path.realpath(catalog_root)).parent / STAGING_DIR_NAME
    staging_dir.mkdir(exist_ok=True)
    _sweep_stale_staging(staging_dir)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(staging_dir), prefix=f".{target_path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            # ^ invariant the mode is set before the move, so the file never appears wider
            os.fchmod(fh.fileno(), mode)
            fh.write(content.encode("utf-8") if isinstance(content, str) else content)
            fh.flush()
            os.fsync(fh.fileno())
            staged = os.fstat(fh.fileno())
        identity = (staged.st_dev, staged.st_ino)
        if exclusive:
            nfs_safe_link_exclusive(tmp_path, str(target_dir / target_path.name))
            _drop_staged_name(tmp_path)
        else:
            os.replace(tmp_path, str(target_dir / target_path.name))
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError as cleanup_exc:
            logger.debug(
                "write_catalog_file: temp file cleanup failed (non-fatal, the "
                "original exception propagates): %s",
                cleanup_exc,
            )
        raise
    try:
        dir_fd = os.open(str(target_dir), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        logger.warning(
            "Catalog file %s is in place but %s could not be fsync'd (%s: %s); "
            "the refresh is owed to the debouncer",
            target_path.name,
            target_dir,
            type(exc).__name__,
            exc,
        )
        return CatalogPublish(False, identity)
    return CatalogPublish(True, identity)
