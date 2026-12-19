"""
Unit tests for CloneBackend Protocol, LocalCloneBackend, OntapCloneBackend,
and CloneBackendFactory (Story #510, AC1-AC3, AC5, AC6).

Mocking policy:
- subprocess.run mocked because we test argument formation, not real cp.
- OntapFlexCloneClient mocked because no real ONTAP in unit tests.
- Filesystem operations use tmp_path to avoid real I/O where possible.
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# CloneBackend Protocol (AC1)
# ---------------------------------------------------------------------------


class TestCloneBackendProtocol:
    """Verify CloneBackend Protocol definition exists and has required methods."""

    def test_protocol_importable(self):
        """CloneBackend can be imported from clone_backend module."""
        from code_indexer.server.storage.shared.clone_backend import CloneBackend

        assert CloneBackend is not None

    def test_protocol_has_create_clone(self):
        """CloneBackend Protocol has create_clone method."""
        from code_indexer.server.storage.shared.clone_backend import CloneBackend

        assert hasattr(CloneBackend, "create_clone")

    def test_protocol_has_delete_clone(self):
        """CloneBackend Protocol has delete_clone method."""
        from code_indexer.server.storage.shared.clone_backend import CloneBackend

        assert hasattr(CloneBackend, "delete_clone")

    def test_protocol_has_list_clones(self):
        """CloneBackend Protocol has list_clones method."""
        from code_indexer.server.storage.shared.clone_backend import CloneBackend

        assert hasattr(CloneBackend, "list_clones")

    def test_protocol_has_clone_exists(self):
        """CloneBackend Protocol has clone_exists method."""
        from code_indexer.server.storage.shared.clone_backend import CloneBackend

        assert hasattr(CloneBackend, "clone_exists")

    def test_protocol_uses_typing_protocol(self):
        """CloneBackend is defined with typing.Protocol (not abc.ABC)."""
        import typing
        from code_indexer.server.storage.shared.clone_backend import CloneBackend

        # Must be a Protocol subclass (structural subtyping, not ABC).
        # issubclass(X, typing.Protocol) is rejected by mypy because typing.Protocol
        # is a special form, not a concrete class.  Inspecting __mro__ achieves the
        # same runtime assertion without the type error.
        assert typing.Protocol in CloneBackend.__mro__


# ---------------------------------------------------------------------------
# LocalCloneBackend (AC2)
# ---------------------------------------------------------------------------


class TestLocalCloneBackendCreateClone:
    """Tests for LocalCloneBackend.create_clone() - wraps cp --reflink=auto."""

    def test_create_clone_calls_cp_reflink_auto(self, tmp_path: Path):
        """create_clone runs cp --reflink=auto -a source dest."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = tmp_path / "source"
        source.mkdir()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            backend.create_clone(str(source), "cidx", "clone-001")

        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "cp"
        assert "--reflink=auto" in cmd
        assert "-a" in cmd
        assert f"{source}/." in cmd

    def test_create_clone_destination_is_namespace_name_under_versioned(
        self, tmp_path: Path
    ):
        """Destination path is {versioned_base}/.versioned/{namespace}/{name}."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = tmp_path / "source"
        source.mkdir()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = backend.create_clone(str(source), "cidx", "clone-001")

        expected_dest = str(tmp_path / ".versioned" / "cidx" / "clone-001")
        assert result == expected_dest
        cmd = mock_run.call_args[0][0]
        assert expected_dest in cmd

    def test_create_clone_creates_parent_directory(self, tmp_path: Path):
        """create_clone creates the parent .versioned/{namespace}/ directory."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = tmp_path / "source"
        source.mkdir()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            backend.create_clone(str(source), "myns", "my-clone")

        parent = tmp_path / ".versioned" / "myns"
        assert parent.exists()

    def test_create_clone_returns_absolute_path(self, tmp_path: Path):
        """create_clone returns an absolute filesystem path string."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = tmp_path / "source"
        source.mkdir()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = backend.create_clone(str(source), "ns", "clone-x")

        assert Path(result).is_absolute()

    def test_create_clone_propagates_subprocess_error(self, tmp_path: Path):
        """create_clone propagates CalledProcessError from cp."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = tmp_path / "source"
        source.mkdir()

        with patch(
            "subprocess.run",
            side_effect=subprocess.CalledProcessError(1, "cp"),
        ):
            with pytest.raises(subprocess.CalledProcessError):
                backend.create_clone(str(source), "ns", "clone-fail")


class TestLocalCloneBackendDeleteClone:
    """Tests for LocalCloneBackend.delete_clone()."""

    def test_delete_clone_removes_directory(self, tmp_path: Path):
        """delete_clone calls shutil.rmtree on the clone path."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        clone_dir = tmp_path / ".versioned" / "ns" / "clone-001"
        clone_dir.mkdir(parents=True)
        (clone_dir / "file.txt").write_text("data")

        result = backend.delete_clone(str(clone_dir))

        assert result is True
        assert not clone_dir.exists()

    def test_delete_clone_returns_true_when_not_exists(self, tmp_path: Path):
        """delete_clone returns True even when path does not exist (idempotent)."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))

        result = backend.delete_clone("/nonexistent/path/clone-x")

        assert result is True


