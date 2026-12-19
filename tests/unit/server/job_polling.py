from __future__ import annotations

import time
from typing import Any, Dict

from fastapi.testclient import TestClient

TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})


def poll_job(client: TestClient, job_id: str, timeout: float = 30.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/jobs/{job_id}")
        assert resp.status_code == 200, resp.text
        body: Dict[str, Any] = resp.json()
        if body["status"] in TERMINAL_JOB_STATUSES:
            return body
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish within {timeout}s")
