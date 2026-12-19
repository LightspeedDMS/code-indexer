import json
import os
import shutil
import types
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import requests as real_requests

# ^ external cow-storage-daemon 0.4.0 POST /api/v1/clones/{identity}/release; registered identity => POST 409; doc:cow-storage-daemon/docs/api/clone-release.md
_PREFIX = "/api/v1/"
_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)
_UNSUPPORTED_BODIES = {
    404: {"detail": "Not Found"},
    405: {"detail": "Method Not Allowed"},
}


def _response(status: int, body: Any) -> real_requests.Response:
    resp = real_requests.Response()
    resp.status_code = status
    resp._content = json.dumps(body).encode()
    resp.url = "http://cow-daemon.example.invalid"
    return resp


def _not_found() -> real_requests.Response:
    return _response(404, {"error": "Not found", "code": "NOT_FOUND"})


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class CowDaemonRegistry:
    def __init__(self) -> None:
        self.clones: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.jobs: Dict[str, Dict[str, Any]] = {}
        self.deletes: List[Tuple[str, str]] = []
        self.releases: List[Tuple[Tuple[str, str], Dict[str, Any]]] = []
        self.fail_deletes = False
        self.fail_delete_keys: Set[Tuple[str, str]] = set()
        self.release_unsupported_status: Optional[int] = None
        self.version = "0.4.0"
        self.health_checks = 0
        # ^ external daemon stores Path(dest).resolve(); True mirrors a symlinked base_path
        self.resolve_paths = False
        self.on_post: Optional[Callable[[dict], None]] = None
        self.on_release: Optional[Callable[[Tuple[str, str]], None]] = None
        self._registrations = 0

    def register(
        self, namespace: str, name: str, clone_path: str, source_path: str
    ) -> None:
        self._registrations += 1
        created = _EPOCH + timedelta(seconds=self._registrations)
        self.clones[(namespace, name)] = {
            "namespace": namespace,
            "name": name,
            "source_path": source_path,
            "clone_path": (
                os.path.realpath(clone_path) if self.resolve_paths else clone_path
            ),
            "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "size_bytes": 0,
        }

    def module(self) -> types.ModuleType:
        mod = types.ModuleType("requests")
        setattr(mod, "post", self._post)
        setattr(mod, "get", self._get)
        setattr(mod, "delete", self._delete)
        setattr(mod, "HTTPError", real_requests.HTTPError)
        return mod

    @staticmethod
    def _route(url: str) -> List[str]:
        return url.split(_PREFIX, 1)[1].split("/")

    def _post(self, url: str, json: Optional[dict] = None, **_: Any):
        assert json is not None
        parts = self._route(url)
        if len(parts) == 4 and parts[0] == "clones" and parts[3] == "release":
            return self._release((parts[1], parts[2]), json)
        if self.on_post is not None:
            self.on_post(json)
        key = (json["namespace"], json["name"])
        if key in self.clones:
            return _response(409, {"error": "Clone already exists", "code": "CONFLICT"})
        dest = json["dest_path"]
        shutil.copytree(json["source_path"], dest, symlinks=True)
        self.register(key[0], key[1], dest, json["source_path"])
        job_id = str(uuid.uuid4())
        # ^ why completed at submit, not a running job; the stand-in copies before the first poll
        self.jobs[job_id] = {"status": "completed", "clone_path": dest}
        return _response(202, {"job_id": job_id, "status": "pending"})

    def _release(self, key: Tuple[str, str], body: dict):
        status = self.release_unsupported_status
        if status is not None:
            return _response(status, _UNSUPPORTED_BODIES[status])
        if self.on_release is not None:
            self.on_release(key)
        self.releases.append((key, dict(body)))
        clone = self.clones.get(key)
        if clone is None:
            return _not_found()
        expected_at = body.get("expected_created_at")
        if os.path.realpath(body["expected_clone_path"]) != os.path.realpath(
            clone["clone_path"]
        ) or (
            expected_at is not None
            and _instant(expected_at) != _instant(clone["created_at"])
        ):
            return _response(
                409,
                {
                    "error": "Clone registration changed since it was observed",
                    "code": "CLONE_REGISTRATION_CHANGED",
                    "current_clone_path": clone["clone_path"],
                    "current_created_at": clone["created_at"],
                },
            )
        return self._remove(key, clone)

    def _get(self, url: str, **_: Any):
        parts = self._route(url)
        if parts == ["health"]:
            self.health_checks += 1
            return _response(200, {"status": "healthy", "version": self.version})
        if parts[0] == "jobs" and len(parts) == 2 and parts[1] in self.jobs:
            return _response(200, self.jobs[parts[1]])
        if parts[0] != "clones" or len(parts) != 3:
            return _not_found()
        clone = self.clones.get((parts[1], parts[2]))
        return _not_found() if clone is None else _response(200, clone)

    def _delete(self, url: str, **_: Any):
        parts = self._route(url)
        if parts[0] != "clones" or len(parts) != 3:
            return _not_found()
        key = (parts[1], parts[2])
        self.deletes.append(key)
        clone = self.clones.get(key)
        if clone is None:
            return _not_found()
        return self._remove(key, clone)

    def _remove(self, key: Tuple[str, str], clone: Dict[str, Any]):
        if self.fail_deletes or key in self.fail_delete_keys:
            return _response(
                500,
                {
                    "error": "Failed to remove clone directory",
                    "code": "CLONE_DELETE_FAILED",
                    "errno": "EIO",
                    "detail": "I/O error",
                },
            )
        if os.path.exists(clone["clone_path"]):
            shutil.rmtree(clone["clone_path"])
        del self.clones[key]
        return _response(
            200, {"status": "deleted", "namespace": key[0], "name": key[1]}
        )