class TestLocalCloneBackendListClones:
    """Tests for LocalCloneBackend.list_clones()."""

    def test_list_clones_returns_empty_when_namespace_absent(self, tmp_path: Path):
        """list_clones returns [] when namespace directory does not exist."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        result = backend.list_clones("cidx")

        assert result == []

    def test_list_clones_returns_subdirectories(self, tmp_path: Path):
        """list_clones returns each subdirectory of .versioned/{namespace}/."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        ns_dir = tmp_path / ".versioned" / "cidx"
        (ns_dir / "clone-a").mkdir(parents=True)
        (ns_dir / "clone-b").mkdir(parents=True)

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        result = backend.list_clones("cidx")

        names = {r["name"] for r in result}
        assert "clone-a" in names
        assert "clone-b" in names

    def test_list_clones_result_contains_required_keys(self, tmp_path: Path):
        """Each item in list_clones result has namespace, name, clone_path keys."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        ns_dir = tmp_path / ".versioned" / "ns"
        (ns_dir / "myc").mkdir(parents=True)

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        result = backend.list_clones("ns")

        assert len(result) == 1
        item = result[0]
        assert "namespace" in item
        assert "name" in item
        assert "clone_path" in item


class TestLocalCloneBackendCloneExists:
    """Tests for LocalCloneBackend.clone_exists()."""

    def test_clone_exists_true_when_directory_present(self, tmp_path: Path):
        """clone_exists returns True when the clone directory exists."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        clone_dir = tmp_path / ".versioned" / "ns" / "clone-a"
        clone_dir.mkdir(parents=True)

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        assert backend.clone_exists("ns", "clone-a") is True

    def test_clone_exists_false_when_directory_absent(self, tmp_path: Path):
        """clone_exists returns False when the clone directory does not exist."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        assert backend.clone_exists("ns", "nonexistent") is False


# ---------------------------------------------------------------------------
# OntapCloneBackend (AC3)
# ---------------------------------------------------------------------------


class TestOntapCloneBackendCreateClone:
    """Tests for OntapCloneBackend.create_clone() - delegates to OntapFlexCloneClient."""

    def _make_mock_client(self):
        from code_indexer.server.storage.shared.ontap_flexclone_client import (
            OntapFlexCloneClient,
        )

        client = MagicMock(spec=OntapFlexCloneClient)
        client.create_clone.return_value = {
            "uuid": "test-uuid",
            "name": "cidx_clone_myrepo_1700000000",
            "job_uuid": "job-abc",
        }
        client.delete_clone.return_value = True
        client.list_clones.return_value = []
        return client

    def test_create_clone_calls_flexclone_client(self):
        """create_clone delegates to OntapFlexCloneClient.create_clone."""
        from code_indexer.server.storage.shared.clone_backend import OntapCloneBackend

        client = self._make_mock_client()
        backend = OntapCloneBackend(
            flexclone_client=client,
            mount_point="/mnt/fsx",
            visibility_waiter=_noop_visibility_waiter,
        )

        backend.create_clone("/ignored/source", "cidx", "cidx_clone_myrepo_1700000000")

        client.create_clone.assert_called_once()

    def test_create_clone_passes_clone_name(self):
        """create_clone passes the clone name to OntapFlexCloneClient.create_clone."""
        from code_indexer.server.storage.shared.clone_backend import OntapCloneBackend

        client = self._make_mock_client()
        backend = OntapCloneBackend(
            flexclone_client=client,
            mount_point="/mnt/fsx",
            visibility_waiter=_noop_visibility_waiter,
        )

        backend.create_clone("/src", "cidx", "my-clone")

        call_args = client.create_clone.call_args
        assert "my-clone" in str(call_args)

    def test_create_clone_returns_mount_path(self):
        """create_clone returns mount_point/clone_name."""
        from code_indexer.server.storage.shared.clone_backend import OntapCloneBackend

        client = self._make_mock_client()
        backend = OntapCloneBackend(
            flexclone_client=client,
            mount_point="/mnt/fsx",
            visibility_waiter=_noop_visibility_waiter,
        )

        result = backend.create_clone("/src", "cidx", "my-clone")

        assert result == "/mnt/fsx/my-clone"

    def test_delete_clone_delegates_to_flexclone_client(self):
        """delete_clone delegates to OntapFlexCloneClient.delete_clone."""
        from code_indexer.server.storage.shared.clone_backend import OntapCloneBackend

        client = self._make_mock_client()
        backend = OntapCloneBackend(flexclone_client=client, mount_point="/mnt/fsx")

        result = backend.delete_clone("/mnt/fsx/cidx_clone_myrepo_1700000000")

        assert result is True
        client.delete_clone.assert_called_once_with("cidx_clone_myrepo_1700000000")

    def test_list_clones_delegates_to_flexclone_client(self):
        """list_clones delegates to OntapFlexCloneClient.list_clones."""
        from code_indexer.server.storage.shared.clone_backend import OntapCloneBackend

        client = self._make_mock_client()
        client.list_clones.return_value = [
            {"name": "cidx_clone_repo_1", "uuid": "u1"},
            {"name": "cidx_clone_repo_2", "uuid": "u2"},
        ]
        backend = OntapCloneBackend(flexclone_client=client, mount_point="/mnt/fsx")

        result = backend.list_clones("cidx")

        client.list_clones.assert_called_once()
        assert len(result) == 2

    def test_clone_exists_returns_true_when_found(self):
        """clone_exists returns True when get_volume_info finds the volume."""
        from code_indexer.server.storage.shared.clone_backend import OntapCloneBackend

        client = self._make_mock_client()
        client.get_volume_info = MagicMock(
            return_value={"name": "my-clone", "uuid": "u1"}
        )
        backend = OntapCloneBackend(flexclone_client=client, mount_point="/mnt/fsx")

        assert backend.clone_exists("cidx", "my-clone") is True

    def test_clone_exists_returns_false_when_not_found(self):
        """clone_exists returns False when get_volume_info returns None."""
        from code_indexer.server.storage.shared.clone_backend import OntapCloneBackend

        client = self._make_mock_client()
        client.get_volume_info = MagicMock(return_value=None)
        backend = OntapCloneBackend(flexclone_client=client, mount_point="/mnt/fsx")

        assert backend.clone_exists("cidx", "nonexistent") is False


# ---------------------------------------------------------------------------
# CloneBackendFactory (AC6)
# ---------------------------------------------------------------------------


class TestCloneBackendFactory:
    """Tests for CloneBackendFactory."""

    def test_local_backend_returned_for_local_config(self):
        """Factory returns LocalCloneBackend when clone_backend='local'."""
        from code_indexer.server.storage.shared.clone_backend import (
            CloneBackendFactory,
            LocalCloneBackend,
        )

        backend = CloneBackendFactory.create(
            clone_backend_type="local",
            versioned_base="/tmp/versioned",
        )

        assert isinstance(backend, LocalCloneBackend)

    def test_ontap_backend_returned_for_ontap_config(self):
        """Factory returns OntapCloneBackend when clone_backend='ontap'."""
        from code_indexer.server.storage.shared.clone_backend import (
            CloneBackendFactory,
            OntapCloneBackend,
        )
        from code_indexer.server.utils.config_manager import OntapConfig

        ontap_config = OntapConfig(
            endpoint="10.0.0.1",
            svm_name="svm1",
            parent_volume="vol1",
            mount_point="/mnt/fsx",
            admin_user="admin",
            admin_password="pass",
        )

        backend = CloneBackendFactory.create(
            clone_backend_type="ontap",
            ontap_config=ontap_config,
        )

        assert isinstance(backend, OntapCloneBackend)

    def test_cow_daemon_backend_returned_for_cow_daemon_config(self):
        """Factory returns CowDaemonBackend when clone_backend='cow-daemon'."""
        from code_indexer.server.storage.shared.clone_backend import (
            CloneBackendFactory,
            CowDaemonBackend,
        )
        from code_indexer.server.utils.config_manager import CowDaemonConfig

        cow_config = CowDaemonConfig(
            daemon_url="http://storage:8081",
            api_key="secret-key",
            mount_point="/mnt/example-index",
        )

        backend = CloneBackendFactory.create(
            clone_backend_type="cow-daemon",
            cow_daemon_config=cow_config,
        )

        assert isinstance(backend, CowDaemonBackend)

    def test_delegated_backend_returned_for_delegated_config(self):
        """Factory returns DelegatedCloneBackend when clone_backend='delegated'."""
        from code_indexer.server.storage.shared.clone_backend import (
            CloneBackendFactory,
            DelegatedCloneBackend,
        )
        from code_indexer.server.utils.config_manager import ContentServiceConfig

        content_service_config = ContentServiceConfig(
            endpoint="http://content.example.com:8080",
            api_key="secret-key",
            mount_point="/mnt/example-index",
        )

        backend = CloneBackendFactory.create(
            clone_backend_type="delegated",
            versioned_base="/tmp/versioned",
            endpoint_config=content_service_config,
        )

        assert isinstance(backend, DelegatedCloneBackend)

    def test_delegated_backend_requires_endpoint_config(self):
        """Factory raises ValueError when delegated backend lacks its config."""
        from code_indexer.server.storage.shared.clone_backend import CloneBackendFactory

        with pytest.raises(ValueError, match="endpoint_config is required"):
            CloneBackendFactory.create(clone_backend_type="delegated")

    def test_invalid_backend_type_raises_value_error(self):
        """Factory raises ValueError for unknown backend type."""
        from code_indexer.server.storage.shared.clone_backend import CloneBackendFactory

        with pytest.raises(ValueError, match="Unsupported clone_backend"):
            CloneBackendFactory.create(clone_backend_type="unknown-backend")

    def test_value_error_lists_valid_options(self):
        """ValueError message includes valid options."""
        from code_indexer.server.storage.shared.clone_backend import CloneBackendFactory

        with pytest.raises(ValueError) as exc_info:
            CloneBackendFactory.create(clone_backend_type="bad")

        msg = str(exc_info.value)
        assert "local" in msg
        assert "ontap" in msg
        assert "cow-daemon" in msg
        assert "delegated" in msg


# ---------------------------------------------------------------------------
# Protocol conformance checks (duck-type)
# ---------------------------------------------------------------------------


class TestProtocolConformance:
    """All backends satisfy CloneBackend Protocol (duck-type check)."""

    def test_local_backend_conforms_to_protocol(self, tmp_path):
        """LocalCloneBackend has all CloneBackend Protocol methods."""
        from code_indexer.server.storage.shared.clone_backend import (
            LocalCloneBackend,
        )

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        # Runtime check: each required method exists and is callable
        assert callable(getattr(backend, "create_clone", None))
        assert callable(getattr(backend, "delete_clone", None))
        assert callable(getattr(backend, "list_clones", None))
        assert callable(getattr(backend, "clone_exists", None))

    def test_ontap_backend_conforms_to_protocol(self):
        """OntapCloneBackend has all CloneBackend Protocol methods."""
        from code_indexer.server.storage.shared.clone_backend import OntapCloneBackend
        from code_indexer.server.storage.shared.ontap_flexclone_client import (
            OntapFlexCloneClient,
        )

        client = MagicMock(spec=OntapFlexCloneClient)
        backend = OntapCloneBackend(flexclone_client=client, mount_point="/mnt/fsx")

        assert callable(getattr(backend, "create_clone", None))
        assert callable(getattr(backend, "delete_clone", None))
        assert callable(getattr(backend, "list_clones", None))
        assert callable(getattr(backend, "clone_exists", None))

    def test_cow_daemon_backend_conforms_to_protocol(self):
        """CowDaemonBackend has all CloneBackend Protocol methods."""
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend
        from code_indexer.server.utils.config_manager import CowDaemonConfig

        config = CowDaemonConfig(
            daemon_url="http://localhost:8081",
            api_key="key",
            mount_point="/mnt/example-index",
        )
        backend = CowDaemonBackend(config=config)

        assert callable(getattr(backend, "create_clone", None))
        assert callable(getattr(backend, "delete_clone", None))
        assert callable(getattr(backend, "list_clones", None))
        assert callable(getattr(backend, "clone_exists", None))

    def test_delegated_backend_conforms_to_protocol(self, tmp_path):
        """DelegatedCloneBackend has all CloneBackend Protocol methods."""
        from code_indexer.server.storage.shared.clone_backend import (
            DelegatedCloneBackend,
        )
        from code_indexer.server.utils.config_manager import ContentServiceConfig

        config = ContentServiceConfig(
            endpoint="http://content.example.com:8080",
            api_key="key",
            mount_point="/mnt/example-index",
        )
        backend = DelegatedCloneBackend(config=config, versioned_base=str(tmp_path))

        assert callable(getattr(backend, "create_clone", None))
        assert callable(getattr(backend, "create_clone_at_path", None))
        assert callable(getattr(backend, "delete_clone", None))
        assert callable(getattr(backend, "list_clones", None))
        assert callable(getattr(backend, "clone_exists", None))


# ---------------------------------------------------------------------------
# Shared helpers for CowDaemonBackend tests
# ---------------------------------------------------------------------------


def _make_response(status_code: int, json_data=None):
    """Build a MagicMock HTTP response with the given status code and JSON body."""
    mock = MagicMock()
    mock.status_code = status_code
    mock.json.return_value = json_data if json_data is not None else {}
    mock.raise_for_status = MagicMock()
    return mock


def _make_cow_config(timeout_seconds: int = 30):
    from code_indexer.server.utils.config_manager import CowDaemonConfig

    return CowDaemonConfig(
        daemon_url="http://daemon:8081",
        api_key="test-api-key",
        mount_point="/mnt/example-index",
        poll_interval_seconds=1,
        timeout_seconds=timeout_seconds,
        # Bug #1320: daemon_storage_path defaults to the SAME value as mount_point.
        # This is a genuine no-op deployment shape (daemon storage co-located with
        # the CIDX-visible mount, no cross-host NFS remap needed), so translation
        # is an identity map on paths under mount_point -- keeping this shared
        # fixture's HTTP-mechanics tests (POST body, sanitization, polling, auth,
        # error handling) unaffected by path translation. Tests that specifically
        # exercise translation/no-translation semantics construct their own
        # CowDaemonConfig with an explicit daemon_storage_path (including None).
        daemon_storage_path="/mnt/example-index",
    )


def _noop_visibility_waiter(_path: str) -> None:
    """No-op NFS visibility waiter for tests that assert HTTP/path behaviour.

    The real read-after-create barrier (Bug #1084) polls os.path.isdir on the
    returned dest; these tests use synthetic dest paths that never exist on
    disk, so a no-op waiter avoids the bounded real poll. The barrier itself is
    covered by tests/unit/server/storage/shared/test_nfs_visibility_bug1084.py.
    """
    return None


def _make_cow_backend(timeout_seconds: int = 30):
    from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

    return CowDaemonBackend(
        config=_make_cow_config(timeout_seconds=timeout_seconds),
        visibility_waiter=_noop_visibility_waiter,
    )


def _mock_requests_module(post_resp=None, get_resp=None, delete_resp=None):
    """Return a MagicMock requests module wired with given response objects."""
    mock_req = MagicMock()
    if post_resp is not None:
        mock_req.post.return_value = post_resp
    if get_resp is not None:
        if isinstance(get_resp, list):
            mock_req.get.side_effect = get_resp
        else:
            mock_req.get.return_value = get_resp
    if delete_resp is not None:
        mock_req.delete.return_value = delete_resp
    return mock_req


# ---------------------------------------------------------------------------
# CowDaemonBackend HTTP behaviour (AC4)
# ---------------------------------------------------------------------------


class TestCowDaemonBackendCreateClone:
    """Tests for CowDaemonBackend.create_clone() canonical layout (Bug #1084).

    create_clone now routes versioned snapshots through the canonical
    ``{mount}/.versioned/{ns}/{name}`` layout (delegates to create_clone_at_path).
    """

    def test_create_clone_posts_canonical_dest_path(self):
        """create_clone POSTs a dest_path under {mount}/.versioned/{ns}/{name}."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "job-123"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "x"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone("/mnt/example-index/src/repo", "ns", "v_123")

        mock_req.post.assert_called_once()
        call_kwargs = mock_req.post.call_args
        assert "/api/v1/clones" in call_kwargs[0][0]
        body = call_kwargs[1]["json"]
        assert body["source_path"] == "/mnt/example-index/src/repo"
        # Canonical dest: {mount}/.versioned/{ns}/{name}
        assert body["dest_path"] == "/mnt/example-index/.versioned/ns/v_123"
        # daemon identity derived from dest parent/name (ns, v_123)
        assert body["namespace"] == "ns"
        assert body["name"] == "v_123"

    def test_create_clone_returns_canonical_mount_path(self):
        """create_clone returns the canonical mount-point path (not the daemon clone_path)."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "j"})
        done_resp = _make_response(
            200, {"status": "completed", "clone_path": "ignored"}
        )
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=done_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.create_clone("/mnt/example-index/src", "myns", "v_777")

        assert result == "/mnt/example-index/.versioned/myns/v_777"

    def test_create_clone_sends_bearer_auth(self):
        """create_clone includes Authorization Bearer header on POST."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "job-abc"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "ns/c"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone("/mnt/example-index/src", "ns", "v_1")

        headers = mock_req.post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer test-api-key"

    def test_create_clone_polls_until_completed(self):
        """create_clone polls job endpoint: pending -> running -> completed."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "job-xyz"})
        poll_resps = [
            _make_response(200, {"status": "pending"}),
            _make_response(200, {"status": "running"}),
            _make_response(200, {"status": "completed", "clone_path": "ns/done"}),
        ]
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resps)

        with patch.dict(sys.modules, {"requests": mock_req}):
            with patch("time.sleep"):
                result = backend.create_clone("/mnt/example-index/src", "ns", "v_99")

        assert mock_req.get.call_count == 3
        assert result == "/mnt/example-index/.versioned/ns/v_99"

    def test_create_clone_raises_runtime_error_on_failed_job(self):
        """create_clone raises RuntimeError when job status is 'failed'."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "fail-job"})
        fail_resp = _make_response(200, {"status": "failed", "error": "disk full"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=fail_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(RuntimeError, match="disk full"):
                backend.create_clone("/mnt/example-index/src", "ns", "clone")

    def test_create_clone_raises_timeout_error_when_job_stalls(self):
        """create_clone raises TimeoutError when job does not complete in time."""
        backend = _make_cow_backend(timeout_seconds=0)
        post_resp = _make_response(202, {"job_id": "slow-job"})
        running_resp = _make_response(200, {"status": "running"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=running_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(TimeoutError, match="slow-job"):
                backend.create_clone("/mnt/example-index/src", "ns", "clone")

    def test_create_clone_sanitizes_namespace_with_dots(self):
        """Bug #1084: dotted alias sanitized (dots->underscores) in the canonical dest."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "job-san"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "x"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.create_clone(
                "/mnt/example-index/src/repo", "alias.with.dots", "v_123"
            )

        body = mock_req.post.call_args[1]["json"]
        # Canonical dest carries the sanitized namespace under .versioned/.
        assert (
            body["dest_path"] == "/mnt/example-index/.versioned/alias_with_dots/v_123"
        )
        assert body["namespace"] == "alias_with_dots"
        assert body["name"] == "v_123"
        assert result == "/mnt/example-index/.versioned/alias_with_dots/v_123"

    def test_create_clone_sanitizes_name_with_dots(self):
        """Bug #1084: dotted name sanitized (dots->underscores) in the canonical dest."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "job-san2"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "x"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone("/mnt/example-index/src/repo", "ns", "v_1.2.3")

        body = mock_req.post.call_args[1]["json"]
        assert body["dest_path"] == "/mnt/example-index/.versioned/ns/v_1_2_3"
        assert body["namespace"] == "ns"
        assert body["name"] == "v_1_2_3"

    def test_create_clone_translates_daemon_path_when_storage_path_set(self):
        """Bug #1084: canonical dest is translated to daemon-local form when
        daemon_storage_path is set; returned path is the canonical CIDX mount view."""
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend
        from code_indexer.server.utils.config_manager import CowDaemonConfig

        config = CowDaemonConfig(
            daemon_url="http://daemon:8081",
            api_key="key",
            mount_point="/example/mount",
            poll_interval_seconds=1,
            timeout_seconds=30,
            daemon_storage_path="/srv/example/storage",
        )
        backend = CowDaemonBackend(
            config=config, visibility_waiter=_noop_visibility_waiter
        )

        post_resp = _make_response(202, {"job_id": "job-tr"})
        poll_resp = _make_response(
            200, {"status": "completed", "clone_path": "ignored"}
        )
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        # Source is the base clone under the mount (real refresh flow); when
        # daemon_storage_path is set, BOTH source and dest are translated to the
        # daemon-local storage path.
        source = "/example/mount/example_trace"
        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.create_clone(source, "example.trace", "v_123")

        # Returned path is the canonical CIDX mount-point view.
        assert result == "/example/mount/.versioned/example_trace/v_123"
        body = mock_req.post.call_args[1]["json"]
        # source + dest translated to daemon-local storage path, dest still canonical.
        assert body["source_path"] == "/srv/example/storage/example_trace"
        assert (
            body["dest_path"] == "/srv/example/storage/.versioned/example_trace/v_123"
        )
        assert body["namespace"] == "example_trace"


class TestCowDaemonBackendDeleteClone:
    """Tests for CowDaemonBackend.delete_clone()."""

    def test_delete_clone_sends_delete_request(self):
        """delete_clone sends DELETE to /api/v1/clones/{namespace}/{name}."""
        backend = _make_cow_backend()
        del_resp = _make_response(204)
        mock_req = _mock_requests_module(delete_resp=del_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.delete_clone("/mnt/example-index/myns/my-clone")

        mock_req.delete.assert_called_once()
        url = mock_req.delete.call_args[0][0]
        assert "myns/my-clone" in url
        assert result is True

    def test_delete_clone_404_returns_true(self):
        """delete_clone returns True when daemon returns 404 (already gone)."""
        backend = _make_cow_backend()
        del_resp = _make_response(404)
        mock_req = _mock_requests_module(delete_resp=del_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.delete_clone("/mnt/example-index/ns/clone")

        assert result is True
        del_resp.raise_for_status.assert_not_called()

    def test_delete_clone_path_outside_mount_raises_value_error(self):
        """delete_clone raises ValueError when path is not under mount_point."""
        backend = _make_cow_backend()

        with pytest.raises(ValueError, match="not under mount_point"):
            backend.delete_clone("/tmp/other/ns/clone")

    def test_delete_clone_path_missing_namespace_name_raises_value_error(self):
        """delete_clone raises ValueError when path has no namespace/name segment."""
        backend = _make_cow_backend()

        with pytest.raises(ValueError, match="at least namespace/name"):
            backend.delete_clone("/mnt/example-index/only-one-segment")

    def test_delete_clone_sends_bearer_auth(self):
        """delete_clone includes Authorization Bearer header."""
        backend = _make_cow_backend()
        del_resp = _make_response(204)
        mock_req = _mock_requests_module(delete_resp=del_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.delete_clone("/mnt/example-index/ns/c")

        headers = mock_req.delete.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer test-api-key"

    def test_delete_clone_canonical_path_skips_versioned_segment(self):
        """Bug #1084: canonical {mount}/.versioned/{ns}/v_* derives (ns, v_*),
        skipping the leading .versioned segment so the daemon DELETE targets
        the right clone identity."""
        backend = _make_cow_backend()
        del_resp = _make_response(204)
        mock_req = _mock_requests_module(delete_resp=del_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.delete_clone(
                "/mnt/example-index/.versioned/my_repo/v_1700000000"
            )

        url = mock_req.delete.call_args[0][0]
        assert url.endswith("/api/v1/clones/my_repo/v_1700000000")
        assert result is True

    def test_delete_clone_legacy_path_parses_ns_name(self):
        """Bug #1084: legacy {mount}/{ns}/v_* (no .versioned) still parses (ns, v_*)."""
        backend = _make_cow_backend()
        del_resp = _make_response(204)
        mock_req = _mock_requests_module(delete_resp=del_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.delete_clone("/mnt/example-index/legacy_ns/v_1699999999")

        url = mock_req.delete.call_args[0][0]
        assert url.endswith("/api/v1/clones/legacy_ns/v_1699999999")

    def test_delete_clone_activated_path_uses_create_identity(self):
        backend = _make_cow_backend()
        mock_req = _mock_requests_module(delete_resp=_make_response(204))

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.delete_clone(
                "/mnt/example-index/activated-repos/jane.doe@example.com/my.repo"
            )

        url = mock_req.delete.call_args[0][0]
        assert url.endswith("/api/v1/clones/jane_doe_example_com/my_repo")


class TestCowDaemonBackendStaleRegistration:
    @staticmethod
    def _setup(tmp_path: Path):
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend
        from code_indexer.server.utils.config_manager import CowDaemonConfig
        from tests.utils.cow_daemon_registry import CowDaemonRegistry

        mount = str(tmp_path)
        backend = CowDaemonBackend(
            config=CowDaemonConfig(
                daemon_url="http://daemon:8081",
                api_key="test-api-key",
                mount_point=mount,
                daemon_storage_path=mount,
            ),
            visibility_waiter=_noop_visibility_waiter,
        )
        source = tmp_path / "golden" / "repo"
        source.mkdir(parents=True)
        (source / "f.txt").write_text("content")
        dest = tmp_path / "activated-repos" / "alice" / "repo"
        dest.parent.mkdir(parents=True)
        return backend, CowDaemonRegistry(), str(source), str(dest)

    @staticmethod
    def _observed(registry, key=("alice", "repo")) -> dict:
        clone = registry.clones[key]
        return {
            "expected_clone_path": clone["clone_path"],
            "expected_created_at": clone["created_at"],
        }

    def test_leaked_row_for_same_dest_is_released_and_create_succeeds(
        self, tmp_path: Path
    ):
        backend, registry, source, dest = self._setup(tmp_path)
        registry.register("alice", "repo", dest, source)
        observed = self._observed(registry)

        with patch.dict(sys.modules, {"requests": registry.module()}):
            backend.create_clone_at_path(source, dest)

        assert (Path(dest) / "f.txt").read_text() == "content"
        assert registry.clones[("alice", "repo")]["clone_path"] == dest
        assert registry.releases == [(("alice", "repo"), observed)]
        assert registry.deletes == []

    @pytest.mark.parametrize("operation", ["create", "release"])
    def test_row_registered_to_another_path_is_refused_and_kept(
        self, tmp_path: Path, operation: str
    ):
        from cidx_backend_workspace.clone import CloneRegistrationConflictError

        backend, registry, source, dest = self._setup(tmp_path)
        foreign = str(tmp_path / "activated-repos" / "bob" / "alice" / "repo")
        registry.register("alice", "repo", foreign, source)

        with patch.dict(sys.modules, {"requests": registry.module()}):
            with pytest.raises(CloneRegistrationConflictError) as refused:
                if operation == "create":
                    backend.create_clone_at_path(source, dest)
                else:
                    backend.release_clone_at_path(dest)

        assert "/" not in str(refused.value) and "bob" not in str(refused.value)
        assert registry.clones[("alice", "repo")]["clone_path"] == foreign
        assert registry.deletes == [] and registry.releases == []
        assert not os.path.exists(dest)

    @pytest.mark.parametrize("registered", [False, True], ids=["absent", "own"])
    def test_release_drops_only_its_own_row(self, tmp_path: Path, registered: bool):
        backend, registry, source, dest = self._setup(tmp_path)
        if registered:
            registry.register("alice", "repo", dest, source)
        expected = [(("alice", "repo"), self._observed(registry))] if registered else []

        with patch.dict(sys.modules, {"requests": registry.module()}):
            assert backend.release_clone_at_path(dest) is True

        assert registry.clones == {}
        assert registry.releases == expected
        assert registry.deletes == []

    def test_registration_changed_after_lookup_is_left_in_place(self, tmp_path: Path):
        from cidx_backend_workspace.clone import CloneRegistrationConflictError

        backend, registry, source, dest = self._setup(tmp_path)
        registry.register("alice", "repo", dest, source)

        def recreated_meanwhile(key) -> None:
            del registry.clones[key]
            os.makedirs(dest)
            Path(dest, "winner.txt").write_text("live")
            registry.register(key[0], key[1], dest, source)

        registry.on_release = recreated_meanwhile
        with patch.dict(sys.modules, {"requests": registry.module()}):
            with pytest.raises(CloneRegistrationConflictError) as refused:
                backend.release_clone_at_path(dest)

        assert "/" not in str(refused.value)
        assert ("alice", "repo") in registry.clones and registry.deletes == []
        assert Path(dest, "winner.txt").read_text() == "live"

    def test_registration_gone_at_release_counts_as_released(self, tmp_path: Path):
        backend, registry, source, dest = self._setup(tmp_path)
        registry.register("alice", "repo", dest, source)
        registry.on_release = registry.clones.pop

        with patch.dict(sys.modules, {"requests": registry.module()}):
            assert backend.release_clone_at_path(dest) is True

        assert len(registry.releases) == 1 and registry.deletes == []

    @pytest.mark.parametrize("status", [404, 405])
    @pytest.mark.parametrize("operation", ["release", "create"])
    def test_daemon_without_release_route_fails_loudly_and_deletes_nothing(
        self, tmp_path: Path, status: int, operation: str
    ):
        from cidx_backend_workspace.clone import CowDaemonReleaseUnsupportedError

        backend, registry, source, dest = self._setup(tmp_path)
        if operation == "release":
            os.makedirs(dest)
            Path(dest, "kept.txt").write_text("kept")
        registry.register("alice", "repo", dest, source)
        registry.release_unsupported_status = status

        with patch.dict(sys.modules, {"requests": registry.module()}):
            with pytest.raises(CowDaemonReleaseUnsupportedError) as refused:
                if operation == "create":
                    backend.create_clone_at_path(source, dest)
                else:
                    backend.release_clone_at_path(dest)

        message = str(refused.value)
        assert "0.4.0" in message
        assert "/" not in message and "daemon:8081" not in message
        assert ("alice", "repo") in registry.clones and registry.deletes == []
        assert os.path.exists(dest) == (operation == "release")

    def test_symlinked_daemon_base_still_recognises_its_own_row(self, tmp_path: Path):
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend
        from code_indexer.server.utils.config_manager import CowDaemonConfig

        _unused, registry, source, dest = self._setup(tmp_path)
        link = tmp_path / "base-link"
        link.symlink_to(tmp_path)
        backend = CowDaemonBackend(
            config=CowDaemonConfig(
                daemon_url="http://daemon:8081",
                api_key="test-api-key",
                mount_point=str(tmp_path),
                daemon_storage_path=str(link),
            ),
            visibility_waiter=_noop_visibility_waiter,
        )
        registry.resolve_paths = True
        registry.register(
            "alice", "repo", str(link / "activated-repos/alice/repo"), source
        )

        with patch.dict(sys.modules, {"requests": registry.module()}):
            assert backend.release_clone_at_path(dest) is True

        assert registry.clones == {} and len(registry.releases) == 1

    def test_lookup_404_without_a_code_is_not_read_as_released(self, tmp_path: Path):
        from tests.utils.cow_daemon_registry import _response

        backend, registry, source, dest = self._setup(tmp_path)
        registry.register("alice", "repo", dest, source)
        daemon = registry.module()
        real_get = daemon.get
        setattr(
            daemon,
            "get",
            lambda url, **kw: (
                _response(404, {"detail": "Not Found"})
                if "/clones/" in url
                else real_get(url, **kw)
            ),
        )

        with patch.dict(sys.modules, {"requests": daemon}):
            with pytest.raises(RuntimeError, match="nothing was released") as e:
                backend.release_clone_at_path(dest)

        assert "/" not in str(e.value) and registry.releases == []

    def test_release_support_is_checked_once_and_an_old_daemon_rechecked(
        self, tmp_path: Path
    ):
        from cidx_backend_workspace.clone import CowDaemonReleaseUnsupportedError

        backend, registry, source, dest = self._setup(tmp_path)
        registry.version = "0.3.0"
        with patch.dict(sys.modules, {"requests": registry.module()}):
            with pytest.raises(CowDaemonReleaseUnsupportedError):
                backend.observe_clone_at_path(dest)
            registry.version = "0.4.0"
            assert backend.release_clone_at_path(dest) is True
            assert backend.release_clone_at_path(dest) is True

        assert registry.health_checks == 2

    def test_self_heal_fails_closed_when_destination_lookup_errors(
        self, tmp_path: Path
    ):
        backend, registry, source, dest = self._setup(tmp_path)
        registry.register("alice", "repo", dest, source)
        real_lstat = os.lstat

        def eio_on_dest(path, *args, **kwargs):
            if os.fspath(path) == dest:
                raise OSError(errno.EIO, "I/O error")
            return real_lstat(path, *args, **kwargs)

        with patch.dict(sys.modules, {"requests": registry.module()}):
            with patch.object(os, "lstat", side_effect=eio_on_dest):
                with pytest.raises(OSError):
                    backend.create_clone_at_path(source, dest)

        assert registry.releases == [] and registry.deletes == []
        assert ("alice", "repo") in registry.clones

    def test_self_heal_refuses_when_destination_exists_at_self_heal_time(
        self, tmp_path: Path
    ):
        from cidx_backend_workspace.clone import CloneRegistrationConflictError

        backend, registry, source, dest = self._setup(tmp_path)
        registry.register("alice", "repo", dest, source)

        def winner_lands(_body: dict) -> None:
            os.makedirs(dest)
            Path(dest, "winner.txt").write_text("live")

        registry.on_post = winner_lands
        with patch.dict(sys.modules, {"requests": registry.module()}):
            with pytest.raises(CloneRegistrationConflictError):
                backend.create_clone_at_path(source, dest)

        assert registry.deletes == [] and registry.releases == []
        assert Path(dest, "winner.txt").read_text() == "live"


class TestCowDaemonBackendListClones:
    """Tests for CowDaemonBackend.list_clones()."""

    def test_list_clones_get_request_with_namespace_param(self):
        """list_clones GETs /api/v1/clones?namespace=X."""
        backend = _make_cow_backend()
        data = [{"namespace": "ns", "name": "c1"}]
        get_resp = _make_response(200, data)
        get_resp.json.return_value = data
        mock_req = _mock_requests_module(get_resp=get_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.list_clones("ns")

        mock_req.get.assert_called_once()
        call_args = mock_req.get.call_args
        assert "/api/v1/clones" in call_args[0][0]
        assert call_args[1]["params"]["namespace"] == "ns"
        assert result == data

    def test_list_clones_sanitizes_dotted_namespace(self):
        """Bug #1084: list_clones sanitizes dots->underscores (symmetry with create/delete)."""
        backend = _make_cow_backend()
        get_resp = _make_response(200, [])
        get_resp.json.return_value = []
        mock_req = _mock_requests_module(get_resp=get_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.list_clones("example.trace.x")

        assert mock_req.get.call_args[1]["params"]["namespace"] == "example_trace_x"

    def test_list_clones_sends_bearer_auth(self):
        """list_clones includes Authorization Bearer header."""
        backend = _make_cow_backend()
        get_resp = _make_response(200, [])
        get_resp.json.return_value = []
        mock_req = _mock_requests_module(get_resp=get_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.list_clones("ns")

        headers = mock_req.get.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer test-api-key"


class TestCowDaemonBackendCloneExists:
    """Tests for CowDaemonBackend.clone_exists()."""

    def test_clone_exists_returns_true_on_200(self):
        """clone_exists returns True when daemon returns 200."""
        backend = _make_cow_backend()
        get_resp = _make_response(200)
        mock_req = _mock_requests_module(get_resp=get_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.clone_exists("ns", "my-clone")

        assert result is True

    def test_clone_exists_returns_false_on_404(self):
        """clone_exists returns False when daemon returns 404."""
        backend = _make_cow_backend()
        get_resp = _make_response(404)
        mock_req = _mock_requests_module(get_resp=get_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.clone_exists("ns", "gone")

        assert result is False

    def test_clone_exists_sends_bearer_auth(self):
        """clone_exists includes Authorization Bearer header."""
        backend = _make_cow_backend()
        get_resp = _make_response(200)
        mock_req = _mock_requests_module(get_resp=get_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.clone_exists("ns", "c")

        headers = mock_req.get.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer test-api-key"

    def test_clone_exists_url_contains_namespace_and_name(self):
        """clone_exists GETs /api/v1/clones/{namespace}/{name}."""
        backend = _make_cow_backend()
        get_resp = _make_response(200)
        mock_req = _mock_requests_module(get_resp=get_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.clone_exists("myns", "mycl")

        url = mock_req.get.call_args[0][0]
        assert "myns/mycl" in url

    def test_clone_exists_sanitizes_dotted_identifiers(self):
        """Bug #1084: clone_exists sanitizes dots->underscores (symmetry with create/delete)."""
        backend = _make_cow_backend()
        get_resp = _make_response(200)
        mock_req = _mock_requests_module(get_resp=get_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.clone_exists("ns.with.dots", "v_1.2")

        url = mock_req.get.call_args[0][0]
        assert url.endswith("/api/v1/clones/ns_with_dots/v_1_2")


# ---------------------------------------------------------------------------
# Path traversal validation
# ---------------------------------------------------------------------------


class TestPathTraversalValidation:
    """LocalCloneBackend rejects namespace/name with traversal characters."""

    def test_namespace_with_double_dot_raises(self, tmp_path: Path):
        """namespace='../evil' raises ValueError."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        with pytest.raises(ValueError, match="invalid characters"):
            backend.create_clone("/src", "../evil", "name")

    def test_name_with_slash_raises(self, tmp_path: Path):
        """name='a/b' raises ValueError."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        with pytest.raises(ValueError, match="invalid characters"):
            backend.clone_exists("ns", "a/b")

    def test_namespace_with_null_byte_raises(self, tmp_path: Path):
        """namespace containing null byte raises ValueError."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        with pytest.raises(ValueError, match="invalid characters"):
            backend.list_clones("ns\x00evil")


# ---------------------------------------------------------------------------
# LocalCloneBackend delete error path
# ---------------------------------------------------------------------------


class TestLocalCloneBackendDeleteErrors:
    """LocalCloneBackend.delete_clone RAISES a classified error on OSError.

    Bug #1844: this used to return False, and the one real caller
    (``CleanupManager._delete_index``) discarded the result -- so a failed
    deletion was recorded as a success, the path left the cleanup queue and
    its durable pending-deletion row was deleted. That is a permanent,
    invisible disk leak (Messi Rule #13), so a failure is now loud and
    carries the kernel errno.
    """

    def test_delete_clone_raises_classified_error_on_os_error(self, tmp_path: Path):
        """A non-retryable OSError raises SnapshotDeleteError, not False."""
        from code_indexer.global_repos.snapshot_deletion_errors import (
            SnapshotDeleteError,
        )
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        clone_dir = tmp_path / ".versioned" / "ns" / "clone"
        clone_dir.mkdir(parents=True)

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        with patch(
            "shutil.rmtree", side_effect=OSError(errno.EACCES, "permission denied")
        ):
            with pytest.raises(SnapshotDeleteError) as caught:
                backend.delete_clone(str(clone_dir))

        assert caught.value.errno_name == "EACCES"

    def test_delete_clone_raises_in_use_error_when_the_tree_is_still_held(
        self, tmp_path: Path
    ):
        """ENOTEMPTY means 'something still holds this' -- a retryable
        condition the old False return could not express at all."""
        from code_indexer.global_repos.snapshot_deletion_errors import (
            SnapshotInUseError,
        )
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        clone_dir = tmp_path / ".versioned" / "ns" / "clone"
        clone_dir.mkdir(parents=True)

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        with patch("shutil.rmtree", side_effect=OSError(errno.ENOTEMPTY, "not empty")):
            with pytest.raises(SnapshotInUseError) as caught:
                backend.delete_clone(str(clone_dir))

        assert caught.value.errno_name == "ENOTEMPTY"


# ---------------------------------------------------------------------------
# CloneBackendFactory missing config guards
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# LocalCloneBackend.create_clone timeout forwarding (Commit 2)
# ---------------------------------------------------------------------------


class TestLocalCloneBackendCreateCloneTimeout:
    """Tests for LocalCloneBackend.create_clone() timeout parameter (Commit 2)."""

    def test_create_clone_forwards_timeout_to_subprocess(self, tmp_path: Path):
        """create_clone(timeout=X) passes timeout=X to subprocess.run."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = tmp_path / "source"
        source.mkdir()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            backend.create_clone(str(source), "ns", "clone-t", timeout=42)

        call_kwargs = mock_run.call_args[1]
        assert call_kwargs.get("timeout") == 42

    def test_create_clone_timeout_none_by_default(self, tmp_path: Path):
        """create_clone without timeout= passes timeout=None to subprocess.run."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = tmp_path / "source"
        source.mkdir()

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            backend.create_clone(str(source), "ns", "clone-default")

        call_kwargs = mock_run.call_args[1]
        assert call_kwargs.get("timeout") is None


# ---------------------------------------------------------------------------
# LocalCloneBackend.create_clone_at_path (Commit 2)
# ---------------------------------------------------------------------------


class TestLocalCloneBackendCreateCloneAtPath:
    """Tests for LocalCloneBackend.create_clone_at_path()."""

    def test_create_clone_at_path_calls_cp_with_dash_a_when_preserve_attrs(
        self, tmp_path: Path
    ):
        """create_clone_at_path uses -a flag when preserve_attrs=True (default)."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = str(tmp_path / "source")
        dest = str(tmp_path / "dest")

        with patch(
            "code_indexer.server.storage.shared.clone_backend"
            ".run_cancellable_subprocess"
        ) as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            backend.create_clone_at_path(source, dest)

        cmd = mock_run.call_args[0][0]
        assert "-a" in cmd
        assert "-r" not in cmd

    def test_create_clone_at_path_calls_cp_with_dash_r_when_no_preserve_attrs(
        self, tmp_path: Path
    ):
        """create_clone_at_path uses -r flag when preserve_attrs=False."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = str(tmp_path / "source")
        dest = str(tmp_path / "dest")

        with patch(
            "code_indexer.server.storage.shared.clone_backend"
            ".run_cancellable_subprocess"
        ) as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            backend.create_clone_at_path(source, dest, preserve_attrs=False)

        cmd = mock_run.call_args[0][0]
        assert "-r" in cmd
        assert "-a" not in cmd

    def test_create_clone_at_path_includes_reflink_auto(self, tmp_path: Path):
        """create_clone_at_path always includes --reflink=auto."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = str(tmp_path / "source")
        dest = str(tmp_path / "dest")

        with patch(
            "code_indexer.server.storage.shared.clone_backend"
            ".run_cancellable_subprocess"
        ) as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            backend.create_clone_at_path(source, dest)

        cmd = mock_run.call_args[0][0]
        assert "--reflink=auto" in cmd

    def test_create_clone_at_path_returns_dest_path(self, tmp_path: Path):
        """create_clone_at_path returns the caller-specified dest_path."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = str(tmp_path / "source")
        dest = str(tmp_path / "my_dest")

        with patch(
            "code_indexer.server.storage.shared.clone_backend"
            ".run_cancellable_subprocess"
        ) as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = backend.create_clone_at_path(source, dest)

        assert result == dest

    def test_create_clone_at_path_forwards_timeout(self, tmp_path: Path):
        """create_clone_at_path passes timeout= to subprocess.run."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = str(tmp_path / "source")
        dest = str(tmp_path / "dest")

        with patch(
            "code_indexer.server.storage.shared.clone_backend"
            ".run_cancellable_subprocess"
        ) as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            backend.create_clone_at_path(source, dest, timeout=99)

        call_kwargs = mock_run.call_args[1]
        assert call_kwargs.get("timeout") == 99

    def test_create_clone_at_path_propagates_called_process_error(self, tmp_path: Path):
        """create_clone_at_path propagates CalledProcessError from cp."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = str(tmp_path / "source")
        dest = str(tmp_path / "dest")

        with patch(
            "code_indexer.server.storage.shared.clone_backend"
            ".run_cancellable_subprocess",
            side_effect=subprocess.CalledProcessError(1, "cp"),
        ):
            with pytest.raises(subprocess.CalledProcessError):
                backend.create_clone_at_path(source, dest)

    def test_create_clone_at_path_propagates_timeout_expired(self, tmp_path: Path):
        """create_clone_at_path propagates subprocess.TimeoutExpired."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = str(tmp_path / "source")
        dest = str(tmp_path / "dest")

        with patch(
            "code_indexer.server.storage.shared.clone_backend"
            ".run_cancellable_subprocess",
            side_effect=subprocess.TimeoutExpired("cp", 5),
        ):
            with pytest.raises(subprocess.TimeoutExpired):
                backend.create_clone_at_path(source, dest, timeout=5)

    def test_create_clone_at_path_passes_source_and_dest_to_cp(self, tmp_path: Path):
        """create_clone_at_path passes source_path and dest_path to cp."""
        from code_indexer.server.storage.shared.clone_backend import LocalCloneBackend

        backend = LocalCloneBackend(versioned_base=str(tmp_path))
        source = str(tmp_path / "my_source")
        dest = str(tmp_path / "my_dest")

        with patch(
            "code_indexer.server.storage.shared.clone_backend"
            ".run_cancellable_subprocess"
        ) as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            backend.create_clone_at_path(source, dest)

        cmd = mock_run.call_args[0][0]
        assert source in cmd
        assert dest in cmd


# ---------------------------------------------------------------------------
# CowDaemonBackend._sanitize_identifier (Commit 2)
# ---------------------------------------------------------------------------


class TestCowDaemonBackendSanitizeIdentifier:
    """Tests for CowDaemonBackend._sanitize_identifier()."""

    def test_sanitize_replaces_dots_with_underscores(self):
        """_sanitize_identifier replaces dots with underscores."""
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        result = CowDaemonBackend._sanitize_identifier(
            "example_trace_sample.example.com-global"
        )
        assert result == "example_trace_sample_example_com-global"

    def test_sanitize_leaves_safe_chars_untouched(self):
        """_sanitize_identifier does not change alphanumeric, hyphen, or underscore."""
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        result = CowDaemonBackend._sanitize_identifier("my-repo_name123")
        assert result == "my-repo_name123"

    def test_sanitize_replaces_multiple_dots(self):
        """_sanitize_identifier replaces every dot, not just the first."""
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        result = CowDaemonBackend._sanitize_identifier("a.b.c")
        assert result == "a_b_c"

    def test_sanitize_replaces_at_symbol_with_underscore(self):
        """Issue #1465: _sanitize_identifier must strip '@' from email usernames.

        Real cluster usernames are email addresses (e.g.
        'Jane.Doe@example.com'). The daemon rejects namespace/name
        values containing '@' with HTTP 400 VALIDATION_ERROR. Prior to the
        fix, _sanitize_identifier only replaced '.', leaving '@' intact and
        breaking activation fleet-wide for every email-style username.
        """
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        result = CowDaemonBackend._sanitize_identifier("Jane.Doe@example.com")
        assert "@" not in result
        assert result == "Jane_Doe_example_com"

    def test_sanitize_replaces_plus_sign(self):
        """_sanitize_identifier strips '+' (valid in email plus-addressing)."""
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        result = CowDaemonBackend._sanitize_identifier("seba+test@example.com")
        assert result == "seba_test_example_com"

    @pytest.mark.parametrize(
        "alias",
        [
            "Jane.Doe@example.com",
            "seba+test@example.com",
            "user name@example.com",
            "user@sub.example.co.uk",
            "my-repo_name123",
            "a.b.c",
        ],
    )
    def test_sanitize_result_always_matches_daemon_allowed_charset(self, alias):
        """_sanitize_identifier output must always satisfy the daemon's own
        validation rule: alphanumeric, hyphens, and underscores only.

        This is the general contract the daemon enforces server-side; any
        realistic username/alias (dots, '@', '+', spaces) must sanitize down
        to a string matching this charset, not just the previously-handled
        dot case.
        """
        import re

        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        result = CowDaemonBackend._sanitize_identifier(alias)
        assert re.fullmatch(r"[A-Za-z0-9_-]+", result), (
            f"sanitized alias {result!r} (from {alias!r}) contains characters "
            "outside the daemon's allowed charset"
        )


# ---------------------------------------------------------------------------
# CowDaemonBackend.create_clone_at_path (Commit 2)
# ---------------------------------------------------------------------------


class TestCowDaemonBackendCreateCloneAtPath:
    """Tests for CowDaemonBackend.create_clone_at_path()."""

    def test_create_clone_at_path_posts_to_clones_endpoint(self):
        """create_clone_at_path POSTs to /api/v1/clones."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "job-123"})
        poll_resp = _make_response(
            200, {"status": "completed", "clone_path": "ns/name"}
        )
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path(
                "/mnt/example-index/src/repo", "/mnt/example-index/myns/myclone"
            )

        mock_req.post.assert_called_once()
        url = mock_req.post.call_args[0][0]
        assert "/api/v1/clones" in url

    def test_create_clone_at_path_includes_dest_path_in_body(self):
        """create_clone_at_path sends dest_path in POST body."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "job-abc"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "ns/cl"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)
        dest = "/mnt/example-index/myns/myclone"

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path("/mnt/example-index/src/repo", dest)

        body = mock_req.post.call_args[1]["json"]
        assert body["dest_path"] == dest

    def test_create_clone_at_path_includes_source_path_in_body(self):
        """create_clone_at_path sends source_path in POST body."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "j"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "ns/cl"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path(
                "/mnt/example-index/src/myrepo", "/mnt/example-index/ns/cl"
            )

        body = mock_req.post.call_args[1]["json"]
        assert body["source_path"] == "/mnt/example-index/src/myrepo"

    def test_create_clone_at_path_sanitizes_namespace_from_dest_path(self):
        """create_clone_at_path derives namespace from dest_path parent directory, sanitized."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "j2"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "ns/cl"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        # dest_path parent name contains dots — must be sanitized
        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path(
                "/mnt/example-index/src/repo",
                "/mnt/example-index/jane.doe/myclone",
            )

        body = mock_req.post.call_args[1]["json"]
        assert body["namespace"] == "jane_doe"

    def test_create_clone_at_path_sanitizes_name_from_dest_path(self):
        """create_clone_at_path derives name from dest_path basename, sanitized."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "j3"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "ns/cl"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path(
                "/mnt/example-index/src/repo",
                "/mnt/example-index/ns/my.clone.v1",
            )

        body = mock_req.post.call_args[1]["json"]
        assert body["name"] == "my_clone_v1"

    def test_create_clone_at_path_returns_caller_specified_dest_path(self):
        """create_clone_at_path returns the caller-specified dest_path, not daemon clone_path."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "j4"})
        poll_resp = _make_response(
            200, {"status": "completed", "clone_path": "something/else"}
        )
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)
        dest = "/mnt/example-index/myns/myclone"

        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.create_clone_at_path("/mnt/example-index/src/repo", dest)

        assert result == dest

    def test_create_clone_at_path_sends_bearer_auth(self):
        """create_clone_at_path includes Authorization Bearer header."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "j5"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "ns/cl"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path(
                "/mnt/example-index/src/repo", "/mnt/example-index/ns/cl"
            )

        headers = mock_req.post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer test-api-key"

    def test_forwards_preserve_attrs_true_in_post_body(self):
        """Bug #1343 AC-3: preserve_attrs=True must appear in the POST body
        sent to the daemon so it can preserve working-tree mtimes (the
        activation CoW-rehash fix depends on this being forwarded, not
        silently dropped)."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "job-pa-true"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "x"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path(
                "/mnt/example-index/src/repo",
                "/mnt/example-index/dest/repo",
                preserve_attrs=True,
            )

        body = mock_req.post.call_args[1]["json"]
        assert body["preserve_attrs"] is True

    def test_forwards_preserve_attrs_false_in_post_body(self):
        """Bug #1343 AC-3: preserve_attrs=False must also appear (not
        silently dropped/defaulted to True)."""
        backend = _make_cow_backend()
        post_resp = _make_response(202, {"job_id": "job-pa-false"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "x"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path(
                "/mnt/example-index/src/repo",
                "/mnt/example-index/dest/repo",
                preserve_attrs=False,
            )

        body = mock_req.post.call_args[1]["json"]
        assert body["preserve_attrs"] is False


class TestCowDaemonBackendTranslateFromDaemonPath:
    """Story #1034: CowDaemonBackend._translate_from_daemon_path reverses daemon-local path to CIDX view."""

    def _make_backend_with_translation(self):
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend
        from code_indexer.server.utils.config_manager import CowDaemonConfig

        config = CowDaemonConfig(
            daemon_url="http://daemon:8081",
            api_key="key",
            mount_point="/example/mount",
            poll_interval_seconds=1,
            timeout_seconds=30,
            daemon_storage_path="/srv/example/storage",
        )
        return CowDaemonBackend(config=config)

    def test_translate_from_daemon_path_strips_daemon_prefix_and_adds_mount_point(self):
        """Daemon absolute path /srv/example/storage/ns/name -> /example/mount/ns/name."""
        backend = self._make_backend_with_translation()
        result = backend._translate_from_daemon_path(
            "/srv/example/storage/example_trace_sample/v_123"
        )
        assert result == "/example/mount/example_trace_sample/v_123"

    def test_translate_from_daemon_path_handles_path_without_leading_slash(self):
        """Daemon returns path without leading slash (e.g. 'srv/example/storage/ns/name')."""
        backend = self._make_backend_with_translation()
        result = backend._translate_from_daemon_path("srv/example/storage/myns/v_456")
        assert result == "/example/mount/myns/v_456"

    def test_translate_from_daemon_path_no_daemon_storage_path_uses_original_behaviour(
        self,
    ):
        """When daemon_storage_path unset, prepends mount_point directly to clone_path."""
        backend = _make_cow_backend()  # no daemon_storage_path
        result = backend._translate_from_daemon_path("ns/clone-001")
        assert result == "/mnt/example-index/ns/clone-001"


class TestCowDaemonBackendPathTranslation:
    """Story #1034: CowDaemonBackend translates CIDX NFS paths to daemon-local XFS paths."""

    def _make_cow_config_with_translation(self):
        from code_indexer.server.utils.config_manager import CowDaemonConfig

        return CowDaemonConfig(
            daemon_url="http://daemon:8081",
            api_key="test-api-key",
            mount_point="/example/mount",
            poll_interval_seconds=1,
            timeout_seconds=30,
            daemon_storage_path="/srv/example/storage",
        )

    def test_create_clone_at_path_translates_paths_when_daemon_storage_path_set(self):
        """Story #1034: CowDaemonBackend must translate mount_point to daemon_storage_path for both source and dest."""
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        config = self._make_cow_config_with_translation()
        backend = CowDaemonBackend(
            config=config, visibility_waiter=_noop_visibility_waiter
        )

        post_resp = _make_response(202, {"job_id": "job-translate"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "ns/cl"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path(
                "/example/mount/golden-repos/myrepo",
                "/example/mount/golden-repos/myrepo/.versioned/ns/v_123",
            )

        body = mock_req.post.call_args[1]["json"]
        assert body["source_path"] == "/srv/example/storage/golden-repos/myrepo"
        assert (
            body["dest_path"]
            == "/srv/example/storage/golden-repos/myrepo/.versioned/ns/v_123"
        )

    def test_create_clone_at_path_identity_translation_when_daemon_storage_path_equals_mount_point(
        self,
    ):
        """Bug #1320: when daemon_storage_path equals mount_point (co-located, no cross-host
        NFS separation -- the shared _make_cow_backend() fixture default), translation is an
        identity map: paths under mount_point pass through unchanged. The distinct "unset
        daemon_storage_path + translation required -> raises" scenario is covered by
        TestCowDaemonBackendTranslateToDaemonPathGuard."""
        backend = _make_cow_backend()  # daemon_storage_path == mount_point (identity)

        post_resp = _make_response(202, {"job_id": "job-notr"})
        poll_resp = _make_response(200, {"status": "completed", "clone_path": "ns/cl"})
        mock_req = _mock_requests_module(post_resp=post_resp, get_resp=poll_resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path(
                "/mnt/example-index/golden-repos/src",
                "/mnt/example-index/golden-repos/dst",
            )

        body = mock_req.post.call_args[1]["json"]
        assert body["source_path"] == "/mnt/example-index/golden-repos/src"
        assert body["dest_path"] == "/mnt/example-index/golden-repos/dst"

    def test_create_clone_at_path_rejects_path_outside_mount_point(self):
        """If daemon_storage_path is set, paths NOT under mount_point raise ValueError."""
        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        config = self._make_cow_config_with_translation()
        backend = CowDaemonBackend(config=config)

        with pytest.raises(ValueError, match="not under mount_point"):
            backend.create_clone_at_path(
                "/elsewhere/golden-repos/src",
                "/elsewhere/golden-repos/dst",
            )


class TestCowDaemonBackendTranslateToDaemonPathGuard:
    """Bug #1320: _translate_to_daemon_path must fail loud, not silently pass through
    an untranslatable path, when translation is genuinely required but daemon_storage_path
    is not configured (root cause of the production HTTP 400 PATH_NOT_ALLOWED failure).
    """

    def _make_backend(self, *, mount_point: str, daemon_storage_path):
        from dataclasses import replace

        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        config = replace(
            _make_cow_config(),
            mount_point=mount_point,
            daemon_storage_path=daemon_storage_path,
        )
        return CowDaemonBackend(
            config=config, visibility_waiter=_noop_visibility_waiter
        )

    def test_raises_when_daemon_storage_path_unset_and_path_under_mount_point(self):
        """daemon_storage_path=None + path under mount_point => translation IS required
        but impossible => must raise a clear, actionable configuration error (not silently
        pass through the untranslatable mount-point path, which the daemon rejects with
        HTTP 400 PATH_NOT_ALLOWED)."""
        backend = self._make_backend(
            mount_point="/example/mount", daemon_storage_path=None
        )

        with pytest.raises(ValueError) as exc_info:
            backend._translate_to_daemon_path("/example/mount/.versioned/ns/v_123")

        message = str(exc_info.value)
        assert "daemon_storage_path" in message
        assert "not configured" in message
        assert "/example/mount/.versioned/ns/v_123" in message
        assert "/example/mount" in message

    def test_no_op_when_mount_point_unset(self):
        """Genuine no-op: mount_point itself unset (no CoW daemon mount context at all)
        => passthrough unchanged, no raise."""
        backend = self._make_backend(mount_point="", daemon_storage_path=None)

        result = backend._translate_to_daemon_path("/some/arbitrary/path")

        assert result == "/some/arbitrary/path"

    def test_no_op_when_path_not_under_mount_point(self):
        """Genuine no-op: path is not under mount_point at all (not a CoW-managed path)
        => passthrough unchanged, no raise, even though daemon_storage_path is unset."""
        backend = self._make_backend(
            mount_point="/example/mount", daemon_storage_path=None
        )

        result = backend._translate_to_daemon_path("/src/some-other-repo")

        assert result == "/src/some-other-repo"

    def test_no_op_when_daemon_storage_path_configured_correctly(self):
        """Sanity: with daemon_storage_path properly configured, translation succeeds
        (no raise) — the guard only fires on the unconfigured case."""
        backend = self._make_backend(
            mount_point="/example/mount",
            daemon_storage_path="/srv/example/storage",
        )

        result = backend._translate_to_daemon_path("/example/mount/.versioned/ns/v_123")

        assert result == "/srv/example/storage/.versioned/ns/v_123"


class TestBug1337GoldenReposSymlinkTranslation:
    """Bug #1337: confirms _translate_to_daemon_path already handles a REAL,
    filesystem-symlinked golden_repos_dir correctly. The root cause of the
    per-user activation failure ("... is not under mount_point ... or
    daemon_storage_path ... cannot translate to daemon view") is NOT in this
    function -- it already raises correctly when the golden clone is a plain
    directory outside the CoW tree. The bug is upstream provisioning drift:
    golden-repos was never made a symlink into the CoW mount. These are
    characterization/regression tests guarding the existing, correct behavior
    so a future change cannot silently break it again.
    """

    def test_symlinked_golden_repos_dir_resolves_under_mount_point_translates(
        self, tmp_path
    ):
        """A golden repo path reached via a REAL symlinked golden_repos_dir
        (-> mount_point) is translated to daemon_storage_path form -- the
        fixed-per-Bug#1337 provisioning shape."""
        from dataclasses import replace

        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        mount_point = tmp_path / "mnt-cow-storage"
        mount_point.mkdir()
        (mount_point / "golden-repos").mkdir()

        golden_repos_dir = tmp_path / "cidx-server-data" / "golden-repos"
        golden_repos_dir.parent.mkdir(parents=True)
        golden_repos_dir.symlink_to(mount_point / "golden-repos")

        config = replace(
            _make_cow_config(),
            mount_point=str(mount_point),
            daemon_storage_path="/srv/example/storage",
        )
        backend = CowDaemonBackend(
            config=config, visibility_waiter=_noop_visibility_waiter
        )

        golden_path = str(golden_repos_dir / "myrepo")
        result = backend._translate_to_daemon_path(golden_path)

        assert result == "/srv/example/storage/golden-repos/myrepo"

    def test_plain_golden_repos_dir_outside_cow_tree_raises(self, tmp_path):
        """Bug #1337 repro: golden_repos_dir is a PLAIN directory (never
        symlinked into the CoW mount) -- realpath == itself, not under
        mount_point or daemon_storage_path -- must raise, matching the
        verbatim staging error from the bug report."""
        from dataclasses import replace

        from code_indexer.server.storage.shared.clone_backend import CowDaemonBackend

        golden_repos_dir = tmp_path / "cidx-server-data" / "golden-repos"
        golden_repos_dir.mkdir(parents=True)

        config = replace(
            _make_cow_config(),
            mount_point="/example/mount",
            daemon_storage_path="/srv/example/storage",
        )
        backend = CowDaemonBackend(
            config=config, visibility_waiter=_noop_visibility_waiter
        )

        golden_path = str(golden_repos_dir / "myrepo")
        with pytest.raises(ValueError, match="cannot translate to daemon view"):
            backend._translate_to_daemon_path(golden_path)


class TestCloneBackendFactoryMissingConfig:
    """Factory raises ValueError when required config is None."""

    def test_ontap_backend_without_config_raises_value_error(self):
        """Factory raises ValueError for 'ontap' when ontap_config is None."""
        from code_indexer.server.storage.shared.clone_backend import CloneBackendFactory

        with pytest.raises(ValueError, match="ontap_config is required"):
            CloneBackendFactory.create(clone_backend_type="ontap", ontap_config=None)

    def test_cow_daemon_backend_without_config_raises_value_error(self):
        """Factory raises ValueError for 'cow-daemon' when cow_daemon_config is None."""
        from code_indexer.server.storage.shared.clone_backend import CloneBackendFactory

        with pytest.raises(ValueError, match="cow_daemon_config is required"):
            CloneBackendFactory.create(
                clone_backend_type="cow-daemon", cow_daemon_config=None
            )


# ---------------------------------------------------------------------------
# DelegatedCloneBackend: delegates the activated-repo CoW clone
# to the content service; performs NO cidx-side filesystem copy.
# ---------------------------------------------------------------------------


class _FakeRequestException(Exception):
    """Stand-in for requests.RequestException in delegated-backend tests."""


def _make_content_service_config(timeout_seconds: int = 30):
    from code_indexer.server.utils.config_manager import ContentServiceConfig

    return ContentServiceConfig(
        endpoint="http://content.example.com:8080",
        api_key="test-api-key",
        mount_point="/mnt/example-index",
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=1,
    )


def _make_delegated_backend(versioned_base: str, timeout_seconds: int = 30):
    from code_indexer.server.storage.shared.clone_backend import DelegatedCloneBackend

    return DelegatedCloneBackend(
        config=_make_content_service_config(timeout_seconds=timeout_seconds),
        versioned_base=versioned_base,
        visibility_waiter=_noop_visibility_waiter,
    )


def _mock_delegated_requests(post_resp=None, post_side_effect=None):
    """MagicMock requests module for the delegated backend, with a real
    RequestException class so `except requests.RequestException` matches."""
    mock_req = MagicMock()
    mock_req.RequestException = _FakeRequestException
    if post_side_effect is not None:
        mock_req.post.side_effect = post_side_effect
    elif post_resp is not None:
        mock_req.post.return_value = post_resp
    return mock_req


class TestDelegatedCloneBackendCreateCloneAtPath:
    """create_clone_at_path forwards to the content service over HTTP (no local cp)."""

    def test_posts_source_and_dest_to_cow_clone_path(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        resp = _make_response(200, {"dest_path": "/d", "method": "reflink"})
        mock_req = _mock_delegated_requests(post_resp=resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.create_clone_at_path(
                "/mnt/example-index/src/repo", "/mnt/example-index/activated/u/repo"
            )

        mock_req.post.assert_called_once()
        url = mock_req.post.call_args[0][0]
        assert url == "http://content.example.com:8080/clone-path"
        body = mock_req.post.call_args[1]["json"]
        assert body["source_path"] == "/mnt/example-index/src/repo"
        assert body["dest_path"] == "/mnt/example-index/activated/u/repo"
        assert body["preserve_attrs"] is True
        # Returns the dest_path (CIDX-view), like every other backend.
        assert result == "/mnt/example-index/activated/u/repo"

    def test_sends_bearer_auth_and_timeout(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path), timeout_seconds=42)
        resp = _make_response(200, {"method": "reflink"})
        mock_req = _mock_delegated_requests(post_resp=resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path("/src", "/dst")

        headers = mock_req.post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer test-api-key"
        # Falls back to config timeout when caller passes none.
        assert mock_req.post.call_args[1]["timeout"] == 42

    def test_forwards_preserve_attrs_false(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        resp = _make_response(200, {})
        mock_req = _mock_delegated_requests(post_resp=resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path("/src", "/dst", preserve_attrs=False)

        assert mock_req.post.call_args[1]["json"]["preserve_attrs"] is False

    def test_raises_runtime_error_on_http_error_no_local_fallback(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        resp = _make_response(500, {})
        resp.text = "boom"
        mock_req = _mock_delegated_requests(post_resp=resp)

        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(RuntimeError, match="HTTP 500"):
                backend.create_clone_at_path("/src", "/dst")

    def test_raises_on_transport_error_no_local_fallback(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(
            post_side_effect=_FakeRequestException("conn refused")
        )

        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(RuntimeError, match="clone request to"):
                backend.create_clone_at_path("/src", "/dst")

    def test_cancel_check_before_request_skips_post(self, tmp_path):
        from code_indexer.server.utils.cancellable_subprocess import (
            SubprocessCancelledError,
        )

        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(post_resp=_make_response(200, {}))

        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(SubprocessCancelledError):
                backend.create_clone_at_path("/src", "/dst", cancel_check=lambda: True)

        mock_req.post.assert_not_called()

    def test_cancel_check_after_request_raises(self, tmp_path):
        from code_indexer.server.utils.cancellable_subprocess import (
            SubprocessCancelledError,
        )

        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(post_resp=_make_response(200, {}))
        # Fire on the SECOND consultation (after the POST completes).
        calls = {"n": 0}

        def cancel_check() -> bool:
            calls["n"] += 1
            return calls["n"] >= 2

        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(SubprocessCancelledError):
                backend.create_clone_at_path("/src", "/dst", cancel_check=cancel_check)

        mock_req.post.assert_called_once()

    def test_waits_for_visibility_of_dest(self, tmp_path):
        from code_indexer.server.storage.shared.clone_backend import (
            DelegatedCloneBackend,
        )

        seen = []
        backend = DelegatedCloneBackend(
            config=_make_content_service_config(),
            versioned_base=str(tmp_path),
            visibility_waiter=lambda p: seen.append(p),
        )
        mock_req = _mock_delegated_requests(post_resp=_make_response(200, {}))

        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path("/src", "/mnt/dst")

        assert seen == ["/mnt/dst"]


class TestDelegatedCloneBackendWorkingCopies:
    """Mount-less activations: clone (if_absent), stat and delete of a working
    copy through the content service, never looking at this pod's disk."""

    def test_clone_working_copy_sends_if_absent_and_skips_visibility(self, tmp_path):
        from code_indexer.server.storage.shared.clone_backend import (
            DelegatedCloneBackend,
        )

        seen = []
        backend = DelegatedCloneBackend(
            config=_make_content_service_config(),
            versioned_base=str(tmp_path),
            visibility_waiter=lambda p: seen.append(p),
        )
        mock_req = _mock_delegated_requests(
            post_resp=_make_response(200, {"method": "reflink"})
        )
        with patch.dict(sys.modules, {"requests": mock_req}):
            result = backend.clone_working_copy("/g/repo", "/a/u/repo")

        assert result == "/a/u/repo"
        assert (
            mock_req.post.call_args[0][0]
            == "http://content.example.com:8080/clone-path"
        )
        assert mock_req.post.call_args[1]["json"] == {
            "source_path": "/g/repo",
            "dest_path": "/a/u/repo",
            "preserve_attrs": True,
            "if_absent": True,
        }
        assert seen == []

    def test_clone_working_copy_409_is_destination_exists(self, tmp_path):
        from code_indexer.server.storage.shared.clone_backend import (
            CloneDestinationExistsError,
        )

        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(post_resp=_make_response(409, {}))
        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(CloneDestinationExistsError):
                backend.clone_working_copy("/g/repo", "/a/u/repo")

    def test_create_clone_at_path_does_not_send_if_absent(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(post_resp=_make_response(200, {}))
        with patch.dict(sys.modules, {"requests": mock_req}):
            backend.create_clone_at_path("/src", "/dst")
        assert "if_absent" not in mock_req.post.call_args[1]["json"]

    def test_stat_working_copy(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(
            post_resp=_make_response(
                200, {"path": "/a", "exists": True, "is_dir": True}
            )
        )
        with patch.dict(sys.modules, {"requests": mock_req}):
            stat_result = backend.stat_working_copy("/a")
        assert (stat_result.exists, stat_result.is_dir) == (True, True)
        assert mock_req.post.call_args[0][0].endswith("/clone-path/stat")
        assert mock_req.post.call_args[1]["json"] == {"path": "/a"}
        headers = mock_req.post.call_args[1]["headers"]
        assert headers["Authorization"] == "Bearer test-api-key"

    def test_stat_wrong_shape_raises_not_absent(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(post_resp=_make_response(200, {}))
        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(RuntimeError, match="exists/is_dir"):
                backend.stat_working_copy("/a")

    def test_stat_http_error_raises(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(post_resp=_make_response(503, {}))
        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(RuntimeError, match="HTTP 503"):
                backend.stat_working_copy("/a")

    def test_delete_working_copy(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(
            post_resp=_make_response(200, {"path": "/a", "deleted": False})
        )
        with patch.dict(sys.modules, {"requests": mock_req}):
            assert backend.delete_working_copy("/a") is False
        assert mock_req.post.call_args[0][0].endswith("/clone-path/delete")

    def test_delete_wrong_shape_and_transport_error_raise(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(post_resp=_make_response(200, []))
        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(RuntimeError, match="not an object"):
                backend.delete_working_copy("/a")
        mock_req = _mock_delegated_requests(
            post_side_effect=_FakeRequestException("conn refused")
        )
        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(RuntimeError, match="conn refused"):
                backend.delete_working_copy("/a")


class TestDelegatedCloneBackendMoveWorkingCopy:
    """POST /clone-path/move {from, to} -- an atomic rename; a
    the content service without the route answers 404 naming no path: False, so the
    caller copies instead."""

    def test_move_posts_from_and_to(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(
            post_resp=_make_response(
                200, {"from": "/g/old", "to": "/g/new", "moved": True}
            )
        )
        with patch.dict(sys.modules, {"requests": mock_req}):
            assert backend.move_working_copy("/g/old", "/g/new") is True
        assert mock_req.post.call_args[0][0].endswith("/clone-path/move")
        assert mock_req.post.call_args[1]["json"] == {"from": "/g/old", "to": "/g/new"}

    def test_a_content_service_without_the_route_reads_as_unsupported(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        response = _make_response(404, {"message": "Cannot POST /clone-path/move"})
        response.text = '{"message": "Cannot POST /clone-path/move"}'
        mock_req = _mock_delegated_requests(post_resp=response)
        with patch.dict(sys.modules, {"requests": mock_req}):
            assert backend.move_working_copy("/g/old", "/g/new") is False

    def test_a_missing_source_raises(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        response = _make_response(404, {"message": "from does not exist"})
        response.text = '{"statusCode": 404, "message": "from does not exist"}'
        mock_req = _mock_delegated_requests(post_resp=response)
        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(RuntimeError):
                backend.move_working_copy("/g/old", "/g/new")

    def test_an_existing_target_is_refused(self, tmp_path):
        from code_indexer.server.storage.shared.clone_backend import (
            CloneDestinationExistsError,
        )

        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(post_resp=_make_response(409, {}))
        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(CloneDestinationExistsError):
                backend.move_working_copy("/g/old", "/g/new")


class TestDelegatedCloneBackendMoveAnswers:
    """The move's other answers raise (never read as "moved")."""

    @pytest.mark.parametrize("status", [400, 401, 403, 503])
    def test_a_refusal_raises(self, tmp_path, status):
        backend = _make_delegated_backend(str(tmp_path))
        response = _make_response(status, {"message": "no"})
        response.text = '{"message": "no"}'
        mock_req = _mock_delegated_requests(post_resp=response)
        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(RuntimeError):
                backend.move_working_copy("/g/old", "/g/new")

    def test_a_200_without_moved_raises(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        mock_req = _mock_delegated_requests(post_resp=_make_response(200, {}))
        with patch.dict(sys.modules, {"requests": mock_req}):
            with pytest.raises(RuntimeError, match="moved"):
                backend.move_working_copy("/g/old", "/g/new")


class TestDelegatedCloneBackendSnapshotMethods:
    """Snapshot-registry / delete methods run locally on the shared mount
    (composed LocalCloneBackend) — no the content service call, no working-tree copy."""

    def test_delete_clone_removes_directory(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        target = tmp_path / "clone"
        target.mkdir()

        assert backend.delete_clone(str(target)) is True
        assert not target.exists()

    def test_list_clones_reads_versioned_dir(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        ns_dir = tmp_path / ".versioned" / "myns"
        (ns_dir / "v_1").mkdir(parents=True)

        clones = backend.list_clones("myns")

        assert len(clones) == 1
        assert clones[0]["name"] == "v_1"
        assert clones[0]["namespace"] == "myns"

    def test_clone_exists_reflects_disk(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        (tmp_path / ".versioned" / "ns" / "v_9").mkdir(parents=True)

        assert backend.clone_exists("ns", "v_9") is True
        assert backend.clone_exists("ns", "missing") is False

    def test_create_clone_delegates_to_local(self, tmp_path):
        backend = _make_delegated_backend(str(tmp_path))
        src = tmp_path / "src"
        src.mkdir()
        (src / "f.txt").write_text("data")

        result = backend.create_clone(str(src), "ns", "v_1")

        assert result.endswith("/.versioned/ns/v_1")
        assert Path(result).is_dir()
