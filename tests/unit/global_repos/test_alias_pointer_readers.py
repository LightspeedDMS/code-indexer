"""Alias pointer readers: lenient for alias management, strict for identity.

``AliasManager.read_alias`` (and ``read_alias_from_disk``) keep answering
None for a pointer they cannot read, as their callers expect. The strict
reader used to establish catalog identity answers None only when there is
no pointer file and raises for one that exists but cannot be used. Real
files on disk.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import pytest

from code_indexer.global_repos.alias_manager import (
    AliasManager,
    AliasPointerUnusable,
    read_alias_from_disk,
    read_alias_pointer_strict,
)

ALIAS = "example-repo-global"
UNREADABLE = ["[]", "{}", "{not json", "<dir>", "<dangling>"]
NON_STRING_TARGET = '{"target_path": ["x"]}'


def _aliases(tmp_path: Path, pointer: str) -> Path:
    aliases = tmp_path / "golden-repos" / "aliases"
    aliases.mkdir(parents=True)
    target = aliases / f"{ALIAS}.json"
    if pointer == "<dir>":
        target.mkdir()
    elif pointer == "<dangling>":
        target.symlink_to(aliases / "missing.json")
    else:
        target.write_text(pointer)
    return aliases


@pytest.mark.parametrize("pointer", UNREADABLE + [NON_STRING_TARGET])
def test_strict_reader_raises_for_a_pointer_that_cannot_be_used(
    tmp_path: Path, pointer: str
) -> None:
    aliases = _aliases(tmp_path, pointer)

    with pytest.raises(AliasPointerUnusable):
        read_alias_pointer_strict(aliases, ALIAS)


@pytest.mark.parametrize("pointer", UNREADABLE)
def test_alias_management_still_reads_an_unreadable_pointer_as_none(
    tmp_path: Path, pointer: str
) -> None:
    aliases = _aliases(tmp_path, pointer)

    assert AliasManager(str(aliases)).read_alias(ALIAS) is None
    assert read_alias_from_disk(aliases, ALIAS) is None


def test_missing_pointer_is_none_to_every_reader(tmp_path: Path) -> None:
    aliases = tmp_path / "golden-repos" / "aliases"

    assert read_alias_pointer_strict(aliases, ALIAS) is None
    assert read_alias_from_disk(aliases, ALIAS) is None
    assert not aliases.exists()
    assert AliasManager(str(aliases)).read_alias(ALIAS) is None


def test_valid_pointer_gives_its_target_to_every_reader(tmp_path: Path) -> None:
    aliases = _aliases(tmp_path, json.dumps({"target_path": "/srv/example"}))

    assert read_alias_pointer_strict(aliases, ALIAS) == "/srv/example"
    assert read_alias_from_disk(aliases, ALIAS) == "/srv/example"
    assert AliasManager(str(aliases)).read_alias(ALIAS) == "/srv/example"


@pytest.fixture(scope="module")
def registry_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from tests.utils.control_plane_metadata_fixtures import build_schema_template

    return build_schema_template(tmp_path_factory.mktemp("registry-template"))


def _registry_read(tmp_path: Path, template: Path, aliases: Path) -> Optional[str]:
    from code_indexer.global_repos.control_plane_metadata import ControlPlaneMetadata
    from tests.utils.control_plane_metadata_fixtures import (
        scoped_install,
        sqlite_backend_from_template,
    )

    backend = sqlite_backend_from_template(template, tmp_path)
    metadata = ControlPlaneMetadata(aliases.parent, backend=backend)
    assert not metadata.reads_files() and not metadata.import_complete
    with scoped_install(metadata):
        return read_alias_pointer_strict(aliases, ALIAS)


@pytest.mark.parametrize("pointer", UNREADABLE + [NON_STRING_TARGET])
def test_strict_reader_raises_on_registry_miss_read_through(
    tmp_path: Path, registry_template: Path, pointer: str
) -> None:
    aliases = _aliases(tmp_path, pointer)

    with pytest.raises(AliasPointerUnusable):
        _registry_read(tmp_path, registry_template, aliases)


def test_registry_miss_without_a_pointer_file_is_none(
    tmp_path: Path, registry_template: Path
) -> None:
    aliases = tmp_path / "golden-repos" / "aliases"
    aliases.mkdir(parents=True)

    assert _registry_read(tmp_path, registry_template, aliases) is None


def test_registry_miss_reads_a_valid_pointer_file(
    tmp_path: Path, registry_template: Path
) -> None:
    aliases = _aliases(tmp_path, json.dumps({"target_path": "/srv/example"}))

    assert _registry_read(tmp_path, registry_template, aliases) == "/srv/example"
