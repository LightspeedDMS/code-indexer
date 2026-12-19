import os
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest.mock import MagicMock, patch

import pytest
import requests

from code_indexer.server.repositories.activated_repo_manager import (
    ActivatedRepoError,
    ActivatedRepoManager,
)
from code_indexer.server.storage.shared.clone_backend import (
    CowDaemonBackend,
    OntapCloneBackend,
)
from code_indexer.server.utils.config_manager import CowDaemonConfig
from tests.utils.cow_daemon_registry import CowDaemonRegistry

USER = "alice"
OTHER = "bob"


def _manager(
    data_dir: Path, backend: Any, actual_repo_path: str = ""
) -> ActivatedRepoManager:
    golden = MagicMock()
    golden.golden_repos = {}
    golden._refresh_scheduler = None
    golden.resource_config = None
    golden.get_actual_repo_path.return_value = actual_repo_path
    return ActivatedRepoManager(
        data_dir=str(data_dir),
        golden_repo_manager=golden,
        background_job_manager=MagicMock(),
        clone_backend=backend,
    )


@pytest.fixture
def env(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    mount = os.path.realpath(tmp_path)
    backend = CowDaemonBackend(
        config=CowDaemonConfig(
            daemon_url="http://daemon:8081",
            api_key="test-api-key",
            mount_point=mount,
            daemon_storage_path=mount,
        ),
        visibility_waiter=lambda _path: None,
    )
    source = tmp_path / "golden-src"
    source.mkdir()
    (source / "f.txt").write_text("content")
    manager = _manager(data_dir, backend, str(source))
    registry = CowDaemonRegistry()
    with patch.dict(sys.modules, {"requests": registry.module()}):
        yield manager, backend, registry, str(source)


def _clone_all(env, user: str, alias: str, members: List[str]) -> List[str]:
    manager, backend, _registry, source = env
    repo_path = os.path.join(manager.activated_repos_dir, user, alias)
    clone_paths = [os.path.join(repo_path, m) for m in members] or [repo_path]
    os.makedirs(os.path.dirname(clone_paths[0]), exist_ok=True)
    for path in clone_paths:
        backend.create_clone_at_path(source, path)
    return clone_paths


def _activate(env, alias: str, members: List[str]) -> List[str]:
    manager = env[0]
    clone_paths = _clone_all(env, USER, alias, members)
    repo_path = os.path.join(manager.activated_repos_dir, USER, alias)
    metadata: Dict = {"user_alias": alias, "username": USER, "path": repo_path}
    if members:
        metadata.update(is_composite=True, golden_repo_aliases=members)
    manager._save_metadata(USER, alias, metadata)
    return clone_paths


def _identities(paths: List[str]) -> List[Tuple[str, str]]:
    return [CowDaemonBackend._clone_identity(p) for p in paths]


@pytest.mark.parametrize(
    "members", [[], ["repo-a", "repo-b"]], ids=["single", "composite"]
)
def test_deactivate_releases_clones_so_recreate_succeeds(env, members):
    manager, _backend, registry, _source = env
    clone_paths = _activate(env, "proj", members)

    result = manager._do_deactivate_repository(USER, "proj")

    assert result["success"] is True
    assert not any(k in registry.clones for k in _identities(clone_paths))
    assert _activate(env, "proj", members) == clone_paths


def test_failed_release_fails_deactivation_and_keeps_registration(env):
    manager, _backend, registry, _source = env
    [clone_path] = _activate(env, "proj", [])
    registry.fail_deletes = True

    with pytest.raises(ActivatedRepoError, match="refused release"):
        manager._do_deactivate_repository(USER, "proj")

    assert manager._load_metadata(USER, "proj") is not None
    registry.fail_deletes = False
    assert manager._do_deactivate_repository(USER, "proj")["success"] is True
    assert manager._load_metadata(USER, "proj") is None
    assert _identities([clone_path])[0] not in registry.clones


def test_transport_error_on_release_keeps_metadata_and_purges_trash(env):
    manager, _backend, registry, _source = env
    _activate(env, "proj", [])
    daemon = sys.modules["requests"]
    real_post = daemon.post
    calls: List[str] = []

    def flaky_release(url: str, **kwargs: Any):
        if url.endswith("/release"):
            calls.append(url)
            if len(calls) == 1:
                raise requests.ConnectionError("daemon unreachable")
        return real_post(url, **kwargs)

    setattr(daemon, "post", flaky_release)

    with pytest.raises(ActivatedRepoError, match="daemon unreachable"):
        manager._do_deactivate_repository(USER, "proj")

    assert manager._load_metadata(USER, "proj") is not None
    assert os.listdir(os.path.join(manager.activated_repos_dir, ".trash")) == []
    assert manager._do_deactivate_repository(USER, "proj")["success"] is True
    assert registry.clones == {}


def test_deactivation_leaves_a_registration_recreated_since_lookup(env):
    manager, _backend, registry, source = env
    [clone_path] = _activate(env, "proj", [])
    key = _identities([clone_path])[0]

    def recreated_meanwhile(released_key) -> None:
        del registry.clones[released_key]
        registry.register(released_key[0], released_key[1], clone_path, source)

    registry.on_release = recreated_meanwhile
    with pytest.raises(ActivatedRepoError, match="changed or belongs to another") as e:
        manager._do_deactivate_repository(USER, "proj")

    assert "/" not in str(e.value)
    assert manager._load_metadata(USER, "proj") is not None
    assert key in registry.clones and registry.deletes == []


def test_registration_replaced_before_the_rename_is_neither_released_nor_removed(env):
    manager, _backend, registry, source = env
    [clone_path] = _activate(env, "proj", [])
    key = _identities([clone_path])[0]

    def replaced_during_drain(*_args: Any) -> None:
        del registry.clones[key]
        shutil.rmtree(clone_path)
        os.makedirs(clone_path)
        Path(clone_path, "winner.txt").write_text("live")
        registry.register(key[0], key[1], clone_path, source)

    original = dict(registry.clones[key])
    with patch(
        "code_indexer.server.repositories.activated_repo_manager."
        "wait_for_activated_repo_query_drain",
        side_effect=replaced_during_drain,
    ):
        with pytest.raises(ActivatedRepoError, match="changed or belongs to another"):
            manager._do_deactivate_repository(USER, "proj")

    assert key in registry.clones and registry.clones[key] != original
    assert Path(clone_path, "winner.txt").read_text() == "live"
    assert manager._load_metadata(USER, "proj") is not None
    assert registry.deletes == []


def test_foreign_registration_aborts_before_any_move(env):
    manager, _backend, registry, _source = env
    [clone_path] = _activate(env, "proj", [])
    key = _identities([clone_path])[0]
    foreign = os.path.join(manager.activated_repos_dir, OTHER, USER, "proj")
    registry.clones[key]["clone_path"] = foreign

    with pytest.raises(ActivatedRepoError, match="changed or belongs to another"):
        manager._do_deactivate_repository(USER, "proj")

    assert Path(clone_path, "f.txt").read_text() == "content"
    assert manager._load_metadata(USER, "proj") is not None
    assert registry.releases == [] and registry.clones[key]["clone_path"] == foreign


def test_orphan_cleanup_keeps_a_registration_changed_at_release(env):
    manager, _backend, registry, source = env
    [clone_path] = _clone_all(env, USER, "proj", [])
    key = _identities([clone_path])[0]

    def replaced(released_key) -> None:
        del registry.clones[released_key]
        Path(clone_path, "winner.txt").write_text("live")
        registry.register(released_key[0], released_key[1], clone_path, source)

    registry.on_release = replaced
    with pytest.raises(ActivatedRepoError, match="changed or belongs to another"):
        manager._do_deactivate_repository(USER, "proj")

    assert Path(clone_path, "winner.txt").read_text() == "live"
    assert key in registry.clones and registry.deletes == []


def test_orphan_symlink_alias_never_releases_the_live_copy(env):
    manager, _backend, registry, _source = env
    [live] = _activate(env, "live_repo", [])
    os.symlink(live, os.path.join(os.path.dirname(live), "live.repo"))

    manager._do_deactivate_repository(USER, "live.repo")

    assert registry.releases == [] and _identities([live])[0] in registry.clones
    assert Path(live, "f.txt").read_text() == "content"
    assert manager._load_metadata(USER, "live_repo") is not None


@pytest.mark.parametrize("members", [[], ["m1", "m2"]], ids=["single", "composite"])
@pytest.mark.parametrize("too_old", ["version", 404, 405])
def test_deactivation_against_a_daemon_without_release_keeps_the_copy(
    env, too_old, members
):
    manager, _backend, registry, _source = env
    clone_paths = _activate(env, "proj", members)
    for path in clone_paths:
        Path(path, "edit.txt").write_text("uncommitted")
    if too_old == "version":
        registry.version = "0.3.0"
    else:
        registry.release_unsupported_status = too_old

    with pytest.raises(ActivatedRepoError, match="0.4.0") as e:
        manager._do_deactivate_repository(USER, "proj")

    assert "/" not in str(e.value) and "daemon:8081" not in str(e.value)
    assert manager._load_metadata(USER, "proj") is not None
    assert set(_identities(clone_paths)) <= set(registry.clones)
    assert registry.deletes == []
    for path in clone_paths:
        assert Path(path, "edit.txt").read_text() == "uncommitted"
    registry.version, registry.release_unsupported_status = "0.4.0", None
    assert manager._do_deactivate_repository(USER, "proj")["success"] is True
    assert registry.clones == {} and manager._load_metadata(USER, "proj") is None


def test_retry_after_partial_release_never_deletes_another_users_clone(env):
    manager, _backend, registry, _source = env
    _activate(env, "proj", ["m1", "m2"])
    registry.fail_delete_keys = {("proj", "m2")}
    with pytest.raises(ActivatedRepoError):
        manager._do_deactivate_repository(USER, "proj")
    registry.fail_delete_keys = set()
    [other_m1] = _clone_all(env, OTHER, "proj", ["m1"])

    with pytest.raises(ActivatedRepoError) as refused:
        manager._do_deactivate_repository(USER, "proj")

    assert registry.clones[("proj", "m1")]["clone_path"] == other_m1
    assert (Path(other_m1) / "f.txt").read_text() == "content"
    assert manager._load_metadata(USER, "proj") is not None
    assert OTHER not in str(refused.value)


@pytest.mark.parametrize(
    "members,path_suffix",
    [(["m1", "VICTIM"], ""), (["m1", "../escape"], ""), (["m1"], "-elsewhere")],
    ids=["absolute-member", "dotdot-member", "path-mismatch"],
)
def test_composite_metadata_outside_its_root_is_refused_before_mutation(
    env, tmp_path, members, path_suffix
):
    manager, _backend, registry, _source = env
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep")
    members = [str(victim) if m == "VICTIM" else m for m in members]
    [clone] = _clone_all(env, USER, "proj", ["m1"])
    repo_path = os.path.dirname(clone)
    manager._save_metadata(
        USER,
        "proj",
        {
            "user_alias": "proj",
            "username": USER,
            "path": repo_path + path_suffix,
            "is_composite": True,
            "golden_repo_aliases": members,
        },
    )

    with pytest.raises(ActivatedRepoError):
        manager._do_deactivate_repository(USER, "proj")

    assert (victim / "keep.txt").read_text() == "keep"
    assert os.path.isdir(clone) and ("proj", "m1") in registry.clones
    assert manager._load_metadata(USER, "proj") is not None


@pytest.mark.parametrize("members", [[], ["m1", "m2"]], ids=["single", "composite"])
def test_orphan_deactivation_releases_rows_and_keeps_dir_on_failure(env, members):
    manager, _backend, registry, _source = env
    _clone_all(env, USER, "proj", members)
    repo_path = os.path.join(manager.activated_repos_dir, USER, "proj")
    registry.fail_deletes = True

    with pytest.raises(ActivatedRepoError):
        manager._do_deactivate_repository(USER, "proj")
    assert os.path.isdir(repo_path)

    registry.fail_deletes = False
    assert manager._do_deactivate_repository(USER, "proj")["success"] is True
    assert registry.clones == {} and not os.path.exists(repo_path)


def test_post_clone_failure_releases_the_created_clone(env):
    manager, _backend, registry, source = env
    scheduler = MagicMock()
    scheduler.acquire_write_lock.return_value = True
    scheduler.raise_if_write_lock_ownership_lost.side_effect = RuntimeError("lost")
    manager.golden_repo_manager._refresh_scheduler = scheduler
    dest = os.path.join(manager.activated_repos_dir, USER, "proj")
    os.makedirs(os.path.dirname(dest))

    with pytest.raises(ActivatedRepoError):
        manager._clone_with_copy_on_write(source, dest, golden_repo_alias="g")

    assert registry.clones == {} and not os.path.exists(dest)


def test_composite_activation_member_hitting_a_foreign_row_leaves_it(env):
    manager, _backend, registry, source = env
    foreign = os.path.join(manager.activated_repos_dir, OTHER, "proj", "m2")
    os.makedirs(foreign)
    Path(foreign, "theirs.txt").write_text("theirs")
    registry.register("proj", "m2", foreign, source)

    with pytest.raises(ActivatedRepoError) as refused:
        manager._run_activate_composite_repository(USER, ["m1", "m2"], "proj")

    assert registry.clones.keys() == {("proj", "m2")}
    assert Path(foreign, "theirs.txt").read_text() == "theirs"
    assert OTHER not in str(refused.value) and foreign not in str(refused.value)


class _ScriptedBackend:
    def __init__(self, outcomes: List[Any]) -> None:
        self.outcomes = outcomes
        self.calls: List[str] = []

    def delete_clone(self, clone_path: str) -> bool:
        self.calls.append(clone_path)
        outcome = self.outcomes[len(self.calls) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return bool(outcome)


def test_backend_declining_release_keeps_the_activation(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    manager = _manager(data_dir, _ScriptedBackend([False]))
    repo_path = os.path.join(manager.activated_repos_dir, USER, "proj")
    os.makedirs(repo_path)
    manager._save_metadata(USER, "proj", {"user_alias": "proj", "path": repo_path})

    with pytest.raises(ActivatedRepoError):
        manager._do_deactivate_repository(USER, "proj")

    assert manager._load_metadata(USER, "proj") is not None


def test_rollback_attempts_every_owned_release(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    backend = _ScriptedBackend([OSError("first failed"), True])
    manager = _manager(data_dir, backend)
    composite = Path(manager.activated_repos_dir, USER, "comp")
    composite.mkdir(parents=True)

    manager._discard_failed_composite(
        composite, False, ["m1", "m2"], cloned=["m1", "m2"]
    )

    assert backend.calls == [str(composite / "m1"), str(composite / "m2")]


def test_failed_activation_rollback_releases_clones(env):
    manager, backend, registry, source = env
    single = os.path.join(manager.activated_repos_dir, USER, "one")
    os.makedirs(os.path.dirname(single))
    backend.create_clone_at_path(source, single)
    composite = Path(manager.activated_repos_dir, USER, "comp")
    composite.mkdir()
    members = [str(composite / m) for m in ("m1", "m2")]
    for path in members:
        backend.create_clone_at_path(source, path)

    manager._discard_failed_activation(single)
    manager._discard_failed_composite(
        composite, False, ["m1", "m2"], cloned=["m1", "m2"]
    )

    assert registry.clones == {}
    assert not os.path.exists(single) and not composite.exists()


def test_ontap_deactivation_never_deletes_a_volume(tmp_path):
    client = MagicMock()
    backend = OntapCloneBackend(
        flexclone_client=client,
        mount_point=str(tmp_path / "ontap"),
        visibility_waiter=lambda _path: None,
    )
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    manager = _manager(data_dir, backend)
    repo_path = os.path.join(manager.activated_repos_dir, USER, "proj")
    os.makedirs(repo_path)
    manager._save_metadata(USER, "proj", {"user_alias": "proj", "path": repo_path})

    assert manager._do_deactivate_repository(USER, "proj")["success"] is True
    client.delete_clone.assert_not_called()
