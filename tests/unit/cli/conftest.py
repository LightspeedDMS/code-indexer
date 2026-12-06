"""Systemd seam for the auto-update installer CLI."""

import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

import pytest


@dataclass
class AutoUpdateSystemd:
    user: str
    interpreter: str = sys.executable
    content: str = ""
    allow_probe: bool = True
    probes: List[List[str]] = field(default_factory=list)

    def run(self, cmd, *args, **kwargs) -> subprocess.CompletedProcess:
        if cmd[:2] == ["systemctl", "show"]:
            runtime = self.interpreter
            return subprocess.CompletedProcess(
                cmd,
                0,
                "LoadState=loaded\nFragmentPath=/etc/systemd/system/cidx-server.service\n"
                f"ExecStart={{ path={runtime} ; argv[]={runtime} -m uvicorn ; ignore_errors=no ; pid=0 }}\n"
                f"User={self.user}\n",
                "",
            )
        if "-I" in cmd:
            self.probes.append(cmd)
            return subprocess.CompletedProcess(
                cmd,
                0 if self.allow_probe else 1,
                "3.11.9\n" if self.allow_probe else "",
                "" if self.allow_probe else "Permission denied",
            )
        if cmd[:2] == ["sudo", "cp"] and str(cmd[2]).endswith(".service"):
            self.content = Path(cmd[2]).read_text()
        return subprocess.CompletedProcess(cmd, 0)


@pytest.fixture
def auto_update_systemd(monkeypatch: pytest.MonkeyPatch) -> AutoUpdateSystemd:
    fixture = AutoUpdateSystemd(os.getenv("USER") or os.environ["LOGNAME"])
    monkeypatch.setattr("code_indexer.cli.subprocess.run", fixture.run)
    monkeypatch.setattr(
        "code_indexer.cli.subprocess.check_output",
        lambda *args, **kwargs: "/fake/repo/path\n",
    )
    return fixture
